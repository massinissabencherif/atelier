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

from atelier.erreurs import (
    BailPerdu,
    CommandeCorrompue,
    CommandeIntrouvable,
    DemandeInvalide,
    ErreurStockage,
    RevisionPerimee,
    TransitionInterdite,
)
from atelier.etats import Etat, Nature
from atelier.stockage import (
    BAIL_STATUT_ACTIF,
    BAIL_STATUT_DEMARRAGE,
    SCHEMA_COMMANDE_VERSION,
    acquerir_bail,
    ajouter_journal,
    bail_est_expire,
    cle_idempotence_action,
    creer_commande,
    ecrire_atomique,
    ecrire_json_atomique,
    heure_depart_processus,
    liberer_bail,
    lire_bail,
    lire_commande,
    lire_journal,
    lister_commandes,
    lister_outbox,
    reconcilier_outbox_commande,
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

    def test_commande_sans_nature_lue_comme_modification(self, tmp_path: Path) -> None:
        """Une commande existante sur disque sans champ `nature` est lue comme `modification`."""
        dossier = tmp_path / "cmd-leg"
        dossier.mkdir()
        ecrire_json_atomique(
            dossier / "commande.json",
            {
                "schema_version": SCHEMA_COMMANDE_VERSION,
                "id": "cmd-leg",
                "depot": "trone",
                "titre": "Ancienne commande",
                "voie": "normale",
                "etat": "spec_en_cours",
                "revision": 1,
                "cree_le": "2026-12-20T10:00:00+01:00",
                "modifie_le": "2026-12-20T10:00:00+01:00",
                "cles_idempotence": {},
                "historique_etats": [],
            },
        )
        cmd = lire_commande(tmp_path, "cmd-leg")
        assert cmd["nature"] == "modification"
        liste = lister_commandes(tmp_path)
        assert len(liste) == 1
        assert liste[0]["nature"] == "modification"

        # Une commande legacy (modification) ne peut pas transiter vers un état d'orchestration
        cmd_echec, _ = transitionner(
            tmp_path, "cmd-leg", Etat.ECHEC, revision_attendue=1, action="echec"
        )
        with pytest.raises(TransitionInterdite):
            transitionner(
                tmp_path,
                "cmd-leg",
                Etat.ANALYSE_EN_COURS,
                revision_attendue=cmd_echec["revision"],
                action="forcer",
            )

    def test_transition_stockage_entre_natures_refusee(self, tmp_path: Path) -> None:
        """transitionner() refuse de faire basculer une commande vers un état d'une autre nature."""
        creer_commande(
            tmp_path,
            commande_id="cmd-ana-1",
            depot="trone",
            titre="Analyse",
            demande_markdown="Analyser.",
            voie="normale",
            etat_initial=Etat.ANALYSE_EN_COURS,
            nature=Nature.ANALYSE,
            conversation_id="conv-20261221-abc123",
        )
        cmd_e, _ = transitionner(
            tmp_path, "cmd-ana-1", Etat.ECHEC, revision_attendue=1, action="echec"
        )
        assert cmd_e["nature"] == "analyse"
        assert cmd_e["conversation_id"] == "conv-20261221-abc123"

        with pytest.raises(TransitionInterdite):
            transitionner(
                tmp_path,
                "cmd-ana-1",
                Etat.EN_ATTENTE,
                revision_attendue=2,
                action="reessayer_mauvaise_nature",
            )
        with pytest.raises(TransitionInterdite):
            transitionner(
                tmp_path,
                "cmd-ana-1",
                Etat.ETUDE_PLAN_EN_COURS,
                revision_attendue=2,
                action="reessayer_etude",
            )

        # Création avec état initial incompatible avec la nature -> refusée
        with pytest.raises(TransitionInterdite):
            creer_commande(
                tmp_path,
                commande_id="cmd-ko-nat",
                depot="trone",
                titre="Incohérent",
                demande_markdown="Demande.",
                voie="normale",
                etat_initial=Etat.SPEC_EN_COURS,
                nature=Nature.ETUDE,
            )

    @pytest.mark.parametrize(
        "conv_invalide",
        ["", ".", "..", "../secret", ".hidden", "a/b", "a\\b", "conv 1", "conv\n1", "a" * 129],
    )
    def test_conversation_id_invalide_refuse(self, tmp_path: Path, conv_invalide: str) -> None:
        with pytest.raises(DemandeInvalide) as exc:
            creer_commande(
                tmp_path,
                commande_id="cmd-conv-ko",
                depot="trone",
                titre="Conv invalide",
                demande_markdown="Demande.",
                voie="normale",
                etat_initial=Etat.ANALYSE_EN_COURS,
                nature=Nature.ANALYSE,
                conversation_id=conv_invalide,
            )
        assert exc.value.code == "DEMANDE_INVALIDE"

    def test_nature_editee_sur_disque_refusee_avant_reessai(
        self, env_atelier: dict[str, object]
    ) -> None:
        """Une modification en `echec` éditée en `analyse` sur disque est refusée avant réessai/reprise/bail/transition."""
        from atelier import interface, noyau

        cfg = env_atelier["config"]
        cmd = noyau.commander(
            "trone",
            "Modification cible",
            texte="Ne doit jamais basculer en analyse.",
            config=cfg,
            lancer_travailleur=False,
        )
        cid = cmd["id"]
        dossier = cfg.dossier_commandes / cid
        transitionner(
            cfg.dossier_commandes,
            cid,
            Etat.ECHEC,
            revision_attendue=1,
            action="etape_echec",
            mises_a_jour={"etape_echec": Etat.SPEC_EN_COURS.value, "motif_echec": "erreur test"},
        )

        # Falsifier `nature` directement dans commande.json sur disque
        chemin_cmd = dossier / "commande.json"
        brut = json.loads(chemin_cmd.read_text(encoding="utf-8"))
        brut["nature"] = Nature.ANALYSE.value
        ecrire_json_atomique(chemin_cmd, brut)

        # 1. Refusé avant tout réessai (ne bascule pas vers analyse_en_cours)
        with pytest.raises(CommandeCorrompue) as exc_re:
            noyau.reessayer(cid, config=cfg, lancer_travailleur=False)
        assert exc_re.value.code == "COMMANDE_CORROMPUE"
        assert isinstance(exc_re.value, ErreurStockage)

        # 2. Refusé avant toute transition directe
        with pytest.raises(CommandeCorrompue) as exc_tr:
            transitionner(
                cfg.dossier_commandes,
                cid,
                Etat.ANALYSE_EN_COURS,
                revision_attendue=2,
                action="forcer",
            )
        assert exc_tr.value.code == "COMMANDE_CORROMPUE"

        # 3. Refusé par l'interface (ne divulgue pas la nature falsifiée)
        rep = interface.commande(cfg, cid)
        assert rep["ok"] is False
        assert rep["erreur"]["code"] == "COMMANDE_CORROMPUE"

        # 4. Même si identite.json est supprimé, l'événement creation du journal empêche la bascule
        (dossier / "identite.json").unlink()
        with pytest.raises(CommandeCorrompue):
            noyau.reessayer(cid, config=cfg, lancer_travailleur=False)

        # 5. Vérifier que la commande n'a subi aucune transition sur disque
        apres = json.loads(chemin_cmd.read_text(encoding="utf-8"))
        assert apres["etat"] == Etat.ECHEC.value
        assert apres["revision"] == 2

    def test_nature_editee_refusee_avant_reprise_recuperation_bail_et_historique(
        self, env_atelier: dict[str, object]
    ) -> None:
        """Refuse aussi la falsification avant reprise, récupération de bail et sur commande historique."""
        from atelier import noyau

        cfg = env_atelier["config"]
        # Cas A : commande active avec bail expiré + nature modifiée sur disque -> refusé avant récupération de bail
        creer_commande(
            cfg.dossier_commandes,
            commande_id="cmd-bail-tamper",
            depot="trone",
            titre="Bail expiré falsifié",
            demande_markdown="Demande.",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
            nature=Nature.MODIFICATION,
        )
        dossier_bail = cfg.dossier_commandes / "cmd-bail-tamper"
        passe = datetime.now(PARIS) - timedelta(minutes=10)
        acquerir_bail(dossier_bail, "cmd-bail-tamper", Etat.SPEC_EN_COURS, duree_s=30, maintenant=passe)
        brut = json.loads((dossier_bail / "commande.json").read_text(encoding="utf-8"))
        brut["nature"] = Nature.ETUDE.value
        ecrire_json_atomique(dossier_bail / "commande.json", brut)

        with pytest.raises(CommandeCorrompue) as exc_rec:
            recuperer_interrompues(cfg.dossier_commandes)
        assert exc_rec.value.code == "COMMANDE_CORROMPUE"
        # Le bail et l'état sur disque n'ont pas été altérés
        assert lire_bail(dossier_bail) is not None
        assert json.loads((dossier_bail / "commande.json").read_text(encoding="utf-8"))["etat"] == "spec_en_cours"

        # Restaurer pour tester le cas B (reprendre)
        brut["nature"] = Nature.MODIFICATION.value
        ecrire_json_atomique(dossier_bail / "commande.json", brut)
        rec = recuperer_interrompues(cfg.dossier_commandes)
        assert len(rec) == 1 and rec[0]["etat"] == "interrompue"

        brut_int = json.loads((dossier_bail / "commande.json").read_text(encoding="utf-8"))
        brut_int["nature"] = Nature.ANALYSE.value
        ecrire_json_atomique(dossier_bail / "commande.json", brut_int)
        with pytest.raises(CommandeCorrompue) as exc_rep:
            noyau.reprendre("cmd-bail-tamper", config=cfg, lancer_travailleur=False)
        assert exc_rep.value.code == "COMMANDE_CORROMPUE"

        # Cas C : commande historique (sans identite.json ni journal) -> `modification` imposée
        dossier_leg = cfg.dossier_commandes / "cmd-historique-tamper"
        dossier_leg.mkdir()
        ecrire_json_atomique(
            dossier_leg / "commande.json",
            {
                "schema_version": SCHEMA_COMMANDE_VERSION,
                "id": "cmd-historique-tamper",
                "depot": "trone",
                "titre": "Historique",
                "nature": "analyse",
                "voie": "normale",
                "etat": "echec",
                "revision": 2,
                "cree_le": "2026-12-20T10:00:00+01:00",
                "modifie_le": "2026-12-20T10:00:00+01:00",
                "cles_idempotence": {},
                "historique_etats": [],
            },
        )
        with pytest.raises(CommandeCorrompue) as exc_leg:
            lire_commande(cfg.dossier_commandes, "cmd-historique-tamper")
        assert exc_leg.value.code == "COMMANDE_CORROMPUE"

    def test_conversation_id_edite_sur_disque_refuse(
        self, env_atelier: dict[str, object]
    ) -> None:
        """Ajout, retrait, remplacement ou traversée de `conversation_id` sur disque sont refusés."""
        from atelier import interface

        cfg = env_atelier["config"]
        # 1. Commande créée avec conversation_id défini
        creer_commande(
            cfg.dossier_commandes,
            commande_id="cmd-conv-1",
            depot="trone",
            titre="Avec conversation",
            demande_markdown="Demande.",
            voie="normale",
            etat_initial=Etat.ANALYSE_EN_COURS,
            nature=Nature.ANALYSE,
            conversation_id="conv-origine-1",
        )
        dossier_1 = cfg.dossier_commandes / "cmd-conv-1"
        chemin_1 = dossier_1 / "commande.json"
        original_1 = json.loads(chemin_1.read_text(encoding="utf-8"))

        # 1a. Remplacement par une autre valeur syntaxiquement valide
        mod_rempl = dict(original_1, conversation_id="conv-autre-2")
        ecrire_json_atomique(chemin_1, mod_rempl)
        with pytest.raises(CommandeCorrompue) as exc_r:
            lire_commande(cfg.dossier_commandes, "cmd-conv-1")
        assert exc_r.value.code == "COMMANDE_CORROMPUE"
        with pytest.raises(CommandeCorrompue) as exc_tr:
            transitionner(
                cfg.dossier_commandes,
                "cmd-conv-1",
                Etat.ECHEC,
                revision_attendue=1,
                action="echec",
            )
        assert exc_tr.value.code == "COMMANDE_CORROMPUE"

        # 1b. Remplacement par un chemin dangereux (`../../autre`)
        mod_trav = dict(original_1, conversation_id="../../autre")
        ecrire_json_atomique(chemin_1, mod_trav)
        with pytest.raises(CommandeCorrompue) as exc_t:
            lire_commande(cfg.dossier_commandes, "cmd-conv-1")
        assert exc_t.value.code == "COMMANDE_CORROMPUE"
        rep_api = interface.commande(cfg, "cmd-conv-1")
        assert rep_api["ok"] is False
        assert rep_api["erreur"]["code"] == "COMMANDE_CORROMPUE"

        # 1c. Retrait (None ou suppression de la clé)
        ecrire_json_atomique(chemin_1, dict(original_1, conversation_id=None))
        with pytest.raises(CommandeCorrompue) as exc_n:
            lire_commande(cfg.dossier_commandes, "cmd-conv-1")
        assert exc_n.value.code == "COMMANDE_CORROMPUE"

        sans_cle = dict(original_1)
        sans_cle.pop("conversation_id", None)
        ecrire_json_atomique(chemin_1, sans_cle)
        with pytest.raises(CommandeCorrompue) as exc_s:
            lire_commande(cfg.dossier_commandes, "cmd-conv-1")
        assert exc_s.value.code == "COMMANDE_CORROMPUE"

        # 1d. Falsification simultanée de identite.json et commande.json détectée via journal.jsonl
        identite_orig = json.loads((dossier_1 / "identite.json").read_text(encoding="utf-8"))
        ecrire_json_atomique(dossier_1 / "identite.json", dict(identite_orig, conversation_id="conv-forgee"))
        ecrire_json_atomique(chemin_1, dict(original_1, conversation_id="conv-forgee"))
        with pytest.raises(CommandeCorrompue):
            lire_commande(cfg.dossier_commandes, "cmd-conv-1")

        # Restaurer la commande 1 pour vérifier que la lecture redevient valide
        ecrire_json_atomique(dossier_1 / "identite.json", identite_orig)
        ecrire_json_atomique(chemin_1, original_1)
        assert lire_commande(cfg.dossier_commandes, "cmd-conv-1")["conversation_id"] == "conv-origine-1"

        # 2. Commande créée SANS conversation_id -> ajout sur disque refusé
        creer_commande(
            cfg.dossier_commandes,
            commande_id="cmd-conv-2",
            depot="trone",
            titre="Sans conversation",
            demande_markdown="Demande.",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
            nature=Nature.MODIFICATION,
            conversation_id=None,
        )
        chemin_2 = cfg.dossier_commandes / "cmd-conv-2" / "commande.json"
        original_2 = json.loads(chemin_2.read_text(encoding="utf-8"))
        ecrire_json_atomique(chemin_2, dict(original_2, conversation_id="conv-ajoutee"))
        with pytest.raises(CommandeCorrompue) as exc_a:
            lire_commande(cfg.dossier_commandes, "cmd-conv-2")
        assert exc_a.value.code == "COMMANDE_CORROMPUE"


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

    def test_bail_demarrage_valide_pendant_grace_puis_expire_ensuite(self, tmp_path: Path) -> None:
        creer_commande(
            tmp_path,
            commande_id="cmd-dem",
            depot="trone",
            titre="Démarrage",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
            bail_demarrage_jeton="jeton-demarrage-1",
            delai_grace_s=30,
        )
        dossier = tmp_path / "cmd-dem"
        bail = lire_bail(dossier)
        assert bail is not None
        assert bail["statut"] == BAIL_STATUT_DEMARRAGE
        assert bail["pid"] is None

        acquis = datetime.fromisoformat(bail["acquis_le"])
        # Pendant le délai de grâce : pas expiré, recuperer_interrompues ne touche à rien
        assert bail_est_expire(bail, maintenant=acquis + timedelta(seconds=15)) is False
        assert recuperer_interrompues(tmp_path, maintenant=acquis + timedelta(seconds=15)) == []
        assert lire_commande(tmp_path, "cmd-dem")["etat"] == "spec_en_cours"

        # Après le délai de grâce : expiré -> interrompue
        assert bail_est_expire(bail, maintenant=acquis + timedelta(seconds=31)) is True
        rec = recuperer_interrompues(tmp_path, maintenant=acquis + timedelta(seconds=31))
        assert len(rec) == 1
        assert rec[0]["etat"] == "interrompue"

    def test_renouveler_bail_active_demarrage_et_refuse_si_expire(self, tmp_path: Path) -> None:
        creer_commande(
            tmp_path,
            commande_id="cmd-ren",
            depot="trone",
            titre="Renouvellement",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
            bail_demarrage_jeton="jeton-ren-1",
            delai_grace_s=30,
        )
        dossier = tmp_path / "cmd-ren"
        assert renouveler_bail(dossier, "jeton-ren-1", duree_s=60, pid=os.getpid()) is True
        bail = lire_bail(dossier)
        assert bail is not None
        assert bail["statut"] == BAIL_STATUT_ACTIF
        assert bail["pid"] == os.getpid()

        # Renouvellement après expiration TTL -> False
        futur = datetime.fromisoformat(bail["expire_le"]) + timedelta(seconds=5)
        assert renouveler_bail(dossier, "jeton-ren-1", duree_s=60, pid=os.getpid(), maintenant=futur) is False

    def test_outbox_reconcilie_journal_manquant_et_purge_non_commite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atelier.stockage as mod_stockage

        creer_commande(
            tmp_path,
            commande_id="cmd-outbox",
            depot="trone",
            titre="Outbox",
            demande_markdown="Demande",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
        )
        dossier = tmp_path / "cmd-outbox"

        # Simuler un plantage juste après commande.json, avant ajouter_journal
        vrai_ajouter = mod_stockage.ajouter_journal

        def _crash_journal(*_args: object, **_kwargs: object) -> dict:
            raise RuntimeError("crash simulé avant journal")

        monkeypatch.setattr(mod_stockage, "ajouter_journal", _crash_journal)
        with pytest.raises(RuntimeError, match="crash simulé"):
            transitionner(
                tmp_path,
                "cmd-outbox",
                Etat.SPEC_PROPOSEE,
                revision_attendue=1,
                action="spec_rendue",
            )
        monkeypatch.setattr(mod_stockage, "ajouter_journal", vrai_ajouter)

        # L'état est passé à rev 2, le journal n'a que rev 1, l'outbox contient rev 1 et rev 2
        assert lire_commande(tmp_path, "cmd-outbox")["revision"] == 2
        assert [e["revision"] for e in lire_journal(dossier)] == [1]
        assert [e["revision"] for e in lister_outbox(dossier)] == [1, 2]

        # Ajouter une fausse entrée d'outbox non commitée (rev 3 > rev actuelle 2)
        ecrire_json_atomique(
            dossier / ".outbox" / "000003.json",
            {
                "schema_version": 1,
                "commande_id": "cmd-outbox",
                "revision": 3,
                "evenement_journal": {"type": "transition", "revision": 3},
                "archives": {"commande": {"id": "cmd-outbox", "revision": 3}},
            },
        )

        publies: list[int] = []
        n = reconcilier_outbox_commande(
            dossier, publier_archives=lambda entree: publies.append(int(entree["revision"]))
        )
        assert n == 2
        assert publies == [1, 2]
        assert [e["revision"] for e in lire_journal(dossier)] == [1, 2]
        assert lister_outbox(dossier) == []

        # Second appel : strictement idempotent
        assert reconcilier_outbox_commande(dossier, publier_archives=lambda e: publies.append(99)) == 0
        assert publies == [1, 2]
