"""Tests for the local SQLite telemetry store (real on-disk database)."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ecoflow_nut.config import SqliteConfig
from ecoflow_nut.db import bucket_seconds
from ecoflow_nut.db_sqlite import SqliteTelemetryStore
from ecoflow_nut.state import DeviceState


def _state(soc: float, ac_out: float) -> DeviceState:
    return DeviceState(
        soc_percent=soc,
        ac_input_watts=0.0,
        ac_output_watts=ac_out,
        usb_output_watts=2.0,
        usbc_output_watts=0.0,
        input_watts=0.0,
        output_watts=ac_out,
        ac_input_present=False,
        ac_output_on=True,
        remain_charge_minutes=0,
        remain_discharge_minutes=120,
        error_code=0,
    )


async def _store(tmp_path: Path, **kw: object) -> SqliteTelemetryStore:
    config = SqliteConfig(
        enabled=True, path=str(tmp_path / "telemetry.db"), **kw  # type: ignore[arg-type]
    )
    store = SqliteTelemetryStore(config)
    await store.connect()
    return store


async def _record_at(
    store: SqliteTelemetryStore, at: float, state: DeviceState, status: str
) -> None:
    """``record()`` as if the clock read ``at``.

    Rewriting a row's timestamp after the fact would leave the per-minute rollup
    (filled by the insert trigger) pointing at the original minute.
    """
    from unittest import mock

    with mock.patch("ecoflow_nut.db_sqlite.time.time", return_value=at):
        await store.record("ecoflow", state, status, 3600)


async def test_connect_creates_file_and_parent(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "telemetry.db"
    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=str(db_path)))
    await store.connect()
    try:
        assert store.connected is True
        assert db_path.exists()
    finally:
        await store.close()
    assert store.connected is False


async def test_record_then_history_returns_points(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await store.record("ecoflow", _state(80, 100), "OB", 3600)
        await store.record("ecoflow", _state(60, 140), "OB LB", 1800)
        points = await store.history("ecoflow", minutes=60)
        assert points, "expected at least one bucket"
        # Averages cover the metric columns and a timestamp is present.
        assert "ts" in points[0]
        assert "soc_percent" in points[0]
        socs = [p["soc_percent"] for p in points if p["soc_percent"] is not None]
        assert socs and all(60 <= v <= 80 for v in socs)
    finally:
        await store.close()


def _insert_at(store: SqliteTelemetryStore, device: str, at: float, soc: float) -> None:
    """Insert a row with an explicit timestamp.

    ``record()`` relies on the column's ``datetime('now')`` default, so every row
    it writes lands in the same second and cannot exercise bucketing or windowing.
    """
    when = datetime.fromtimestamp(at, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    store._conn.execute(  # type: ignore[union-attr]
        "INSERT INTO ecoflow_samples (ts, device, soc_percent) VALUES (?, ?, ?)",
        (when, device, soc),
    )
    store._conn.commit()  # type: ignore[union-attr]


async def test_history_window_selects_only_rows_inside(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        for i in range(10):
            _insert_at(store, "ecoflow", base + i * 60, 50 + i)
        points = await store.history(
            "ecoflow", since=base + 120, until=base + 300, max_points=100
        )
        socs = [p["soc_percent"] for p in points]
        # Rows at +120, +180, +240 are inside; +300 is the exclusive upper bound.
        assert socs == [52, 53, 54]
    finally:
        await store.close()


async def test_history_window_is_half_open(tmp_path: Path) -> None:
    """A sample exactly at ``until`` belongs to the next window, not this one."""
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        _insert_at(store, "ecoflow", base, 10)
        _insert_at(store, "ecoflow", base + 60, 20)
        points = await store.history(
            "ecoflow", since=base, until=base + 60, max_points=100
        )
        assert [p["soc_percent"] for p in points] == [10]
    finally:
        await store.close()


async def test_history_buckets_are_epoch_aligned(tmp_path: Path) -> None:
    """Bucket boundaries must not move with the window, or panning shimmers."""
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        for i in range(20):
            _insert_at(store, "ecoflow", base + i * 30, 50 + i)
        # Two windows offset from one another must agree on shared boundaries.
        a = await store.history("ecoflow", since=base, until=base + 600, max_points=10)
        b = await store.history(
            "ecoflow", since=base + 137, until=base + 737, max_points=10
        )
        bucket = 60
        for points in (a, b):
            for p in points:
                epoch = datetime.fromisoformat(p["ts"]).timestamp()
                assert epoch % bucket == 0
        # Interior buckets must agree exactly. (The first and last bucket of any
        # window are clipped by its edges, so they legitimately hold fewer
        # samples -- only whole buckets are comparable.)
        interior = {p["ts"]: p["soc_percent"] for p in a[1:-1]}
        overlapping = [p for p in b[1:-1] if p["ts"] in interior]
        assert overlapping, "expected the two windows to share interior buckets"
        for p in overlapping:
            assert p["soc_percent"] == interior[p["ts"]]
    finally:
        await store.close()


async def test_history_averages_within_a_bucket(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        _insert_at(store, "ecoflow", base + 1, 40)
        _insert_at(store, "ecoflow", base + 2, 60)
        points = await store.history("ecoflow", since=base, until=base + 60, max_points=1)
        assert [p["soc_percent"] for p in points] == [50]
    finally:
        await store.close()


async def test_history_empty_window_returns_no_points(tmp_path: Path) -> None:
    """Live mode keeps the right edge just ahead of now; that is not an error."""
    store = await _store(tmp_path)
    try:
        await store.record("ecoflow", _state(50, 100), "OB", 3600)
        future = time.time() + 3600
        assert await store.history("ecoflow", since=future, until=future + 60) == []
    finally:
        await store.close()


async def test_history_max_points_clamped(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        _insert_at(store, "ecoflow", base, 50)
        for bad in (0, -5):
            points = await store.history(
                "ecoflow", since=base, until=base + 600, max_points=bad
            )
            assert len(points) >= 1
    finally:
        await store.close()


async def test_energy_series_window(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        store._conn.executemany(  # type: ignore[union-attr]
            "INSERT INTO ecoflow_samples (ts, device, ac_input_watts) "
            "VALUES (?, 'ecoflow', ?)",
            [
                (
                    datetime.fromtimestamp(base + i * 60, tz=UTC).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    100.0 * i,
                )
                for i in range(5)
            ],
        )
        store._conn.commit()  # type: ignore[union-attr]
        rows = await store.energy_series("ecoflow", 0, 60, since=base, until=base + 180)
        assert [r["in_w"] for r in rows] == [0.0, 100.0, 200.0]
    finally:
        await store.close()


async def test_a_store_with_no_solar_column_data_reports_no_solar(
    tmp_path: Path,
) -> None:
    """End to end for the solar/grid split's unknown case.

    These rows carry AC input and nothing else, as a model that does not report
    PV would write them. avg() over the all-NULL column must arrive at the
    pricing code as None -- coerce it to 0.0 anywhere on the way and the UI
    claims "100% grid" for a station that simply cannot see its own panels.
    """
    from ecoflow_nut.config import PricingConfig
    from ecoflow_nut.pricing import compute_energy

    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        store._conn.executemany(  # type: ignore[union-attr]
            "INSERT INTO ecoflow_samples (ts, device, ac_input_watts) "
            "VALUES (?, 'ecoflow', ?)",
            [
                (
                    datetime.fromtimestamp(base + i * 60, tz=UTC).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    500.0,
                )
                for i in range(5)
            ],
        )
        store._conn.commit()  # type: ignore[union-attr]
        rows = await store.energy_series("ecoflow", 0, 60, since=base, until=base + 300)

        assert all(r["solar_w"] is None for r in rows), "NULL must survive the query"
        money = compute_energy(rows, 60, PricingConfig(enabled=True))
        assert money["grid_kwh"] > 0, "the grid draw is real and still counted"
        assert money["solar_reported"] is False
        assert money["solar_share"] is None
    finally:
        await store.close()


async def test_history_filters_by_device(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await store.record("ecoflow", _state(50, 100), "OB", 3600)
        assert await store.history("other-device", minutes=60) == []
    finally:
        await store.close()


async def test_min_interval_throttles_writes(tmp_path: Path) -> None:
    store = await _store(tmp_path, min_interval_seconds=3600)
    try:
        await store.record("ecoflow", _state(80, 100), "OB", 3600)
        await store.record("ecoflow", _state(70, 100), "OB", 3600)  # throttled
        count = store._conn.execute(  # type: ignore[union-attr]
            "SELECT count(*) AS n FROM ecoflow_samples"
        ).fetchone()["n"]
        assert count == 1
    finally:
        await store.close()


async def test_min_interval_change_takes_effect_without_restart(tmp_path: Path) -> None:
    """The Settings page edits the live config object; the store must honour the
    new value on its next write rather than the one it was constructed with."""
    store = await _store(tmp_path, min_interval_seconds=3600)
    try:
        await store.record("ecoflow", _state(80, 100), "OB", 3600)
        await store.record("ecoflow", _state(70, 100), "OB", 3600)  # throttled
        store._config.min_interval_seconds = 0  # what a live edit does
        await store.record("ecoflow", _state(60, 100), "OB", 3600)
        count = store._conn.execute(  # type: ignore[union-attr]
            "SELECT count(*) AS n FROM ecoflow_samples"
        ).fetchone()["n"]
        assert count == 2
    finally:
        await store.close()


async def test_prune_deletes_only_rows_past_retention(tmp_path: Path) -> None:
    store = await _store(tmp_path, retention_days=7)
    try:
        now = time.time()
        _insert_at(store, "ecoflow", now - 30 * 86400, 10)  # older than retention
        _insert_at(store, "ecoflow", now - 1 * 86400, 20)  # inside retention
        await store.prune("ecoflow")
        rows = store._conn.execute(  # type: ignore[union-attr]
            "SELECT soc_percent FROM ecoflow_samples"
        ).fetchall()
        assert [r["soc_percent"] for r in rows] == [20]
    finally:
        await store.close()


async def test_prune_keeps_everything_when_retention_is_zero(tmp_path: Path) -> None:
    store = await _store(tmp_path, retention_days=0)
    try:
        _insert_at(store, "ecoflow", time.time() - 3650 * 86400, 10)
        await store.prune("ecoflow")
        count = store._conn.execute(  # type: ignore[union-attr]
            "SELECT count(*) AS n FROM ecoflow_samples"
        ).fetchone()["n"]
        assert count == 1
    finally:
        await store.close()


async def test_prune_leaves_other_devices_alone(tmp_path: Path) -> None:
    store = await _store(tmp_path, retention_days=7)
    try:
        _insert_at(store, "other-device", time.time() - 30 * 86400, 10)
        await store.prune("ecoflow")
        count = store._conn.execute(  # type: ignore[union-attr]
            "SELECT count(*) AS n FROM ecoflow_samples"
        ).fetchone()["n"]
        assert count == 1
    finally:
        await store.close()


async def test_noop_before_connect() -> None:
    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=":memory:"))
    assert store.connected is False
    assert await store.history("ecoflow", 60) == []
    await store.record("ecoflow", _state(50, 100), "OB", 1)  # must not raise
    await store.prune("ecoflow")


@pytest.mark.parametrize("bad", ["bad; drop", "a b"])
def test_unsafe_table_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        SqliteTelemetryStore(SqliteConfig(table=bad))


def test_missing_columns_are_added_to_an_existing_database(tmp_path):
    """CREATE TABLE IF NOT EXISTS leaves an old table alone.

    Without a migration, a database created before a metric existed would fail
    every insert from then on.
    """
    import sqlite3

    path = tmp_path / "telemetry.db"
    # A table as an older version would have created it: no solar column.
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE ecoflow_samples ("
        "ts TEXT NOT NULL DEFAULT (datetime('now')), device TEXT NOT NULL, "
        "soc_percent REAL)"
    )
    conn.commit()
    conn.close()

    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=str(path)))
    asyncio.run(store.connect())
    try:
        columns = {
            row[1]
            for row in store._conn.execute("PRAGMA table_info(ecoflow_samples)")  # type: ignore[union-attr]
        }
        assert "solar_input_watts" in columns
        # Every other later-added metric must be back too, not just the newest.
        assert {"ac_input_watts", "status", "error_code"} <= columns
    finally:
        asyncio.run(store.close())


async def test_solar_is_never_billed_as_grid_energy(tmp_path: Path) -> None:
    """Cost is metered on AC input alone, because the sun does not invoice.

    ``input_watts`` is the device's *total* intake -- mains plus PV plus the car
    port -- so costing against it would charge for every free watt harvested.
    Nothing pinned that choice before: it was correct only by construction, and
    a refactor reaching for the more obvious-sounding "input" column would have
    silently inflated every figure on the Energy page.
    """
    from ecoflow_nut.config import PricingConfig
    from ecoflow_nut.pricing import compute_energy

    store = await _store(tmp_path)
    try:
        # A sunny hour: 900 W of PV, nothing at all drawn from the wall.
        solar = DeviceState(
            soc_percent=80.0,
            ac_input_watts=0.0,
            solar_input_watts=900.0,
            input_watts=900.0,  # total intake, as the PD heartbeat reports it
            ac_output_watts=200.0,
            output_watts=200.0,
        )
        base = time.time() - 3600
        for i in range(6):
            await _record_at(store, base + i * 600, solar, "OL")
        store._conn.commit()  # type: ignore[union-attr]

        series = await store.energy_series("ecoflow", minutes=120, bucket_width=600)
        assert series, "the samples are there"
        assert all(
            (row["in_w"] or 0.0) == 0.0 for row in series
        ), "the grid series must see none of the solar"

        money = compute_energy(
            # Same price in both windows: the samples are placed relative to
            # "now", so whether they fall in HC or HP depends on the clock.
            series,
            600,
            PricingConfig(enabled=True, price_hp=0.25, price_hc=0.25),
        )
        assert money["grid_kwh"] == 0.0
        assert money["total_cost"] == 0.0
        assert money["peak_grid_watts"] == 0.0
    finally:
        await store.close()


async def test_mains_draw_is_still_billed(tmp_path: Path) -> None:
    """The other half: AC input must actually reach the bill."""
    from ecoflow_nut.config import PricingConfig
    from ecoflow_nut.pricing import compute_energy

    store = await _store(tmp_path)
    try:
        grid = DeviceState(
            soc_percent=50.0,
            ac_input_watts=600.0,
            solar_input_watts=0.0,
            input_watts=600.0,
            ac_output_watts=100.0,
        )
        base = time.time() - 3600
        for i in range(6):
            await _record_at(store, base + i * 600, grid, "OL")
        store._conn.commit()  # type: ignore[union-attr]

        series = await store.energy_series("ecoflow", minutes=120, bucket_width=600)
        money = compute_energy(
            # Same price in both windows: the samples are placed relative to
            # "now", so whether they fall in HC or HP depends on the clock.
            series,
            600,
            PricingConfig(enabled=True, price_hp=0.25, price_hc=0.25),
        )
        assert money["grid_kwh"] == pytest.approx(0.6, abs=0.01), "600 W for an hour"
        assert money["total_cost"] > 0
    finally:
        await store.close()


async def test_solar_reaches_the_savings_figure(tmp_path: Path) -> None:
    """Harvest has to survive the round trip through the store to be worth anything.

    The costing query gained a solar column; without this, a future edit could
    drop it and the Energy page would quietly report zero saved forever, which
    reads as "solar is not helping" rather than as a bug.
    """
    from ecoflow_nut.config import PricingConfig
    from ecoflow_nut.pricing import compute_energy

    store = await _store(tmp_path)
    try:
        state = DeviceState(
            soc_percent=70.0,
            ac_input_watts=0.0,
            solar_input_watts=500.0,
            ac_output_watts=500.0,
        )
        base = time.time() - 3600
        for i in range(6):
            await _record_at(store, base + i * 600, state, "OL")
        store._conn.commit()  # type: ignore[union-attr]

        series = await store.energy_series("ecoflow", minutes=120, bucket_width=600)
        assert all(row["solar_w"] == pytest.approx(500.0) for row in series)

        money = compute_energy(
            series, 600, PricingConfig(enabled=True, price_hp=0.20, price_hc=0.20)
        )
        assert money["total_cost"] == 0.0, "nothing was bought"
        assert money["solar_savings"] > 0, "but the sun did the work"
        assert money["net_saving"] == pytest.approx(money["load_cost"])
    finally:
        await store.close()


# --------------------------------------------------------------------------- #
# Integer epoch column + per-minute rollup
# --------------------------------------------------------------------------- #
def _insert_full(
    store: SqliteTelemetryStore, at: int, soc: float | None, ac_out: float | None
) -> None:
    store._conn.execute(  # type: ignore[union-attr]
        "INSERT INTO ecoflow_samples (t, device, soc_percent, ac_output_watts) "
        "VALUES (?, 'ecoflow', ?, ?)",
        (at, soc, ac_out),
    )


async def test_rollup_path_matches_a_raw_average(tmp_path: Path) -> None:
    """Whole-minute buckets come from the rollup but must equal the raw mean,
    including the clipped edge minutes and columns that are sometimes NULL."""
    import random

    rng = random.Random(42)
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000
        rows = []
        for _ in range(3000):
            at = base + rng.randrange(0, 4 * 3600)
            soc = rng.uniform(0, 100)
            ac_out = None if rng.random() < 0.2 else rng.uniform(0, 500)
            rows.append((at, soc, ac_out))
            _insert_full(store, at, soc, ac_out)
        store._conn.commit()  # type: ignore[union-attr]

        since, until = base + 437, base + 3 * 3600 + 1234  # unaligned edges
        points = await store.history("ecoflow", since=since, until=until, max_points=12)
        bucket = bucket_seconds(until - since, 12)
        assert bucket % 60 == 0, "this test must exercise the rollup path"
        assert len(points) <= 12

        expected: dict[int, tuple[list[float], list[float]]] = {}
        for at, soc, ac_out in rows:
            if since <= at < until:
                socs, outs = expected.setdefault((at // bucket) * bucket, ([], []))
                socs.append(soc)
                if ac_out is not None:
                    outs.append(ac_out)
        assert len(points) == len(expected)
        for p in points:
            key = int(datetime.fromisoformat(p["ts"]).timestamp())
            socs, outs = expected[key]
            assert p["soc_percent"] == pytest.approx(sum(socs) / len(socs))
            if outs:
                assert p["ac_output_watts"] == pytest.approx(sum(outs) / len(outs))
            else:
                assert p["ac_output_watts"] is None
    finally:
        await store.close()


async def test_energy_series_uses_rollup_and_matches_raw(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        base = 1_700_000_000 - 1_700_000_000 % 3600
        for i in range(360):  # one sample every 10 s for an hour
            _insert_full(store, base + i * 10, 50, 100 + (i % 6))
        store._conn.commit()  # type: ignore[union-attr]
        series = await store.energy_series(
            "ecoflow", 0, 600, since=base, until=base + 3600
        )
        assert len(series) == 6
        for s in series:
            assert s["out_w"] == pytest.approx(102.5)
    finally:
        await store.close()


async def test_old_database_is_migrated_in_place(tmp_path: Path) -> None:
    """A database written before the epoch column keeps all its history."""
    import sqlite3

    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE ecoflow_samples (
            ts TEXT NOT NULL DEFAULT (datetime('now')),
            device TEXT NOT NULL,
            soc_percent REAL, ac_input_watts REAL, ac_output_watts REAL,
            usb_output_watts REAL, usbc_output_watts REAL, input_watts REAL,
            output_watts REAL, runtime_seconds INTEGER, status TEXT,
            ac_input_present INTEGER, ac_output_on INTEGER,
            remain_charge_min INTEGER, remain_discharge_min INTEGER,
            error_code INTEGER
        );
        CREATE INDEX ecoflow_samples_device_ts_idx ON ecoflow_samples (device, ts DESC);
        """)
    base = 1_700_000_000 - 1_700_000_000 % 3600
    for i in range(120):
        when = datetime.fromtimestamp(base + i * 30, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO ecoflow_samples (ts, device, soc_percent) VALUES (?, ?, ?)",
            (when, "ecoflow", float(i)),
        )
    conn.commit()
    conn.close()

    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=str(db_path)))
    await store.connect()
    await store.wait_migrated()
    try:
        assert store.migrated
        c = store._conn
        assert c is not None
        assert (
            c.execute("SELECT count(*) FROM ecoflow_samples WHERE t IS NULL").fetchone()[
                0
            ]
            == 0
        )
        assert c.execute("SELECT sum(n) FROM ecoflow_samples_1m").fetchone()[0] == 120
        indexes = {r[1] for r in c.execute("PRAGMA index_list(ecoflow_samples)")}
        assert "ecoflow_samples_device_ts_idx" not in indexes
        points = await store.history(
            "ecoflow", since=base, until=base + 3600, max_points=6
        )
        assert [p["soc_percent"] for p in points] == [
            pytest.approx(9.5 + 20 * k) for k in range(6)
        ]
    finally:
        await store.close()

    # Re-opening an already migrated database must not double-count the rollup.
    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=str(db_path)))
    await store.connect()
    try:
        total = store._conn.execute(  # type: ignore[union-attr]
            "SELECT sum(n) FROM ecoflow_samples_1m"
        ).fetchone()[0]
        assert total == 120
    finally:
        await store.close()


