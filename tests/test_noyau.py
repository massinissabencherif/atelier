"""Tests TDD pour noyau.py (flux complet détaché, voie rapide, baux, idempotence, stubs)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from archives.registre import Registre

from atelier.erreurs import (
    DemandeInvalide,
    NonImplemente,
    RevisionPerimee,
    TransitionInterdite,
)
from atelier.etats import Etat
from atelier.noyau import (
    abandonner,
    accepter,
    attendre_etape,
    commander,
    corriger_spec,
    etat,
    lancer_fabrication,
    reessayer,
    renvoyer,
    reprendre,
    valider_spec,
    verifier_commande,
)
from atelier.stockage import (
    acquerir_bail,
    cle_idempotence_action,
    lire_bail,
    lire_journal,
)
from tests.conftest import plan_valide_exemple, spec_valide_exemple

PARIS = ZoneInfo("Europe/Paris")


class TestNoyauVoieNormale:
    def test_commander_detache_spec_puis_valider_et_archives(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        cmd = commander("trone", "Ajouter onglet Commandes", texte="Créer une zone Commandes.", config=cfg)
        assert cmd["etat"] == "spec_en_cours"
        assert cmd["voie"] == "normale"
        assert cmd["revision"] == 1

        # Attendre la fin du processus détaché
        cmd_spec = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert cmd_spec["etat"] == "spec_proposee"
        assert cmd_spec["revision"] == 2
        dossier = cfg.dossier_commandes / cmd["id"]
        assert (dossier / "spec.md").is_file()
        assert lire_bail(dossier) is None

        # Valider la spec -> en_attente
        cmd_val = valider_spec(cmd["id"], config=cfg)
        assert cmd_val["etat"] == "en_attente"
        assert cmd_val["revision"] == 3

        # Registre des Archives : 3 entrées chaînées valides (creation, spec_proposee, en_attente)
        reg = Registre(cfg.chemin_registre_archives)
        assert reg.verifier() == []
        entrees = reg.entrees()
        assert len(entrees) == 3
        assert [e["donnees"]["etat_nouveau"] for e in entrees] == [
            "spec_en_cours",
            "spec_proposee",
            "en_attente",
        ]

    def test_commander_depuis_idee(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        env_atelier["idees_path"].write_text(
            json.dumps({"id": "idee-42", "titre": "Télécommande", "texte": "Une télécommande simple."}) + "\n",
            encoding="utf-8",
        )
        cmd = commander("trone", "Télécommande v1", idee="idee-42", config=cfg, lancer_travailleur=False)
        assert cmd["idee_id"] == "idee-42"
        demande = (cfg.dossier_commandes / cmd["id"] / "demande.md").read_text(encoding="utf-8")
        assert "télécommande simple" in demande

    def test_commander_texte_et_idee_exclusifs(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        with pytest.raises(DemandeInvalide):
            commander("trone", "Sans source", config=cfg)
        with pytest.raises(DemandeInvalide):
            commander("trone", "Deux sources", texte="a", idee="b", config=cfg)

    def test_corriger_spec_relance_architecte_avec_remarque(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        cmd = commander("trone", "Refonte", texte="Refondre l'écran.", config=cfg)
        cmd_spec = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert cmd_spec["etat"] == "spec_proposee"

        env_atelier["definir_comportement"](
            {"spec": {"json": spec_valide_exemple(titre="Refonte v2")}}
        )
        cmd_corr = corriger_spec(cmd["id"], "Ajouter les raccourcis clavier.", config=cfg)
        assert cmd_corr["etat"] == "spec_en_cours"
        assert cmd_corr["remarques"] == ["Ajouter les raccourcis clavier."]

        cmd_spec2 = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert cmd_spec2["etat"] == "spec_proposee"
        assert "Refonte v2" in (cfg.dossier_commandes / cmd["id"] / "spec.md").read_text(encoding="utf-8")

        traces = [json.loads(l) for l in env_atelier["trace_path"].read_text(encoding="utf-8").splitlines()]
        assert len(traces) == 2
        assert "raccourcis clavier" in traces[1]["stdin"]

    def test_double_action_idempotente_et_revision_perimee(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        cmd = commander("trone", "Idempotence", texte="Test double clic.", config=cfg)
        cmd_spec = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        rev = cmd_spec["revision"]
        cle = cle_idempotence_action(cmd["id"], rev, "valider_spec")

        r1 = valider_spec(cmd["id"], config=cfg, revision=rev, cle_idempotence=cle)
        nb_journal = len(lire_journal(cfg.dossier_commandes / cmd["id"]))
        nb_reg = len(Registre(cfg.chemin_registre_archives).entrees())

        r2 = valider_spec(cmd["id"], config=cfg, revision=rev, cle_idempotence=cle)
        assert r2["revision"] == r1["revision"]
        assert r2["etat"] == "en_attente"
        assert len(lire_journal(cfg.dossier_commandes / cmd["id"])) == nb_journal
        assert len(Registre(cfg.chemin_registre_archives).entrees()) == nb_reg

        # Révision périmée avec une autre action -> refusée
        with pytest.raises(RevisionPerimee):
            abandonner(cmd["id"], config=cfg, revision=rev)


class TestNoyauVoieRapideEtEchecs:
    def test_voie_rapide_petite_passe_a_en_attente(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        cmd = commander("trone", "Petit fix", texte="Corriger une faute.", rapide=True, config=cfg)
        assert cmd["etat"] == "plan_en_cours"
        assert cmd["voie"] == "rapide"

        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "en_attente"
        assert fin["voie"] == "rapide"
        assert fin["bascule_voie_normale"] is False
        assert (cfg.dossier_commandes / cmd["id"] / "plan.json").is_file()

    def test_voie_rapide_jugee_grande_retour_en_voie_normale(self, env_atelier: dict[str, Any]) -> None:
        """Critère d'acceptation : voie rapide jugée grande → retour en voie normale."""
        env_atelier["definir_comportement"](
            {
                "plan": {"json": plan_valide_exemple(taille="grande", nb_taches=2)},
                "spec": {"json": spec_valide_exemple(titre="Spec après bascule", taille="grande")},
            }
        )
        cfg = env_atelier["config"]
        cmd = commander("trone", "Refonte complète", texte="Tout refaire.", rapide=True, config=cfg)
        assert cmd["etat"] == "plan_en_cours"

        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "spec_proposee"
        assert fin["voie"] == "normale"
        assert fin["bascule_voie_normale"] is True
        assert "grande" in str(fin["motif_bascule"])
        dossier = cfg.dossier_commandes / cmd["id"]
        assert not (dossier / "plan.json").exists()
        assert (dossier / "spec.md").is_file()

        # Vérifier la suite exacte des transitions : plan_en_cours -> spec_en_cours -> spec_proposee
        etats_historique = [h["etat"] for h in fin["historique_etats"]]
        assert etats_historique == ["plan_en_cours", "spec_en_cours", "spec_proposee"]

    def test_sortie_architecte_non_conforme_passe_en_echec_sans_fichier_ecrit(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """Critère d'acceptation : sortie architecte non conforme au schéma → echec sans fichier écrit."""
        env_atelier["definir_comportement"](
            {"spec": {"json": {"schema_version": 1, "titre": "Invalide"}}}
        )
        cfg = env_atelier["config"]
        cmd = commander("trone", "Spec cassée", texte="Test erreur.", config=cfg)
        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "echec"
        assert fin["etape_echec"] == "spec_en_cours"
        assert not (cfg.dossier_commandes / cmd["id"] / "spec.md").exists()

        # Corriger l'architecte puis réessayer -> réussit
        env_atelier["definir_comportement"]({"spec": {"json": spec_valide_exemple()}})
        relance = reessayer(cmd["id"], config=cfg)
        assert relance["etat"] == "spec_en_cours"
        fin2 = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin2["etat"] == "spec_proposee"
        assert (cfg.dossier_commandes / cmd["id"] / "spec.md").is_file()


class TestBailExpireRepriseAbandonEtStubs:
    def test_bail_expire_passe_a_interrompue_puis_reprendre(self, env_atelier: dict[str, Any]) -> None:
        """Critère d'acceptation : bail expiré → interrompue puis reprendre."""
        cfg = env_atelier["config"]
        cmd = commander("trone", "Coupure", texte="Demande interrompue.", config=cfg, lancer_travailleur=False)
        dossier = cfg.dossier_commandes / cmd["id"]
        passe = datetime.now(PARIS) - timedelta(minutes=15)
        acquerir_bail(dossier, cmd["id"], Etat.SPEC_EN_COURS, duree_s=30, maintenant=passe)

        # Lecture d'état déclenche recuperer_interrompues -> interrompue
        vue = etat(cmd["id"], config=cfg)
        assert isinstance(vue, dict)
        assert vue["etat"] == "interrompue"
        assert vue["etape_interrompue"] == "spec_en_cours"

        # Reprendre relance le travailleur détaché et aboutit à spec_proposee
        reprise = reprendre(cmd["id"], config=cfg)
        assert reprise["etat"] == "spec_en_cours"
        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "spec_proposee"

    def test_double_commander_meme_cle_idempotence(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        c1 = commander(
            "trone",
            "Unique",
            texte="Ne créer qu'une fois.",
            config=cfg,
            cle_idempotence="trone:0:commander-unique",
            lancer_travailleur=False,
        )
        c2 = commander(
            "trone",
            "Unique",
            texte="Ne créer qu'une fois.",
            config=cfg,
            cle_idempotence="trone:0:commander-unique",
            lancer_travailleur=False,
        )
        assert c1["id"] == c2["id"]
        assert len(etat(config=cfg, verifier_baux=False)) == 1

    def test_voie_rapide_jugee_normale_retour_en_voie_normale(self, env_atelier: dict[str, Any]) -> None:
        env_atelier["definir_comportement"](
            {
                "plan": {"json": plan_valide_exemple(taille="normale", nb_taches=1)},
                "spec": {"json": spec_valide_exemple(titre="Spec normale", taille="normale")},
            }
        )
        cfg = env_atelier["config"]
        cmd = commander("trone", "Tâche moyenne", texte="Plus gros que prévu.", rapide=True, config=cfg)
        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "spec_proposee"
        assert fin["voie"] == "normale"
        assert fin["bascule_voie_normale"] is True
        assert not (cfg.dossier_commandes / cmd["id"] / "plan.json").exists()

    def test_voie_rapide_plan_invalide_passe_en_echec_sans_fichier(self, env_atelier: dict[str, Any]) -> None:
        plan_ko = plan_valide_exemple(taille="petite")
        plan_ko["taches"][0]["fichiers_autorises"] = ["../hors.py"]
        env_atelier["definir_comportement"]({"plan": {"json": plan_ko}})
        cfg = env_atelier["config"]
        cmd = commander("trone", "Plan dangereux", texte="Fix.", rapide=True, config=cfg)
        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "echec"
        assert fin["etape_echec"] == "plan_en_cours"
        assert not (cfg.dossier_commandes / cmd["id"] / "plan.json").exists()

    def test_abandonner_et_transition_interdite_ensuite(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        cmd = commander("trone", "À abandonner", texte="Test.", config=cfg)
        attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        ab = abandonner(cmd["id"], motif="Plus besoin", config=cfg)
        assert ab["etat"] == "abandonnee"
        assert ab["motif_abandon"] == "Plus besoin"

        with pytest.raises(TransitionInterdite):
            valider_spec(cmd["id"], config=cfg)

    def test_points_entree_livraisons_2_et_3_levent_non_implemente(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]
        with pytest.raises(NonImplemente) as exc1:
            lancer_fabrication("cmd-x", config=cfg)
        assert exc1.value.code == "NON_IMPLEMENTE"
        with pytest.raises(NonImplemente):
            verifier_commande("cmd-x", config=cfg)
        with pytest.raises(NonImplemente):
            accepter("cmd-x", config=cfg)
        with pytest.raises(NonImplemente):
            renvoyer("cmd-x", "À revoir", config=cfg)
