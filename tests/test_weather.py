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


# 2026-09-01 00:00 local at UTC-4, as Open-Meteo returns it with
# timezone=auto&timeformat=unixtime.
T0 = 1788235200
OFFSET = -4 * 3600


def _hourly(codes, gusts, gti=None, sunshine=None):
    n = len(codes)
    data = {
        "utc_offset_seconds": OFFSET,
        "hourly": {
            "time": [T0 + h * 3600 for h in range(n)],
            "weather_code": codes,
            "wind_gusts_10m": gusts,
            "global_tilted_irradiance": gti if gti is not None else [None] * n,
        },
    }
    if sunshine is not None:
        data["daily"] = {
            "time": [T0 + d * 86400 for d in range(len(sunshine))],
            "sunshine_duration": sunshine,
        }
    return data


def _om(data, now=T0, hours=24, gust=70, storms=True):
    return weather.parse_open_meteo(
        data, now=now, forecast_hours=hours, gust_threshold_kmh=gust, thunderstorms=storms
    )


def test_open_meteo_thunderstorm():
    reasons = _om(_hourly([1, 2, 95], [20, 25, 30]))
    assert reasons == ["Open-Meteo : orage prévu (01/09 02h)"]


def test_open_meteo_thunderstorm_can_be_ignored():
    assert _om(_hourly([95], [20]), storms=False) == []


def test_open_meteo_gusts():
    reasons = _om(_hourly([3, 3], [40, 85.4]))
    assert reasons == ["Open-Meteo : rafales 85 km/h (01/09 01h)"]


def test_open_meteo_ignores_hours_past_the_horizon():
    codes = [0] * 30 + [95]
    assert _om(_hourly(codes, [10] * 31), hours=24) == []
    assert _om(_hourly(codes, [10] * 31), hours=36)


def test_open_meteo_calm():
    assert _om(_hourly([0, 1, None], [10, None, 12])) == []


def test_solar_forecast_matches_the_dashboard_format():
    gti = [0] * 6 + [100, 500, 800] + [0] * 63  # 72 h
    data = _hourly([0] * 72, [10] * 72, gti=gti, sunshine=[21600, 3600, None])
    cfg = _cfg(solar_kwp=1.0, solar_performance_ratio=0.8)
    f = weather.parse_solar(data, cfg, now=T0 + 1800)
    assert f["source"] == "open-meteo"
    assert len(f["hours"]) == 48
    assert f["hours"][7] == {"t": T0 + 7 * 3600, "pv_w": 400}
    assert f["days"][0] == {"date": "2026-09-01", "pv_kwh": 1.12, "sun_hours": 6.0}
    assert f["days"][2]["sun_hours"] is None
    assert f["assumptions"]["kwp"] == 1.0


def test_solar_forecast_without_panels_still_gives_sunshine():
    data = _hourly([0] * 24, [10] * 24, gti=[300] * 24, sunshine=[36000])
    f = weather.parse_solar(data, _cfg(), now=T0)
    assert f["hours"][0]["pv_w"] is None
    assert f["days"][0] == {"date": "2026-09-01", "pv_kwh": None, "sun_hours": 10.0}


def test_check_sources_isolates_a_failing_source():
    def fetch(url):
        if "nhc" in url:
            raise OSError("no route")
        return _hourly([95], [10], sunshine=[3600])

    check = weather.check_sources(_cfg(), fetch=fetch, now=T0)
    by_name = {r.name: r for r in check.results}
    assert by_name["nhc"].ok is False
    assert by_name["open_meteo"].ok and by_name["open_meteo"].reasons
    assert check.solar is not None


def test_check_sources_needs_coordinates():
    assert weather.check_sources(_cfg(latitude=None), fetch=lambda u: {}).results == []


def test_one_open_meteo_call_asks_for_weather_and_sun():
    url = weather.open_meteo_url(_cfg(solar_tilt=20, solar_azimuth=-10))
    for part in (
        "weather_code",
        "wind_gusts_10m",
        "global_tilted_irradiance",
        "sunshine_duration",
        "tilt=20",
        "azimuth=-10",
        "timeformat=unixtime",
    ):
        assert part in url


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
    g = WeatherGuard(
        _cfg(
            normal_max_charge_percent=80,
            storm_ac_charge_watts=1500,
            normal_requires_solar=False,
        )
    )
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


def test_no_panel_keeps_full_charge_in_normal_weather():
    g = WeatherGuard(_cfg(normal_max_charge_percent=80))
    assert g.profile is Profile.NORMAL
    assert g.targets(now=1000) == (100, None)
    assert g.status(now=1000)["solar_present"] is False


def test_panel_producing_enables_the_solar_margin_through_the_night():
    g = WeatherGuard(_cfg(normal_max_charge_percent=80, solar_present_hours=20))
    g.note_solar(2.0, now=0)  # noise, not a panel
    assert g.targets(now=0) == (100, None)
    g.note_solar(120.0, now=0)
    assert g.targets(now=0) == (80, None)
    # Night: 0 W for 14 h, the panel is still assumed plugged.
    g.note_solar(0.0, now=14 * 3600)
    assert g.targets(now=14 * 3600) == (80, None)
    # A full day with no production: the panel has been unplugged.
    assert g.targets(now=21 * 3600) == (100, None)


def test_storm_still_wins_with_a_panel():
    g = WeatherGuard(_cfg(normal_max_charge_percent=80))
    g.note_solar(300.0, now=0)
    g.observe(ALERT, now=0)
    assert g.targets(now=0) == (100, None)


def test_solar_seen_survives_restart(tmp_path):
    path = str(tmp_path / "wx.json")
    g = WeatherGuard(_cfg())
    g.note_solar(200.0, now=456.0)
    weather.save_state(path, g)
    assert weather.load_solar_seen(path) == 456.0
    assert weather.load_solar_seen(str(tmp_path / "absent.json")) is None
