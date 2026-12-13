"""Optional local SQLite telemetry logging for the EcoFlow NUT bridge.

A 100%-local store built on the Python standard library (``sqlite3``) -- no extra
dependency and no separate database server, so the whole bridge can run
self-contained on a Raspberry Pi. It mirrors :class:`ecoflow_nut.db.TelemetryStore`
(same method signatures) so the daemon can use either backend interchangeably.

``sqlite3`` is blocking, so every call runs in a worker thread via
``asyncio.to_thread`` and an :class:`asyncio.Lock` serialises access to the single
connection (kept ``check_same_thread=False`` for that reason).

Each row carries an integer epoch column ``t`` (indexed with the device), so
windowing and bucketing are integer arithmetic. The original text ``ts`` column
is kept for readability and for older databases, which are migrated in place on
first start: parsing ``ts`` with ``strftime`` on every row of every chart query
was the main cost on a Raspberry Pi Zero.

A per-minute rollup table (``<table>_1m``) holds the sum and count of each metric,
kept current by a trigger on every insert. A window whose buckets are whole
minutes reads that table for its interior and the raw rows only for its two
partial edge minutes, so a 30-day chart touches ~43k rows instead of ~260k. The
sums and counts make the result identical to averaging the raw rows.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from .config import SqliteConfig
from .db import _METRIC_COLUMNS, _ident, bucket_seconds, resolve_window
from .state import DeviceState

log = structlog.get_logger(__name__)

# PRAGMA user_version once the epoch column, its index and the rollup are in
# place. Lower means a migration is still owed (possibly a half-finished one).
_SCHEMA_VERSION = 2
# Rows per migration chunk: a second or two on a Pi Zero 2W, so a sample waiting
# on the lock is never held for long.
_MIGRATE_CHUNK_ROWS = 20_000


def _window_bounds(since: float, until: float) -> tuple[int, int]:
    """Whole-second bounds for a window, widened so nothing is truncated inward."""
    return math.floor(since), math.ceil(until)


# Per-sample columns with their SQLite affinity. Booleans are stored as 0/1.
_COLUMN_TYPES = {
    "soc_percent": "REAL",
    "ac_input_watts": "REAL",
    "ac_output_watts": "REAL",
    "usb_output_watts": "REAL",
    "usbc_output_watts": "REAL",
    "input_watts": "REAL",
    "output_watts": "REAL",
    "runtime_seconds": "INTEGER",
    "status": "TEXT",
    "ac_input_present": "INTEGER",
    "ac_output_on": "INTEGER",
    "remain_charge_min": "INTEGER",
    "remain_discharge_min": "INTEGER",
    "error_code": "INTEGER",
    # Appended deliberately: ALTER TABLE ADD COLUMN puts new columns last,
    # so appending here keeps a migrated database and a fresh one identical.
    "solar_input_watts": "REAL",
}


class SqliteTelemetryStore:
    """Persists telemetry samples to a local SQLite file and serves history."""

    def __init__(self, config: SqliteConfig) -> None:
        self._config = config
        self._table = _ident(config.table)
        self._rollup = _ident(f"{config.table}_1m")
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        self._last_write_monotonic = 0.0
        self._migrated = False
        self._migration: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        return self._conn is not None

    async def connect(self) -> None:
        """Open (and create) the database file and ensure the schema exists.

        Returns quickly even on a large database from an older version: the
        one-off migration (filling ``t``, building the index and the rollup)
        runs in the background, in chunks, so it never holds up the BLE link
        and the NUT state file. Until it finishes, queries scan raw rows.
        """
        needs = await asyncio.to_thread(self._connect_sync)
        log.info("db.connected", backend="sqlite", path=self._config.path)
        if needs:
            self._migration = asyncio.create_task(self._migrate(needs))
        else:
            self._migrated = True

    @property
    def migrated(self) -> bool:
        return self._migrated

    async def wait_migrated(self) -> None:
        """Wait for a background migration, if one is running."""
        if self._migration is not None:
            await asyncio.shield(self._migration)

    def _connect_sync(self) -> set[str]:
        path = Path(self._config.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._config.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # WAL + NORMAL: durable enough for telemetry, far less SD-card wear.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        table = self._table
        columns = ",\n                ".join(
            f"{name} {affinity}" for name, affinity in _COLUMN_TYPES.items()
        )
        conn.executescript(f"""
            CREATE TABLE IF NOT EXISTS {table} (
                ts     TEXT NOT NULL DEFAULT (datetime('now')),
                device TEXT NOT NULL,
                {columns},
                t      INTEGER
            );
            """)
        self._add_missing_columns(conn)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        needs: set[str] = set()
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "t" not in existing:
            # Instant: SQLite only rewrites the schema. Filling it is deferred.
            conn.execute(f"ALTER TABLE {table} ADD COLUMN t INTEGER")
        if version < _SCHEMA_VERSION:
            # Also covers a migration that an earlier version started but did
            # not finish: the fill only touches rows still missing t.
            # The rollup is recounted too: an interrupted run may have left it
            # short, and a recount of a correct one changes nothing.
            needs |= {"fill", "index", "rollup"}

        rollup = self._rollup
        sums = ", ".join(f"s_{c} REAL, c_{c} INTEGER" for c in _METRIC_COLUMNS)
        had_rollup = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (rollup,),
        ).fetchone()
        t_expr = "coalesce(NEW.t, CAST(strftime('%s', NEW.ts) AS INTEGER))"
        new_vals = ", ".join(f"NEW.{c}, NEW.{c} IS NOT NULL" for c in _METRIC_COLUMNS)
        upsert = ", ".join(
            f"s_{c} = coalesce(s_{c}, 0) + coalesce(excluded.s_{c}, 0), "
            f"c_{c} = c_{c} + excluded.c_{c}"
            for c in _METRIC_COLUMNS
        )
        conn.executescript(f"""
            CREATE TABLE IF NOT EXISTS {rollup} (
                device TEXT NOT NULL,
                t      INTEGER NOT NULL,
                n      INTEGER NOT NULL,
                {sums},
                PRIMARY KEY (device, t)
            ) WITHOUT ROWID;


            -- Rows inserted without t (older tools, hand-written SQL) still get it.
            CREATE TRIGGER IF NOT EXISTS {table}_fill_t AFTER INSERT ON {table}
            WHEN NEW.t IS NULL BEGIN
                UPDATE {table} SET t = CAST(strftime('%s', NEW.ts) AS INTEGER)
                WHERE rowid = NEW.rowid;
            END;

            """)
        # A metric added in a later version needs its rollup columns too. Old
        # minutes then read as "no samples" for it (count 0), never as zero.
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({rollup})")}
        for c in _METRIC_COLUMNS:
            if f"s_{c}" not in have:
                conn.execute(f"ALTER TABLE {rollup} ADD COLUMN s_{c} REAL")
                conn.execute(
                    f"ALTER TABLE {rollup} ADD COLUMN c_{c} INTEGER NOT NULL DEFAULT 0"
                )
        # Rebuilt on every start so it always covers the current metric list.
        names = ", ".join(f"s_{c}, c_{c}" for c in _METRIC_COLUMNS)
        conn.executescript(f"""
            DROP TRIGGER IF EXISTS {table}_rollup;
            CREATE TRIGGER {table}_rollup AFTER INSERT ON {table}
            BEGIN
                INSERT INTO {rollup} (device, t, n, {names}) VALUES (
                    NEW.device, ({t_expr} / 60) * 60, 1, {new_vals}
                )
                ON CONFLICT (device, t) DO UPDATE SET n = n + 1, {upsert};
            END;
            """)
        if not had_rollup:
            needs.add("rollup")
        if needs and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None:
            # Nothing stored yet: the whole "migration" is one empty index.
            self._migrate_index_sync(conn)
            needs = set()
        if not needs:
            conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        conn.commit()
        self._conn = conn
        return needs

    # -- one-off migration of an older database, in the background ---------- #
    async def _migrate(self, needs: set[str]) -> None:
        """Bring an older database up to date without blocking anything.

        Each chunk takes the store's lock for a moment and releases it, so new
        samples keep being recorded and the chart keeps answering (from raw
        rows) while this runs. On a Pi Zero 2W with a large database this can
        take many minutes; the BLE link and NUT are unaffected.
        """
        log.warning("db.migrating", path=self._config.path, steps=sorted(needs))
        started = time.monotonic()
        try:
            if "fill" in needs:
                filled = 0
                lo, hi = await self._locked(self._rowid_bounds_sync)
                for start in range(lo, hi + 1, _MIGRATE_CHUNK_ROWS):
                    filled += await self._locked(
                        self._fill_t_chunk_sync, start, start + _MIGRATE_CHUNK_ROWS
                    )
                log.info(
                    "db.migrated",
                    step="epoch_column",
                    rows=filled,
                    seconds=round(time.monotonic() - started, 1),
                )
            if "index" in needs:
                await self._locked(self._migrate_index_sync)
                log.info(
                    "db.migrated",
                    step="index",
                    seconds=round(time.monotonic() - started, 1),
                )
            if "rollup" in needs:
                devices = await self._locked(self._devices_sync)
                for device in devices:
                    lo_t, hi_t = await self._locked(self._t_bounds_sync, device)
                    day = 86400
                    for a in range((lo_t // day) * day, hi_t + 1, day):
                        await self._locked(self._rebuild_rollup_sync, device, a, a + day)
                log.info(
                    "db.migrated",
                    step="minute_rollup",
                    seconds=round(time.monotonic() - started, 1),
                )
            await self._locked(self._set_version_sync)
            self._migrated = True
            log.info("db.migration_done", seconds=round(time.monotonic() - started, 1))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - history must never stop the bridge
            log.error(
                "db.migration_failed", error=str(exc), error_type=type(exc).__name__
            )

    async def _locked(self, fn: Any, *args: Any) -> Any:
        if self._conn is None:
            raise RuntimeError("store closed during migration")
        async with self._lock:
            return await asyncio.to_thread(fn, *args)

    def _rowid_bounds_sync(self) -> tuple[int, int]:
        assert self._conn is not None
        lo, hi = self._conn.execute(
            f"SELECT coalesce(min(rowid), 0), coalesce(max(rowid), -1) FROM {self._table}"
        ).fetchone()
        return int(lo), int(hi)

    def _fill_t_chunk_sync(self, lo: int, hi: int) -> int:
        assert self._conn is not None
        cur = self._conn.execute(
            f"UPDATE {self._table} SET t = CAST(strftime('%s', ts) AS INTEGER) "
            "WHERE rowid >= ? AND rowid < ? AND t IS NULL",
            (lo, hi),
        )
        self._conn.commit()
        return cur.rowcount

    def _migrate_index_sync(self, conn: sqlite3.Connection | None = None) -> None:
        conn = conn or self._conn
        assert conn is not None
        conn.executescript(f"""
            CREATE INDEX IF NOT EXISTS {self._table}_device_t_idx
                ON {self._table} (device, t);
            -- Superseded by the integer index; dropping it saves a write per row.
            DROP INDEX IF EXISTS {self._table}_device_ts_idx;
            """)

    def _devices_sync(self) -> list[str]:
        assert self._conn is not None
        return [
            r[0] for r in self._conn.execute(f"SELECT DISTINCT device FROM {self._table}")
        ]

    def _t_bounds_sync(self, device: str) -> tuple[int, int]:
        assert self._conn is not None
        lo, hi = self._conn.execute(
            f"SELECT coalesce(min(t), 0), coalesce(max(t), -1) FROM {self._table} "
            "WHERE device = ?",
            (device,),
        ).fetchone()
        return int(lo), int(hi)

    def _rebuild_rollup_sync(self, device: str, lo: int, hi: int) -> None:
        """Recount one day of rollup minutes from the raw rows.

        A recount, not an add: rows recorded since the trigger existed are
        already in the rollup, and are counted again here exactly once.
        """
        assert self._conn is not None
        agg = ", ".join(f"sum({c}), count({c})" for c in _METRIC_COLUMNS)
        names = ", ".join(f"s_{c}, c_{c}" for c in _METRIC_COLUMNS)
        self._conn.execute(
            f"DELETE FROM {self._rollup} WHERE device = ? AND t >= ? AND t < ?",
            (device, lo, hi),
        )
        self._conn.execute(
            f"INSERT INTO {self._rollup} (device, t, n, {names}) "
            f"SELECT device, (t / 60) * 60, count(*), {agg} FROM {self._table} "
            "WHERE device = ? AND t >= ? AND t < ? GROUP BY device, (t / 60) * 60",
            (device, lo, hi),
        )
        self._conn.commit()

    def _set_version_sync(self) -> None:
        assert self._conn is not None
        self._conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        self._conn.commit()

    def _add_missing_columns(self, conn: sqlite3.Connection) -> None:
        """Add columns introduced after this database was created.

        CREATE TABLE IF NOT EXISTS leaves an existing table untouched, so a
        database from an older version would silently keep failing every insert
        once a metric is added.
        """
        existing = {
            row["name"] for row in conn.execute(f"PRAGMA table_info({self._table})")
        }
        for name, affinity in _COLUMN_TYPES.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {self._table} ADD COLUMN {name} {affinity}")
                log.info("db.column_added", column=name, backend="sqlite")

    async def close(self) -> None:
        if self._migration is not None and not self._migration.done():
            # Safe to stop between chunks: the next start resumes it.
            self._migration.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._migration
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            await asyncio.to_thread(conn.close)

    async def record(
        self,
        device: str,
        state: DeviceState,
        status: str,
        runtime_seconds: int,
    ) -> None:
        """Insert one sample, honouring the min-interval throttle."""
        if self._conn is None:
            return
        now = asyncio.get_running_loop().time()
        if (
            self._config.min_interval_seconds
            and self._last_write_monotonic
            and now - self._last_write_monotonic < self._config.min_interval_seconds
        ):
            return
        self._last_write_monotonic = now
        values = (
            int(time.time()),
            device,
            state.soc_percent,
            state.ac_input_watts,
            state.ac_output_watts,
            state.usb_output_watts,
            state.usbc_output_watts,
            state.input_watts,
            state.output_watts,
            runtime_seconds,
            status,
            state.ac_input_present,
            state.ac_output_on,
            state.remain_charge_minutes,
            state.remain_discharge_minutes,
            state.error_code,
            state.solar_input_watts,
        )
        try:
            async with self._lock:
                await asyncio.to_thread(self._insert_sync, values)
        except Exception as exc:  # noqa: BLE001 - logging must never crash the poll
            log.warning("db.record_failed", error=str(exc))

    def _insert_sync(self, values: tuple[Any, ...]) -> None:
        assert self._conn is not None
        placeholders = ", ".join(["?"] * len(values))
        columns = "t, device, " + ", ".join(_COLUMN_TYPES)
        self._conn.execute(
            f"INSERT INTO {self._table} ({columns}) VALUES ({placeholders})", values
        )
        self._conn.commit()

    async def history(
        self,
        device: str,
        minutes: int = 60,
        max_points: int = 240,
        *,
        since: float | None = None,
        until: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return down-sampled averages over a time window for a device.

        The window is either explicit (``since``/``until`` as epoch seconds, used
        by the chart's zoom and pan) or the last ``minutes``. Buckets are anchored
        to the Unix epoch rather than to the window start, so panning does not
        resample onto shifting boundaries (which would make the line shimmer).
        """
        if self._conn is None:
            return []
        start, end = resolve_window(minutes, since, until)
        bucket = bucket_seconds(end - start, max_points)
        async with self._lock:
            rows = await asyncio.to_thread(self._history_sync, device, start, end, bucket)
        return rows

    def _history_sync(
        self, device: str, since: float, until: float, bucket: int
    ) -> list[dict[str, Any]]:
        rows = self._bucketed(device, since, until, bucket, _METRIC_COLUMNS)
        return [
            {
                "ts": datetime.fromtimestamp(int(r["bucket"]), tz=UTC).isoformat(),
                **{c: r[c] for c in _METRIC_COLUMNS},
            }
            for r in rows
        ]

    def _bucketed(
        self,
        device: str,
        since: float,
        until: float,
        bucket: int,
        metrics: tuple[str, ...],
    ) -> list[sqlite3.Row]:
        """Per-bucket averages of ``metrics`` over ``[since, until)``.

        Buckets are anchored to the Unix epoch. Whole-minute buckets read the
        rollup for every minute fully inside the window and the raw rows only for
        the clipped minutes at either edge, so the answer matches a raw scan.
        """
        assert self._conn is not None
        start, end = _window_bounds(since, until)
        first_minute = -(-start // 60) * 60
        last_minute = (end // 60) * 60
        if bucket % 60 or first_minute >= last_minute or not self._migrated:
            averages = ", ".join(f"avg({c}) AS {c}" for c in metrics)
            sql = (
                f"SELECT (t / ?) * ? AS bucket, {averages} FROM {self._table} "
                "WHERE device = ? AND t >= ? AND t < ? "
                "GROUP BY bucket ORDER BY bucket ASC"
            )
            return self._conn.execute(
                sql, (bucket, bucket, device, start, end)
            ).fetchall()

        raw_cols = ", ".join(f"{c} AS s_{c}, {c} IS NOT NULL AS c_{c}" for c in metrics)
        roll_cols = ", ".join(f"s_{c}, c_{c}" for c in metrics)
        averages = ", ".join(
            f"CAST(sum(s_{c}) AS REAL) / sum(c_{c}) AS {c}" for c in metrics
        )
        raw = (
            f"SELECT t, {raw_cols} FROM {self._table} "
            "WHERE device = ? AND t >= ? AND t < ?"
        )
        sql = (
            f"SELECT (t / ?) * ? AS bucket, {averages} FROM ("
            f"SELECT t, {roll_cols} FROM {self._rollup} "
            "WHERE device = ? AND t >= ? AND t < ? "
            f"UNION ALL {raw} UNION ALL {raw}"
            ") GROUP BY bucket ORDER BY bucket ASC"
        )
        params = (
            bucket,
            bucket,
            device,
            first_minute,
            last_minute,
            device,
            start,
            first_minute,
            device,
            last_minute,
            end,
        )
        return self._conn.execute(sql, params).fetchall()

    async def energy_series(
        self,
        device: str,
        minutes: int,
        bucket_width: int,
        *,
        since: float | None = None,
        until: float | None = None,
    ) -> list[dict[str, Any]]:
        """Average AC in/out watts per fixed-width bucket, for energy costing."""
        if self._conn is None:
            return []
        start, end = resolve_window(minutes, since, until)
        bucket_width = max(1, int(bucket_width))
        async with self._lock:
            return await asyncio.to_thread(
                self._energy_series_sync, device, start, end, bucket_width
            )

    def _energy_series_sync(
        self, device: str, since: float, until: float, bucket: int
    ) -> list[dict[str, Any]]:
        rows = self._bucketed(
            device,
            since,
            until,
            bucket,
            ("ac_input_watts", "ac_output_watts", "solar_input_watts"),
        )
        return [
            {
                "ts": datetime.fromtimestamp(int(r["bucket"]), tz=UTC).isoformat(),
                "in_w": r["ac_input_watts"],
                "out_w": r["ac_output_watts"],
                "solar_w": r["solar_input_watts"],
            }
            for r in rows
        ]

    async def prune(self, device: str) -> None:
        """Delete rows older than the configured retention window (if any)."""
        if self._conn is None or not self._config.retention_days:
            return
        try:
            async with self._lock:
                await asyncio.to_thread(self._prune_sync, device)
        except Exception as exc:  # noqa: BLE001
            log.warning("db.prune_failed", error=str(exc))

    def _prune_sync(self, device: str) -> None:
        assert self._conn is not None
        cutoff = int(time.time()) - int(self._config.retention_days) * 86400
        self._conn.execute(
            f"DELETE FROM {self._table} WHERE device = ? AND t < ?", (device, cutoff)
        )
        # Rollup minutes go with their raw rows. The one minute straddling the
        # cutoff keeps its rollup row until the next prune; 90 days back, that
        # is not worth a recount.
        self._conn.execute(
            f"DELETE FROM {self._rollup} WHERE device = ? AND t < ?",
            (device, (cutoff // 60) * 60),
        )
        self._conn.commit()
