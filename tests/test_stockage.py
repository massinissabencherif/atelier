"""Tests TDD pour stockage.py (atomique, CAS, verrous, journal, baux, idempotence)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from atelier.erreurs import CommandeIntrouvable, RevisionPerimee, TransitionInterdite
from atelier.etats import Etat
from atelier.stockage import (
    SCHEMA_COMMANDE_VERSION,
    acquerir_bail,
    ajouter_journal,
    bail_est_expire,
    cle_idempotence_action,
    creer_commande,
    ecrire_atomique,
    heure_depart_processus,
    liberer_bail,
    lire_bail,
    lire_commande,
    lire_journal,
    lister_commandes,
    recuperer_interrompues,
    renouveler_bail,
    transitionner,
    verrou_commande,
    verrou_depot,
)

PARIS = ZoneInfo("Europe/Paris")


class TestEcritureAtomiqueEtJournal:
    def test_ecrire_atomique_remplace_sans_laisser_de_temporaire(self, tmp_path: Path) -> None:
        cible = tmp_path / "sous" / "fichier.json"
        ecrire_atomique(cible, '{"v": 1}\n')
        assert cible.read_text(encoding="utf-8") == '{"v": 1}\n'
        ecrire_atomique(cible, '{"v": 2}\n')
        assert cible.read_text(encoding="utf-8") == '{"v": 2}\n'
        fichiers = [p.name for p in cible.parent.iterdir()]
        assert fichiers == ["fichier.json"]

    def test_journal_ajout_seul(self, tmp_path: Path) -> None:
        ajouter_journal(tmp_path, {"type": "creation", "revision": 1})
        ajouter_journal(tmp_path, {"type": "transition", "revision": 2})
        lignes = lire_journal(tmp_path)
        assert len(lignes) == 2
        assert lignes[0]["type"] == "creation"
        assert lignes[1]["revision"] == 2
        assert "ts" in lignes[0]

    def test_verrous_commande_et_depot(self, tmp_path: Path) -> None:
        with verrou_commande(tmp_path):
            assert (tmp_path / ".verrou").exists()
        with verrou_depot(tmp_path, "trone"):
            assert (tmp_path / ".verrous-depots" / "trone.verrou").exists()


class TestCommandeCasEtIdempotence:
    def test_creation_et_lecture_commande(self, tmp_path: Path) -> None:
        cmd = creer_commande(
            tmp_path,
            commande_id="cmd-001",
            depot="trone",
            titre="Améliorer la carte",
            demande_markdown="Ajouter le statut des tests.",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
            base_sha="abc1234",
        )
        assert cmd["schema_version"] == SCHEMA_COMMANDE_VERSION
        assert cmd["id"] == "cmd-001"
        assert cmd["revision"] == 1
        assert cmd["etat"] == "spec_en_cours"
        assert cmd["base_sha"] == "abc1234"
        assert (tmp_path / "cmd-001" / "demande.md").read_text(encoding="utf-8") == "Ajouter le statut des tests."

        relue = lire_commande(tmp_path, "cmd-001")
        assert relue == cmd
        assert len(lister_commandes(tmp_path)) == 1
        assert len(lire_journal(tmp_path / "cmd-001")) == 1

    def test_commande_introuvable(self, tmp_path: Path) -> None:
        with pytest.raises(CommandeIntrouvable) as exc:
            lire_commande(tmp_path, "inexistante")
        assert exc.value.code == "COMMANDE_INTROUVABLE"

    def test_transition_cas_revision_perimee_refusee(self, tmp_path: Path) -> None:
        creer_commande(
            tmp_path,
            commande_id="cmd-002",
            depot="trone",
            titre="Test CAS",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        cmd2, deja = transitionner(
            tmp_path,
            "cmd-002",
            Etat.SPEC_PROPOSEE,
            revision_attendue=1,
            action="spec_rendue",
        )
        assert deja is False
        assert cmd2["revision"] == 2
        assert cmd2["etat"] == "spec_proposee"

        # Une autre action avec l'ancienne révision 1 doit être refusée
        with pytest.raises(RevisionPerimee) as exc:
            transitionner(
                tmp_path,
                "cmd-002",
                Etat.ECHEC,
                revision_attendue=1,
                action="architecte_echec",
            )
        assert exc.value.code == "REVISION_PERIMEE"
        assert exc.value.details["revision_attendue"] == 1
        assert exc.value.details["revision_actuelle"] == 2

    def test_double_action_meme_cle_idempotence_une_seule_execution(self, tmp_path: Path) -> None:
        creer_commande(
            tmp_path,
            commande_id="cmd-003",
            depot="trone",
            titre="Test Idempotence",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        transitionner(tmp_path, "cmd-003", Etat.SPEC_PROPOSEE, revision_attendue=1, action="spec_rendue")

        cle = cle_idempotence_action("cmd-003", 2, "valider_spec")
        assert cle == "cmd-003:2:valider_spec"

        cmd_1, deja_1 = transitionner(
            tmp_path,
            "cmd-003",
            Etat.EN_ATTENTE,
            revision_attendue=2,
            action="valider_spec",
            cle_idempotence=cle,
        )
        assert deja_1 is False
        assert cmd_1["revision"] == 3
        assert cmd_1["etat"] == "en_attente"
        nb_journal_apres_1 = len(lire_journal(tmp_path / "cmd-003"))

        # Second appel avec la même clé d'idempotence (double clic) -> aucune réexécution
        cmd_2, deja_2 = transitionner(
            tmp_path,
            "cmd-003",
            Etat.EN_ATTENTE,
            revision_attendue=2,
            action="valider_spec",
            cle_idempotence=cle,
        )
        assert deja_2 is True
        assert cmd_2["revision"] == 3
        assert cmd_2["etat"] == "en_attente"
        assert len(lire_journal(tmp_path / "cmd-003")) == nb_journal_apres_1

    def test_transition_interdite_refusee_sans_modifier_revision(self, tmp_path: Path) -> None:
        creer_commande(
            tmp_path,
            commande_id="cmd-004",
            depot="trone",
            titre="Transition illégale",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        with pytest.raises(TransitionInterdite):
            transitionner(tmp_path, "cmd-004", Etat.ACCEPTEE, revision_attendue=1, action="forcer")
        assert lire_commande(tmp_path, "cmd-004")["revision"] == 1
        assert lire_commande(tmp_path, "cmd-004")["etat"] == "spec_en_cours"


class TestBailEtRecuperation:
    def test_bail_acquisition_renouvellement_liberation_et_jeton(self, tmp_path: Path) -> None:
        dossier = tmp_path / "cmd-bail"
        dossier.mkdir()
        bail = acquerir_bail(dossier, "cmd-bail", Etat.SPEC_EN_COURS, duree_s=60)
        assert bail["pid"] == os.getpid()
        assert bail["heure_depart_processus"] == heure_depart_processus(os.getpid())
        assert len(bail["jeton"]) >= 16
        assert lire_bail(dossier) == bail
        assert bail_est_expire(bail) is False

        # Renouvellement avec mauvais jeton -> refusé (False)
        assert renouveler_bail(dossier, "mauvais-jeton", duree_s=120) is False
        assert renouveler_bail(dossier, bail["jeton"], duree_s=120) is True

        # Libération avec mauvais jeton -> ne supprime pas le bail
        assert liberer_bail(dossier, "mauvais-jeton") is False
        assert lire_bail(dossier) is not None

        assert liberer_bail(dossier, bail["jeton"]) is True
        assert lire_bail(dossier) is None

    def test_bail_expire_par_ttl_ou_pid_mort_ou_pid_recycle(self, tmp_path: Path) -> None:
        maintenant = datetime.now(PARIS)
        dossier = tmp_path / "cmd-exp"
        dossier.mkdir()

        # 1. TTL expiré
        bail = acquerir_bail(dossier, "cmd-exp", Etat.SPEC_EN_COURS, duree_s=10, maintenant=maintenant)
        assert bail_est_expire(bail, maintenant=maintenant + timedelta(seconds=15)) is True

        # 2. PID mort (sous-processus terminé)
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        bail_mort = dict(bail, pid=proc.pid, expire_le=(maintenant + timedelta(hours=1)).isoformat())
        assert bail_est_expire(bail_mort, maintenant=maintenant) is True

        # 3. PID vivant mais heure de départ différente (PID recyclé)
        bail_recycle = dict(
            bail,
            pid=os.getpid(),
            heure_depart_processus="1999-01-01T00:00:00+00:00",
            expire_le=(maintenant + timedelta(hours=1)).isoformat(),
        )
        assert bail_est_expire(bail_recycle, maintenant=maintenant) is True

    def test_recuperer_interrompues_passe_etat_a_interrompue(self, tmp_path: Path) -> None:
        creer_commande(
            tmp_path,
            commande_id="cmd-int",
            depot="trone",
            titre="Coupure Mac",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        passe = datetime.now(PARIS) - timedelta(minutes=10)
        acquerir_bail(tmp_path / "cmd-int", "cmd-int", Etat.SPEC_EN_COURS, duree_s=30, maintenant=passe)

        recuperees = recuperer_interrompues(tmp_path)
        assert len(recuperees) == 1
        assert recuperees[0]["id"] == "cmd-int"
        assert recuperees[0]["etat"] == "interrompue"
        assert recuperees[0]["etape_interrompue"] == "spec_en_cours"
        assert lire_bail(tmp_path / "cmd-int") is None

        # Appel suivant : déjà interrompue, plus rien à récupérer
        assert recuperer_interrompues(tmp_path) == []

    def test_recuperer_interrompues_ignore_bail_valide(self, tmp_path: Path) -> None:
        creer_commande(
            tmp_path,
            commande_id="cmd-ok",
            depot="trone",
            titre="En cours actif",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        acquerir_bail(tmp_path / "cmd-ok", "cmd-ok", Etat.SPEC_EN_COURS, duree_s=120)

        recuperees = recuperer_interrompues(tmp_path)
        assert recuperees == []
        assert lire_commande(tmp_path, "cmd-ok")["etat"] == "spec_en_cours"
