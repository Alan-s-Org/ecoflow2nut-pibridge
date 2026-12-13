"""In-memory journal of notable events, shown on the dashboard.

Nothing is written to disk (the Pi's SD card): the journal starts empty at each
restart. Texts are in French, which is what the owner reads.
"""

from __future__ import annotations

from collections import deque
from typing import Any


class EventLog:
    def __init__(self, max_entries: int = 100) -> None:
        self._events: deque[dict[str, Any]] = deque(maxlen=max_entries)

    def add(self, kind: str, text: str, ts: float) -> None:
        self._events.append({"ts": ts, "kind": kind, "text": text})

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """The ``limit`` latest events, newest first."""
        return list(reversed(self._events))[: max(0, limit)]


def _on_battery(state: dict[str, Any] | None) -> bool | None:
    if not state or "status" not in state:
        return None
    return "OB" in str(state["status"]).split()


def transitions(
    prev_state: dict[str, Any] | None,
    state: dict[str, Any],
    prev_servers: list[dict[str, Any]],
    servers: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Events (kind, text) between two consecutive snapshots."""
    out: list[tuple[str, str]] = []
    before, after = _on_battery(prev_state), _on_battery(state)
    if before is not None and after is not None and before != after:
        out.append(
            ("secteur", "Coupure secteur · passage sur batterie")
            if after
            else ("secteur", "Retour du secteur")
        )
    was = {s["host"]: bool(s.get("connected")) for s in prev_servers}
    for s in servers:
        if s["host"] not in was or was[s["host"]] == bool(s.get("connected")):
            continue
        verb = "connecté à" if s["connected"] else "déconnecté de"
        out.append(("serveur", f"{s['name']} {verb} NUT"))
    return out
