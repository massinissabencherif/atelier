"""Tests de robustesse et concurrence du noyau (corrections après relecture Codex).

Couvre :
1. Double `commander` réellement concurrent (`multiprocessing`).
2. Bail perdu pendant un faux appel à Claude lent -> arrêt immédiat, rien d'écrit.
3. Plantage simulé entre état, journal et Archives -> réconcilié au démarrage (`etat` / `reprendre`).
4. Démarrage observé par un `etat()` concurrent -> jamais déclaré `interrompue`.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from archives.registre import Registre

import atelier
from atelier import noyau as mod_noyau
from atelier import stockage as mod_stockage
from atelier.config import charger_config
from atelier.erreurs import BailPerdu
from atelier.etats import Etat
from atelier.noyau import (
    attendre_etape,
    commander,
    corriger_spec,
    etat,
    executer_etape,
    reprendre,
    valider_spec,
)
from atelier.stockage import (
    BAIL_STATUT_ACTIF,
    BAIL_STATUT_DEMARRAGE,
    acquerir_bail,
    ecrire_json_atomique,
    horodatage_iso,
    lire_bail,
    lire_commande,
    lire_journal,
    lister_outbox,
    processus_vivant,
)
from tests.conftest import plan_valide_exemple, spec_valide_exemple

PARIS = ZoneInfo("Europe/Paris")
SRC_DIR = str(Path(atelier.__file__).resolve().parent.parent)


def _worker_commander_concurrent(
    src_dir: str,
    config_path_str: str,
    cle: str,
    lancer_travailleur: bool,
    barriere: Any,
    file_resultats: Any,
) -> None:
    """Processus enfant `multiprocessing` invoquant `commander()` de façon synchronisée."""
    if src_dir not in sys.path or sys.path[0] != src_dir:
        sys.path.insert(0, src_dir)
    from atelier.config import charger_config as _charger_config
    from atelier.noyau import commander as _commander

    cfg = _charger_config(Path(config_path_str))
    barriere.wait(timeout=15)
    try:
        cmd = _commander(
            "trone",
            "Commande concurrente MP",
            texte="Doit être créée exactement une fois malgré plusieurs processus.",
            config=cfg,
            cle_idempotence=cle,
            lancer_travailleur=lancer_travailleur,
        )
        file_resultats.put(("ok", cmd["id"]))
    except BaseException as exc:  # pragma: no cover - diagnostic en cas d'échec
        file_resultats.put(("err", f"{type(exc).__name__}: {exc}"))


def _attendre_bail_actif(dossier: Path, delai_s: float = 5.0) -> dict[str, Any]:
    echeance = time.monotonic() + delai_s
    while time.monotonic() < echeance:
        bail = lire_bail(dossier)
        if bail is not None and bail.get("statut") == BAIL_STATUT_ACTIF and isinstance(bail.get("pid"), int):
            return bail
        time.sleep(0.02)
    raise AssertionError("Le bail actif du travailleur n'est jamais apparu")


def _attendre_fin_pid(pid: int, delai_s: float = 5.0) -> bool:
    echeance = time.monotonic() + delai_s
    while time.monotonic() < echeance:
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        if not processus_vivant(pid):
            return True
        time.sleep(0.03)
    return not processus_vivant(pid)


class TestCommanderConcurrentMultiprocessing:
    def test_double_commander_concurrent_multiprocessing(self, env_atelier: dict[str, Any]) -> None:
        """4 processus simultanés sur la même clé produisent une seule commande atomique."""
        cfg = env_atelier["config"]
        cfg_path = str(env_atelier["config_path"])
        ctx = multiprocessing.get_context("spawn")
        nb_proc = 4
        barriere = ctx.Barrier(nb_proc)
        file_resultats = ctx.Queue()

        processus = [
            ctx.Process(
                target=_worker_commander_concurrent,
                args=(SRC_DIR, cfg_path, "cle-mp-atomique-1", False, barriere, file_resultats),
            )
            for _ in range(nb_proc)
        ]
        for p in processus:
            p.start()
        for p in processus:
            p.join(timeout=20)
            assert p.exitcode == 0

        resultats = [file_resultats.get(timeout=5) for _ in range(nb_proc)]
        for statut, valeur in resultats:
            assert statut == "ok", f"Échec processus enfant : {valeur}"

        ids = {valeur for _, valeur in resultats}
        assert len(ids) == 1
        cmd_id = next(iter(ids))

        commandes = etat(config=cfg, verifier_baux=False)
        assert isinstance(commandes, list)
        assert len(commandes) == 1
        assert commandes[0]["id"] == cmd_id

        index_path = cfg.dossier_commandes / ".cles-creation.json"
        assert index_path.is_file()
        assert json.loads(index_path.read_text(encoding="utf-8"))["cle-mp-atomique-1"] == cmd_id

        reg = Registre(cfg.chemin_registre_archives)
        assert reg.verifier() == []
        assert len(reg.entrees()) == 1

    def test_double_commander_concurrent_multiprocessing_avec_travailleur(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """2 processus simultanés avec travailleur détaché : 1 seule commande, 1 seul appel Claude."""
        cfg = env_atelier["config"]
        cfg_path = str(env_atelier["config_path"])
        ctx = multiprocessing.get_context("spawn")
        barriere = ctx.Barrier(2)
        file_resultats = ctx.Queue()

        processus = [
            ctx.Process(
                target=_worker_commander_concurrent,
                args=(SRC_DIR, cfg_path, "cle-mp-worker-1", True, barriere, file_resultats),
            )
            for _ in range(2)
        ]
        for p in processus:
            p.start()
        for p in processus:
            p.join(timeout=20)
            assert p.exitcode == 0

        resultats = [file_resultats.get(timeout=5) for _ in range(2)]
        ids = {val for statut, val in resultats if statut == "ok"}
        assert len(resultats) == 2 and all(s == "ok" for s, _ in resultats)
        assert len(ids) == 1
        cmd_id = next(iter(ids))

        fin = attendre_etape(cmd_id, config=cfg, delai_s=10.0)
        assert fin["etat"] == "spec_proposee"
        assert len(etat(config=cfg)) == 1
        traces = env_atelier["trace_path"].read_text(encoding="utf-8").splitlines()
        assert len(traces) == 1


class TestPerteDeBailPendantAppelLent:
    def test_bail_perdu_pendant_faux_claude_lent_arrete_travailleur_sans_rien_ecrire(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """Si renouveler_bail() renvoie False pendant un faux Claude lent, arrêt immédiat et rien d'écrit."""
        # Configurer bail_duree_s = 1 pour un battement rapide (~0.33 s)
        cfg_path = env_atelier["config_path"]
        texte_cfg = cfg_path.read_text(encoding="utf-8").replace("bail_duree_s = 60", "bail_duree_s = 1")
        cfg_path.write_text(texte_cfg, encoding="utf-8")
        cfg = charger_config(cfg_path)

        env_atelier["definir_comportement"](
            {"spec": {"sommeil_s": 5.0, "json": spec_valide_exemple(titre="Ne doit jamais être écrite")}}
        )

        cmd = commander("trone", "Appel lent", texte="Test perte bail.", config=cfg)
        dossier = cfg.dossier_commandes / cmd["id"]
        bail = _attendre_bail_actif(dossier, delai_s=5.0)
        ancien_pid = int(bail["pid"])

        # Simuler l'expiration du bail et sa détection par etat() -> interrompue + bail supprimé
        passe = datetime.now(PARIS) - timedelta(minutes=5)
        bail_expire = dict(bail, expire_le=horodatage_iso(passe))
        ecrire_json_atomique(dossier / "bail.json", bail_expire)

        vue = etat(cmd["id"], config=cfg)
        assert isinstance(vue, dict)
        assert vue["etat"] == "interrompue"
        assert lire_bail(dossier) is None

        # Le travailleur doit s'arrêter rapidement dès le battement suivant (bien avant les 5 s de sommeil)
        debut = time.monotonic()
        assert _attendre_fin_pid(ancien_pid, delai_s=3.0) is True
        assert time.monotonic() - debut < 3.0

        # Rien n'a été écrit par l'ancien travailleur
        assert not (dossier / "spec.md").exists()
        relue = lire_commande(cfg.dossier_commandes, cmd["id"])
        assert relue["etat"] == "interrompue"
        assert relue["revision"] == vue["revision"]

    def test_ancien_travailleur_evince_par_reprise_n_ecrase_pas_spec(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """Après expiration + reprise, l'ancien travailleur lent n'écrase jamais la spec du nouveau."""
        cfg_path = env_atelier["config_path"]
        texte_cfg = cfg_path.read_text(encoding="utf-8").replace("bail_duree_s = 60", "bail_duree_s = 1")
        cfg_path.write_text(texte_cfg, encoding="utf-8")
        cfg = charger_config(cfg_path)

        env_atelier["definir_comportement"](
            {"spec": {"sommeil_s": 4.0, "json": spec_valide_exemple(titre="ANCIEN WORKER")}}
        )

        cmd = commander("trone", "Reprise propre", texte="Éviction ancien worker.", config=cfg)
        dossier = cfg.dossier_commandes / cmd["id"]
        bail = _attendre_bail_actif(dossier, delai_s=5.0)
        ancien_pid = int(bail["pid"])

        # Expirer le bail de l'ancien travailleur -> interrompue
        ecrire_json_atomique(
            dossier / "bail.json",
            dict(bail, expire_le=horodatage_iso(datetime.now(PARIS) - timedelta(minutes=5))),
        )
        vue = etat(cmd["id"], config=cfg)
        assert isinstance(vue, dict) and vue["etat"] == "interrompue"

        # Basculer le faux Claude sur une réponse rapide pour le nouveau travailleur puis reprendre
        env_atelier["definir_comportement"](
            {"spec": {"sommeil_s": 0.0, "json": spec_valide_exemple(titre="NOUVEAU WORKER")}}
        )
        reprise = reprendre(cmd["id"], config=cfg)
        assert reprise["etat"] == "spec_en_cours"

        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "spec_proposee"
        assert _attendre_fin_pid(ancien_pid, delai_s=5.0) is True

        spec_texte = (dossier / "spec.md").read_text(encoding="utf-8")
        assert "NOUVEAU WORKER" in spec_texte
        assert "ANCIEN WORKER" not in spec_texte
        assert lire_commande(cfg.dossier_commandes, cmd["id"])["etat"] == "spec_proposee"

    def test_executer_etape_plan_bail_remplace_juste_avant_ecriture_n_ecrit_rien(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """Même sans battement, la vérification sous verrou avant écriture bloque plan.json."""
        cfg = env_atelier["config"]
        env_atelier["definir_comportement"](
            {"plan": {"sommeil_s": 0.5, "json": plan_valide_exemple(taille="petite", nb_taches=1)}}
        )
        cmd = commander("trone", "Plan évincé", texte="Fix.", rapide=True, config=cfg, lancer_travailleur=False)
        dossier = cfg.dossier_commandes / cmd["id"]
        bail_ancien = acquerir_bail(dossier, cmd["id"], Etat.PLAN_EN_COURS, duree_s=60)

        # Un fil remplace le bail pendant l'appel au faux Claude (avant le retour de rediger_plan)
        def _voler_bail() -> None:
            time.sleep(0.15)
            ecrire_json_atomique(
                dossier / "bail.json",
                dict(bail_ancien, jeton="autre-jeton-repreneur"),
            )

        t = threading.Thread(target=_voler_bail, daemon=True)
        t.start()
        with pytest.raises(BailPerdu):
            executer_etape(
                cfg,
                cmd["id"],
                Etat.PLAN_EN_COURS,
                revision_attendue=int(cmd["revision"]),
                jeton_bail=bail_ancien["jeton"],
            )
        t.join(timeout=2.0)

        assert not (dossier / "plan.json").exists()
        relue = lire_commande(cfg.dossier_commandes, cmd["id"])
        assert relue["etat"] == "plan_en_cours"
        assert relue["revision"] == 1


class TestTransactionOutboxEtReconciliation:
    def test_plantage_entre_etat_et_journal_reconcilie_au_demarrage_par_etat(
        self, env_atelier: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Plantage après commande.json, avant journal.jsonl et Archives -> réparé par etat()."""
        cfg = env_atelier["config"]
        cmd = commander("trone", "Crash journal", texte="Test outbox.", config=cfg)
        cmd_spec = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert cmd_spec["etat"] == "spec_proposee"
        dossier = cfg.dossier_commandes / cmd["id"]

        vrai_ajouter_journal = mod_stockage.ajouter_journal

        def _crash_journal(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("plantage simulé entre commande.json et journal.jsonl")

        monkeypatch.setattr(mod_stockage, "ajouter_journal", _crash_journal)
        with pytest.raises(RuntimeError, match="plantage simulé"):
            valider_spec(cmd["id"], config=cfg)
        monkeypatch.setattr(mod_stockage, "ajouter_journal", vrai_ajouter_journal)

        # État déjà publié à rev 3 (en_attente), mais rev 3 manque au journal et aux Archives
        assert lire_commande(cfg.dossier_commandes, cmd["id"])["etat"] == "en_attente"
        assert lire_commande(cfg.dossier_commandes, cmd["id"])["revision"] == 3
        assert [e["revision"] for e in lire_journal(dossier)] == [1, 2]
        assert len(Registre(cfg.chemin_registre_archives).entrees()) == 2
        assert [e["revision"] for e in lister_outbox(dossier)] == [3]

        # Démarrage / consultation par etat() -> réconciliation idempotente complète
        vue = etat(cmd["id"], config=cfg)
        assert isinstance(vue, dict) and vue["etat"] == "en_attente"
        assert [e["revision"] for e in lire_journal(dossier)] == [1, 2, 3]
        reg = Registre(cfg.chemin_registre_archives)
        assert reg.verifier() == []
        assert [e["donnees"]["revision"] for e in reg.entrees()] == [1, 2, 3]
        assert lister_outbox(dossier) == []

        # Second appel à etat() : strictement idempotent, aucun doublon
        etat(cmd["id"], config=cfg)
        assert [e["revision"] for e in lire_journal(dossier)] == [1, 2, 3]
        assert len(Registre(cfg.chemin_registre_archives).entrees()) == 3

    def test_plantage_entre_journal_et_archives_reconcilie_par_reprendre(
        self, env_atelier: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Plantage après journal.jsonl, avant Archives -> réparé par reprendre() sans doublon journal."""
        cfg = env_atelier["config"]
        cmd = commander("trone", "Crash archives", texte="Test outbox archives.", config=cfg, lancer_travailleur=False)
        dossier = cfg.dossier_commandes / cmd["id"]
        passe = datetime.now(PARIS) - timedelta(minutes=10)
        acquerir_bail(dossier, cmd["id"], Etat.SPEC_EN_COURS, duree_s=30, maintenant=passe)

        # Simuler un échec des Archives lors de la transition vers interrompue
        vrai_inscrire = mod_noyau.inscrire_transition

        def _crash_archives(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("plantage simulé des Archives")

        monkeypatch.setattr(mod_noyau, "inscrire_transition", _crash_archives)
        with pytest.raises(OSError, match="plantage simulé des Archives"):
            etat(cmd["id"], config=cfg)
        monkeypatch.setattr(mod_noyau, "inscrire_transition", vrai_inscrire)

        # commande.json et journal.jsonl ont la rev 2 (interrompue), mais Archives n'a que rev 1
        assert lire_commande(cfg.dossier_commandes, cmd["id"])["etat"] == "interrompue"
        assert [e["revision"] for e in lire_journal(dossier)] == [1, 2]
        assert len(Registre(cfg.chemin_registre_archives).entrees()) == 1
        assert [e["revision"] for e in lister_outbox(dossier)] == [2]

        # reprendre() réconcilie d'abord l'outbox manquant (rev 2) puis reprend (rev 3)
        rep = reprendre(cmd["id"], config=cfg)
        assert rep["etat"] == "spec_en_cours"
        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "spec_proposee"

        # Journal et Archives sont tous deux complets [1, 2, 3, 4], sans aucun doublon
        assert [e["revision"] for e in lire_journal(dossier)] == [1, 2, 3, 4]
        reg = Registre(cfg.chemin_registre_archives)
        assert reg.verifier() == []
        assert [e["donnees"]["revision"] for e in reg.entrees()] == [1, 2, 3, 4]
        assert [e["donnees"]["etat_nouveau"] for e in reg.entrees()] == [
            "spec_en_cours",
            "interrompue",
            "spec_en_cours",
            "spec_proposee",
        ]
        assert lister_outbox(dossier) == []

    def test_plantage_avant_commande_json_purge_outbox_sans_publier(
        self, env_atelier: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Plantage après écriture outbox mais avant commande.json -> rien publié au redémarrage."""
        cfg = env_atelier["config"]
        cmd = commander("trone", "Crash avant commit", texte="Test.", config=cfg)
        attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        dossier = cfg.dossier_commandes / cmd["id"]

        vrai_ecrire_json = mod_stockage.ecrire_json_atomique

        def _crash_sur_commande_json(chemin: Path, donnees: dict[str, Any]) -> None:
            if Path(chemin).name == "commande.json":
                raise RuntimeError("plantage simulé avant publication commande.json")
            vrai_ecrire_json(chemin, donnees)

        monkeypatch.setattr(mod_stockage, "ecrire_json_atomique", _crash_sur_commande_json)
        with pytest.raises(RuntimeError, match="avant publication"):
            valider_spec(cmd["id"], config=cfg)
        monkeypatch.setattr(mod_stockage, "ecrire_json_atomique", vrai_ecrire_json)

        # Outbox contient rev 3 non commitée, commande.json est restée à rev 2
        assert lire_commande(cfg.dossier_commandes, cmd["id"])["revision"] == 2
        assert [e["revision"] for e in lister_outbox(dossier)] == [3]

        # etat() purge l'entrée non commitée sans polluer journal ni Archives
        vue = etat(cmd["id"], config=cfg)
        assert isinstance(vue, dict) and vue["etat"] == "spec_proposee" and vue["revision"] == 2
        assert [e["revision"] for e in lire_journal(dossier)] == [1, 2]
        assert len(Registre(cfg.chemin_registre_archives).entrees()) == 2
        assert lister_outbox(dossier) == []


class TestDemarrageConcurrentSansFausseInterruption:
    def test_demarrage_observe_par_etat_concurrent_pas_interrompue(
        self, env_atelier: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Un appel etat() intercalé juste avant le lancement du travailleur voit le bail démarrage."""
        cfg = env_atelier["config"]
        vrai_lancer = mod_noyau._lancer_etape_detachee
        observations: list[tuple[str, str | None]] = []

        def _lancer_avec_etat_concurrent(
            config: Any,
            commande_id: str,
            etape: Etat,
            revision: int,
            *,
            jeton: str | None = None,
        ) -> dict[str, Any] | None:
            dossier = config.dossier_commandes / commande_id
            bail_avant = lire_bail(dossier)
            assert bail_avant is not None
            assert bail_avant["statut"] == BAIL_STATUT_DEMARRAGE
            assert bail_avant["jeton"] == jeton
            # Appel concurrent à etat() dans la fenêtre critique avant Popen !
            vue = etat(commande_id, config=config)
            assert isinstance(vue, dict)
            observations.append((vue["etat"], bail_avant["statut"]))
            return vrai_lancer(config, commande_id, etape, revision, jeton=jeton)

        monkeypatch.setattr(mod_noyau, "_lancer_etape_detachee", _lancer_avec_etat_concurrent)

        # 1. commander()
        cmd = commander("trone", "Fenêtre démarrage", texte="Test concurrence démarrage.", config=cfg)
        fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin["etat"] == "spec_proposee"

        # 2. corriger_spec()
        corriger_spec(cmd["id"], "Préciser le comportement.", config=cfg)
        fin2 = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        assert fin2["etat"] == "spec_proposee"

        assert observations == [
            ("spec_en_cours", BAIL_STATUT_DEMARRAGE),
            ("spec_en_cours", BAIL_STATUT_DEMARRAGE),
        ]

    def test_demarrage_observe_par_etat_concurrent_en_boucle(
        self, env_atelier: dict[str, Any]
    ) -> None:
        """Un thread appelant etat() en boucle serrée pendant commander() ne déclenche jamais interrompue."""
        cfg = env_atelier["config"]
        stop = threading.Event()
        etats_vus: list[str] = []
        erreurs: list[Exception] = []

        def _poller_etat() -> None:
            while not stop.is_set():
                try:
                    liste = etat(config=cfg)
                    assert isinstance(liste, list)
                    for item in liste:
                        etats_vus.append(str(item["etat"]))
                except Exception as exc:
                    erreurs.append(exc)
                time.sleep(0.005)

        fil = threading.Thread(target=_poller_etat, daemon=True)
        fil.start()
        try:
            cmd = commander("trone", "Boucle etat concurrent", texte="Démarrage propre.", config=cfg)
            fin = attendre_etape(cmd["id"], config=cfg, delai_s=10.0)
        finally:
            stop.set()
            fil.join(timeout=3.0)

        assert erreurs == []
        assert fin["etat"] == "spec_proposee"
        assert "interrompue" not in etats_vus
