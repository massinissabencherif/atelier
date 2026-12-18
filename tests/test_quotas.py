"""Tests TDD pour atelier.quotas (règle des 70 %, format Vigie, pannes)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from atelier.erreurs import ErreurQuotas
from atelier.quotas import (
    SEUIL_QUOTA_PCT,
    choisir_agent_selon_quotas,
    extraire_pourcentage_5h,
    lire_quotas_vigie,
)


def _vigie_payload(pct_antigravity: float, pct_codex: float) -> dict[str, Any]:
    return {
        "codex": {
            "releve": "2026-12-18T16:24:31.318Z",
            "fenetres": [
                {"nom": "5 h", "utilise": pct_codex, "reinitialise_a": 1797624851, "reinitialisee": False},
                {"nom": "7 j", "utilise": 35.0, "reinitialise_a": 1798017216, "reinitialisee": False},
            ],
        },
        "antigravity": {
            "releve": "2026-12-18T19:30:08+0100",
            "groupes": [
                {
                    "nom": "Gemini",
                    "fenetres": [
                        {"nom": "5 h", "utilise": pct_antigravity, "reinitialise_a": "2026-12-18T20:24:05Z"},
                        {"nom": "7 j", "utilise": 41.0, "reinitialise_a": "2026-12-22T18:06:05Z"},
                    ],
                },
                {
                    "nom": "Claude et GPT",
                    "fenetres": [
                        {"nom": "5 h", "utilise": 0.0, "reinitialise_a": None},
                        {"nom": "7 j", "utilise": 0.0, "reinitialise_a": None},
                    ],
                },
            ],
        },
    }


class TestExtractionQuotas:
    def test_exemple_reel_vigie(self) -> None:
        exemple_path = Path(__file__).parent / "fixtures" / "vigie-usage.json"
        donnees = json.loads(exemple_path.read_text(encoding="utf-8"))
        assert extraire_pourcentage_5h(donnees, "codex") == 27.0
        assert extraire_pourcentage_5h(donnees, "antigravity") == 56.0

    def test_fenetre_reinitialisee_vaut_zero(self) -> None:
        donnees = {
            "codex": {
                "fenetres": [{"nom": "5 h", "utilise": 95.0, "reinitialisee": True}],
            }
        }
        assert extraire_pourcentage_5h(donnees, "codex") == 0.0

    def test_antigravity_prend_le_max_des_groupes(self) -> None:
        donnees = {
            "antigravity": {
                "groupes": [
                    {"nom": "Gemini", "fenetres": [{"nom": "5 h", "utilise": 20.0}]},
                    {"nom": "Claude et GPT", "fenetres": [{"nom": "5 h", "utilise": 78.5}]},
                ]
            }
        }
        assert extraire_pourcentage_5h(donnees, "antigravity") == 78.5


class TestRegle70Pourcent:
    def test_agent_prevu_sous_70_conserve(self) -> None:
        dec = choisir_agent_selon_quotas(
            "antigravity",
            url_vigie="http://127.0.0.1:1/inutilise",
            lecteur=lambda: _vigie_payload(56.0, 27.0),
        )
        assert dec.autorise is True
        assert dec.agent_choisi == "antigravity"
        assert dec.bascule is False
        assert dec.motif is None
        assert dec.quotas_5h == {"antigravity": 56.0, "codex": 27.0}

    def test_agent_prevu_a_70_exactement_conserve(self) -> None:
        dec = choisir_agent_selon_quotas(
            "antigravity",
            url_vigie="http://127.0.0.1:1/inutilise",
            lecteur=lambda: _vigie_payload(SEUIL_QUOTA_PCT, 10.0),
        )
        assert dec.autorise is True
        assert dec.agent_choisi == "antigravity"
        assert dec.bascule is False

    def test_quota_au_dela_70_bascule_vers_autre_agent(self) -> None:
        dec = choisir_agent_selon_quotas(
            "antigravity",
            url_vigie="http://127.0.0.1:1/inutilise",
            lecteur=lambda: _vigie_payload(75.0, 27.0),
        )
        assert dec.autorise is True
        assert dec.agent_choisi == "codex"
        assert dec.agent_prevu == "antigravity"
        assert dec.bascule is True
        assert dec.motif is not None and "bascule" in dec.motif

        # Et dans l'autre sens : codex > 70 % → antigravity
        dec2 = choisir_agent_selon_quotas(
            "codex",
            url_vigie="http://127.0.0.1:1/inutilise",
            lecteur=lambda: _vigie_payload(40.0, 82.0),
        )
        assert dec2.autorise is True
        assert dec2.agent_choisi == "antigravity"
        assert dec2.bascule is True

    def test_les_deux_au_dela_70_refuse_pour_en_attente(self) -> None:
        dec = choisir_agent_selon_quotas(
            "antigravity",
            url_vigie="http://127.0.0.1:1/inutilise",
            lecteur=lambda: _vigie_payload(75.0, 85.0),
        )
        assert dec.autorise is False
        assert dec.agent_choisi is None
        assert dec.motif is not None and "quotas dépassés" in dec.motif

    def test_vigie_injoignable_donne_quotas_inconnus(self) -> None:
        def _panne() -> dict[str, Any]:
            raise ConnectionRefusedError("Vigie arrêtée")

        dec = choisir_agent_selon_quotas(
            "antigravity",
            url_vigie="http://127.0.0.1:1/inutilise",
            lecteur=_panne,
        )
        assert dec.autorise is False
        assert dec.agent_choisi is None
        assert dec.motif is not None and "quotas inconnus" in dec.motif

    def test_donnees_5h_manquantes_donnent_quotas_inconnus(self) -> None:
        dec = choisir_agent_selon_quotas(
            "antigravity",
            url_vigie="http://127.0.0.1:1/inutilise",
            lecteur=lambda: {"codex": {"fenetres": []}},
        )
        assert dec.autorise is False
        assert dec.motif is not None and "quotas inconnus" in dec.motif

    def test_agent_inconnu_leve_erreur(self) -> None:
        with pytest.raises(ErreurQuotas) as exc:
            choisir_agent_selon_quotas("inconnu", url_vigie="http://127.0.0.1:1/x", lecteur=lambda: {})
        assert exc.value.code == "AGENT_INCONNU"

    def test_lecture_http_locale_vigie_et_panne_http(self) -> None:
        payload = _vigie_payload(45.0, 12.0)

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/api/usage":
                    corps = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(corps)))
                    self.end_headers()
                    self.wfile.write(corps)
                else:
                    self.send_response(503)
                    self.end_headers()

            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

        serveur = HTTPServer(("127.0.0.1", 0), _Handler)
        port = serveur.server_address[1]
        fil = threading.Thread(target=serveur.serve_forever, daemon=True)
        fil.start()
        try:
            donnees = lire_quotas_vigie(f"http://127.0.0.1:{port}/api/usage", delai_s=2.0)
            assert extraire_pourcentage_5h(donnees, "antigravity") == 45.0
            assert extraire_pourcentage_5h(donnees, "codex") == 12.0

            # Erreur 503 → quotas inconnus via choisir_agent_selon_quotas
            dec_ko = choisir_agent_selon_quotas(
                "antigravity",
                url_vigie=f"http://127.0.0.1:{port}/panne",
                delai_s=2.0,
            )
            assert dec_ko.autorise is False
            assert dec_ko.motif is not None and "quotas inconnus" in dec_ko.motif
        finally:
            serveur.shutdown()
            serveur.server_close()
