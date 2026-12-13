"""Writable power-station settings, described independently of the protocol.

Each driver lists the settings its model accepts (charge limits, AC charging
power, ...) as :class:`DeviceSetting` entries and builds the packet for one. The
CLI (``ecoflow-nut set``), the control socket, the web settings form and storm
mode all go through that list, so a setting a model does not have is simply not
offered for it.

Keys are shared across models where the meaning is the same, so storm mode can
ask any driver for ``max_charge_percent`` without knowing which protocol it is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class DeviceSetting:
    """One writable setting, as the UI and the CLI describe it."""

    key: str
    kind: str  # "int" | "bool"
    label: str
    minimum: int = 0
    maximum: int = 1
    unit: str = ""
    help: str = ""


# Shared definitions, so the same key reads the same on every model.
MAX_CHARGE = DeviceSetting(
    "max_charge_percent",
    "int",
    "Limite de charge max",
    50,
    100,
    "%",
    "La batterie s'arrête de charger à ce niveau.",
)
MIN_DISCHARGE = DeviceSetting(
    "min_discharge_percent",
    "int",
    "Réserve de décharge min",
    0,
    30,
    "%",
    "Les sorties se coupent sous ce niveau.",
)
ENERGY_BACKUP = DeviceSetting("energy_backup", "bool", "Réserve de secours")
ENERGY_BACKUP_PERCENT = DeviceSetting(
    "energy_backup_percent",
    "int",
    "Seuil de la réserve de secours",
    0,
    100,
    "%",
    "Active aussi la réserve de secours.",
)


def coerce_value(setting: DeviceSetting, value: Any) -> int:
    """Validate a value for ``setting`` and return it as an int (bools as 0/1)."""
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


def find(settings: tuple[DeviceSetting, ...], key: str) -> DeviceSetting:
    for setting in settings:
        if setting.key == key:
            return setting
    raise ValueError(f"unknown device setting for this model: {key}")
