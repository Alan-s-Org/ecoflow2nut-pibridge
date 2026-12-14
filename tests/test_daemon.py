"""Tests for the daemon's background loops."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

import pytest

from ecoflow_nut.config import AutoShutdownConfig, Config, EcoflowConfig, NutConfig
from ecoflow_nut.eve_outlet import EveReading
from ecoflow_nut.main import Daemon


class _StubStore:
    """Records prune calls so the test can assert the retention window runs."""

    def __init__(self) -> None:
        self.pruned: list[str] = []

    async def prune(self, device: str) -> None:
        self.pruned.append(device)


def _daemon(tmp_path: Path) -> Daemon:
    return Daemon(
        Config(
            ecoflow=EcoflowConfig(mac="AA:BB:CC:DD:EE:FF", serial="P231"),
            nut=NutConfig(dev_file_path=str(tmp_path / "ecoflow.dev")),
            settings_file=str(tmp_path / "settings.json"),
        )
    )


async def test_prune_loop_prunes_immediately(tmp_path: Path) -> None:
    """Retention must be applied at startup, not one interval later.

    prune() existed on both stores but was never called by anything, so
    retention_days was silently inert -- this pins the wiring.
    """
    daemon = _daemon(tmp_path)
    store = _StubStore()
    daemon._store = store

    task = asyncio.create_task(daemon._prune_loop())
    await asyncio.sleep(0)  # let it reach the first await
    try:
        assert store.pruned == ["ecoflow"]
    finally:
        task.cancel()


async def test_prune_loop_without_a_store_is_inert(tmp_path: Path) -> None:
    """History logging is optional; the loop must not care."""
    daemon = _daemon(tmp_path)
    assert daemon._store is None

    task = asyncio.create_task(daemon._prune_loop())
    await asyncio.sleep(0)
    task.cancel()
    # Cancelling an un-started sleep is the only outcome; nothing raised.
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_prune_loop_stops_with_the_daemon(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path)
    daemon._store = _StubStore()
    daemon._stop.set()
    await asyncio.wait_for(daemon._prune_loop(), timeout=1)


# --- Eve idle confirmation before a cut ------------------------------------ #


class _FakeEve:
    """Stands in for EveOutlet: yields scripted readings from a held session."""

    def __init__(self, readings: list[object]) -> None:
        self._readings = list(readings)
        self.sessions = 0
        self.reads = 0
        self.commanded: list[bool] = []

    @contextlib.asynccontextmanager
    async def session(self):
        self.sessions += 1
        outer = self

        class _Session:
            async def read(self) -> EveReading:
                outer.reads += 1
                if not outer._readings:
                    return EveReading(on=True, watts=0.0)
                nxt = outer._readings.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return EveReading(on=True, watts=nxt)

            async def set(self, on: bool) -> None:
                outer.commanded.append(on)

        yield _Session()

    async def set(self, on: bool) -> None:
        self.commanded.append(on)


def _confirm_daemon(tmp_path: Path, eve: _FakeEve, **kw: object) -> Daemon:
    policy = dict(
        enabled=True,
        cut_eve=True,
        eve_confirm_idle_watts=5.0,
        eve_confirm_samples=2,
        eve_confirm_poll_seconds=0.01,  # floored to 0.05s; keeps tests quick
    )
    policy.update(kw)
    daemon = Daemon(
        Config(
            ecoflow=EcoflowConfig(mac="AA:BB:CC:DD:EE:FF", serial="P231"),
            nut=NutConfig(dev_file_path=str(tmp_path / "ecoflow.dev")),
            settings_file=str(tmp_path / "settings.json"),
            auto_shutdown=AutoShutdownConfig(**policy),  # type: ignore[arg-type]
        )
    )
    daemon._eve = eve  # type: ignore[assignment]
    return daemon


async def test_waits_until_the_outlet_reports_idle(tmp_path: Path) -> None:
    """The point of the feature: don't cut while the server is still drawing."""
    eve = _FakeEve([180.0, 90.0, 40.0, 2.0, 1.5])
    daemon = _confirm_daemon(tmp_path, eve)
    await asyncio.wait_for(daemon._await_eve_idle(), timeout=5)
    # Five readings: three above the threshold, then the two consecutive idle
    # ones that satisfy eve_confirm_samples.
    assert eve.reads == 5
    assert eve.sessions == 1, "expected one held connection, not one per sample"


