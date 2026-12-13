"""Contrat du journal des événements affiché sur le tableau de bord.

Gardé en mémoire (pas d'écriture disque de plus sur la carte SD du Pi), borné,
servi par GET /api/log. Les textes sont en français : c'est ce qu'Alan lit.
"""

from __future__ import annotations

from ecoflow_nut.event_log import EventLog, transitions


def test_recent_is_newest_first_and_bounded() -> None:
    log = EventLog(max_entries=3)
    for i in range(5):
        log.add("secteur", f"e{i}", ts=1000.0 + i)
    assert [e["text"] for e in log.recent()] == ["e4", "e3", "e2"]
    assert log.recent(limit=1) == [{"ts": 1004.0, "kind": "secteur", "text": "e4"}]


def test_mains_lost_and_back() -> None:
    assert transitions({"status": "OL"}, {"status": "OB"}, [], []) == [
        ("secteur", "Coupure secteur · passage sur batterie")
    ]
    assert transitions({"status": "OB LB"}, {"status": "OL CHRG"}, [], []) == [
        ("secteur", "Retour du secteur")
    ]


def test_no_event_without_change_or_on_first_sample() -> None:
    assert transitions({"status": "OB"}, {"status": "OB LB"}, [], []) == []
    assert transitions(None, {"status": "OB"}, [], []) == []


def test_server_connect_and_disconnect() -> None:
    before = [
        {"name": "Unraid principal", "host": "192.168.1.10", "connected": True},
        {"name": "Proxmox", "host": "192.168.1.12", "connected": False},
    ]
    after = [
        {"name": "Unraid principal", "host": "192.168.1.10", "connected": False},
        {"name": "Proxmox", "host": "192.168.1.12", "connected": True},
    ]
    assert transitions({"status": "OL"}, {"status": "OL"}, before, after) == [
        ("serveur", "Unraid principal déconnecté de NUT"),
        ("serveur", "Proxmox connecté à NUT"),
    ]
