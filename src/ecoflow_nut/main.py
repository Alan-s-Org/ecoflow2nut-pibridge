"""Daemon: poll the power station over BLE and keep the NUT dummy-ups file fresh."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import structlog

# ``db`` is safe to import eagerly: asyncpg is only referenced under TYPE_CHECKING,
# so this pulls in the shared bucket arithmetic without the optional dependency.
from . import db, devices, pricing, settings_store, weather
from .autoshutdown import AutoShutdownController, EveIdleConfirmer, ShutdownAction
from .ble_client import EcoFlowBLE
from .config import Config, load_config
from .devices import OUTPUT_KINDS, DeviceDriver
from .eve_outlet import EveOutlet
from .event_log import EventLog, transitions
from .nut_clients import fetch_clients, merge_servers
from .nut_writer import NutWriter, RuntimeLowLatch, derive_status
from .settings_store import SettingsStore
from .state import DeviceState
from .switchbot import SwitchBot

log = structlog.get_logger(__name__)

# Longest wait for an AC-input reading before publishing a status anyway.
AC_EVIDENCE_GRACE_SECONDS = 15.0

# How long telemetry may go quiet before the watchdog intervenes.
WATCHDOG_TIMEOUT_SECONDS = 120
# How often the watchdog looks.
WATCHDOG_TICK_SECONDS = 5
# Consecutive in-process reconnects to try before handing the problem to the
# supervisor (systemd / Docker) for a restart from a clean state.
WATCHDOG_MAX_RECOVERIES = 3
# Ticks to wait after forcing a reconnect before judging whether it worked. A
# cold reconnect is a scan plus a handshake -- tens of seconds -- and tearing
# that down half-way would cause the very failure it is meant to repair.
WATCHDOG_RECOVERY_HOLD_TICKS = 18
# How often the retention window is applied. Deleting rows is cheap next to the
# cost of scanning for them, so there is no reason to do it often.
PRUNE_INTERVAL_SECONDS = 6 * 3600


class QueryCache:
    """A tiny time-boxed cache for the dashboard's history and energy queries.

    A chart query scans the SQLite file, which on a Pi Zero costs real time;
    every open dashboard asking for the same window inside the same bucket gets
    the same answer, so it is computed once. Keys carry the bucket index, so a
    window that has moved on to a new bucket is a miss, never a stale hit.
    """

    def __init__(self, max_entries: int = 32) -> None:
        self._entries: dict[tuple[object, ...], tuple[float, Any]] = {}
        self._max = max_entries

    async def get(
        self,
        key: tuple[object, ...],
        ttl: float,
        compute: Callable[[], Awaitable[Any]],
    ) -> Any:
        now = time.monotonic()
        hit = self._entries.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        value = await compute()
        if len(self._entries) >= self._max:
            # Drop expired entries first, then the oldest if still full.
            self._entries = {k: v for k, v in self._entries.items() if v[0] > now}
            while len(self._entries) >= self._max:
                self._entries.pop(next(iter(self._entries)))
        self._entries[key] = (now + ttl, value)
        return value


def seed_state() -> DeviceState:
    """Placeholder telemetry used before the first BLE read (reads as ``OL``)."""
    return DeviceState(
        soc_percent=100, ac_input_present=True, ac_input_watts=100, ac_output_watts=0
    )


def parse_set_command(line: str) -> tuple[str, str] | None:
    """Parse ``set <setting> <value>`` into ``(setting, value)``; None otherwise."""
    parts = line.strip().split()
    if not parts or parts[0].lower() != "set":
        return None
    if len(parts) != 3:
        raise ValueError("usage: set <setting> <value>")
    return parts[1].lower(), parts[2]


def parse_control_command(line: str) -> tuple[str, bool]:
    """Parse a control line like ``ac off`` into ``("ac", False)``.

    Raises ValueError on anything that is not ``<ac|usb|dc> <on|off>``.
    """
    parts = line.strip().lower().split()
    if len(parts) != 2 or parts[0] not in OUTPUT_KINDS or parts[1] not in ("on", "off"):
        raise ValueError("usage: <ac|usb|dc> <on|off>")
    return parts[0], parts[1] == "on"


def configure_logging(level: str, fmt: str) -> None:
    """Configure structlog for JSON or console output."""
    renderer = (
        structlog.processors.JSONRenderer()
        if fmt == "json"
        else structlog.dev.ConsoleRenderer()
    )
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
    )


CLIENTS_INTERVAL_SECONDS = 15.0


class Daemon:
    """Owns the BLE connection lifecycle, the poll loop and the watchdog."""

    def __init__(self, config: Config) -> None:
        self._config = config
        # Overlay any persisted live-edited settings before building subsystems.
        self._settings = SettingsStore(config.settings_file)
        self._settings.load_into(config)
        # Protocol driver for the configured model; raises on an unknown model.
        self._driver: DeviceDriver = devices.get_driver(config.ecoflow.model)
        self._writer = NutWriter(config.nut)
        self._runtime_low = RuntimeLowLatch(config.nut)
        self._no_ac_since: float | None = None
        self._stop = asyncio.Event()
        self._last_write_monotonic = time.monotonic()
        self._autoshutdown = AutoShutdownController(config.auto_shutdown)
        self._active_client: EcoFlowBLE | None = None
        # Optional downstream HomeKit-over-BLE outlet (independent cut target).
        self._eve: EveOutlet | None = (
            EveOutlet(config.eve) if config.eve.enabled else None
        )
        # Last on/off state we commanded the Eve outlet into (the outlet is not
        # polled to avoid extra BLE traffic; None == unknown until first command).
        self._eve_state: bool | None = None
        # Set while a cut is holding for the Eve's load to go idle, so the UI can
        # say so rather than claiming "CUT sent" when nothing has been cut yet.
        self._eve_confirm: EveIdleConfirmer | None = None
        self._eve_confirm_task: asyncio.Task[None] | None = None
        # Optional SwitchBot Bot (manual server power-button presser).
        self._switchbot: SwitchBot | None = (
            SwitchBot(config.switchbot) if config.switchbot.enabled else None
        )
        # One-shot startup reconciliation of the auto-shutdown cut state.
        self._reconciled = False
        # Latest published telemetry, surfaced to the optional web UI / DB logger.
        self._latest_state: DeviceState | None = None
        self._latest_status: str = "OB"
        self._latest_runtime: int = 0
        self._latest_update_monotonic: float = 0.0
        # What the BLE link is doing right now, for the dashboard. Without this
        # a four-second reconnect and a device that is genuinely gone both
        # render as "awaiting device", which is no way to tell them apart.
        self._link_state = "starting"
        self._link_error: str | None = None
        # Optional subsystems (web UI / Postgres / MQTT), created in run().
        self._web: object | None = None
        self._store: object | None = None
        self._mqtt: object | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._last_logged: tuple[str, int | None] | None = None
        # Short-lived results of chart queries, shared by every open dashboard.
        self._query_cache = QueryCache()
        # Storm mode. State is persisted so a restart mid-storm stays in storm.
        self._weather = weather.WeatherGuard(config.weather)
        self._weather.restore(*weather.load_state(config.weather.state_file))
        self._weather.solar_seen_at = weather.load_solar_seen(config.weather.state_file)
        # The (max %, AC W) targets last sent to the device, so a profile is
        # sent once per change rather than every poll. None = not sent yet.
        self._weather_applied: tuple[int, int | None] | None = None
        self._weather_apply_error: str = ""
        self._weather_last_send = -1e9
        self._weather_wake = asyncio.Event()
        # Latest solar forecast, refreshed by the weather loop (see weather.py).
        self._solar_forecast: dict[str, object] | None = None
        # Journal of events and servers seen by upsd (dashboard v2); all in memory.
        self._events = EventLog()
        self._servers: list[dict[str, object]] = []
        self._unknown_clients: list[str] = []
        self._prev_event_state: dict[str, object] | None = None

    def request_stop(self, *_: object) -> None:
        log.info("daemon.stop_requested")
        self._stop.set()

    async def run(self) -> int:
        # Seed the NUT file immediately so clients have something to read while
        # we establish the first BLE connection. Default optimistically to
        # "online" so clients do not briefly see "on battery" at startup.
        self._writer.write(seed_state())

        await self._start_store()
        await self._start_web()
        await self._start_mqtt()
        control = await self._start_control_server()
        watchdog = asyncio.create_task(self._watchdog())
        pruner = asyncio.create_task(self._prune_loop())
        weather_task = asyncio.create_task(self._weather_loop())
        clients_task = asyncio.create_task(self._clients_loop())
        try:
            backoff = 1.0
            while not self._stop.is_set():
                client = EcoFlowBLE(
                    self._config.ecoflow,
                    self._config.ble,
                    on_state=self._on_state,
                )
                try:
                    self._link_state = "connecting"
                    await client.connect()
                    self._link_state = "authenticating"
                    if not await client.wait_authenticated(timeout=30):
                        raise TimeoutError("authentication/first-read timed out")
                    log.info("daemon.connected")
                    self._link_state = "connected"
                    self._link_error = None
                    backoff = 1.0
                    self._active_client = client
                    # A profile change made while disconnected is sent now.
                    self._weather_wake.set()
                    await self._poll_loop(client)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._link_state = "error"
                    self._link_error = str(exc)
                    log.error(
                        "daemon.connection_error",
                        error=str(exc),
                        error_type=type(exc).__name__,
                        error_repr=repr(exc),
                    )
                finally:
                    self._active_client = None
                    await client.disconnect()

                if self._stop.is_set():
                    break
                backoff = min(backoff * 2, self._config.ble.reconnect_backoff_max_seconds)
                if self._link_state != "error":
                    self._link_state = "reconnecting"
                log.info("daemon.reconnect_wait", seconds=round(backoff, 1))
                await self._sleep_or_stop(backoff)
        finally:
            watchdog.cancel()
            pruner.cancel()
            weather_task.cancel()
            clients_task.cancel()
            if control is not None:
                control.close()
            self._remove_control_socket()
            await self._stop_mqtt()
            await self._stop_web()
            await self._stop_store()
        return 0

    # -- optional subsystems: web UI + telemetry store ---------------------- #
    async def _start_store(self) -> None:
        """Bring up the telemetry store. Postgres wins if both are enabled."""
        pg = self._config.postgres
        lite = self._config.sqlite
        try:
            if pg.enabled:
                if not pg.dsn:
                    log.warning("db.disabled", reason="postgres.enabled but no dsn")
                    return
                if lite.enabled:
                    log.warning("db.both_enabled", note="using postgres, ignoring sqlite")
                from .db import TelemetryStore

                store: object = TelemetryStore(pg)
            elif lite.enabled:
                from .db_sqlite import SqliteTelemetryStore

                store = SqliteTelemetryStore(lite)
            else:
                return
            await store.connect()  # type: ignore[attr-defined]
            self._store = store
        except Exception as exc:  # noqa: BLE001 - DB must not prevent the bridge
            log.error("db.start_failed", error=str(exc), error_type=type(exc).__name__)
            self._store = None

    async def _start_mqtt(self) -> None:
        """Bring up the MQTT publisher. Never fatal: the broker is a consumer,
        not a dependency, so a bad host must not stop NUT being served."""
        cfg = self._config.mqtt
        if not cfg.enabled:
            return
        try:
            from .mqtt import MqttPublisher

            publisher = MqttPublisher(
                cfg,
                device_model=self._config.nut.static_values.model,
                device_serial=self._config.nut.static_values.serial,
                control=self.control_output,
            )
            await publisher.start()
            self._mqtt = publisher
        except Exception as exc:  # noqa: BLE001
            log.error("mqtt.start_failed", error=str(exc), error_type=type(exc).__name__)
            self._mqtt = None

    async def _stop_mqtt(self) -> None:
        if self._mqtt is not None:
            try:
                await self._mqtt.stop()  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001
                log.warning("mqtt.stop_failed", error=str(exc))
            self._mqtt = None

    async def _stop_store(self) -> None:
        if self._store is not None:
            try:
                await self._store.close()  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001
                log.debug("db.close_failed", error=str(exc))
            self._store = None

    async def _start_web(self) -> None:
        if not self._config.web.enabled:
            return
        try:
            from .webapp import WebServer

            web = WebServer(
                self._config.web,
                state_provider=self._web_state,
                control=self.control_output,
                history=self._web_history,
                autoshutdown_status=self._autoshutdown_status,
                get_settings=self._get_settings,
                update_settings=self._update_settings,
                energy=self._web_energy,
                history_enabled=self._store is not None,
                eve_control=self.control_eve if self._eve is not None else None,
                switchbot_press=(
                    self.control_switchbot if self._switchbot is not None else None
                ),
                solar_forecast=(
                    self._solar_forecast_view if self._config.weather.enabled else None
                ),
                event_log=lambda limit: self._events.recent(limit),
            )
            await web.start()
            self._web = web
        except Exception as exc:  # noqa: BLE001 - web UI must not prevent the bridge
            log.error("web.start_failed", error=str(exc), error_type=type(exc).__name__)
            self._web = None

    async def _stop_web(self) -> None:
        if self._web is not None:
            try:
                await self._web.stop()  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001
                log.debug("web.stop_failed", error=str(exc))
            self._web = None

    def _web_state(self) -> dict[str, object]:
        """Current telemetry snapshot for the web UI's ``/api/state``."""
        s = self._latest_state
        age = (
            round(time.monotonic() - self._latest_update_monotonic, 1)
            if self._latest_update_monotonic
            else None
        )
        eve = (
            {"eve_enabled": True, "eve_on": self._eve_state}
            if self._eve is not None
            else {}
        )
        if self._switchbot is not None:
            eve = {**eve, "switchbot_enabled": True}
        # The browser plots server timestamps, so it needs this host's clock to
        # place "now" -- a phone's clock can be minutes off. It also paces its
        # polling off the device's cadence rather than guessing.
        common: dict[str, object] = {
            "server_time": time.time(),
            # How often a new reading actually appears. This is the number the
            # UI must pace itself against: poll_interval_seconds below is the
            # BLE *link watchdog* tick and says nothing about telemetry rate, so
            # pacing off it showed 2-second-old data on a 5-second refresh --
            # and would have looked outright dead to anyone who set the
            # watchdog to the minute-scale value its name invites.
            "publish_interval_seconds": self._config.nut.min_write_interval_seconds,
            "poll_interval_seconds": self._config.ecoflow.poll_interval_seconds,
            # The bridge drives several models, so the UI names the configured
            # one rather than hardcoding a device the user may not own.
            "device_model": self._config.nut.static_values.model,
            # Full scale for the charge/discharge meter. Without it the UI has
            # to guess, and a guess that suits a 2400 W station makes a 300 W
            # one look permanently idle.
            "rated_watts": self._config.nut.realpower_nominal,
            # So the UI can say what it is waiting for rather than just that it
            # is waiting.
            "link_state": self._link_state,
            "link_error": self._link_error,
            # Servers protected by the battery, as upsd sees them (dashboard v2).
            "servers": self._servers,
            "unknown_clients": self._unknown_clients,
            "thresholds": {
                "low_battery_percent": self._config.nut.thresholds.low_battery_percent,
                "trigger_soc_percent": self._config.auto_shutdown.trigger_soc_percent,
                "recover_soc_percent": self._config.auto_shutdown.recover_soc_percent,
                "restore_on_recovery": self._config.auto_shutdown.restore_on_recovery,
                "auto_shutdown_enabled": self._config.auto_shutdown.enabled,
                "shutdown_runtime_seconds": self._config.nut.shutdown_runtime_seconds,
                "min_load_watts": self._config.auto_shutdown.min_load_watts,
            },
        }
        if self._config.weather.enabled:
            common["weather"] = self._weather_status()
        if s is None:
            return {
                "status": self._latest_status,
                "updated_seconds_ago": age,
                **common,
                **eve,
            }
        return {
            **common,
            **eve,
            "soc_percent": s.soc_percent,
            "ac_input_watts": s.ac_input_watts,
            "ac_input_voltage": s.ac_input_voltage,
            "solar_input_watts": s.solar_input_watts,
            "battery_watts": s.battery_watts,
            "ac_output_watts": s.ac_output_watts,
            "usb_output_watts": s.usb_output_watts,
            "usbc_output_watts": s.usbc_output_watts,
            "input_watts": s.input_watts,
            "output_watts": s.output_watts,
            "dc_output_watts": s.dc_output_watts,
            "ac_input_present": s.ac_input_present,
            "ac_output_on": s.ac_output_on,
            "usb_output_on": s.usb_output_on,
            "dc_output_on": s.dc_output_on,
            "remain_charge_minutes": s.remain_charge_minutes,
            "remain_discharge_minutes": s.remain_discharge_minutes,
            "error_code": s.error_code,
            "device_settings": dict(s.settings),
            "status": self._latest_status,
            "runtime_seconds": self._latest_runtime,
            "updated_seconds_ago": age,
        }

    async def _web_history(
        self, *, since: float, until: float, max_points: int
    ) -> dict[str, object]:
        """Down-sampled history over an absolute window, for the UI's chart."""
        if self._store is None:
            return {"points": [], "bucket_seconds": 0}
        bucket = db.bucket_seconds(until - since, max_points)
        key = ("history", bucket, int(since) // bucket, int(until) // bucket)

        async def _query() -> dict[str, object]:
            points = await self._store.history(  # type: ignore[union-attr]
                self._config.nut.device_name,
                max_points=max_points,
                since=since,
                until=until,
            )
            # Report the bucket width so the chart can label its resolution
            # without re-deriving the arithmetic in JS (which would drift).
            return {"points": points, "bucket_seconds": bucket}

        return await self._query_cache.get(key, min(bucket, 60), _query)

    async def _web_energy(self, *, since: float, until: float) -> dict[str, object]:
        """Energy + HC/HP cost summary over a window, for the UI."""
        if self._store is None:
            return {"enabled": False}
        span = max(1.0, until - since)
        # ~one bucket per minute, capped so very long ranges stay cheap. Keep the
        # 60 s floor: compute_energy classifies buckets by local time-of-day, so
        # sub-minute buckets add cost without adding accuracy. Whole minutes also
        # let the SQLite store read its per-minute rollup instead of raw rows.
        bucket_seconds = max(60, -(-int(span // 2000) // 60) * 60)
        key = ("energy", bucket_seconds, int(since) // 60, int(until) // 60)

        async def _query() -> list[dict[str, object]]:
            return await self._store.energy_series(  # type: ignore[union-attr, no-any-return]
                self._config.nut.device_name,
                0,
                bucket_seconds,
                since=since,
                until=until,
            )

        series = await self._query_cache.get(key, 60, _query)
        summary = pricing.compute_energy(series, bucket_seconds, self._config.pricing)
        summary["enabled"] = True
        summary["minutes"] = round(span / 60)
        summary["since"] = since
        summary["until"] = until
        summary["bucket_seconds"] = bucket_seconds
        return summary

    def _device_settings(self) -> dict[str, object]:
        """Last values the device reported for its own settings, form-keyed."""
        reported = self._latest_state.settings if self._latest_state else {}
        return {
            settings_store.DEVICE_PREFIX + s.key: reported.get(s.key)
            for s in self._driver.settings
        }

    def _get_settings(self) -> dict[str, object]:
        """Editable-settings schema + current values for the UI form."""
        return {
            "fields": settings_store.schema(self._driver.settings),
            "values": {
                **settings_store.current_values(self._config),
                **self._device_settings(),
            },
        }

    async def _update_settings(self, updates: dict[str, object]) -> dict[str, object]:
        """Validate + apply edited settings live, persist, and echo new values.

        ``device.*`` keys are the power station's own settings: they are sent to
        the unit rather than stored, and the form reads them back from telemetry.
        """
        prefix = settings_store.DEVICE_PREFIX
        device = {
            k.removeprefix(prefix): v for k, v in updates.items() if k.startswith(prefix)
        }
        updates = {k: v for k, v in updates.items() if not k.startswith(prefix)}
        state = self._latest_state or DeviceState()
        for key, value in device.items():  # validate all before sending any
            try:
                self._driver.setting_packet(key, value, state)
            except ValueError as exc:
                raise ValueError(prefix + str(exc)) from None
        changed = settings_store.apply_updates(self._config, updates)  # raises ValueError
        if any(k.startswith("auto_shutdown.") for k in changed):
            # Rebuild the controller so the new policy (and its reset state) applies.
            self._autoshutdown = AutoShutdownController(self._config.auto_shutdown)
        if changed:
            self._settings.save(self._config)
            log.info("settings.updated", keys=changed)
        if any(k.startswith("weather.") for k in changed):
            # A new mode or target is applied now, not at the next poll.
            self._weather_wake.set()
        for key, value in device.items():
            await self.control_device_setting(key, value)  # RuntimeError if offline
            changed.append(prefix + key)
            await asyncio.sleep(0.3)
        return {
            "values": {
                **settings_store.current_values(self._config),
                **self._device_settings(),
                # Echo what was just sent; telemetry confirms it a moment later.
                **{prefix + k: v for k, v in device.items()},
            },
            "changed": changed,
        }

    def _autoshutdown_status(self) -> dict[str, object]:
        cfg = self._config.auto_shutdown
        return {
            "enabled": cfg.enabled,
            "armed": self._autoshutdown.armed,
            "triggered": self._autoshutdown.triggered,
            "seconds_until_cut": self._autoshutdown.seconds_until_cut(time.monotonic()),
            "trigger_soc_percent": cfg.trigger_soc_percent,
            "recover_soc_percent": cfg.recover_soc_percent,
            "grace_period_seconds": cfg.grace_period_seconds,
            "cut_outputs": self._cut_outputs(),
            # The controller latches `triggered` before any I/O, so while we are
            # holding for the outlet to go idle it already reads as cut. Say what
            # is actually happening instead.
            "awaiting_eve_idle": self._eve_confirm is not None,
            "eve_watts": (
                self._eve_confirm.last_watts if self._eve_confirm is not None else None
            ),
            "eve_confirm_idle_watts": cfg.eve_confirm_idle_watts,
        }

    async def control_output(self, kind: str, enabled: bool) -> str:
        """Send an output toggle over the live BLE connection. Raises on failure."""
        if kind not in OUTPUT_KINDS:
            raise ValueError(f"unknown output: {kind}")
        client = self._active_client
        if client is None or not client.is_connected:
            raise RuntimeError("not connected to device")
        await client.send_command_packet(self._driver.output_packet(kind, enabled))
        log.info("control.command", output=kind, enabled=enabled)
        return f"{kind} {'on' if enabled else 'off'}"

    async def control_device_setting(self, key: str, value: object) -> str:
        """Send one device setting over the live BLE connection. Raises on failure.

        ValueError for a bad key/value, RuntimeError when disconnected.
        """
        state = self._latest_state or DeviceState()
        packet = self._driver.setting_packet(key, value, state)
        client = self._active_client
        if client is None or not client.is_connected:
            raise RuntimeError("not connected to device")
        await client.send_command_packet(packet)
        log.info("control.setting", setting=key, value=value)
        return f"{key} = {value}"

    async def control_eve(self, enabled: bool) -> str:
        """Toggle the downstream HomeKit outlet. Raises on failure.

        Cancels any auto-shutdown confirmation still waiting for the load to go
        idle: an explicit command from the CLI or the dashboard is the operator
        overruling the wait, and it must not queue behind it on the BLE lock.
        """
        if self._eve is None:
            raise RuntimeError("eve outlet is not enabled")
        await self._cancel_eve_confirm()
        await self._eve.set(enabled)
        self._eve_state = enabled
        log.info("control.eve", enabled=enabled)
        return f"eve {'on' if enabled else 'off'}"

    async def control_switchbot(self, action: str = "press") -> str:
        """Send a one-shot command to the SwitchBot Bot. Raises on failure."""
        if self._switchbot is None:
            raise RuntimeError("switchbot is not enabled")
        message = await self._switchbot.send(action)
        log.info("control.switchbot", action=action)
        return message

    def _record_sample(self, state: DeviceState, status: str, runtime: int) -> None:
        """Fire-and-forget a Postgres write (errors are swallowed in the store)."""
        store = self._store
        if store is None:
            return

        async def _write() -> None:
            await store.record(  # type: ignore[attr-defined]
                self._config.nut.device_name, state, status, runtime
            )

        task = asyncio.create_task(_write())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # -- control socket ----------------------------------------------------- #
    async def _start_control_server(self) -> asyncio.AbstractServer | None:
        path = self._config.control_socket_path
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._remove_control_socket()
            server = await asyncio.start_unix_server(self._handle_control, path=path)
            os.chmod(path, 0o660)
            log.info("control.listening", socket=path)
            return server
        except Exception as exc:  # noqa: BLE001
            log.warning("control.unavailable", socket=path, error=str(exc))
            return None

    def _remove_control_socket(self) -> None:
        try:
            os.unlink(self._config.control_socket_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.debug("control.unlink_failed", error=str(exc))

    async def _handle_control(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=10)
            response = await self._exec_control(raw.decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            response = f"error: {exc}"
        try:
            writer.write((response + "\n").encode())
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async def _exec_control(self, line: str) -> str:
        setting = parse_set_command(line)  # raises ValueError -> error
        if setting is not None:
            try:
                return "ok: " + await self.control_device_setting(*setting)
            except RuntimeError as exc:
                return f"error: {exc}"
        kind, enabled = parse_control_command(line)  # raises ValueError -> error
        try:
            return "ok: " + await self.control_output(kind, enabled)
        except RuntimeError as exc:
            return f"error: {exc}"

    async def _poll_loop(self, client: EcoFlowBLE) -> None:
        while not self._stop.is_set():
            if not client.is_connected:
                log.warning("daemon.poll_lost_connection")
                return
            # Re-read each cycle so a live poll-interval edit takes effect.
            await self._sleep_or_stop(self._config.ecoflow.poll_interval_seconds)

    def _ac_evidence_ready(self, state: DeviceState, now: float) -> bool:
        """Hold NUT on its last status until the first AC-input reading.

        Right after a (re)connect the battery frames can arrive before the
        inverter's: with no AC voltage, flag or watts yet, ``derive_status``
        would read "no draw" as an outage and flash OB to every client. Wait up
        to ``AC_EVIDENCE_GRACE_SECONDS`` for real evidence, then publish anyway.
        """
        if (
            state.ac_input_voltage is not None
            or state.ac_input_present is not None
            or state.ac_input_watts is not None
        ):
            self._no_ac_since = None
            return True
        if self._no_ac_since is None:
            self._no_ac_since = now
        return now - self._no_ac_since >= AC_EVIDENCE_GRACE_SECONDS

    def _on_state(self, state: DeviceState) -> None:
        if not state.is_complete:
            return
        now = time.monotonic()
        # Always keep the dashboard's snapshot live: it is just a reference.
        self._latest_state = state
        self._weather.note_solar(state.solar_input_watts, time.time())
        if not self._ac_evidence_ready(state, now):
            return

        # Rewriting the NUT file on every frame pegged a Pi Zero near 80% CPU
        # against a DELTA 2 generation device, which streams several subsystem
        # heartbeats per second where the DELTA 3 sends one periodic frame --
        # dozens of atomic file rewrites a second, for data NUT re-reads every
        # two. (poll_interval_seconds is the BLE link watchdog, not this.)
        on_battery = derive_status(state, self._config.nut).startswith("OB")
        runtime_low = self._runtime_low.update(state, on_battery, now)
        status = derive_status(state, self._config.nut, runtime_low)
        interval = max(0.0, self._config.nut.min_write_interval_seconds)
        due = now - self._last_write_monotonic >= interval
        # A status change is never delayed: an outage must reach NUT clients at
        # once, not up to an interval later.
        if not due and status == self._latest_status:
            return

        self._writer.runtime_low = runtime_low
        variables = self._writer.write(state)
        self._last_write_monotonic = now
        status = variables.get("ups.status", status)
        # Snapshot the latest values for the web UI and Postgres logger.
        self._latest_status = status
        self._latest_runtime = int(variables.get("battery.runtime", "0"))
        self._latest_update_monotonic = now
        self._journal({"status": status})
        # Push to any open dashboard before touching the store: the browser is
        # waiting on this, and a slow disk should not delay it. publish() never
        # blocks -- a client that cannot keep up drops frames instead.
        if self._web is not None and self._web.has_listeners:  # type: ignore[attr-defined]
            self._web.publish(self._web_state())  # type: ignore[attr-defined]
        if self._mqtt is not None:
            # Records the snapshot only; the publisher's own task does the
            # writing, so a slow broker never reaches the decode path.
            self._mqtt.publish(self._web_state())  # type: ignore[attr-defined]
        if self._store is not None:
            self._record_sample(state, status, self._latest_runtime)
        # A frame arrives about every second. Logging each one at INFO filled the
        # journal (and the SD card) with identical lines, so only a change of
        # status or whole-percent SoC is worth INFO; the rest stays at DEBUG.
        soc_whole = int(state.soc_percent) if state.soc_percent is not None else None
        changed = (status, soc_whole) != self._last_logged
        self._last_logged = (status, soc_whole)
        (log.info if changed else log.debug)(
            "state.updated",
            soc=state.soc_percent,
            ac_in=state.ac_input_watts,
            ac_out=state.ac_output_watts,
            status=status,
        )

        on_battery = status != "OL"
        if not self._reconciled:
            self._reconcile_shutdown_state(state.soc_percent, on_battery)
        action = self._autoshutdown.evaluate(
            time.monotonic(),
            state.soc_percent,
            on_battery,
            state.ac_output_watts,
        )
        if action is not ShutdownAction.NONE:
            self._handle_shutdown_action(action)

    def _reconcile_shutdown_state(self, soc: float | None, on_battery: bool) -> None:
        """One-shot startup check for a deep-discharge reboot.

        Auto-shutdown state lives in memory, so a full battery drain that
        power-cycles the host loses the fact that we had cut output. If we boot
        on line power but still below ``recover_soc_percent``, assume we are
        recovering from such a drain: hold the cut outputs off until SoC climbs
        back to the recover level (so protected gear isn't re-powered without a
        battery buffer to shut down again).
        """
        self._reconciled = True
        cfg = self._config.auto_shutdown
        if (
            cfg.enabled
            and cfg.restore_on_recovery
            and self._cut_outputs()
            and not on_battery
            and soc is not None
            and soc < cfg.recover_soc_percent
        ):
            log.warning(
                "auto_shutdown.hold_until_recovery",
                soc=soc,
                recover_soc=cfg.recover_soc_percent,
                outputs=self._cut_outputs(),
            )
            self._autoshutdown.force_triggered()
            self._send_outputs(enabled=False)

    def _handle_shutdown_action(self, action: ShutdownAction) -> None:
        cfg = self._config.auto_shutdown
        if action is ShutdownAction.ARMED:
            self._events.add(
                "arrêt auto",
                f"Arrêt automatique armé (coupure AC à {cfg.trigger_soc_percent} %)",
                time.time(),
            )
            log.warning(
                "auto_shutdown.armed",
                trigger_soc=cfg.trigger_soc_percent,
                grace_seconds=cfg.grace_period_seconds,
            )
        elif action is ShutdownAction.DISARMED:
            self._events.add("arrêt auto", "Arrêt automatique désarmé", time.time())
            log.info("auto_shutdown.disarmed")
        elif action is ShutdownAction.CUT:
            self._events.add(
                "arrêt auto", "Sortie AC coupée (arrêt automatique)", time.time()
            )
            log.critical("auto_shutdown.cut", outputs=self._cut_outputs())
            self._send_outputs(enabled=False)
        elif action is ShutdownAction.RESTORE:
            self._events.add("arrêt auto", "Sortie AC rallumée", time.time())
            log.warning("auto_shutdown.restore", outputs=self._cut_outputs())
            self._send_outputs(enabled=True)

    def _cut_outputs(self) -> list[str]:
        cfg = self._config.auto_shutdown
        names = []
        if cfg.cut_ac:
            names.append("ac")
        if cfg.cut_usb:
            names.append("usb")
        if cfg.cut_dc:
            names.append("dc")
        if cfg.cut_eve and self._eve is not None:
            names.append("eve")
        return names

    def _send_outputs(self, enabled: bool) -> None:
        cfg = self._config.auto_shutdown
        client = self._active_client
        packets = []
        if cfg.cut_ac:
            packets.append(self._driver.output_packet("ac", enabled))
        if cfg.cut_usb:
            packets.append(self._driver.output_packet("usb", enabled))
        if cfg.cut_dc:
            packets.append(self._driver.output_packet("dc", enabled))
        if packets and client is None:
            log.error("auto_shutdown.no_client", note="cannot send EcoFlow command")

        cut_eve = cfg.cut_eve and self._eve is not None
        # Only a cut waits: restoring power to an idle outlet needs no proof.
        confirm_first = not enabled and cut_eve and cfg.eve_confirm_idle_watts is not None

        async def _send_ecoflow() -> None:
            if client is None:
                return
            for packet in packets:
                try:
                    await client.send_command_packet(packet)
                except Exception as exc:  # noqa: BLE001
                    log.error("auto_shutdown.send_failed", error=str(exc))
                await asyncio.sleep(0.3)

        async def _send_eve() -> None:
            # The HomeKit outlet is an independent cut target on its own radio,
            # so drive it regardless of the EcoFlow link state.
            try:
                await self.control_eve(enabled)
            except Exception as exc:  # noqa: BLE001
                log.error("auto_shutdown.eve_failed", error=str(exc))

        async def _send() -> None:
            if confirm_first:
                # Cut the outlet FIRST when confirming. The Eve hangs off a
                # DELTA 3 socket, so cutting the AC bank first would kill it --
                # and the load behind it -- before the confirmation could mean
                # anything.
                await self._await_eve_idle()
                await _send_eve()
                await _send_ecoflow()
                return
            await _send_ecoflow()
            if cut_eve:
                await _send_eve()

        # Retained: a confirmation wait can run for a long time, and a task with
        # no live reference is garbage-collectable mid-flight.
        task = asyncio.create_task(_send())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        if confirm_first:
            self._eve_confirm_task = task

    async def _await_eve_idle(self) -> None:
        """Hold until the Eve outlet's own draw shows the load has powered down.

        Holds ONE connection for the whole wait: a cold call costs a scan, a BLE
        connect, a pair-verify and a full GATT read, which would be seconds of
        airtime per sample. On a read failure the session is dropped and reopened
        on the next pass, so a flaky link recovers instead of aborting.

        With no timeout configured this waits indefinitely -- deliberately, since
        cutting a server that is still writing is the thing we are avoiding. The
        dashboard's Eve Off button cancels this and cuts immediately, and
        ``eve_confirm_timeout_seconds`` bounds it for the unattended case.
        """
        cfg = self._config.auto_shutdown
        if self._eve is None or cfg.eve_confirm_idle_watts is None:
            return
        confirmer = EveIdleConfirmer(cfg, time.monotonic())
        self._eve_confirm = confirmer
        # Floored rather than allowed to be 0: a real BLE read takes longer than
        # this anyway, so the floor only stops a misconfigured 0 spinning hot.
        poll = max(0.05, float(cfg.eve_confirm_poll_seconds))
        log.warning(
            "auto_shutdown.eve_confirm_wait",
            idle_watts=cfg.eve_confirm_idle_watts,
            samples=cfg.eve_confirm_samples,
            timeout=cfg.eve_confirm_timeout_seconds,
        )
        try:
            while True:
                try:
                    async with self._eve.session() as eve:
                        while True:
                            reading = await eve.read()
                            if confirmer.observe(reading.watts):
                                log.critical(
                                    "auto_shutdown.eve_confirmed_idle",
                                    watts=reading.watts,
                                )
                                return
                            if confirmer.expired(time.monotonic()):
                                log.critical(
                                    "auto_shutdown.eve_confirm_timeout",
                                    watts=reading.watts,
                                    note="cutting anyway",
                                )
                                return
                            log.info(
                                "auto_shutdown.eve_still_drawing",
                                watts=reading.watts,
                                consecutive_idle=confirmer.consecutive,
                            )
                            await asyncio.sleep(poll)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # Unreadable is not idle: keep holding, and retry the link.
                    confirmer.observe(None)
                    log.error("auto_shutdown.eve_confirm_read_failed", error=str(exc))
                    if confirmer.expired(time.monotonic()):
                        log.critical(
                            "auto_shutdown.eve_confirm_timeout",
                            note="outlet unreadable; cutting anyway",
                        )
                        return
                    await asyncio.sleep(poll)
        finally:
            self._eve_confirm = None

    async def _cancel_eve_confirm(self) -> None:
        """Stop any in-flight confirmation so a manual command takes over."""
        task = self._eve_confirm_task
        self._eve_confirm_task = None
        if task is None or task.done():
            return
        log.warning("auto_shutdown.eve_confirm_cancelled", reason="manual override")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # -- storm mode and solar forecast -------------------------------------- #
    def _weather_status(self) -> dict[str, object]:
        status = self._weather.status()
        status["applied"] = self._weather_applied == self._weather.targets()
        status["apply_error"] = self._weather_apply_error
        return status

    def _solar_forecast_view(self) -> dict[str, object] | None:
        return self._solar_forecast

    async def _weather_loop(self) -> None:
        """Poll the weather sources and keep the device on the right profile."""
        next_check = 0.0
        while not self._stop.is_set():
            cfg = self._config.weather
            if cfg.enabled and time.monotonic() >= next_check:
                next_check = time.monotonic() + max(5, cfg.poll_interval_minutes) * 60
                check = await asyncio.to_thread(weather.check_sources, cfg)
                for r in check.results:
                    if not r.ok:
                        log.warning("weather.source_failed", source=r.name, error=r.error)
                if check.solar is not None:
                    self._solar_forecast = check.solar
                self._weather.observe(check.results, time.time())
                await asyncio.to_thread(weather.save_state, cfg.state_file, self._weather)
            if cfg.enabled:
                await self._apply_weather_profile()
            self._weather_wake.clear()
            # Wake on a reconnect or a settings edit; otherwise re-check every
            # minute so a missed send is retried without waiting a full poll.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._weather_wake.wait(), timeout=60)

    async def _apply_weather_profile(self) -> None:
        targets = self._weather.targets()
        max_soc, ac_watts = targets
        keys = {s.key for s in self._driver.settings}
        # The unit reports its settings back: if the limit was changed behind
        # our back (EcoFlow app, screen), send ours again.
        reported = self._latest_state.settings if self._latest_state else {}
        drifted = reported.get("max_charge_percent") not in (None, max_soc) or (
            ac_watts is not None
            and reported.get("ac_charge_watts") not in (None, ac_watts)
        )
        if targets == self._weather_applied and not drifted:
            return
        # A unit that keeps refusing a value must not be spammed every minute.
        if drifted and time.monotonic() - self._weather_last_send < 600:
            return
        self._weather_last_send = time.monotonic()
        sends: list[tuple[str, int]] = [("max_charge_percent", max_soc)]
        if ac_watts is not None and "ac_charge_watts" in keys:
            sends.append(("ac_charge_watts", ac_watts))
        try:
            for key, value in sends:
                await self.control_device_setting(key, value)
                await asyncio.sleep(0.3)
        except Exception as exc:  # noqa: BLE001 - retried on the next pass
            self._weather_apply_error = str(exc)
            log.warning("weather.apply_failed", error=str(exc))
            return
        self._weather_applied = targets
        self._weather_apply_error = ""
        log.info(
            "weather.profile_applied",
            profile=self._weather.profile.value,
            max_charge_percent=max_soc,
            ac_charge_watts=ac_watts,
        )

    def _journal(
        self,
        state: dict[str, object] | None = None,
        servers: list[dict[str, object]] | None = None,
    ) -> None:
        """Record what changed since the previous snapshot into the journal."""
        new_state = state if state is not None else self._prev_event_state
        new_servers = servers if servers is not None else self._servers
        old_servers = self._servers if servers is not None else new_servers
        if new_state is None:
            return
        now = time.time()
        for kind, text in transitions(
            self._prev_event_state, new_state, old_servers, new_servers
        ):
            self._events.add(kind, text, now)
        self._prev_event_state = new_state

    async def _clients_loop(self) -> None:
        """Ask upsd every 15 s which servers are connected. Never raises."""
        cfg = self._config
        first = True
        while not self._stop.is_set():
            try:
                clients = await fetch_clients(
                    "127.0.0.1", cfg.nut.upsd_port, cfg.nut.device_name, timeout=3.0
                )
                if clients is not None:
                    rows, unknown = merge_servers(cfg.servers, clients)
                    if not first:
                        self._journal(servers=rows)
                    self._servers = rows
                    self._unknown_clients = unknown
                    first = False
                elif self._servers:
                    # upsd unreachable: nobody is verifiably connected.
                    self._servers = [{**r, "connected": False} for r in self._servers]
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - never take the bridge down
                log.debug("nut_clients.failed", error=str(exc))
            await self._sleep_or_stop(CLIENTS_INTERVAL_SECONDS)

    async def _prune_loop(self) -> None:
        """Apply the store's retention window at startup, then periodically.

        Prunes before sleeping so a restart is enough to reclaim space, and so a
        retention change made in the UI is not deferred by up to a full interval.
        Both stores no-op when ``retention_days`` is 0 and swallow their own
        errors, so this can never interrupt the NUT path.
        """
        while not self._stop.is_set():
            if self._store is not None:
                await self._store.prune(  # type: ignore[attr-defined]
                    self._config.nut.device_name
                )
            await self._sleep_or_stop(PRUNE_INTERVAL_SECONDS)

    async def _watchdog(self) -> None:
        """Recover a link that has gone quiet -- in-process first.

        A stalled BLE stream used to exit the process and let the supervisor
        start us over. That works, but it is the most expensive repair
        available: ten seconds of restart backoff, a cold scan, a fresh
        handshake, and every accumulated reading discarded -- to fix a fault
        that dropping and re-establishing the link fixes on its own. Worse, the
        restart races the device: a station that has just lost its one client
        needs a moment to advertise again, and a process that exits and
        immediately rescans tends to miss that window and report the device
        missing entirely.

        So reconnect first, and keep the hard exit for what reconnecting cannot
        fix -- a wedged adapter, where only a clean process (or a clean host)
        will do.
        """
        recoveries = 0
        hold = 0
        while not self._stop.is_set():
            await asyncio.sleep(WATCHDOG_TICK_SECONDS)
            stale = time.monotonic() - self._last_write_monotonic
            if stale <= WATCHDOG_TIMEOUT_SECONDS:
                # Telemetry is flowing; whatever we last did, it worked.
                recoveries = 0
                hold = 0
                continue
            if hold > 0:
                # A reconnect is in flight. Give it room.
                hold -= 1
                continue
            recoveries += 1
            if recoveries > WATCHDOG_MAX_RECOVERIES:
                log.critical(
                    "daemon.watchdog_timeout",
                    stale_seconds=round(stale),
                    recoveries=recoveries - 1,
                )
                self._stop.set()
                await self._release_link()
                # Hard-exit so the supervisor restarts us.
                sys.exit(70)
            log.warning(
                "daemon.watchdog_reconnect",
                stale_seconds=round(stale),
                attempt=recoveries,
                of=WATCHDOG_MAX_RECOVERIES,
            )
            # Dropping the link is the whole intervention: the poll loop sees
            # the connection go, returns, and the run loop reconnects.
            await self._release_link()
            hold = WATCHDOG_RECOVERY_HOLD_TICKS

    async def _release_link(self) -> None:
        """Tear the BLE link down, whether we are retrying or exiting.

        Dropping it without this -- and in particular exiting without it --
        leaves BlueZ holding the connection. The device, which accepts one
        client at a time, then believes it still has one, so it stops
        advertising and becomes invisible to every scanner on the host, not
        just to us. Nothing can reach it again until it is power-cycled, which
        is a miserable failure mode for a watchdog whose whole job is to
        recover unattended.
        """
        client = self._active_client
        if client is None:
            return
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5)
            log.info("daemon.link_released")
        except Exception as exc:  # noqa: BLE001 - recovering regardless
            log.warning("daemon.link_release_failed", error=str(exc))

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            pass


async def _amain(config: Config) -> int:
    daemon = Daemon(config)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, daemon.request_stop)
        except NotImplementedError:  # pragma: no cover - non-unix
            signal.signal(sig, daemon.request_stop)
    return await daemon.run()


def run_daemon(config_path: str) -> int:
    """Synchronous entry point used by the CLI ``run`` command."""
    config = load_config(config_path)
    configure_logging(config.logging.level, config.logging.format)
    log.info("daemon.starting", mac=config.ecoflow.mac, model=config.ecoflow.model)
    return asyncio.run(_amain(config))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(run_daemon(sys.argv[1] if len(sys.argv) > 1 else "config.yaml"))
