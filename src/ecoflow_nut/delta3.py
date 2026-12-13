"""DELTA 3 specific protocol: DisplayPropertyUpload decoding and control commands.

The DELTA 3 (``pd335`` family, serial prefix ``P231``, advertised name ``EF-D3``)
reports state in a ``DisplayPropertyUpload`` protobuf and accepts control via a
``ConfigWrite`` protobuf. The protobuf field numbers below were taken from the
``pd335_sys.proto`` definition recovered by the ha-ef-ble project and were
cross-checked by decoding real captured frames from a sibling device
(River 3 / ``pr705``), which shares identical field numbers for these fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import protocol
from .protocol import Packet, ProtoField

# --- DisplayPropertyUpload field numbers (read) ---------------------------- #
F_ERRCODE = 1
F_POW_IN_SUM_W = 3  # total input watts (float)
F_POW_OUT_SUM_W = 4  # total output watts (float)
# A DELTA 3 has two USB-A and two USB-C ports and reports each separately, all
# as negative floats (like AC output). Reading only port 1 of each made a load on
# a second port invisible: the dashboard showed 0 W and "idle/off" while the
# EcoFlow app reported the port on and drawing. Field 12 is confirmed against a
# real DELTA 3 (it carried the bridge's own ~1 W with 9/10/11 all at 0.0);
# 10 is inferred from the pattern and reads 0.0 on the same frame.
F_POW_GET_QCUSB1 = 9  # USB-A port 1 watts (float)
F_POW_GET_QCUSB2 = 10  # USB-A port 2 watts (float)
F_POW_GET_TYPEC1 = 11  # USB-C port 1 watts (float)
F_POW_GET_TYPEC2 = 12  # USB-C port 2 watts (float)
# Per-port flow state. NOT booleans -- see flow_is_on(). The DELTA 3's USB is a
# single master switch (cfg_usb_open), so all four USB ports report the same
# state; any of them answers "is USB on".
F_FLOW_INFO_QCUSB1 = 13
F_FLOW_INFO_QCUSB2 = 14
F_FLOW_INFO_TYPEC1 = 15
F_FLOW_INFO_TYPEC2 = 16
F_FLOW_INFO_12V = 33  # 12V DC output flow state
F_POW_GET_12V = 37  # 12V DC output watts (float)
F_PLUG_IN_INFO_AC_CHARGER_FLAG = 202  # AC charger connected (bool/uint32)
F_BMS_BATT_SOC = 242  # BMS state of charge (float %)
F_CMS_BATT_SOC = 262  # combined/displayed state of charge (float %)
F_CMS_DSG_REM_TIME = 268  # discharge remaining time (uint32, minutes)
F_CMS_CHG_REM_TIME = 269  # charge remaining time (uint32, minutes)
F_FLOW_INFO_AC_OUT = 367  # AC output flow state (uint32, 0=off)
F_POW_GET_AC_IN = 54  # AC input watts (float)
F_POW_GET_AC_OUT = 368  # AC output watts (float, reported negative)

# Field number -> the name we know it by, for the 'read --raw' diagnostic. The
# device sends far more fields than we decode; this labels the ones we do so an
# unknown field stands out in the dump.
DISPLAY_FIELD_NAMES: dict[int, str] = {
    F_ERRCODE: "errcode",
    F_FLOW_INFO_QCUSB1: "flow_info_qcusb1",
    F_FLOW_INFO_QCUSB2: "flow_info_qcusb2",
    F_FLOW_INFO_TYPEC1: "flow_info_typec1",
    F_FLOW_INFO_TYPEC2: "flow_info_typec2",
    F_FLOW_INFO_12V: "flow_info_12v",
    F_POW_GET_12V: "pow_get_12v",
    F_POW_IN_SUM_W: "pow_in_sum_w",
    F_POW_OUT_SUM_W: "pow_out_sum_w",
    F_POW_GET_QCUSB1: "pow_get_qcusb1",
    F_POW_GET_QCUSB2: "pow_get_qcusb2",
    F_POW_GET_TYPEC1: "pow_get_typec1",
    F_POW_GET_TYPEC2: "pow_get_typec2",
    F_POW_GET_AC_IN: "pow_get_ac_in",
    F_PLUG_IN_INFO_AC_CHARGER_FLAG: "plug_in_info_ac_charger_flag",
    F_BMS_BATT_SOC: "bms_batt_soc",
    F_CMS_BATT_SOC: "cms_batt_soc",
    F_CMS_DSG_REM_TIME: "cms_dsg_rem_time",
    F_CMS_CHG_REM_TIME: "cms_chg_rem_time",
    F_FLOW_INFO_AC_OUT: "flow_info_ac_out",
    F_POW_GET_AC_OUT: "pow_get_ac_out",
}

# Field numbers worth a second look in the 'read --raw' dump: the neighbourhoods
# of things we already decode, where a sibling field we have missed is most
# likely to be hiding.
SUSPECT_FIELDS: frozenset[int] = (
    frozenset(range(9, 17)) | frozenset(range(33, 38)) | frozenset(range(360, 369))
)


def flow_is_on(value: Any) -> bool:
    """Interpret a ``flow_info_*`` value as a port on/off state.

    These are bitmasks, not booleans: a real DELTA 3 reports 14 (0b1110) for an
    active port and 4 (0b0100) for an inactive one, so a plain ``bool()`` reads
    every inactive-but-present port as ON. Only the low two bits carry the
    state; this matches the check the EcoFlow app itself makes (and
    ha-ef-ble's ``flow_is_on``). Values whose low bits are 0b01 are unknown and
    treated as off.
    """
    return (int(value) & 0b11) in (0b10, 0b11)


# The frame that carries DisplayPropertyUpload.
DISPLAY_SRC = 0x02
DISPLAY_CMD_SET = 0xFE
DISPLAY_CMD_ID = 0x15

# --- ConfigWrite field numbers (control) ----------------------------------- #
CFG_DC_12V_OUT_OPEN = 18  # 12V DC output enable (bool)
CFG_USB_OPEN = 19  # USB output enable (bool)
CFG_AC_OUT_OPEN = 76  # AC output enable (bool)

# ConfigWrite frame addressing (from ha-ef-ble delta3 _send_config_packet).
CONFIG_SRC = 0x20
CONFIG_DST = 0x02
CONFIG_CMD_SET = 0xFE
CONFIG_CMD_ID = 0x11
CONFIG_VERSION = 0x13


@dataclass(slots=True)
class DeviceState:
    """Accumulated DELTA 3 telemetry.

    The device only includes changed fields in each DisplayPropertyUpload, so we
    merge successive frames into a single rolling state and keep last-known
    values for fields that are absent in a given frame.
    """

    soc_percent: float | None = None
    ac_input_watts: float | None = None
    ac_output_watts: float | None = None
    input_watts: float | None = None
    output_watts: float | None = None
    # Totals across all ports of each type -- what the UI, NUT and the telemetry
    # store consume.
    usb_output_watts: float | None = None
    usbc_output_watts: float | None = None
    # Per-port readings behind those totals. Held separately because frames are
    # partial: a frame carrying only port 1 must not wipe what port 2 last
    # reported, so the totals are recomputed from last-known values rather than
    # from whatever happened to arrive.
    usb_a1_watts: float | None = None
    usb_a2_watts: float | None = None
    usb_c1_watts: float | None = None
    usb_c2_watts: float | None = None
    dc_output_watts: float | None = None
    ac_input_present: bool | None = None
    ac_output_on: bool | None = None
    usb_output_on: bool | None = None
    dc_output_on: bool | None = None
    remain_charge_minutes: int | None = None
    remain_discharge_minutes: int | None = None
    error_code: int | None = None
    # Current device settings (see DEVICE_SETTINGS), merged frame by frame.
    settings: dict[str, int | bool] = field(default_factory=dict)

    @property
    def is_complete(self) -> bool:
        """True once the essential value (SoC) has been seen.

        The DELTA 3 does not include every field in every frame -- notably the
        AC-charger flag (field 202) is often absent -- so we only require SoC to
        start publishing. AC presence falls back to AC input watts when the flag
        has not been seen yet (see ``nut_writer.derive_status``).
        """
        return self.soc_percent is not None

    def merge_display_payload(self, payload: bytes) -> None:
        """Merge a DisplayPropertyUpload protobuf payload into this state."""
        fields = protocol.decode_message(payload)

        if (v := fields.get(F_CMS_BATT_SOC)) is not None:
            self.soc_percent = round(float(v), 1)
        elif (v := fields.get(F_BMS_BATT_SOC)) is not None:
            self.soc_percent = round(float(v), 1)

        if (v := fields.get(F_POW_GET_AC_IN)) is not None:
            self.ac_input_watts = round(float(v), 1)
        if (v := fields.get(F_POW_GET_AC_OUT)) is not None:
            # AC output is reported negative; expose it as a positive load.
            self.ac_output_watts = round(abs(float(v)), 1)
        if (v := fields.get(F_POW_IN_SUM_W)) is not None:
            self.input_watts = round(float(v), 1)
        if (v := fields.get(F_POW_OUT_SUM_W)) is not None:
            self.output_watts = round(float(v), 1)
        self._merge_usb(fields)

        if (v := fields.get(F_POW_GET_12V)) is not None:
            self.dc_output_watts = round(abs(float(v)), 1)

        if (v := fields.get(F_PLUG_IN_INFO_AC_CHARGER_FLAG)) is not None:
            self.ac_input_present = bool(v)
        if (v := fields.get(F_FLOW_INFO_AC_OUT)) is not None:
            self.ac_output_on = flow_is_on(v)
        if (v := fields.get(F_FLOW_INFO_12V)) is not None:
            self.dc_output_on = flow_is_on(v)
        # One master switch drives all four USB ports, so whichever port's flag
        # a (partial) frame happens to carry answers for the lot.
        for number in (
            F_FLOW_INFO_QCUSB1,
            F_FLOW_INFO_QCUSB2,
            F_FLOW_INFO_TYPEC1,
            F_FLOW_INFO_TYPEC2,
        ):
            if (v := fields.get(number)) is not None:
                self.usb_output_on = flow_is_on(v)

        if (v := fields.get(F_CMS_CHG_REM_TIME)) is not None:
            self.remain_charge_minutes = int(v)
        if (v := fields.get(F_CMS_DSG_REM_TIME)) is not None:
            self.remain_discharge_minutes = int(v)
        if (v := fields.get(F_ERRCODE)) is not None:
            self.error_code = int(v)
        self.settings.update(read_settings(fields))

    def _merge_usb(self, fields: dict[int, Any]) -> None:
        """Update the per-port USB readings, then recompute the two totals.

        Ports report negative watts (as AC output does); we expose the load as a
        positive number. Totals are summed from last-known per-port values so a
        partial frame cannot zero a port it simply did not mention.
        """
        for number, attr in (
            (F_POW_GET_QCUSB1, "usb_a1_watts"),
            (F_POW_GET_QCUSB2, "usb_a2_watts"),
            (F_POW_GET_TYPEC1, "usb_c1_watts"),
            (F_POW_GET_TYPEC2, "usb_c2_watts"),
        ):
            if (v := fields.get(number)) is not None:
                setattr(self, attr, round(abs(float(v)), 1))

        for total, ports in (
            ("usb_output_watts", (self.usb_a1_watts, self.usb_a2_watts)),
            ("usbc_output_watts", (self.usb_c1_watts, self.usb_c2_watts)),
        ):
            # Stay None until at least one port of that type has been seen, so
            # "not reported" reads differently from "reported zero".
            if any(p is not None for p in ports):
                setattr(self, total, round(sum(p or 0.0 for p in ports), 1))

    def is_display_packet(self, packet: Packet) -> bool:
        return (
            packet.src == DISPLAY_SRC
            and packet.cmd_set == DISPLAY_CMD_SET
            and packet.cmd_id == DISPLAY_CMD_ID
        )


def _config_packet(field_number: int, enabled: bool) -> Packet:
    return _config_varint_packet(field_number, 1 if enabled else 0)


def _config_varint_packet(field_number: int, value: int) -> Packet:
    return _config_fields_packet([ProtoField(field_number, protocol.WIRE_VARINT, value)])


def _config_fields_packet(fields: list[ProtoField]) -> Packet:
    payload = protocol.encode_message(fields)
    return Packet(
        src=CONFIG_SRC,
        dst=CONFIG_DST,
        cmd_set=CONFIG_CMD_SET,
        cmd_id=CONFIG_CMD_ID,
        payload=payload,
        dsrc=0x01,
        ddst=0x01,
        version=CONFIG_VERSION,
    )


def set_ac_enabled_packet(enabled: bool) -> Packet:
    """Build a ConfigWrite packet to toggle AC output."""
    return _config_packet(CFG_AC_OUT_OPEN, enabled)


def set_usb_enabled_packet(enabled: bool) -> Packet:
    """Build a ConfigWrite packet to toggle USB output."""
    return _config_packet(CFG_USB_OPEN, enabled)


def set_dc_enabled_packet(enabled: bool) -> Packet:
    """Build a ConfigWrite packet to toggle 12V DC output."""
    return _config_packet(CFG_DC_12V_OUT_OPEN, enabled)


# --- Device settings (ConfigWrite) ----------------------------------------- #
# Field numbers read from the serialized ``pd335_sys.proto`` descriptor in
# ha-ef-ble (``pd335_sys_pb2.py``): ConfigWrite to set, DisplayPropertyUpload to
# read the current value back. Like the output toggles above, they are verified
# against the proto, not yet against a real unit.
CFG_ENERGY_BACKUP = 43  # nested CfgEnergyBackup {1: energy_backup_en, 2: start_soc}
CFG_AC_IN_CHG_MODE = 125
AC_IN_CHG_MODE_SELF_DEF_POW = 0  # "custom power": required for the W setting to stick


@dataclass(frozen=True, slots=True)
class DeviceSetting:
    """One writable DELTA 3 setting.

    ``field_number`` is the ConfigWrite field (inside ``parent`` when the setting
    lives in a nested message); ``extra`` are sibling fields always sent with it;
    ``read_field`` is where DisplayPropertyUpload reports the current value.
    """

    key: str
    proto_name: str
    field_number: int
    kind: str  # "int" | "bool"
    label: str
    read_field: int | None = None
    minimum: int = 0
    maximum: int = 1
    unit: str = ""
    help: str = ""
    parent: int | None = None
    extra: tuple[tuple[int, int], ...] = ()


# Ranges are the ones the EcoFlow app allows on a DELTA 3.
DEVICE_SETTINGS: tuple[DeviceSetting, ...] = (
    DeviceSetting(
        "max_charge_percent",
        "cfg_max_chg_soc",
        33,
        "int",
        "Limite de charge max",
        270,
        50,
        100,
        "%",
        "La batterie s'arrête de charger à ce niveau.",
    ),
    DeviceSetting(
        "min_discharge_percent",
        "cfg_min_dsg_soc",
        34,
        "int",
        "Réserve de décharge min",
        271,
        0,
        30,
        "%",
        "Les sorties se coupent sous ce niveau.",
    ),
    DeviceSetting(
        "ac_charge_watts",
        "cfg_plug_in_info_ac_in_chg_pow_max",
        54,
        "int",
        "Puissance de charge secteur",
        209,
        100,
        1500,
        "W",
        extra=((CFG_AC_IN_CHG_MODE, AC_IN_CHG_MODE_SELF_DEF_POW),),
    ),
    DeviceSetting(
        "ac_standby_minutes",
        "cfg_ac_standby_time",
        10,
        "int",
        "Mise en veille AC",
        19,
        0,
        1440,
        "min",
        "0 = jamais. À laisser à 0 pour des serveurs.",
    ),
    DeviceSetting(
        "dc_standby_minutes",
        "cfg_dc_standby_time",
        11,
        "int",
        "Mise en veille DC",
        20,
        0,
        1440,
        "min",
        "0 = jamais.",
    ),
    DeviceSetting(
        "device_standby_minutes",
        "cfg_dev_standby_time",
        13,
        "int",
        "Mise en veille de l'appareil",
        17,
        0,
        1440,
        "min",
        "0 = jamais. À laisser à 0 pour des serveurs.",
    ),
    DeviceSetting(
        "screen_off_seconds",
        "cfg_screen_off_time",
        12,
        "int",
        "Extinction de l'écran",
        18,
        0,
        1800,
        "s",
        "0 = jamais.",
    ),
    DeviceSetting(
        "output_memory",
        "cfg_output_power_off_memory",
        141,
        "bool",
        "Mémoire des sorties",
        147,
        help="Rallume les sorties dans leur dernier état après un redémarrage.",
    ),
    DeviceSetting(
        "energy_backup",
        "cfg_energy_backup.energy_backup_en",
        1,
        "bool",
        "Réserve de secours",
        7,
        parent=CFG_ENERGY_BACKUP,
    ),
    DeviceSetting(
        "energy_backup_percent",
        "cfg_energy_backup.energy_backup_start_soc",
        2,
        "int",
        "Seuil de la réserve de secours",
        8,
        0,
        100,
        "%",
        parent=CFG_ENERGY_BACKUP,
        extra=((1, 1),),
    ),
    DeviceSetting(
        "xboost",
        "cfg_xboost_en",
        25,
        "bool",
        "X-Boost",
        25,
        help="Laisse tourner un appareil trop gourmand en baissant la tension.",
    ),
    DeviceSetting("beep", "cfg_beep_en", 9, "bool", "Bip", 195),
)

DEVICE_SETTINGS_BY_KEY = {s.key: s for s in DEVICE_SETTINGS}


def coerce_setting_value(setting: DeviceSetting, value: Any) -> int:
    """Validate a value for ``setting`` and return the varint to send."""
    if setting.kind == "bool":
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, str) and value.lower() in ("on", "off", "true", "false"):
            return int(value.lower() in ("on", "true"))
        raise ValueError(f"{setting.key}: expected on/off")
    if isinstance(value, bool):
        raise ValueError(f"{setting.key}: expected a number")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{setting.key}: expected a whole number") from None
    if not setting.minimum <= number <= setting.maximum:
        raise ValueError(
            f"{setting.key}: must be between {setting.minimum} and {setting.maximum}"
        )
    return number


def setting_packet(key: str, value: Any) -> Packet:
    """Build the ConfigWrite packet for one device setting.

    Raises ValueError for an unknown key or a value out of range.
    """
    setting = DEVICE_SETTINGS_BY_KEY.get(key)
    if setting is None:
        raise ValueError(f"unknown device setting: {key}")
    number = coerce_setting_value(setting, value)
    fields = [ProtoField(n, protocol.WIRE_VARINT, v) for n, v in setting.extra]
    fields.append(ProtoField(setting.field_number, protocol.WIRE_VARINT, number))
    if setting.parent is not None:
        fields = [
            ProtoField(setting.parent, protocol.WIRE_LEN, protocol.encode_message(fields))
        ]
    return _config_fields_packet(fields)


def read_settings(fields: dict[int, Any]) -> dict[str, int | bool]:
    """Current setting values present in one DisplayPropertyUpload."""
    out: dict[str, int | bool] = {}
    for setting in DEVICE_SETTINGS:
        if setting.read_field is None:
            continue
        value = fields.get(setting.read_field)
        if value is None or isinstance(value, bytes | bytearray | float):
            continue
        out[setting.key] = bool(value) if setting.kind == "bool" else int(value)
    return out


# Label the settings' read-back fields in the 'read --raw' dump too.
DISPLAY_FIELD_NAMES.update(
    {
        s.read_field: s.proto_name.removeprefix("cfg_")
        for s in DEVICE_SETTINGS
        if s.read_field
    }
)
