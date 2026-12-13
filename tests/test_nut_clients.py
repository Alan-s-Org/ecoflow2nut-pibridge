"""Contrat de la liste des serveurs protégés (PR tableau de bord v2).

La batterie protège plusieurs serveurs. Chacun est un client upsmon connecté à
upsd ; upsd les liste avec ``LIST CLIENT <ups>`` (commande en lecture, sans
login). Le pont croise cette liste avec la clé de config ``servers:`` pour
afficher un nom lisible, et signale les clients qu'il ne connaît pas.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ecoflow_nut.config import ServerConfig, load_config
from ecoflow_nut.nut_clients import fetch_clients, merge_servers, parse_list_client

LIST_REPLY = (
    "BEGIN LIST CLIENT ecoflow\n"
    "CLIENT ecoflow 192.168.1.10\n"
    "CLIENT ecoflow 192.168.1.11\n"
    "CLIENT ecoflow ::ffff:192.168.1.42\n"
    "END LIST CLIENT ecoflow\n"
)


def test_parse_list_client_returns_ips_in_order() -> None:
    assert parse_list_client(LIST_REPLY, "ecoflow") == [
        "192.168.1.10",
        "192.168.1.11",
        "192.168.1.42",  # le préfixe IPv4 mappé ::ffff: est retiré
    ]


def test_parse_list_client_ignores_other_ups_and_noise() -> None:
    text = (
        "BEGIN LIST CLIENT ecoflow\n"
        "CLIENT other 10.0.0.1\n"
        "garbage\n"
        "CLIENT ecoflow 10.0.0.2\n"
        "CLIENT ecoflow 10.0.0.2\n"
        "END LIST CLIENT ecoflow\n"
    )
    assert parse_list_client(text, "ecoflow") == ["10.0.0.2"]  # dédoublonné


def test_parse_list_client_error_reply_is_empty() -> None:
    assert parse_list_client("ERR UNKNOWN-UPS\n", "ecoflow") == []


def test_merge_servers_marks_connected_and_unknown() -> None:
    servers = [
        ServerConfig(name="Unraid principal", host="192.168.1.10"),
        ServerConfig(name="NAS backup", host="192.168.1.11"),
        ServerConfig(name="Proxmox", host="192.168.1.12"),
    ]
    clients = ["192.168.1.10", "192.168.1.11", "192.168.1.42"]
    rows, unknown = merge_servers(servers, clients)
    assert rows == [
        {"name": "Unraid principal", "host": "192.168.1.10", "connected": True},
        {"name": "NAS backup", "host": "192.168.1.11", "connected": True},
        {"name": "Proxmox", "host": "192.168.1.12", "connected": False},
    ]
    assert unknown == ["192.168.1.42"]


def test_merge_servers_without_config_lists_every_client_as_unknown() -> None:
    rows, unknown = merge_servers([], ["10.0.0.5"])
    assert rows == []
    assert unknown == ["10.0.0.5"]


async def test_fetch_clients_talks_to_upsd() -> None:
    seen: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = (await reader.readline()).decode()
        seen.append(line)
        writer.write(LIST_REPLY.encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        ips = await fetch_clients("127.0.0.1", port, "ecoflow", timeout=2.0)
    assert seen == ["LIST CLIENT ecoflow\n"]
    assert ips == ["192.168.1.10", "192.168.1.11", "192.168.1.42"]


async def test_fetch_clients_unreachable_returns_none() -> None:
    # upsd absent (port fermé) : None, jamais d'exception qui casserait la boucle.
    assert await fetch_clients("127.0.0.1", 1, "ecoflow", timeout=0.5) is None


def _write(tmp_path: Path, extra: str) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(
        "ecoflow:\n  mac: '11:22:33:44:55:66'\n  serial: 'R351ZEB4HF000000'\n" + extra
    )
    return p


def test_config_servers_default_empty(tmp_path: Path) -> None:
    assert load_config(_write(tmp_path, "")).servers == []


def test_config_servers_parsed(tmp_path: Path) -> None:
    cfg = load_config(
        _write(
            tmp_path,
            "servers:\n"
            "  - name: Unraid principal\n    host: 192.168.1.10\n"
            "  - name: NAS backup\n    host: 192.168.1.11\n",
        )
    )
    assert cfg.servers == [
        ServerConfig(name="Unraid principal", host="192.168.1.10"),
        ServerConfig(name="NAS backup", host="192.168.1.11"),
    ]


@pytest.mark.parametrize(
    "yaml_text",
    [
        "servers:\n  - name: ''\n    host: 192.168.1.10\n",
        "servers:\n  - name: NAS\n",
        "servers:\n  - name: A\n    host: 10.0.0.1\n  - name: B\n    host: 10.0.0.1\n",
    ],
)
def test_config_servers_rejects_bad_entries(tmp_path: Path, yaml_text: str) -> None:
    with pytest.raises(ValueError, match="servers"):
        load_config(_write(tmp_path, yaml_text))
