"""Storm mode: raise the DELTA 3's charge limit when severe weather is coming.

Day to day the battery is held below 100 % so solar has somewhere to go. When a
storm or cyclone is forecast, the servers matter more than the solar margin, so
the charge limit goes to 100 % (and, optionally, AC charging to full speed) and
stays there until the alerts have been quiet for a while.

Two free, keyless sources, each polled with one small HTTPS GET from the stdlib
(no new dependency, a few kB per call -- fine for a Pi Zero):

* NHC ``CurrentStorms.json``: every active tropical system in the Atlantic and
  East Pacific with its current position. A system within ``nhc_radius_km`` of
  the site raises the alert.
* Open-Meteo forecast: hourly WMO weather code and wind gusts. A thunderstorm
  (codes 95-99) or gusts at/above ``gust_threshold_kmh`` within the next
  ``forecast_hours`` raises the alert.

A source that fails (no Internet, bad JSON) never changes the mode: an outage
during a storm must not drop the battery back to the solar profile.
"""

from __future__ import annotations

import json
import math
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .config import WeatherGuardConfig

log = structlog.get_logger(__name__)

NHC_URL = "https://www.nhc.noaa.gov/CurrentStorms.json"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
HTTP_TIMEOUT_SECONDS = 20
USER_AGENT = "ecoflow-nut-bridge (weather guard)"

# WMO weather interpretation codes used by Open-Meteo for thunderstorms.
THUNDERSTORM_CODES = frozenset({95, 96, 99})

MODES = ("auto", "storm", "normal")


class Profile(Enum):
    NORMAL = "normal"
    STORM = "storm"


@dataclass(slots=True)
class SourceResult:
    """What one source said on one poll."""

    name: str
    ok: bool
    reasons: list[str] = field(default_factory=list)
    error: str = ""


# --------------------------------------------------------------------------- #
# Parsing (pure, unit-tested)
# --------------------------------------------------------------------------- #
def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _coord(value: Any, positive: str, negative: str) -> float | None:
    """Read an NHC coordinate: numeric, or a string like '17.9N' / '62.8W'."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str) and value:
        text = value.strip().upper()
        sign = 1.0
        if text[-1] in (positive, negative):
            sign = -1.0 if text[-1] == negative else 1.0
            text = text[:-1]
        try:
            return sign * float(text)
        except ValueError:
            return None
    return None


def _first_coord(storm: dict, base: str, positive: str, negative: str) -> float | None:
    for key in (f"{base}_numeric", f"{base}Numeric", base):
        value = _coord(storm.get(key), positive, negative)
        if value is not None:
            return value
    return None


def parse_nhc(data: Any, lat: float, lon: float, radius_km: float) -> list[str]:
    """Active NHC systems within ``radius_km`` of the site, as reasons."""
    storms = data.get("activeStorms") if isinstance(data, dict) else None
    if not isinstance(storms, list):
        raise ValueError("NHC: no activeStorms list")
    reasons: list[str] = []
    for storm in storms:
        if not isinstance(storm, dict):
            continue
        # The NHC reference spells the numeric keys latitude_numeric, live
        # files have used latitudeNumeric; the "17.9N" strings are the fallback.
        s_lat = _first_coord(storm, "latitude", "N", "S")
        s_lon = _first_coord(storm, "longitude", "E", "W")
        if s_lat is None or s_lon is None:
            continue
        distance = haversine_km(lat, lon, s_lat, s_lon)
        if distance <= radius_km:
            name = storm.get("name") or storm.get("id") or "?"
            kind = storm.get("classification") or ""
            reasons.append(f"NHC {kind} {name} à {round(distance)} km".replace("  ", " "))
    return reasons


def _local_label(epoch: float, offset: int) -> str:
    """'14/12 15h' in the site's local time."""
    when = datetime.fromtimestamp(epoch + offset, tz=UTC)
    return when.strftime("%d/%m %Hh")


def parse_open_meteo(
    data: Any,
    *,
    now: float,
    forecast_hours: int,
    gust_threshold_kmh: float | None,
    thunderstorms: bool,
) -> list[str]:
    """Thunderstorm / strong-gust hours in the next ``forecast_hours``."""
    hourly = data.get("hourly") if isinstance(data, dict) else None
    if not isinstance(hourly, dict):
        raise ValueError("Open-Meteo: no hourly block")
    offset = int(data.get("utc_offset_seconds") or 0)
    horizon = now + forecast_hours * 3600
    rows = [
        (t, c, g)
        for t, c, g in zip(
            hourly.get("time") or [],
            hourly.get("weather_code") or [],
            hourly.get("wind_gusts_10m") or [],
            strict=False,
        )
        if isinstance(t, int | float) and now - 3600 <= t <= horizon
    ]
    reasons: list[str] = []
    storms = [t for t, c, _ in rows if c is not None and int(c) in THUNDERSTORM_CODES]
    if thunderstorms and storms:
        reasons.append(f"Open-Meteo : orage prévu ({_local_label(storms[0], offset)})")
    if gust_threshold_kmh is not None:
        gusts = [(t, g) for t, _, g in rows if g is not None]
        if gusts:
            t_max, g_max = max(gusts, key=lambda tg: tg[1])
            if g_max >= gust_threshold_kmh:
                label = _local_label(t_max, offset)
                reasons.append(f"Open-Meteo : rafales {round(g_max)} km/h ({label})")
    return reasons


