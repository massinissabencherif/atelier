"""Tests TDD pour registre.py (intégration avec archives.registre.Registre)."""

from __future__ import annotations

from pathlib import Path

import pytest
from archives.registre import TYPES_ENTREE, Registre

from atelier import registre as mod_registre
from atelier.etats import Etat
from atelier.registre import (
    TYPE_COMMANDE_SUPPORTE,
    calculer_empreintes_documents,
    inscrire_transition,
)
from atelier.stockage import creer_commande, ecrire_atomique


class TestRegistreArchives:
    def test_inscrire_transition_cree_entree_valide_et_chaine_integre(self, tmp_path: Path) -> None:
        dossier_commandes = tmp_path / "commandes"
        cmd = creer_commande(
            dossier_commandes,
            commande_id="cmd-reg-1",
            depot="trone",
            titre="Carte commandes",
            demande_markdown="Ajouter la zone Commandes.",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
            base_sha="deadbeef1234",
        )
        dossier_cmd = dossier_commandes / "cmd-reg-1"
        ecrire_atomique(dossier_cmd / "spec.md", "# Spec\n")

        chemin_reg = tmp_path / "archives" / "registre" / "registre.jsonl"
        entree = inscrire_transition(
            chemin_reg,
            dossier_cmd,
            cmd,
            etat_precedent=None,
            etat_nouveau="spec_en_cours",
            action="commander",
        )
        assert entree is not None
        assert entree["id"] == "forge:atelier:cmd-reg-1:r1:spec_en_cours"
        assert entree["origine"] == "atelier"
        if "commande" in TYPES_ENTREE:
            assert TYPE_COMMANDE_SUPPORTE is True
            assert entree["type"] == "commande"
        else:
            assert TYPE_COMMANDE_SUPPORTE is False
            assert entree["type"] == "decision"
            assert entree["donnees"]["type_reel"] == "commande"

        assert entree["donnees"]["commande_id"] == "cmd-reg-1"
        assert entree["donnees"]["base_sha"] == "deadbeef1234"
        assert "demande.md" in entree["empreintes"]
        assert "spec.md" in entree["empreintes"]
        assert "commande.json" in entree["empreintes"]
        assert entree["empreintes"]["spec.md"].startswith("sha256:")

        reg = Registre(chemin_reg)
        assert reg.verifier() == []
        assert len(reg.entrees()) == 1

    def test_idempotence_inscription_registre(self, tmp_path: Path) -> None:
        dossier_commandes = tmp_path / "commandes"
        cmd = creer_commande(
            dossier_commandes,
            commande_id="cmd-reg-2",
            depot="trone",
            titre="Idempotence registre",
            demande_markdown="Demande.",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        chemin_reg = tmp_path / "archives" / "registre" / "registre.jsonl"
        e1 = inscrire_transition(
            chemin_reg,
            dossier_commandes / "cmd-reg-2",
            cmd,
            etat_precedent=None,
            etat_nouveau="spec_en_cours",
            action="commander",
        )
        e2 = inscrire_transition(
            chemin_reg,
            dossier_commandes / "cmd-reg-2",
            cmd,
            etat_precedent=None,
            etat_nouveau="spec_en_cours",
            action="commander",
        )
        assert e1 is not None
        assert e2 is None
        assert len(Registre(chemin_reg).entrees()) == 1

    def test_bascule_type_commande_si_supporte_par_archives(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Vérifie que si archives accepte le type 'commande', registre.py l'utilise directement."""
        appels: list[dict] = []

        class FauxRegistre:
            def __init__(self, chemin: Path) -> None:
                self.chemin = chemin

            def ajouter_si_absent(self, **kwargs):
                appels.append(kwargs)
                return {"id": kwargs["id"], "type": kwargs["type"], "donnees": kwargs["donnees"]}

        monkeypatch.setattr(mod_registre, "Registre", FauxRegistre)
        monkeypatch.setattr(mod_registre, "TYPES_ENTREE", (*TYPES_ENTREE, "commande"))

        dossier_commandes = tmp_path / "commandes"
        cmd = creer_commande(
            dossier_commandes,
            commande_id="cmd-reg-3",
            depot="trone",
            titre="Type natif",
            demande_markdown="Demande.",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        entree = inscrire_transition(
            tmp_path / "reg.jsonl",
            dossier_commandes / "cmd-reg-3",
            cmd,
            etat_precedent=None,
            etat_nouveau="spec_en_cours",
            action="commander",
        )
        assert entree is not None
        assert entree["type"] == "commande"
        assert "type_reel" not in entree["donnees"]
        assert len(appels) == 1

    def test_calculer_empreintes_inclut_passes(self, tmp_path: Path) -> None:
        ecrire_atomique(tmp_path / "demande.md", "hello")
        ecrire_atomique(tmp_path / "passes" / "1" / "livraison.json", "{}")
        emp = calculer_empreintes_documents(tmp_path)
        assert "demande.md" in emp
        assert "passes/1/livraison.json" in emp
