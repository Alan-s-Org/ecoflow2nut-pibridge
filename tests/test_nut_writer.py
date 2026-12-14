"""NUT writer and status/runtime derivation tests."""

import pytest

from ecoflow_nut.config import NutConfig
from ecoflow_nut.nut_writer import (
    NutWriter,
    build_variables,
    derive_status,
    estimate_runtime_seconds,
    render,
)
from ecoflow_nut.state import DeviceState


@pytest.fixture
def nut() -> NutConfig:
    cfg = NutConfig(battery_capacity_wh=1024)
    cfg.static_values.serial = "P231ZE1APH560861"
    return cfg


def test_status_online_when_ac_present_and_charging(nut):
    state = DeviceState(soc_percent=80, ac_input_present=True, ac_input_watts=200)
    assert derive_status(state, nut) == "OL"


def test_status_on_battery_when_no_ac(nut):
    state = DeviceState(soc_percent=80, ac_input_present=False, ac_input_watts=0)
    assert derive_status(state, nut) == "OB"


def test_status_on_battery_low_below_threshold(nut):
    state = DeviceState(soc_percent=20, ac_input_present=False, ac_input_watts=0)
    assert derive_status(state, nut) == "OB LB"


def test_status_ac_present_but_negligible_draw_is_on_battery(nut):
    # AC plugged in but drawing < threshold (e.g. 5 W) is treated as on battery.
    state = DeviceState(soc_percent=80, ac_input_present=True, ac_input_watts=5)
    assert derive_status(state, nut) == "OB"


def test_status_infers_ac_from_watts_when_flag_absent(nut):
    # The DELTA 3 omits the AC-charger flag in many frames; fall back to watts.
    state = DeviceState(soc_percent=80, ac_input_present=None, ac_input_watts=300)
    assert derive_status(state, nut) == "OL"


def test_status_online_on_measured_mains_even_with_no_draw(nut):
    """The regression a watts-only rule causes on a DELTA 2 Max.

    A full battery with an idle load draws ~0 W from the mains. Judging on watts
    alone would call that an outage and start shutting NUT clients down, so a
    model that measures input voltage must be believed over the wattage.
    """
    state = DeviceState(soc_percent=100, ac_input_watts=0, ac_input_voltage=230.4)
    assert derive_status(state, nut) == "OL"


def test_status_on_battery_when_measured_mains_collapse(nut):
    state = DeviceState(soc_percent=80, ac_input_watts=0, ac_input_voltage=0.0)
    assert derive_status(state, nut) == "OB"


def test_status_ignores_stale_charger_flag_when_voltage_is_measured(nut):
    # Voltage is the ground truth; a lingering charger flag must not override it.
    state = DeviceState(
        soc_percent=80, ac_input_present=True, ac_input_watts=200, ac_input_voltage=0.0
    )
    assert derive_status(state, nut) == "OB"


def test_input_voltage_variable_reports_the_measurement_when_available(nut):
    live = build_variables(DeviceState(soc_percent=50, ac_input_voltage=228.6), nut)
    assert live["input.voltage"] == "228.6"
    # Models that do not measure it keep publishing the configured nominal.
    static = build_variables(DeviceState(soc_percent=50), nut)
    assert static["input.voltage"] == str(nut.static_values.input_voltage)


def test_state_complete_with_soc_only():
    # Publishing must not require the AC-charger flag, only SoC.
    assert DeviceState(soc_percent=80).is_complete is True
    assert DeviceState().is_complete is False


def test_runtime_idle_when_no_load(nut):
    state = DeviceState(soc_percent=50, ac_output_watts=0)
    assert estimate_runtime_seconds(state, nut) == 99999


def test_runtime_scales_with_load(nut):
    # 50% of 1024 Wh * 0.9 = 460.8 Wh; at 460.8 W that is exactly 1 hour.
    state = DeviceState(soc_percent=50, ac_output_watts=460.8)
    assert estimate_runtime_seconds(state, nut) == pytest.approx(3600, abs=2)


def test_build_variables_has_required_fields(nut):
    state = DeviceState(
        soc_percent=75,
        ac_input_present=True,
        ac_input_watts=100,
        ac_output_watts=250,
    )
    variables = build_variables(state, nut)
    assert variables["ups.status"] == "OL"
    assert variables["battery.charge"] == "75"
    # ups.load is a percent of nominal (250 W of 1800 W ≈ 14%); watts live in
    # ups.realpower.
    assert variables["ups.load"] == "14"
    assert variables["ups.realpower"] == "250"
    assert variables["ups.realpower.nominal"] == "1800"
    assert variables["device.serial"] == "P231ZE1APH560861"
    assert variables["battery.type"] == "LiFePO4"
    assert variables["battery.voltage.nominal"] == "51.2"


def test_render_is_parseable_dummy_ups_format(nut):
    state = DeviceState(soc_percent=60, ac_input_present=False, ac_output_watts=120)
    content = render(build_variables(state, nut))
    parsed = {}
    for line in content.splitlines():
        name, _, value = line.partition(": ")
        parsed[name] = value
    assert parsed["battery.charge"] == "60"
    assert parsed["ups.status"] == "OB"
    # Every line must be "name: value" with no empty names/values.
    for line in content.splitlines():
        assert ": " in line
        name, _, value = line.partition(": ")
        assert name and value