def parse_solar(data: Any, cfg: WeatherGuardConfig, now: float) -> dict[str, Any]:
    """The dashboard's solar forecast, from the same Open-Meteo response.

    ``pv_w`` = tilted irradiance (W/m²) / 1000 x kWp x performance ratio, so it
    is null throughout when no ``solar_kwp`` is configured. ``sun_hours`` comes
    from Open-Meteo's ``sunshine_duration`` and needs no panel data.
    """
    hourly = data.get("hourly") if isinstance(data, dict) else None
    daily = data.get("daily") if isinstance(data, dict) else None
    if not isinstance(hourly, dict):
        raise ValueError("Open-Meteo: no hourly block")
    offset = int(data.get("utc_offset_seconds") or 0)
    kwp = cfg.solar_kwp

    def pv_watts(irradiance: Any) -> float | None:
        if kwp is None or irradiance is None:
            return None
        # W/m² x kWp gives watts directly (STC is 1000 W/m² for 1000 W/kWp).
        return round(float(irradiance) * kwp * cfg.solar_performance_ratio)

    pairs = list(
        zip(
            hourly.get("time") or [],
            hourly.get("global_tilted_irradiance") or [],
            strict=False,
        )
    )
    start = now - now % 3600
    hours = [
        {"t": int(t), "pv_w": pv_watts(gti)}
        for t, gti in pairs
        if isinstance(t, int | float) and start <= t < start + 48 * 3600
    ]

    days: list[dict[str, Any]] = []
    if isinstance(daily, dict):
        for t, sun in zip(
            daily.get("time") or [], daily.get("sunshine_duration") or [], strict=False
        ):
            if not isinstance(t, int | float):
                continue
            # Daily timestamps are local midnight; hourly energy is summed over
            # that local day (each hourly value covers the hour before it).
            day_hours = [pv_watts(g) for h, g in pairs if t < h <= t + 86400]
            known = [w for w in day_hours if w is not None]
            days.append(
                {
                    "date": datetime.fromtimestamp(t + offset, tz=UTC).date().isoformat(),
                    "pv_kwh": round(sum(known) / 1000, 2) if known else None,
                    "sun_hours": round(float(sun) / 3600, 1) if sun is not None else None,
                }
            )
    return {
        "updated": int(now),
        "source": "open-meteo",
        "hours": hours,
        "days": days[:3],
        "assumptions": {
            "kwp": kwp,
            "tilt": cfg.solar_tilt,
            "azimuth": cfg.solar_azimuth,
            "performance_ratio": cfg.solar_performance_ratio,
        },
    }


def open_meteo_url(cfg: WeatherGuardConfig) -> str:
    """One call for both storm mode and the solar forecast (3 days, local days)."""
    return (
        f"{OPEN_METEO_URL}?latitude={cfg.latitude:.3f}&longitude={cfg.longitude:.3f}"
        "&hourly=weather_code,wind_gusts_10m,global_tilted_irradiance"
        "&daily=sunshine_duration&wind_speed_unit=kmh"
        f"&tilt={cfg.solar_tilt:g}&azimuth={cfg.solar_azimuth:g}"
        "&timezone=auto&timeformat=unixtime&forecast_days=3"
    )


def _fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:  # noqa: S310
        return json.loads(resp.read(512 * 1024))


@dataclass(slots=True)
class Check:
    """One poll: what each source said, and the solar forecast if it came."""

    results: list[SourceResult]
    solar: dict[str, Any] | None = None


def check_sources(
    cfg: WeatherGuardConfig, fetch=_fetch_json, now: float | None = None
) -> Check:
    """Poll every enabled source once. Blocking: run it in a thread."""
    now = time.time() if now is None else now
    check = Check([])
    lat, lon = cfg.latitude, cfg.longitude
    if lat is None or lon is None:
        return check
    if cfg.nhc_enabled:
        try:
            reasons = parse_nhc(fetch(NHC_URL), lat, lon, cfg.nhc_radius_km)
            check.results.append(SourceResult("nhc", True, reasons))
        except Exception as exc:  # noqa: BLE001 - a source failing is not fatal
            check.results.append(SourceResult("nhc", False, error=str(exc)))
    if cfg.open_meteo_enabled:
        try:
            data = fetch(open_meteo_url(cfg))
            reasons = parse_open_meteo(
                data,
                now=now,
                forecast_hours=cfg.forecast_hours,
                gust_threshold_kmh=cfg.gust_threshold_kmh,
                thunderstorms=cfg.thunderstorm_alert,
            )
            check.results.append(SourceResult("open_meteo", True, reasons))
            try:
                check.solar = parse_solar(data, cfg, now)
            except Exception as exc:  # noqa: BLE001 - storm mode must not care
                log.warning("weather.solar_parse_failed", error=str(exc))
        except Exception as exc:  # noqa: BLE001
            check.results.append(SourceResult("open_meteo", False, error=str(exc)))
    return check


