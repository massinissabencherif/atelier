"""Tests TDD pour interface.py (contrat JSON version_api=1 pour le Trône, sans dépendance au Trône)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from archives.registre import Registre

from atelier import interface, noyau
from atelier.erreurs import TransitionInterdite
from atelier.etats import Etat, Nature
from atelier.noyau import attendre_etape
from atelier.stockage import acquerir_bail, creer_commande, liberer_bail, lire_journal, transitionner
from tests.test_acceptation import _preparer_env_acceptation, _retest_ok_capture


def _verifier_json_pur(reponse: dict[str, Any]) -> dict[str, Any]:
    """Vérifie que la réponse est strictement sérialisable en JSON et porte version_api=1."""
    assert reponse["version_api"] == 1
    assert isinstance(reponse["ok"], bool)
    brut = json.dumps(reponse, ensure_ascii=False)
    recharge = json.loads(brut)
    assert recharge == reponse
    return recharge


class TestInterfaceTrone:
    def test_prochaine_action_massi_exhaustive(self) -> None:
        assert interface.prochaine_action_massi(Etat.SPEC_EN_COURS.value) is None
        assert interface.prochaine_action_massi(Etat.PLAN_EN_COURS.value) is None
        assert interface.prochaine_action_massi(Etat.SPEC_PROPOSEE.value) == "valider_spec"
        assert interface.prochaine_action_massi(Etat.EN_ATTENTE.value) == "lancer_fabrication"
        assert interface.prochaine_action_massi(Etat.EN_FABRICATION.value) is None
        assert interface.prochaine_action_massi(Etat.ANNULATION_DEMANDEE.value) is None
        assert interface.prochaine_action_massi(Etat.VERIFICATION.value) is None
        assert interface.prochaine_action_massi(Etat.LIVREE.value) == "accepter"
        assert interface.prochaine_action_massi(Etat.INTEGRATION.value) is None
        assert interface.prochaine_action_massi(Etat.PUSH_EN_ATTENTE.value) == "reessayer"
        assert interface.prochaine_action_massi(Etat.CONFLIT.value) == "reessayer"
        assert interface.prochaine_action_massi(Etat.INTERROMPUE.value) == "reprendre"
        assert interface.prochaine_action_massi(Etat.ECHEC.value) == "reessayer"
        assert interface.prochaine_action_massi(Etat.ACCEPTEE.value) is None
        assert interface.prochaine_action_massi(Etat.ABANDONNEE.value) is None
        assert interface.prochaine_action_massi(Etat.ANALYSE_EN_COURS.value) is None
        assert interface.prochaine_action_massi(Etat.ETUDE_PLAN_EN_COURS.value) is None
        assert interface.prochaine_action_massi(Etat.ETUDE_PLAN_PROPOSE.value) == "valider_plan_etude"
        assert interface.prochaine_action_massi(Etat.ETUDE_FABRICATION.value) is None
        assert interface.prochaine_action_massi(Etat.ETUDE_EXECUTION.value) is None
        assert interface.prochaine_action_massi(Etat.RAPPORT_EN_COURS.value) is None
        assert interface.prochaine_action_massi(Etat.RAPPORT_PRET.value) == "lire_rapport"
        assert interface.prochaine_action_massi(Etat.RAPPORT_PRET.value, classee=True) is None

        assert interface.actions_possibles(Etat.ANALYSE_EN_COURS.value) == ["abandonner"]
        assert interface.actions_possibles(Etat.ETUDE_PLAN_EN_COURS.value) == ["abandonner"]
        assert interface.actions_possibles(Etat.ETUDE_PLAN_PROPOSE.value) == [
            "valider_plan_etude",
            "corriger_plan_etude",
            "abandonner",
        ]
        assert interface.actions_possibles(Etat.ETUDE_FABRICATION.value) == ["abandonner"]
        assert interface.actions_possibles(Etat.ETUDE_EXECUTION.value) == ["abandonner"]
        assert interface.actions_possibles(Etat.RAPPORT_EN_COURS.value) == []
        assert interface.actions_possibles(Etat.RAPPORT_PRET.value) == ["lire_rapport", "classer"]
        assert interface.actions_possibles(Etat.RAPPORT_PRET.value, classee=True) == [
            "lire_rapport"
        ]

    def test_cycle_commandes_detail_et_actions_spec(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]

        # Liste vide au départ
        rep_vide = _verifier_json_pur(interface.commandes(cfg))
        assert rep_vide["ok"] is True
        assert rep_vide["donnees"] == []

        # commander
        rep_cmd = _verifier_json_pur(
            interface.commander(
                cfg,
                "trone",
                "Interface Trône",
                texte="Afficher les commandes dans le Trône.",
            )
        )
        assert rep_cmd["ok"] is True
        cid = rep_cmd["donnees"]["id"]
        attendre_etape(cid, config=cfg, delai_s=10.0)

        # commandes(cfg) -> liste résumée complète
        rep_liste = _verifier_json_pur(interface.commandes(cfg))
        assert rep_liste["ok"] is True
        assert len(rep_liste["donnees"]) == 1
        item = rep_liste["donnees"][0]
        assert item["id"] == cid
        assert item["titre"] == "Interface Trône"
        assert item["depot"] == "trone"
        assert item["voie"] == "normale"
        assert item["etat"] == "spec_proposee"
        assert isinstance(item["depuis"], str) and item["depuis"]
        assert item["prochaine_action_massi"] == "valider_spec"
        assert "valider_spec" in item["actions_possibles"]

        # commande(cfg, id) -> détail complet (demande, spec, plan, passes, livraison, mesures)
        rep_detail = _verifier_json_pur(interface.commande(cfg, cid))
        assert rep_detail["ok"] is True
        det = rep_detail["donnees"]
        assert det["id"] == cid
        assert "Afficher les commandes" in det["demande"]
        assert isinstance(det["spec"], str) and "Spec exemple" in det["spec"]
        assert det["plan"] is None
        assert det["passes"] == []
        assert det["livraison"] is None
        assert det["mesures"]["commande_id"] == cid

        # corriger_spec
        rep_corr = _verifier_json_pur(
            interface.corriger_spec(cfg, cid, "Préciser le rendu mobile.")
        )
        assert rep_corr["ok"] is True
        assert rep_corr["donnees"]["etat"] == "spec_en_cours"
        attendre_etape(cid, config=cfg, delai_s=10.0)

        # valider_spec
        rep_val = _verifier_json_pur(interface.valider_spec(cfg, cid))
        assert rep_val["ok"] is True
        assert rep_val["donnees"]["etat"] == "en_attente"

        # Erreur structurée sur transition interdite (valider_spec alors qu'en_attente)
        rep_err = _verifier_json_pur(interface.valider_spec(cfg, cid))
        assert rep_err["ok"] is False
        assert rep_err["erreur"]["code"] == "TRANSITION_INTERDITE"
        assert isinstance(rep_err["erreur"]["message"], str)
        assert isinstance(rep_err["erreur"]["details"], dict)

        # abandonner
        rep_ab = _verifier_json_pur(interface.abandonner(cfg, cid, motif="Hors sujet"))
        assert rep_ab["ok"] is True
        assert rep_ab["donnees"]["etat"] == "abandonnee"

        # mesures_globales
        rep_mes = _verifier_json_pur(interface.mesures_globales(cfg))
        assert rep_mes["ok"] is True
        assert rep_mes["donnees"]["total"] == 1

    def test_interface_accepter_renvoyer_reessayer_et_erreurs(self, tmp_path: Any) -> None:
        # 1. Accepter via interface (acceptation complète + détail avec livraison et signature)
        env1 = _preparer_env_acceptation(tmp_path / "cas1")
        cfg1 = env1["config"]
        cid1 = env1["commande_id"]

        rep_det1 = _verifier_json_pur(interface.commande(cfg1, cid1))
        assert rep_det1["ok"] is True
        assert rep_det1["donnees"]["livraison"]["head_sha"] == env1["head_sha"]
        assert len(rep_det1["donnees"]["passes"]) == 1
        assert rep_det1["donnees"]["prochaine_action_massi"] == "accepter"

        rep_acc = _verifier_json_pur(
            interface.accepter(cfg1, cid1, lanceur_enclume=_retest_ok_capture([]))
        )
        assert rep_acc["ok"] is True
        assert rep_acc["donnees"]["etat"] == "acceptee"
        assert rep_acc["donnees"]["merge_sha"]

        rep_det1_fin = _verifier_json_pur(interface.commande(cfg1, cid1))
        assert rep_det1_fin["donnees"]["prochaine_action_massi"] is None
        assert rep_det1_fin["donnees"]["passes"][0]["signature"] is not None
        assert rep_det1_fin["donnees"]["mesures"]["accepte_premier_passage"] is True

        # 2. Renvoyer via interface
        env2 = _preparer_env_acceptation(tmp_path / "cas2")
        rep_renv = _verifier_json_pur(
            interface.renvoyer(env2["config"], env2["commande_id"], "Corriger le contraste")
        )
        assert rep_renv["ok"] is True
        assert rep_renv["donnees"]["etat"] == "en_attente"

        # 3. Push en attente puis reessayer via interface
        env3 = _preparer_env_acceptation(tmp_path / "cas3")
        bare_off = tmp_path / "cas3" / "remote_off.git"
        rep_att = _verifier_json_pur(
            interface.accepter(
                env3["config"],
                env3["commande_id"],
                lanceur_enclume=_retest_ok_capture([], hook=lambda _k: env3["bare"].rename(bare_off)),
            )
        )
        assert rep_att["ok"] is True
        assert rep_att["donnees"]["etat"] == "push_en_attente"

        bare_off.rename(env3["bare"])
        rep_re = _verifier_json_pur(interface.reessayer(env3["config"], env3["commande_id"]))
        assert rep_re["ok"] is True
        assert rep_re["donnees"]["etat"] == "acceptee"

        # 4. Commande introuvable -> erreur structurée
        rep_404 = _verifier_json_pur(interface.commande(cfg1, "inexistante"))
        assert rep_404["ok"] is False
        assert rep_404["erreur"]["code"] == "COMMANDE_INTROUVABLE"

        # 5. Signature refusée -> erreur structurée via interface.accepter
        env4 = _preparer_env_acceptation(tmp_path / "cas4", mode_signataire="refus")
        rep_refus = _verifier_json_pur(
            interface.accepter(env4["config"], env4["commande_id"], lanceur_enclume=_retest_ok_capture([]))
        )
        assert rep_refus["ok"] is False
        assert rep_refus["erreur"]["code"] == "SIGNATURE_REFUSEE"

    def test_classer_idempotent_et_reserve_a_rapport_pret(self, env_atelier: dict[str, Any]) -> None:
        cfg = env_atelier["config"]

        # 1. Créer une analyse avec conversation_id et vérifier le résumé avant rapport_pret
        creer_commande(
            cfg.dossier_commandes,
            commande_id="ana-001",
            depot="trone",
            titre="Décryptage Trône",
            demande_markdown="Décrypter le Trône.",
            voie="normale",
            etat_initial=Etat.ANALYSE_EN_COURS,
            nature=Nature.ANALYSE,
            conversation_id="conv-20261221-xyz",
        )
        bail_ana = acquerir_bail(
            cfg.dossier_commandes / "ana-001", "ana-001", Etat.ANALYSE_EN_COURS, duree_s=120
        )
        # Refusé tant que pas en rapport_pret (analyse_en_cours)
        with pytest.raises(TransitionInterdite) as exc1:
            noyau.classer("ana-001", config=cfg)
        assert exc1.value.code == "TRANSITION_INTERDITE"

        rep_refus = _verifier_json_pur(interface.classer(cfg, "ana-001"))
        assert rep_refus["ok"] is False
        assert rep_refus["erreur"]["code"] == "TRANSITION_INTERDITE"

        # Refusé en rapport_en_cours
        transitionner(
            cfg.dossier_commandes,
            "ana-001",
            Etat.RAPPORT_EN_COURS,
            revision_attendue=1,
            action="consolidation",
        )
        with pytest.raises(TransitionInterdite):
            noyau.classer("ana-001", config=cfg)

        # Passer l'analyse à rapport_pret puis libérer son bail
        transitionner(
            cfg.dossier_commandes,
            "ana-001",
            Etat.RAPPORT_PRET,
            revision_attendue=2,
            action="rapport_rendu",
        )
        liberer_bail(cfg.dossier_commandes / "ana-001", bail_ana["jeton"])

        # Refusé aussi sur une commande de nature modification (ex. spec_proposee)
        creer_commande(
            cfg.dossier_commandes,
            commande_id="mod-001",
            depot="trone",
            titre="Modification",
            demande_markdown="Modifier.",
            voie="normale",
            etat_initial=Etat.SPEC_EN_COURS,
            nature=Nature.MODIFICATION,
        )
        transitionner(
            cfg.dossier_commandes,
            "mod-001",
            Etat.SPEC_PROPOSEE,
            revision_attendue=1,
            action="spec_rendue",
        )
        with pytest.raises(TransitionInterdite):
            noyau.classer("mod-001", config=cfg)
        # Vérifier le résumé avant classer (nature, conversation_id, classee=False, actions)
        rep_liste = _verifier_json_pur(interface.commandes(cfg))
        assert rep_liste["ok"] is True
        resume_ana = next(item for item in rep_liste["donnees"] if item["id"] == "ana-001")
        assert resume_ana["nature"] == "analyse"
        assert resume_ana["conversation_id"] == "conv-20261221-xyz"
        assert resume_ana["classee"] is False
        assert resume_ana["prochaine_action_massi"] == "lire_rapport"
        assert resume_ana["actions_possibles"] == ["lire_rapport", "classer"]

        # 2. Premier appel à classer -> classee: True
        rep_cl1 = _verifier_json_pur(interface.classer(cfg, "ana-001"))
        assert rep_cl1["ok"] is True
        assert rep_cl1["donnees"]["etat"] == "rapport_pret"
        assert rep_cl1["donnees"]["classee"] is True
        rev_apres_1 = rep_cl1["donnees"]["revision"]
        nb_journal_1 = len(lire_journal(cfg.dossier_commandes / "ana-001"))
        nb_reg_1 = len(Registre(cfg.chemin_registre_archives).entrees())

        # Résumé après classer : classee=True, plus d'action en attente
        rep_det = _verifier_json_pur(interface.commande(cfg, "ana-001"))
        assert rep_det["ok"] is True
        assert rep_det["donnees"]["classee"] is True
        assert rep_det["donnees"]["nature"] == "analyse"
        assert rep_det["donnees"]["conversation_id"] == "conv-20261221-xyz"
        assert rep_det["donnees"]["prochaine_action_massi"] is None
        assert rep_det["donnees"]["actions_possibles"] == ["lire_rapport"]

        # 3. Second appel (idempotent) : aucun effet de bord, même révision, même journal, même registre
        rep_cl2 = _verifier_json_pur(interface.classer(cfg, "ana-001"))
        assert rep_cl2["ok"] is True
        assert rep_cl2["donnees"]["classee"] is True
        assert rep_cl2["donnees"]["revision"] == rev_apres_1
        assert len(lire_journal(cfg.dossier_commandes / "ana-001")) == nb_journal_1
        assert len(Registre(cfg.chemin_registre_archives).entrees()) == nb_reg_1

        # 4. Commande introuvable -> erreur structurée
        rep_404 = _verifier_json_pur(interface.classer(cfg, "inexistante"))
        assert rep_404["ok"] is False
        assert rep_404["erreur"]["code"] == "COMMANDE_INTROUVABLE"

    def test_classer_etude_supprime_ses_branches(self, env_atelier: dict[str, Any]) -> None:
        """Classer une étude supprime localement ses branches `etude/<id>/*` sans jamais pousser."""
        cfg = env_atelier["config"]
        depot_path: Path = cfg.depots["trone"].chemin

        def _git(*args: str) -> str:
            res = subprocess.run(
                ["git", "-C", str(depot_path), *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
            )
            return res.stdout.strip()

        def _branches_locales() -> set[str]:
            sortie = _git("for-each-ref", "--format=%(refname:short)", "refs/heads/")
            return {ligne for ligne in sortie.splitlines() if ligne}

        # Initialiser depot_path comme dépôt git local + remote nu pour prouver qu'aucun push n'est tenté
        _git("init", "-b", "main")
        _git("config", "user.email", "test@atelier.local")
        _git("config", "user.name", "Test")
        _git("config", "commit.gpgsign", "false")
        _git("config", "tag.gpgsign", "false")
        _git("add", ".")
        _git("commit", "-m", "init")

        bare_path = depot_path.parent / "remote.git"
        subprocess.run(
            ["git", "init", "--bare", str(bare_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
        )
        _git("remote", "add", "origin", str(bare_path))
        _git("push", "-u", "origin", "main")

        head_sha = _git("rev-parse", "HEAD")
        # Branches de l'étude visée, d'autres études (y compris préfixe proche) et d'une modification
        _git("branch", "etude/etude-42/variante-a", head_sha)
        _git("branch", "etude/etude-42/variante-b", head_sha)
        _git("branch", "etude/etude-420/variante-a", head_sha)
        _git("branch", "etude/etude-99/variante-a", head_sha)
        _git("branch", "atelier/etude-42", head_sha)

        creer_commande(
            cfg.dossier_commandes,
            commande_id="etude-42",
            depot="trone",
            titre="Comparer A et B",
            demande_markdown="Simuler A contre B.",
            voie="normale",
            etat_initial=Etat.ETUDE_PLAN_EN_COURS,
            nature=Nature.ETUDE,
            conversation_id="conv-etude-1",
            base_sha=head_sha,
        )
        transitionner(
            cfg.dossier_commandes, "etude-42", Etat.ETUDE_PLAN_PROPOSE, revision_attendue=1, action="plan"
        )
        transitionner(
            cfg.dossier_commandes, "etude-42", Etat.ETUDE_FABRICATION, revision_attendue=2, action="valider"
        )
        bail_etude = acquerir_bail(
            cfg.dossier_commandes / "etude-42", "etude-42", Etat.ETUDE_FABRICATION, duree_s=120
        )
        # Avant rapport_pret : classer est refusé et ne touche à aucune branche
        with pytest.raises(TransitionInterdite):
            noyau.classer("etude-42", config=cfg)
        assert "etude/etude-42/variante-a" in _branches_locales()
        assert "etude/etude-42/variante-b" in _branches_locales()
        liberer_bail(cfg.dossier_commandes / "etude-42", bail_etude["jeton"])

        transitionner(
            cfg.dossier_commandes, "etude-42", Etat.ETUDE_EXECUTION, revision_attendue=3, action="fab"
        )
        transitionner(
            cfg.dossier_commandes, "etude-42", Etat.RAPPORT_EN_COURS, revision_attendue=4, action="exec"
        )
        transitionner(
            cfg.dossier_commandes, "etude-42", Etat.RAPPORT_PRET, revision_attendue=5, action="rapport"
        )

        # Rendre le remote inaccessible (supprimé) pour prouver que classer ne touche pas au réseau/remote
        bare_refs_avant = subprocess.run(
            ["git", "-C", str(bare_path), "for-each-ref", "--format=%(refname) %(objectname)"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

        cmd_classee = noyau.classer("etude-42", config=cfg)
        assert cmd_classee["classee"] is True
        assert cmd_classee["etat"] == "rapport_pret"

        apres = _branches_locales()
        assert "etude/etude-42/variante-a" not in apres
        assert "etude/etude-42/variante-b" not in apres
        assert "etude/etude-420/variante-a" in apres
        assert "etude/etude-99/variante-a" in apres
        assert "atelier/etude-42" in apres
        assert "main" in apres

        # Remote strictement inchangé
        bare_refs_apres = subprocess.run(
            ["git", "-C", str(bare_path), "for-each-ref", "--format=%(refname) %(objectname)"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert bare_refs_apres == bare_refs_avant

        # Second appel idempotent (aucune branche restante, aucun échec)
        cmd_classee_2 = noyau.classer("etude-42", config=cfg)
        assert cmd_classee_2["classee"] is True
        assert cmd_classee_2["revision"] == cmd_classee["revision"]

    def test_classer_cle_reutilisee_ne_supprime_aucune_branche(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """Une clé d'idempotence déjà utilisée par une autre action ne supprime aucune branche."""
        from atelier.erreurs import RevisionPerimee
        from atelier.stockage import lire_commande

        cfg = env_atelier["config"]
        depot_path: Path = cfg.depots["trone"].chemin

        def _git(*args: str) -> str:
            res = subprocess.run(
                ["git", "-C", str(depot_path), *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
            )
            return res.stdout.strip()

        def _branches_locales() -> set[str]:
            sortie = _git("for-each-ref", "--format=%(refname:short)", "refs/heads/")
            return {ligne for ligne in sortie.splitlines() if ligne}

        _git("init", "-b", "main")
        _git("config", "user.email", "test@atelier.local")
        _git("config", "user.name", "Test")
        _git("config", "commit.gpgsign", "false")
        _git("config", "tag.gpgsign", "false")
        _git("add", ".")
        _git("commit", "-m", "init")
        head_sha = _git("rev-parse", "HEAD")

        _git("branch", "etude/etude-idem/variante-a", head_sha)
        _git("branch", "etude/etude-idem/variante-b", head_sha)

        creer_commande(
            cfg.dossier_commandes,
            commande_id="etude-idem",
            depot="trone",
            titre="Étude idempotence",
            demande_markdown="Comparer A et B.",
            voie="normale",
            etat_initial=Etat.ETUDE_PLAN_EN_COURS,
            nature=Nature.ETUDE,
            cle_idempotence="cle-creation-K",
            base_sha=head_sha,
        )
        transitionner(
            cfg.dossier_commandes, "etude-idem", Etat.ETUDE_PLAN_PROPOSE, revision_attendue=1, action="plan"
        )
        transitionner(
            cfg.dossier_commandes, "etude-idem", Etat.ETUDE_EXECUTION, revision_attendue=2, action="valider"
        )
        transitionner(
            cfg.dossier_commandes, "etude-idem", Etat.RAPPORT_EN_COURS, revision_attendue=3, action="exec"
        )
        cmd_pret, _ = transitionner(
            cfg.dossier_commandes,
            "etude-idem",
            Etat.RAPPORT_PRET,
            revision_attendue=4,
            action="rapport",
            cle_idempotence="cle-rapport-K",
        )
        rev_avant = cmd_pret["revision"]
        nb_journal_avant = len(lire_journal(cfg.dossier_commandes / "etude-idem"))

        # 1. Réutiliser une clé d'idempotence d'une autre action ("cle-rapport-K") -> aucune branche supprimée
        res_reutilisee = noyau.classer("etude-idem", config=cfg, cle_idempotence="cle-rapport-K")
        assert res_reutilisee["classee"] is False
        assert res_reutilisee["revision"] == rev_avant
        assert len(lire_journal(cfg.dossier_commandes / "etude-idem")) == nb_journal_avant
        branches_apres = _branches_locales()
        assert "etude/etude-idem/variante-a" in branches_apres
        assert "etude/etude-idem/variante-b" in branches_apres

        # 2. Réutiliser la clé de création ("cle-creation-K") -> toujours aucune branche supprimée
        res_creation = noyau.classer("etude-idem", config=cfg, cle_idempotence="cle-creation-K")
        assert res_creation["classee"] is False
        assert "etude/etude-idem/variante-a" in _branches_locales()
        assert "etude/etude-idem/variante-b" in _branches_locales()

        # 3. Révision périmée -> RevisionPerimee et aucune branche supprimée
        with pytest.raises(RevisionPerimee):
            noyau.classer("etude-idem", config=cfg, revision=rev_avant - 1)
        assert "etude/etude-idem/variante-a" in _branches_locales()
        assert "etude/etude-idem/variante-b" in _branches_locales()
        assert lire_commande(cfg.dossier_commandes, "etude-idem")["classee"] is False

        # 4. Nouveau classement avec nouvelle clé -> supprime les branches et classe
        res_ok = noyau.classer("etude-idem", config=cfg, cle_idempotence="cle-classer-neuve")
        assert res_ok["classee"] is True
        assert "etude/etude-idem/variante-a" not in _branches_locales()
        assert "etude/etude-idem/variante-b" not in _branches_locales()

    def test_classer_etude_depot_absent_erreur_non_classee(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """Classer une étude dont le dépôt est absent, non Git ou non déclaré échoue sans classer."""
        import dataclasses
        import shutil

        from atelier.erreurs import ConfigurationInvalide, ErreurBranche
        from atelier.stockage import lire_commande

        cfg = env_atelier["config"]
        depot_path: Path = cfg.depots["trone"].chemin

        # Préparer une étude en `rapport_pret`
        creer_commande(
            cfg.dossier_commandes,
            commande_id="etude-depot-ko",
            depot="trone",
            titre="Étude dépôt absent",
            demande_markdown="Tester dépôt absent.",
            voie="normale",
            etat_initial=Etat.ETUDE_PLAN_EN_COURS,
            nature=Nature.ETUDE,
        )
        transitionner(
            cfg.dossier_commandes, "etude-depot-ko", Etat.ETUDE_PLAN_PROPOSE, revision_attendue=1, action="plan"
        )
        transitionner(
            cfg.dossier_commandes, "etude-depot-ko", Etat.ETUDE_EXECUTION, revision_attendue=2, action="valider"
        )
        transitionner(
            cfg.dossier_commandes, "etude-depot-ko", Etat.RAPPORT_EN_COURS, revision_attendue=3, action="exec"
        )
        cmd_pret, _ = transitionner(
            cfg.dossier_commandes, "etude-depot-ko", Etat.RAPPORT_PRET, revision_attendue=4, action="rapport"
        )
        rev_initiale = cmd_pret["revision"]

        # Cas 1 : le répertoire existe mais n'est PAS un dépôt Git (pas de `git init`)
        with pytest.raises(ErreurBranche) as exc_nongit:
            noyau.classer("etude-depot-ko", config=cfg)
        assert exc_nongit.value.code == "DEPOT_GIT_INVALIDE"
        relue_1 = lire_commande(cfg.dossier_commandes, "etude-depot-ko")
        assert relue_1["classee"] is False
        assert relue_1["revision"] == rev_initiale

        # Cas 2 : le répertoire du dépôt est totalement absent sur disque
        shutil.rmtree(depot_path)
        assert not depot_path.exists()
        rep_abs = _verifier_json_pur(interface.classer(cfg, "etude-depot-ko"))
        assert rep_abs["ok"] is False
        assert rep_abs["erreur"]["code"] == "DEPOT_ABSENT"
        with pytest.raises(ErreurBranche) as exc_abs:
            noyau.classer("etude-depot-ko", config=cfg)
        assert exc_abs.value.code == "DEPOT_ABSENT"
        relue_2 = lire_commande(cfg.dossier_commandes, "etude-depot-ko")
        assert relue_2["classee"] is False
        assert relue_2["revision"] == rev_initiale

        # Cas 3 : le dépôt n'est plus déclaré dans la configuration
        cfg_sans_depot = dataclasses.replace(cfg, depots={})
        with pytest.raises(ConfigurationInvalide) as exc_nondec:
            noyau.classer("etude-depot-ko", config=cfg_sans_depot)
        assert exc_nondec.value.code == "CONFIGURATION_INVALIDE"
        relue_3 = lire_commande(cfg.dossier_commandes, "etude-depot-ko")
        assert relue_3["classee"] is False
        assert relue_3["revision"] == rev_initiale

        # Cas 4 : une fois le dépôt Git restauré, classer supprime la branche et marque classee=True
        depot_path.mkdir(parents=True)
        (depot_path / "README.md").write_text("# trone\n", encoding="utf-8")
        for args in (
            ("init", "-b", "main"),
            ("config", "user.email", "test@atelier.local"),
            ("config", "user.name", "Test"),
            ("config", "commit.gpgsign", "false"),
            ("config", "tag.gpgsign", "false"),
            ("add", "."),
            ("commit", "-m", "init"),
            ("branch", "etude/etude-depot-ko/var-1"),
        ):
            subprocess.run(
                ["git", "-C", str(depot_path), *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
            )

        cmd_ok = noyau.classer("etude-depot-ko", config=cfg)
        assert cmd_ok["classee"] is True
        branches_apres = subprocess.run(
            ["git", "-C", str(depot_path), "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert "etude/etude-depot-ko/var-1" not in branches_apres