def test_writer_writes_atomically(tmp_path, nut):
    nut.dev_file_path = str(tmp_path / "sub" / "ecoflow.dev")
    writer = NutWriter(nut)
    state = DeviceState(soc_percent=42, ac_input_present=False, ac_output_watts=80)
    writer.write(state)
    dev = tmp_path / "sub" / "ecoflow.dev"
    content = dev.read_text()
    assert "battery.charge: 42" in content
    # The dummy-ups driver runs as the 'nut' user and must be able to read it.
    assert (dev.stat().st_mode & 0o444) == 0o444
    # No leftover temp files in the directory.
    leftovers = [p for p in (tmp_path / "sub").iterdir() if p.name != "ecoflow.dev"]
    assert leftovers == []


def test_writer_skips_identical_rewrites(tmp_path, nut, monkeypatch):
    """Most frames change nothing NUT reports; those must not touch the file."""
    nut.dev_file_path = str(tmp_path / "ecoflow.dev")
    writer = NutWriter(nut)
    state = DeviceState(soc_percent=42, ac_input_present=False, ac_output_watts=80)
    writer.write(state)
    dev = tmp_path / "ecoflow.dev"
    first = dev.stat().st_ino
    writer.write(state)
    assert dev.stat().st_ino == first, "identical content was rewritten"

    writer.write(DeviceState(soc_percent=41, ac_input_present=False, ac_output_watts=80))
    assert dev.stat().st_ino != first
    assert "battery.charge: 41" in dev.read_text()


def test_writer_refreshes_unchanged_file_periodically(tmp_path, nut, monkeypatch):
    import ecoflow_nut.nut_writer as nw

    nut.dev_file_path = str(tmp_path / "ecoflow.dev")
    clock = [1000.0]
    monkeypatch.setattr(nw.time, "monotonic", lambda: clock[0])
    writer = NutWriter(nut)
    state = DeviceState(soc_percent=42, ac_input_present=False, ac_output_watts=80)
    writer.write(state)
    dev = tmp_path / "ecoflow.dev"
    first = dev.stat().st_ino
    clock[0] += nw._REWRITE_UNCHANGED_SECONDS
    writer.write(state)
    assert dev.stat().st_ino != first


def test_writer_recreates_a_deleted_file(tmp_path, nut):
    nut.dev_file_path = str(tmp_path / "ecoflow.dev")
    writer = NutWriter(nut)
    state = DeviceState(soc_percent=42, ac_input_present=False, ac_output_watts=80)
    writer.write(state)
    (tmp_path / "ecoflow.dev").unlink()
    writer.write(state)
    assert (tmp_path / "ecoflow.dev").exists()


# -- Arrêt sur l'autonomie restante ------------------------------------------ #


def _on_battery(soc: float, minutes: int | None, watts: float = 250.0) -> DeviceState:
    return DeviceState(
        soc_percent=soc,
        ac_input_watts=0.0,
        ac_output_watts=watts,
        remain_discharge_minutes=minutes,
    )


def test_runtime_low_raises_lb_only_after_confirmation() -> None:
    from ecoflow_nut.nut_writer import RuntimeLowLatch

    nut = NutConfig(shutdown_runtime_seconds=1800, shutdown_runtime_confirm_seconds=60)
    latch = RuntimeLowLatch(nut)
    state = _on_battery(soc=40, minutes=29)
    assert latch.update(state, on_battery=True, now=0.0) is False
    assert latch.update(state, on_battery=True, now=59.0) is False
    assert latch.update(state, on_battery=True, now=60.0) is True
    assert derive_status(state, nut, runtime_low=True) == "OB LB"


def test_a_load_spike_does_not_trip_runtime_low() -> None:
    from ecoflow_nut.nut_writer import RuntimeLowLatch

    nut = NutConfig(shutdown_runtime_seconds=1800, shutdown_runtime_confirm_seconds=60)
    latch = RuntimeLowLatch(nut)
    assert latch.update(_on_battery(40, 25), True, 0.0) is False
    assert latch.update(_on_battery(40, 90), True, 30.0) is False  # pic fini
    assert latch.update(_on_battery(40, 25), True, 70.0) is False  # repart de zéro
    assert latch.update(_on_battery(40, 25), True, 130.0) is True


def test_runtime_low_holds_on_battery_and_clears_on_mains() -> None:
    from ecoflow_nut.nut_writer import RuntimeLowLatch

    nut = NutConfig(shutdown_runtime_seconds=1800, shutdown_runtime_confirm_seconds=0)
    latch = RuntimeLowLatch(nut)
    assert latch.update(_on_battery(40, 20), True, 0.0) is True
    # Serveurs éteints : la charge chute, l'autonomie remonte, LB reste.
    assert latch.update(_on_battery(40, 600, watts=3.0), True, 10.0) is True
    assert latch.update(_on_battery(40, 600), False, 20.0) is False


def test_runtime_low_off_by_default() -> None:
    from ecoflow_nut.nut_writer import RuntimeLowLatch

    latch = RuntimeLowLatch(NutConfig())
    assert latch.update(_on_battery(40, 1), True, 0.0) is False


def test_runtime_falls_back_to_estimate_without_device_figure() -> None:
    from ecoflow_nut.nut_writer import runtime_for_shutdown

    nut = NutConfig(battery_capacity_wh=2048)
    # 50 % de 2048 Wh, 90 % de rendement, 250 W : environ 3 h 41.
    assert runtime_for_shutdown(_on_battery(50, None), nut) == int(
        1024 * 0.9 / 250 * 3600
    )
    assert runtime_for_shutdown(_on_battery(50, 42), nut) == 42 * 60


def test_runtime_low_reported_as_battery_runtime_low() -> None:
    nut = NutConfig(shutdown_runtime_seconds=1800)
    assert build_variables(_on_battery(50, 100), nut)["battery.runtime.low"] == "1800"
