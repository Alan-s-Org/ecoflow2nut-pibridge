"""Which servers are connected to upsd (``LIST CLIENT``).

Every machine protected by the battery runs upsmon, which keeps a connection
open to upsd. upsd lists those connections with ``LIST CLIENT <ups>``, a
read-only command that needs no login. The bridge matches the addresses with
the ``servers:`` config key to show readable names. Standard library only.
"""

from __future__ import annotations

import asyncio
import contextlib

from .config import ServerConfig

_V4_MAPPED = "::ffff:"


def parse_list_client(text: str, device: str) -> list[str]:
    """Client IPs of ``device`` from a LIST CLIENT reply, in order, de-duplicated."""
    ips: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[0] != "CLIENT" or parts[1] != device:
            continue
        ip = parts[2]
        if ip.lower().startswith(_V4_MAPPED):
            ip = ip[len(_V4_MAPPED) :]
        if ip not in ips:
            ips.append(ip)
    return ips


def merge_servers(
    servers: list[ServerConfig], clients: list[str]
) -> tuple[list[dict[str, object]], list[str]]:
    """Cross the configured servers with the connected clients.

    Returns ``(rows, unknown)``: one row per configured server, and the client
    addresses that match none of them.
    """
    connected = set(clients)
    known = {s.host for s in servers}
    rows: list[dict[str, object]] = [
        {"name": s.name, "host": s.host, "connected": s.host in connected}
        for s in servers
    ]
    return rows, [ip for ip in clients if ip not in known]


async def fetch_clients(
    host: str, port: int, device: str, timeout: float = 3.0
) -> list[str] | None:
    """Ask upsd for its clients. ``None`` when upsd cannot be reached."""

    async def _ask() -> list[str]:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(f"LIST CLIENT {device}\n".encode())
            await writer.drain()
            lines: list[str] = []
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").strip()
                lines.append(line)
                if line.startswith(("END LIST", "ERR")):
                    break
            return parse_list_client("\n".join(lines), device)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    try:
        return await asyncio.wait_for(_ask(), timeout)
    except (OSError, TimeoutError):
        return None
