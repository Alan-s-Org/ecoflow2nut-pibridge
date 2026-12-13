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

    @property
    def connected(self) -> bool:
        return self._conn is not None

    async def connect(self) -> None:
        """Open (and create) the database file and ensure the schema exists."""
        await asyncio.to_thread(self._connect_sync)
        log.info("db.connected", backend="sqlite", path=self._config.path)

    def _connect_sync(self) -> None:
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
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "t" not in existing:
            # Database from before the integer column: add it and fill it once.
            log.warning("db.migrating", step="epoch_column", path=self._config.path)
            started = time.monotonic()
            conn.execute(f"ALTER TABLE {table} ADD COLUMN t INTEGER")
            conn.execute(f"UPDATE {table} SET t = CAST(strftime('%s', ts) AS INTEGER)")
            log.info(
                "db.migrated",
                step="epoch_column",
                seconds=round(time.monotonic() - started, 1),
            )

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

            CREATE INDEX IF NOT EXISTS {table}_device_t_idx ON {table} (device, t);
            -- Superseded by the integer index; dropping it saves a write per row.
            DROP INDEX IF EXISTS {table}_device_ts_idx;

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
            # First start with the rollup: build it from whatever is already
            # stored. A one-off full scan -- tens of seconds on a Pi Zero for a
            # 90-day database -- after which the trigger keeps it current.
            started = time.monotonic()
            agg = ", ".join(f"sum({c}), count({c})" for c in _METRIC_COLUMNS)
            names = ", ".join(f"s_{c}, c_{c}" for c in _METRIC_COLUMNS)
            conn.execute(
                f"INSERT OR REPLACE INTO {rollup} (device, t, n, {names}) "
                f"SELECT device, (t / 60) * 60, count(*), {agg} FROM {table} "
                "WHERE t IS NOT NULL GROUP BY device, (t / 60) * 60"
            )
            log.info(
                "db.migrated",
                step="minute_rollup",
                seconds=round(time.monotonic() - started, 1),
            )
        conn.commit()
        self._conn = conn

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
        if bucket % 60 or first_minute >= last_minute:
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