async def test_never_cuts_while_the_load_keeps_drawing(tmp_path: Path) -> None:
    eve = _FakeEve([200.0] * 50)
    daemon = _confirm_daemon(tmp_path, eve)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(daemon._await_eve_idle(), timeout=0.2)
    assert eve.commanded == [], "must not have cut anything"


async def test_a_failed_read_reopens_the_session(tmp_path: Path) -> None:
    """A flaky link should recover, not abort the wait and cut blindly."""
    eve = _FakeEve([1.0, RuntimeError("ble dropped"), 1.0, 1.0])
    daemon = _confirm_daemon(tmp_path, eve)
    await asyncio.wait_for(daemon._await_eve_idle(), timeout=5)
    assert eve.sessions == 2, "expected the session to be reopened after the error"


async def test_timeout_cuts_anyway_when_configured(tmp_path: Path) -> None:
    """The opt-in bound on 'never cut without confirmation'."""
    eve = _FakeEve([300.0] * 100)
    daemon = _confirm_daemon(tmp_path, eve, eve_confirm_timeout_seconds=0)
    await asyncio.wait_for(daemon._await_eve_idle(), timeout=5)


async def test_no_threshold_means_no_wait(tmp_path: Path) -> None:
    """Unset, the historical immediate-cut behaviour is unchanged."""
    eve = _FakeEve([500.0] * 10)
    daemon = _confirm_daemon(tmp_path, eve, eve_confirm_idle_watts=None)
    await asyncio.wait_for(daemon._await_eve_idle(), timeout=5)
    assert eve.reads == 0


