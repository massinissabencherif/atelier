"""Tests TDD pour interface.py (contrat JSON version_api=1 pour le Trône, sans dépendance au Trône)."""

from __future__ import annotations

import json
from typing import Any

from atelier import interface
from atelier.etats import Etat
from atelier.noyau import attendre_etape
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
