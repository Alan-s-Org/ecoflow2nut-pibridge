"""GET /api/log : journal des événements (PR tableau de bord v2)."""

from __future__ import annotations

from aiohttp.test_utils import TestClient, TestServer

from ecoflow_nut.config import WebConfig
from ecoflow_nut.webapp import WebServer


async def _noop(*_a: object, **_k: object) -> dict[str, object]:
    return {}


def _server(event_log: object) -> WebServer:
    return WebServer(
        WebConfig(),
        state_provider=lambda: {},
        control=_noop,  # type: ignore[arg-type]
        history=_noop,  # type: ignore[arg-type]
        autoshutdown_status=dict,
        get_settings=dict,
        update_settings=_noop,  # type: ignore[arg-type]
        energy=_noop,  # type: ignore[arg-type]
        event_log=event_log,  # type: ignore[arg-type]
    )


async def test_log_returns_recent_events() -> None:
    events = [{"ts": 2.0, "kind": "secteur", "text": "Retour du secteur"}]
    client = TestClient(TestServer(_server(lambda limit: events[:limit]).build_app()))
    await client.start_server()
    try:
        resp = await client.get("/api/log?limit=5")
        assert resp.status == 200
        assert await resp.json() == {"events": events}
    finally:
        await client.close()


async def test_log_absent_is_404() -> None:
    client = TestClient(TestServer(_server(None).build_app()))
    await client.start_server()
    try:
        assert (await client.get("/api/log")).status == 404
    finally:
        await client.close()
