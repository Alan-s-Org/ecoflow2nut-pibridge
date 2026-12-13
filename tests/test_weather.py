"""Storm mode: source parsing and the storm/normal state machine."""

import pytest

from ecoflow_nut import weather
from ecoflow_nut.config import WeatherGuardConfig
from ecoflow_nut.weather import Profile, SourceResult, WeatherGuard

# Saint-Barthélemy.
LAT, LON = 17.90, -62.83


def _cfg(**kw) -> WeatherGuardConfig:
    base = dict(enabled=True, latitude=LAT, longitude=LON)
    base.update(kw)
    return WeatherGuardConfig(**base)


def test_haversine_sbh_to_guadeloupe():
    # Pointe-à-Pitre is roughly 230 km south-east of Gustavia.
    assert 200 < weather.haversine_km(LAT, LON, 16.24, -61.53) < 260


def test_nhc_storm_in_radius_raises_reason():
    data = {
        "activeStorms": [
            {
                "name": "Ana",
                "classification": "HU",
                "latitudeNumeric": 16.5,
                "longitudeNumeric": -60.0,
            },
            {
                "name": "Far",
                "classification": "TS",
                "latitudeNumeric": 30.0,
                "longitudeNumeric": -40.0,
            },
        ]
    }
    reasons = weather.parse_nhc(data, LAT, LON, 600)
    assert len(reasons) == 1
    assert "Ana" in reasons[0]


def test_nhc_accepts_snake_case_numeric_keys():
    data = {
        "activeStorms": [
            {"name": "Cy", "latitude_numeric": 18.0, "longitude_numeric": -63.0}
        ]
    }
    assert weather.parse_nhc(data, LAT, LON, 100)


def test_nhc_accepts_string_coordinates():
    data = {"activeStorms": [{"name": "Bo", "latitude": "17.5N", "longitude": "62.0W"}]}
    assert weather.parse_nhc(data, LAT, LON, 200)


def test_nhc_empty_season_is_ok_and_quiet():
    assert weather.parse_nhc({"activeStorms": []}, LAT, LON, 600) == []


def test_nhc_garbage_raises():
    with pytest.raises(ValueError):
        weather.parse_nhc({"oops": 1}, LAT, LON, 600)


def _hourly(codes, gusts):
    return {
        "hourly": {
            "time": [f"2026-09-01T{h:02d}:00" for h in range(len(codes))],
            "weather_code": codes,
            "wind_gusts_10m": gusts,
        }
    }


def test_open_meteo_thunderstorm():
    data = _hourly([1, 2, 95], [20, 25, 30])
    reasons = weather.parse_open_meteo(data, gust_threshold_kmh=70, thunderstorms=True)
    assert len(reasons) == 1 and "orage" in reasons[0]


def test_open_meteo_thunderstorm_can_be_ignored():
    data = _hourly([95], [20])
    assert (
        weather.parse_open_meteo(data, gust_threshold_kmh=70, thunderstorms=False) == []
    )


def test_open_meteo_gusts():
    data = _hourly([3, 3], [40, 85.4])
    reasons = weather.parse_open_meteo(data, gust_threshold_kmh=70, thunderstorms=True)
    assert reasons == ["Open-Meteo : rafales 85 km/h (2026-09-01T01:00 UTC)"]


def test_open_meteo_calm():
    data = _hourly([0, 1, None], [10, None, 12])
    assert weather.parse_open_meteo(data, gust_threshold_kmh=70, thunderstorms=True) == []


def test_check_sources_isolates_a_failing_source():
    def fetch(url):
        if "nhc" in url:
            raise OSError("no route")
        return _hourly([95], [10])

    results = weather.check_sources(_cfg(), fetch=fetch)
    by_name = {r.name: r for r in results}
    assert by_name["nhc"].ok is False
    assert by_name["open_meteo"].ok and by_name["open_meteo"].reasons


def test_check_sources_needs_coordinates():
    assert weather.check_sources(_cfg(latitude=None), fetch=lambda u: {}) == []


ALERT = [
    SourceResult("nhc", True, ["NHC HU Ana à 300 km"]),
    SourceResult("open_meteo", True),
]
QUIET = [SourceResult("nhc", True), SourceResult("open_meteo", True)]
DOWN = [
    SourceResult("nhc", False, error="x"),
    SourceResult("open_meteo", False, error="x"),
]


def test_alert_switches_to_storm_and_targets_100():
    g = WeatherGuard(_cfg(normal_max_charge_percent=80, storm_ac_charge_watts=1500))
    assert g.targets() == (80, None)
    g.observe(ALERT, now=0)
    assert g.profile is Profile.STORM
    assert g.targets() == (100, 1500)


def test_storm_holds_until_quiet_period_elapses():
    g = WeatherGuard(_cfg(clear_after_hours=6))
    g.observe(ALERT, now=0)
    g.observe(QUIET, now=5 * 3600)
    assert g.profile is Profile.STORM
    g.observe(QUIET, now=6 * 3600)
    assert g.profile is Profile.NORMAL


def test_new_alert_restarts_the_quiet_timer():
    g = WeatherGuard(_cfg(clear_after_hours=6))
    g.observe(ALERT, now=0)
    g.observe(ALERT, now=4 * 3600)
    g.observe(QUIET, now=8 * 3600)
    assert g.profile is Profile.STORM


def test_outage_never_clears_storm():
    g = WeatherGuard(_cfg(clear_after_hours=1))
    g.observe(ALERT, now=0)
    g.observe(DOWN, now=48 * 3600)
    assert g.profile is Profile.STORM
    # One source down, the other quiet: still not proof the storm has passed.
    g.observe([QUIET[0], DOWN[1]], now=49 * 3600)
    assert g.profile is Profile.STORM


def test_manual_mode_overrides_weather():
    cfg = _cfg(mode="storm")
    g = WeatherGuard(cfg)
    assert g.profile is Profile.STORM
    cfg.mode = "normal"
    g.observe(ALERT, now=0)
    assert g.profile is Profile.NORMAL
    cfg.mode = "auto"
    assert g.profile is Profile.STORM


def test_state_survives_restart(tmp_path):
    path = str(tmp_path / "wx.json")
    g = WeatherGuard(_cfg())
    g.observe(ALERT, now=123.0)
    weather.save_state(path, g)
    g2 = WeatherGuard(_cfg())
    g2.restore(*weather.load_state(path))
    assert g2.profile is Profile.STORM
    assert g2.last_alert_at == 123.0


def test_missing_state_file_defaults_to_normal(tmp_path):
    assert weather.load_state(str(tmp_path / "absent.json")) == (False, None)
