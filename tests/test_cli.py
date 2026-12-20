"""Tests TDD pour la CLI `atelier` (__main__.py), sortie française et --json."""

from __future__ import annotations

import json
from typing import Any

import pytest

from atelier.__main__ import main


class TestCliAtelier:
    def test_commander_etat_valider_en_json(
        self, env_atelier: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(
            [
                "--json",
                "commander",
                "--depot",
                "trone",
                "--titre",
                "Zone Commandes",
                "--texte",
                "Ajouter les cartes commandes.",
                "--attendre",
            ]
        )
        assert code == 0
        sortie = json.loads(capsys.readouterr().out)
        assert sortie["schema_version"] == 1
        assert sortie["ok"] is True
        cmd_id = sortie["donnees"]["id"]
        assert sortie["donnees"]["etat"] == "spec_proposee"

        # atelier etat --json (flag après la sous-commande aussi supporté)
        assert main(["etat", cmd_id, "--json"]) == 0
        vue = json.loads(capsys.readouterr().out)
        assert vue["ok"] is True
        assert vue["donnees"]["id"] == cmd_id

        # atelier valider-spec <id> --json
        assert main(["valider-spec", cmd_id, "--json"]) == 0
        val = json.loads(capsys.readouterr().out)
        assert val["ok"] is True
        assert val["donnees"]["etat"] == "en_attente"

        # atelier abandonner <id> --json
        assert main(["abandonner", cmd_id, "--motif", "Test terminé", "--json"]) == 0
        ab = json.loads(capsys.readouterr().out)
        assert ab["ok"] is True
        assert ab["donnees"]["etat"] == "abandonnee"

    def test_sortie_lisible_en_francais(
        self, env_atelier: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["etat"]) == 0
        assert "Aucune commande" in capsys.readouterr().out

        assert (
            main(
                [
                    "commander",
                    "--depot",
                    "trone",
                    "--titre",
                    "Bouton aperçu",
                    "--texte",
                    "Ajouter un aperçu.",
                    "--attendre",
                ]
            )
            == 0
        )
        out = capsys.readouterr().out
        assert "Bouton aperçu" in out
        assert "spec_proposee" in out

    def test_erreur_structuree_json_pour_introuvable_et_transition_interdite(
        self, env_atelier: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(["--json", "accepter", "cmd-quelconque"])
        assert code == 1
        err = json.loads(capsys.readouterr().out)
        assert err["schema_version"] == 1
        assert err["version_api"] == 1
        assert err["ok"] is False
        assert err["erreur"]["code"] == "COMMANDE_INTROUVABLE"
        assert "message" in err["erreur"]
        assert "details" in err["erreur"]

        code2 = main(["--json", "renvoyer", "cmd-quelconque", "--remarque", "À revoir"])
        assert code2 == 1
        err2 = json.loads(capsys.readouterr().out)
        assert err2["erreur"]["code"] == "COMMANDE_INTROUVABLE"

    def test_cli_corriger_reessayer_et_rapide(
        self, env_atelier: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert (
            main(
                [
                    "commander",
                    "--depot",
                    "trone",
                    "--titre",
                    "Petit correctif",
                    "--texte",
                    "Corriger un texte.",
                    "--rapide",
                    "--attendre",
                    "--json",
                ]
            )
            == 0
        )
        res = json.loads(capsys.readouterr().out)
        assert res["donnees"]["etat"] == "en_attente"
        assert res["donnees"]["voie"] == "rapide"

        assert (
            main(
                [
                    "commander",
                    "--depot",
                    "trone",
                    "--titre",
                    "Spec à corriger",
                    "--texte",
                    "Nouvelle vue.",
                    "--attendre",
                    "--json",
                ]
            )
            == 0
        )
        cmd_id = json.loads(capsys.readouterr().out)["donnees"]["id"]
        assert (
            main(
                [
                    "corriger-spec",
                    cmd_id,
                    "--remarque",
                    "Préciser les délais",
                    "--attendre",
                    "--json",
                ]
            )
            == 0
        )
        corr = json.loads(capsys.readouterr().out)
        assert corr["donnees"]["etat"] == "spec_proposee"
        assert corr["donnees"]["remarques"] == ["Préciser les délais"]

    def test_cli_etat_json_liste_et_accepter_reessayer(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from tests.test_acceptation import _preparer_env_acceptation, _retest_ok_capture

        env = _preparer_env_acceptation(tmp_path)
        cid = env["commande_id"]
        cfg_path = env["config_path"]

        # atelier etat --json (liste résumée version_api=1)
        assert main(["--config", str(cfg_path), "etat", "--json"]) == 0
        liste = json.loads(capsys.readouterr().out)
        assert liste["version_api"] == 1
        assert liste["ok"] is True
        assert len(liste["donnees"]) == 1
        assert liste["donnees"][0]["id"] == cid
        assert liste["donnees"][0]["prochaine_action_massi"] == "accepter"
        assert "depuis" in liste["donnees"][0]

        # atelier accepter --json (push en panne -> push_en_attente) puis atelier reessayer --json
        bare_off = tmp_path / "remote_off.git"
        monkeypatch.setattr(
            "atelier.verification._importer_client_enclume",
            lambda: (
                __import__("atelier.verification", fromlist=["SourceEnclume"]).SourceEnclume,
                _retest_ok_capture([], hook=lambda _k: env["bare"].rename(bare_off)),
            ),
        )
        assert main(["--config", str(cfg_path), "accepter", cid, "--json"]) == 0
        res_acc = json.loads(capsys.readouterr().out)
        assert res_acc["ok"] is True
        assert res_acc["donnees"]["etat"] == "push_en_attente"

        bare_off.rename(env["bare"])
        assert main(["--config", str(cfg_path), "reessayer", cid, "--json"]) == 0
        res_re = json.loads(capsys.readouterr().out)
        assert res_re["ok"] is True
        assert res_re["donnees"]["etat"] == "acceptee"
        assert res_re["donnees"]["merge_sha"] == res_acc["donnees"]["merge_sha_en_attente"]

    def test_cli_classer_rapport_pret_et_refus(
        self, env_atelier: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        from atelier.etats import Etat, Nature
        from atelier.stockage import acquerir_bail, creer_commande, liberer_bail, transitionner

        cfg = env_atelier["config"]
        creer_commande(
            cfg.dossier_commandes,
            commande_id="ana-cli-1",
            depot="trone",
            titre="Analyse CLI",
            demande_markdown="Analyser.",
            voie="normale",
            etat_initial=Etat.ANALYSE_EN_COURS,
            nature=Nature.ANALYSE,
            conversation_id="conv-cli-1",
        )
        bail = acquerir_bail(
            cfg.dossier_commandes / "ana-cli-1", "ana-cli-1", Etat.ANALYSE_EN_COURS, duree_s=120
        )

        # Refus en analyse_en_cours
        assert main(["classer", "ana-cli-1", "--json"]) == 1
        err = json.loads(capsys.readouterr().out)
        assert err["ok"] is False
        assert err["erreur"]["code"] == "TRANSITION_INTERDITE"
        liberer_bail(cfg.dossier_commandes / "ana-cli-1", bail["jeton"])

        # Passage à rapport_pret puis classer en JSON et en sortie lisible (idempotent)
        transitionner(
            cfg.dossier_commandes, "ana-cli-1", Etat.RAPPORT_EN_COURS, revision_attendue=1, action="cons"
        )
        transitionner(
            cfg.dossier_commandes, "ana-cli-1", Etat.RAPPORT_PRET, revision_attendue=2, action="rap"
        )

        assert main(["classer", "ana-cli-1", "--json"]) == 0
        res = json.loads(capsys.readouterr().out)
        assert res["version_api"] == 1
        assert res["ok"] is True
        assert res["donnees"]["classee"] is True
        assert res["donnees"]["etat"] == "rapport_pret"

        # Sortie lisible en français (idempotente)
        assert main(["classer", "ana-cli-1"]) == 0
        out = capsys.readouterr().out
        assert "ana-cli-1" in out
        assert "rapport_pret" in out
        assert "oui" in out.lower()