# --------------------------------------------------------------------------- #
# Decision (pure state machine)
# --------------------------------------------------------------------------- #
class WeatherGuard:
    """Decides the charge profile from source results, with a quiet-period exit.

    * any reason from any source -> STORM, and the quiet timer restarts;
    * STORM ends only once ``clear_after_hours`` have passed with every source
      answering and none raising a reason;
    * a source that fails neither raises nor clears anything.

    ``mode`` overrides the decision: "storm" or "normal" pins that profile,
    "auto" follows the weather.
    """

    def __init__(self, cfg: WeatherGuardConfig) -> None:
        self._cfg = cfg
        self.storm_active = False
        self.last_alert_at: float | None = None
        self.last_check_at: float | None = None
        self.reasons: list[str] = []
        self.errors: dict[str, str] = {}
        # Last time the panel produced (epoch s): see ``solar_present``.
        self.solar_seen_at: float | None = None

    def restore(self, storm_active: bool, last_alert_at: float | None) -> None:
        self.storm_active = bool(storm_active)
        self.last_alert_at = last_alert_at

    def observe(self, results: list[SourceResult], now: float) -> None:
        self.last_check_at = now
        self.errors = {r.name: r.error for r in results if not r.ok}
        reasons = [reason for r in results if r.ok for reason in r.reasons]
        self.reasons = reasons
        if reasons:
            if not self.storm_active:
                log.warning("weather.storm_on", reasons=reasons)
            self.storm_active = True
            self.last_alert_at = now
            return
        all_ok = bool(results) and all(r.ok for r in results)
        if self.storm_active and all_ok and self.last_alert_at is not None:
            quiet = now - self.last_alert_at
            if quiet >= self._cfg.clear_after_hours * 3600:
                log.info("weather.storm_off", quiet_hours=round(quiet / 3600, 1))
                self.storm_active = False

    def note_solar(self, watts: float | None, now: float) -> None:
        """Record a live solar reading; production marks the panel as plugged."""
        if watts is not None and watts >= self._cfg.solar_present_watts:
            self.solar_seen_at = now

    def solar_present(self, now: float | None = None) -> bool:
        """True while a panel has produced within ``solar_present_hours``.

        The XT60 reads 0 W at night whether a panel is plugged or not, so a
        plugged panel is inferred from recent production, which spans a night.
        """
        if self.solar_seen_at is None:
            return False
        now = time.time() if now is None else now
        return now - self.solar_seen_at <= self._cfg.solar_present_hours * 3600

    @property
    def profile(self) -> Profile:
        mode = self._cfg.mode
        if mode == "storm":
            return Profile.STORM
        if mode == "normal":
            return Profile.NORMAL
        return Profile.STORM if self.storm_active else Profile.NORMAL

    def targets(self, now: float | None = None) -> tuple[int, int | None]:
        """(max charge %, AC charge watts or None) for the current profile.

        Without a panel the normal profile keeps the storm charge limit: the
        margin left for solar would otherwise just be missing backup.
        """
        cfg = self._cfg
        if self.profile is Profile.STORM:
            return cfg.storm_max_charge_percent, cfg.storm_ac_charge_watts
        if cfg.normal_requires_solar and not self.solar_present(now):
            return cfg.storm_max_charge_percent, cfg.normal_ac_charge_watts
        return cfg.normal_max_charge_percent, cfg.normal_ac_charge_watts

    def status(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        max_soc, ac_watts = self.targets(now)
        return {
            "enabled": self._cfg.enabled,
            "mode": self._cfg.mode,
            "profile": self.profile.value,
            "storm_active": self.storm_active,
            "reasons": self.reasons,
            "errors": self.errors,
            "last_check_at": self.last_check_at,
            "last_alert_at": self.last_alert_at,
            "target_max_charge_percent": max_soc,
            "target_ac_charge_watts": ac_watts,
            "solar_present": self.solar_present(now),
            "solar_seen_at": self.solar_seen_at,
        }


def load_state(path: str) -> tuple[bool, float | None]:
    """Read the persisted (storm_active, last_alert_at); defaults if absent."""
    try:
        with open(path) as handle:
            data = json.load(handle)
        return bool(data.get("storm_active")), data.get("last_alert_at")
    except (OSError, ValueError, AttributeError):
        return False, None


def load_solar_seen(path: str) -> float | None:
    """Read the persisted time the panel last produced, if any."""
    try:
        with open(path) as handle:
            value = json.load(handle).get("solar_seen_at")
        return float(value) if value is not None else None
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def save_state(path: str, guard: WeatherGuard) -> None:
    import os
    import tempfile

    try:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        with os.fdopen(fd, "w") as handle:
            json.dump(
                {
                    "storm_active": guard.storm_active,
                    "last_alert_at": guard.last_alert_at,
                    "solar_seen_at": guard.solar_seen_at,
                },
                handle,
            )
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("weather.save_failed", error=str(exc))
