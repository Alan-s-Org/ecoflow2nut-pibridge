"""Contrat de l'écran « tableau de bord » v2, lu comme du texte.

Maquette validée par Alan le 13 déc. 2026 :
https://claude.ai/artifact/DwwL52cii7mXiQbw9r59SU
Ordre des blocs, libellés en français, plus de schéma de flux ni de barre de mix
sur le tableau de bord, prévision solaire et journal branchés sur l'API.
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "ecoflow_nut" / "static"
HTML = (STATIC / "index.html").read_text()
VIEWS = (STATIC / "views.js").read_text()
CSS = (STATIC / "app.css").read_text()

BLOCKS = ["hero", "tiles", "now", "servers", "autostop", "forecast", "outputs", "log"]


def _dashboard() -> str:
    pattern = (
        r'<section[^>]*data-view="dashboard"[^>]*>(.*?)</section>\s*<!-- /dashboard -->'
    )
    m = re.search(pattern, HTML, re.S)
    assert m, 'vue attendue : <section data-view="dashboard"> … <!-- /dashboard -->'
    return m.group(1)


def test_blocks_present_in_order() -> None:
    body = _dashboard()
    pos = [body.find(f'data-block="{b}"') for b in BLOCKS]
    assert all(p >= 0 for p in pos), dict(zip(BLOCKS, pos, strict=True))
    assert pos == sorted(pos)


def test_flow_diagram_and_mix_bar_are_gone_from_dashboard() -> None:
    body = _dashboard()
    assert 'id="flow' not in body
    assert "nSolar" not in body and "nGrid" not in body


def test_french_labels() -> None:
    body = _dashboard()
    for label in (
        "En ce moment",
        "Serveurs protégés",
        "Arrêt automatique",
        "Soleil prévu",
        "Sorties de la batterie",
        "Derniers événements",
    ):
        assert label in body, label


def test_hero_has_level_column_and_big_percentage() -> None:
    body = _dashboard()
    assert 'id="heroLevel"' in body  # colonne qui se remplit selon la charge
    assert 'id="heroSoc"' in body
    assert 'id="heroTitle"' in body and 'id="heroText"' in body


def test_views_use_new_endpoints_and_state_keys() -> None:
    assert "api/solar_forecast" in VIEWS
    assert "api/log" in VIEWS
    assert "servers" in VIEWS and "unknown_clients" in VIEWS
    assert "storm_active" in VIEWS  # bandeau mode intempéries (PR 7)


def test_forecast_card_hides_when_endpoint_missing() -> None:
    # 404 = météo désactivée ou PR 7 absente : la carte se masque, rien ne casse.
    assert re.search(r"404", VIEWS), "gérer le 404 de /api/solar_forecast"
    assert 'data-block="forecast"' in _dashboard()


def test_ac_cut_asks_confirmation_listing_servers() -> None:
    assert '<dialog id="cutDialog"' in HTML
    assert "Couper la sortie AC" in VIEWS
    assert 'id="cutAck"' in HTML  # case « j'ai compris » avant de couper


def test_solar_and_signal_tokens_in_both_themes() -> None:
    for token in ("--sun", "--signal"):
        assert CSS.count(f"{token}:") >= 3, f"{token} : sombre + les 2 palettes claires"