async def test_record_feeds_the_rollup(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await store.record("ecoflow", _state(80, 100), "OB", 3600)
        row = store._conn.execute(  # type: ignore[union-attr]
            "SELECT n, s_soc_percent, c_ac_output_watts FROM ecoflow_samples_1m"
        ).fetchone()
        assert tuple(row) == (1, 80.0, 1)
    finally:
        await store.close()


async def test_prune_also_trims_the_rollup(tmp_path: Path) -> None:
    store = await _store(tmp_path, retention_days=7)
    try:
        now = int(time.time())
        _insert_full(store, now - 30 * 86400, 10, None)
        _insert_full(store, now - 86400, 20, None)
        store._conn.commit()  # type: ignore[union-attr]
        await store.prune("ecoflow")
        kept = store._conn.execute(  # type: ignore[union-attr]
            "SELECT s_soc_percent FROM ecoflow_samples_1m"
        ).fetchall()
        assert [r[0] for r in kept] == [20.0]
    finally:
        await store.close()


async def test_migration_runs_in_the_background(tmp_path: Path, monkeypatch) -> None:
    """connect() must not wait for the migration: the BLE link and NUT are held
    up behind it otherwise (13+ minutes on a Pi Zero with a 742 MB database).
    Samples recorded meanwhile land in the history exactly once."""
    import sqlite3

    import ecoflow_nut.db_sqlite as mod

    monkeypatch.setattr(mod, "_MIGRATE_CHUNK_ROWS", 50)  # many small chunks
    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE ecoflow_samples (ts TEXT NOT NULL DEFAULT (datetime('now')), "
        "device TEXT NOT NULL, soc_percent REAL)"
    )
    now = int(time.time())
    base = now - now % 3600 - 3600
    for i in range(600):
        when = datetime.fromtimestamp(base + i * 6, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO ecoflow_samples (ts, device, soc_percent) "
            "VALUES (?, 'ecoflow', 50)",
            (when,),
        )
    conn.commit()
    conn.close()

    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=str(db_path)))
    await store.connect()
    try:
        assert not store.migrated, "connect() waited for the whole migration"
        # Recorded while the migration is still running.
        await store.record("ecoflow", _state(80, 100), "OB", 3600)
        # Queries answer (from raw rows) before the migration is done.
        await store.history("ecoflow", since=base, until=now + 60, max_points=10)
        await store.wait_migrated()
        assert store.migrated
        c = store._conn
        assert c is not None
        assert c.execute("PRAGMA user_version").fetchone()[0] == mod._SCHEMA_VERSION
        assert c.execute("SELECT sum(n) FROM ecoflow_samples_1m").fetchone()[0] == 601
    finally:
        await store.close()


async def test_close_stops_a_running_migration(tmp_path: Path, monkeypatch) -> None:
    import sqlite3

    import ecoflow_nut.db_sqlite as mod

    monkeypatch.setattr(mod, "_MIGRATE_CHUNK_ROWS", 10)
    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE ecoflow_samples (ts TEXT NOT NULL DEFAULT (datetime('now')), "
        "device TEXT NOT NULL, soc_percent REAL)"
    )
    conn.executemany(
        "INSERT INTO ecoflow_samples (device, soc_percent) VALUES ('ecoflow', ?)",
        [(float(i),) for i in range(500)],
    )
    conn.commit()
    conn.close()

    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=str(db_path)))
    await store.connect()
    await store.close()  # must not hang or raise mid-migration

    # The next start finishes the job.
    store = SqliteTelemetryStore(SqliteConfig(enabled=True, path=str(db_path)))
    await store.connect()
    await store.wait_migrated()
    try:
        c = store._conn
        assert c is not None
        assert (
            c.execute("SELECT count(*) FROM ecoflow_samples WHERE t IS NULL").fetchone()[
                0
            ]
            == 0
        )
        assert c.execute("SELECT sum(n) FROM ecoflow_samples_1m").fetchone()[0] == 500
    finally:
        await store.close()