async def test_status_reports_the_wait_instead_of_claiming_cut(
    tmp_path: Path,
) -> None:
    """`triggered` latches before any I/O, so the UI needs the real phase."""
    eve = _FakeEve([200.0] * 50)
    daemon = _confirm_daemon(tmp_path, eve)
    task = asyncio.create_task(daemon._await_eve_idle())
    await asyncio.sleep(0.05)
    try:
        status = daemon._autoshutdown_status()
        assert status["awaiting_eve_idle"] is True
        assert status["eve_watts"] == pytest.approx(200.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert daemon._autoshutdown_status()["awaiting_eve_idle"] is False


async def test_manual_override_cancels_the_wait(tmp_path: Path) -> None:
    """The operator must always be able to cut now."""
    eve = _FakeEve([200.0] * 100)
    daemon = _confirm_daemon(tmp_path, eve)
    task = asyncio.create_task(daemon._await_eve_idle())
    daemon._eve_confirm_task = task  # type: ignore[assignment]
    await asyncio.sleep(0.05)

    await asyncio.wait_for(daemon.control_eve(False), timeout=5)
    assert task.cancelled() or task.done()
    assert eve.commanded == [False]
    assert daemon._eve_state is False


def _watchdog_daemon(tmp_path: Path) -> Daemon:
    config = Config(
        ecoflow=EcoflowConfig(
            mac="DC:06:75:A8:3E:29", serial="E201ZE1APH560861", model="e2000"
        )
    )
    config.nut.dev_file_path = str(tmp_path / "ecoflow.dev")
    config.settings_file = str(tmp_path / "settings.json")
    return Daemon(config)


def _hurry_the_watchdog(monkeypatch):
    """Collapse the watchdog's tick, without starving the event loop.

    Bind the real sleep first: the patch target is the shared ``asyncio``
    module, so a replacement that called ``asyncio.sleep`` would recurse -- and
    so a test that wants to wait for real needs the returned original, not the
    patched name.
    """
    real_sleep = asyncio.sleep

    async def _tick(_seconds: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("ecoflow_nut.main.asyncio.sleep", _tick)
    return real_sleep


async def test_watchdog_reconnects_before_it_restarts_the_process(tmp_path, monkeypatch):
    """A quiet link is worth a reconnect before it is worth a restart.

    Exiting costs the supervisor's backoff, a cold scan and a fresh handshake,
    and races the device: a station that has just lost its only client needs a
    moment before it advertises again. Reconnecting in-process is both cheaper
    and likelier to work, so it has to be tried first.
    """
    from ecoflow_nut import main as main_mod

    daemon = _watchdog_daemon(tmp_path)
    disconnects: list[bool] = []

    class _Client:
        async def disconnect(self) -> None:
            disconnects.append(True)

    daemon._active_client = _Client()  # type: ignore[assignment]
    # Make the link look stale enough to trip the watchdog immediately, and
    # keep it stale: nothing here ever brings the telemetry back.
    daemon._last_write_monotonic = time.monotonic() - 10_000
    _hurry_the_watchdog(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        await daemon._watchdog()

    assert exc.value.code == 70, "gives up eventually so the supervisor restarts us"
    assert (
        len(disconnects) == main_mod.WATCHDOG_MAX_RECOVERIES + 1
    ), "one release per reconnect attempt, plus one before exiting"


async def test_watchdog_stands_down_once_the_link_recovers(tmp_path, monkeypatch):
    """A reconnect that works must not still cost a restart."""
    daemon = _watchdog_daemon(tmp_path)
    disconnects: list[bool] = []

    class _Client:
        async def disconnect(self) -> None:
            disconnects.append(True)
            # Stand in for the run loop reconnecting and telemetry resuming.
            daemon._last_write_monotonic = time.monotonic()

    daemon._active_client = _Client()  # type: ignore[assignment]
    daemon._last_write_monotonic = time.monotonic() - 10_000
    real_sleep = _hurry_the_watchdog(monkeypatch)

    task = asyncio.create_task(daemon._watchdog())
    await real_sleep(0.2)  # thousands of ticks at the patched rate
    assert not task.done(), "a recovered link must not be escalated to a restart"
    assert disconnects == [True], "and must not be dropped again"
    daemon._stop.set()
    await asyncio.wait_for(task, timeout=5)


async def test_watchdog_still_exits_if_the_disconnect_fails(tmp_path, monkeypatch):
    """A wedged link must not stop the restart -- exiting is the recovery."""
    daemon = _watchdog_daemon(tmp_path)

    class _StuckClient:
        async def disconnect(self) -> None:
            raise OSError("transport already gone")

    daemon._active_client = _StuckClient()  # type: ignore[assignment]
    daemon._last_write_monotonic = time.monotonic() - 10_000
    _hurry_the_watchdog(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        await daemon._watchdog()
    assert exc.value.code == 70


async def test_watchdog_escalates_when_there_is_nothing_to_disconnect(
    tmp_path, monkeypatch
):
    """Stuck mid-reconnect with no client is exactly when the restart is due."""
    daemon = _watchdog_daemon(tmp_path)
    daemon._last_write_monotonic = time.monotonic() - 10_000
    _hurry_the_watchdog(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        await daemon._watchdog()
    assert exc.value.code == 70


async def test_query_cache_shares_a_result_until_it_expires(monkeypatch) -> None:
    import ecoflow_nut.main as main_mod

    clock = [100.0]
    monkeypatch.setattr(main_mod.time, "monotonic", lambda: clock[0])
    cache = main_mod.QueryCache(max_entries=2)
    calls = []

    async def compute() -> int:
        calls.append(1)
        return len(calls)

    assert await cache.get(("a",), 10, compute) == 1
    assert await cache.get(("a",), 10, compute) == 1  # served from cache
    clock[0] += 10
    assert await cache.get(("a",), 10, compute) == 2  # expired, recomputed
    await cache.get(("b",), 10, compute)
    await cache.get(("c",), 10, compute)  # evicts the oldest, stays bounded
    assert len(cache._entries) <= 2


# --- device settings + storm mode ------------------------------------------ #
class _FakeClient:
    is_connected = True

    def __init__(self) -> None:
        self.sent: list = []

    async def send_command_packet(self, packet) -> None:
        self.sent.append(packet)


def _e2000(tmp_path: Path) -> Daemon:
    return Daemon(
        Config(
            ecoflow=EcoflowConfig(mac="AA:BB:CC:DD:EE:FF", serial="E201", model="e2000"),
            nut=NutConfig(dev_file_path=str(tmp_path / "ecoflow.dev")),
            settings_file=str(tmp_path / "settings.json"),
        )
    )


def _sent(client: _FakeClient) -> list[tuple[int, bytes]]:
    return [(p.cmd_id, p.payload) for p in client.sent]


async def test_device_settings_go_to_the_unit_not_the_settings_file(
    tmp_path: Path,
) -> None:
    daemon = _e2000(tmp_path)
    client = _FakeClient()
    daemon._active_client = client
    result = await daemon._update_settings({"device.max_charge_percent": 95})
    assert _sent(client) == [(0x31, bytes([95]))]
    assert result["values"]["device.max_charge_percent"] == 95
    assert "device.max_charge_percent" in result["changed"]
    assert not (tmp_path / "settings.json").exists()


async def test_settings_form_lists_the_connected_models_settings(
    tmp_path: Path,
) -> None:
    keys = {f["key"] for f in _e2000(tmp_path)._get_settings()["fields"]}
    assert "device.ac_charging" in keys  # DELTA 2 generation only
    assert "device.beep" not in keys  # DELTA 3 only
    keys = {f["key"] for f in _daemon(tmp_path)._get_settings()["fields"]}
    assert "device.beep" in keys


async def test_bad_device_setting_sends_nothing(tmp_path: Path) -> None:
    daemon = _e2000(tmp_path)
    client = _FakeClient()
    daemon._active_client = client
    with pytest.raises(ValueError, match="device.max_charge_percent"):
        await daemon._update_settings(
            {"device.ac_charging": True, "device.max_charge_percent": 10}
        )
    assert client.sent == []


async def test_device_setting_while_offline_raises(tmp_path: Path) -> None:
    daemon = _e2000(tmp_path)
    with pytest.raises(RuntimeError):
        await daemon._update_settings({"device.ac_charging": False})


async def test_set_over_the_control_socket(tmp_path: Path) -> None:
    daemon = _e2000(tmp_path)
    client = _FakeClient()
    daemon._active_client = client
    assert await daemon._exec_control("set ac_charge_watts 1500") == (
        "ok: ac_charge_watts = 1500"
    )
    assert _sent(client) == [(0x45, b"\xff\xff\xdc\x05\xff")]


async def test_storm_profile_is_sent_once_then_back_to_normal(tmp_path: Path) -> None:
    from ecoflow_nut.weather import SourceResult

    daemon = _e2000(tmp_path)
    cfg = daemon._config.weather
    cfg.enabled = True
    cfg.storm_ac_charge_watts = 1800
    daemon._weather.note_solar(250.0, time.time())  # a panel is plugged
    client = _FakeClient()
    daemon._active_client = client

    await daemon._apply_weather_profile()  # normal profile: 80 %
    assert _sent(client) == [(0x31, bytes([80]))]
    await daemon._apply_weather_profile()  # unchanged: nothing resent
    assert len(client.sent) == 1

    daemon._weather.observe([SourceResult("nhc", True, ["cyclone"])], now=0)
    await daemon._apply_weather_profile()
    assert _sent(client)[1:] == [(0x31, bytes([100])), (0x45, b"\xff\xff\x08\x07\xff")]

    cfg.mode = "normal"
    await daemon._apply_weather_profile()
    assert _sent(client)[-1] == (0x31, bytes([80]))
    assert daemon._weather_status()["applied"] is True


async def test_no_panel_keeps_the_storm_charge_limit(tmp_path: Path) -> None:
    daemon = _e2000(tmp_path)
    daemon._config.weather.enabled = True
    client = _FakeClient()
    daemon._active_client = client
    await daemon._apply_weather_profile()
    assert _sent(client) == [(0x31, bytes([100]))]
    assert daemon._weather_status()["solar_present"] is False


async def test_storm_profile_waits_for_a_connection(tmp_path: Path) -> None:
    daemon = _e2000(tmp_path)
    daemon._config.weather.enabled = True
    await daemon._apply_weather_profile()
    assert daemon._weather_status()["applied"] is False
    assert "not connected" in daemon._weather_status()["apply_error"]
