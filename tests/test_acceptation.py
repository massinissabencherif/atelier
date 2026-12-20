"""Tests TDD pour acceptation.py et noyau.accepter / reessayer (push_en_attente) / reprendre (integration)."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from archives.registre import Registre

import atelier.acceptation as acceptation_module
from atelier.acceptation import (
    charger_intention_integration,
    chemin_intention_integration,
    chemin_signature_acceptation,
    construire_intention_initiale,
    ref_integration_commande,
)
from atelier.branches import (
    branche_existe,
    creer_branche_commande,
    nom_branche_commande,
    ref_branche_commande,
    resoudre_ref,
)
from atelier.config import Config, charger_config
from atelier.erreurs import ErreurAtelier, ErreurIntegration, ErreurSignature, TransitionInterdite
from atelier.etats import Etat
from atelier.noyau import (
    accepter,
    abandonner,
    commander,
    etat,
    reessayer,
    reprendre,
)
from atelier.signature import signer_decision, verifier_enregistrement_signature
from atelier.stockage import (
    acquerir_bail,
    cle_idempotence_action,
    ecrire_json_atomique,
    horodatage_iso,
    lire_journal,
    transitionner,
)
from atelier.verification import ResultatEnclume
from tests.conftest import plan_valide_exemple
from tests.test_signature import creer_faux_signataire, generer_cle_ed25519

PARIS = ZoneInfo("Europe/Paris")


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _configurer_git_local(repo: Path) -> None:
    _git(repo, "config", "user.email", "test@atelier.local")
    _git(repo, "config", "user.name", "Test Atelier")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "tag.gpgsign", "false")


def _creer_depot_avec_remote_nu(tmp_path: Path) -> tuple[Path, Path]:
    """Crée un dépôt nu local (`remote.git`) et un clone local (`local`) avec commit initial sur `main`."""
    bare = tmp_path / "remote.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-b", "main")

    local = tmp_path / "local"
    local.mkdir(parents=True)
    _git(local, "init", "-b", "main")
    _configurer_git_local(local)
    (local / "src").mkdir()
    (local / "src" / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
    (local / "README.txt").write_text("Initial\n", encoding="utf-8")
    _git(local, "add", ".")
    _git(local, "commit", "-m", "init")
    _git(local, "remote", "add", "origin", str(bare))
    _git(local, "push", "-u", "origin", "main")
    return bare, local


def _pousser_commit_concurrent(
    bare: Path,
    tmp_path: Path,
    nom_clone: str,
    fichier: str,
    contenu: str,
    message: str = "commit concurrent",
) -> str:
    clone = tmp_path / nom_clone
    subprocess.run(
        ["git", "clone", "-b", "main", str(bare), str(clone)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    _configurer_git_local(clone)
    cible = clone / fichier
    cible.parent.mkdir(parents=True, exist_ok=True)
    cible.write_text(contenu, encoding="utf-8")
    _git(clone, "add", fichier)
    _git(clone, "commit", "-m", message)
    _git(clone, "push", "origin", "main")
    return _git(clone, "rev-parse", "HEAD")


def _preparer_env_acceptation(
    tmp_path: Path,
    *,
    mode_signataire: str = "ok",
    delai_signature_s: int = 15,
    fichier_modifie: str = "src/app.py",
    contenu_branche: str = "VERSION = 2\n",
) -> dict[str, Any]:
    bare, local = _creer_depot_avec_remote_nu(tmp_path)
    base_sha = _git(local, "rev-parse", "HEAD")

    cles_dir = tmp_path / "cles"
    cles_dir.mkdir()
    privee, publique = generer_cle_ed25519(cles_dir)
    trace_signer = tmp_path / "signer_trace.jsonl"
    signataire = creer_faux_signataire(
        cles_dir,
        cle_privee=privee,
        cle_publique_attendue=publique,
        mode=mode_signataire,
        sommeil_s=10.0,
        trace_path=trace_signer,
    )

    hub = tmp_path / "hub"
    hub.mkdir()
    archives = tmp_path / "archives"
    archives.mkdir()
    commandes = tmp_path / "commandes"
    commandes.mkdir()
    idees = tmp_path / "idees.jsonl"

    depots_toml = tmp_path / "depots.toml"
    depots_toml.write_text(
        f"""
[depots.trone]
chemin = "{local}"
visibilite = "public"
image = "enclume-python"
reseau = "paquets"

[depots.trone.tests]
unit = "pytest -q"

[depots.trone.limites]
duree_s = 300
memoire_mo = 1024
""",
        encoding="utf-8",
    )

    cfg_toml = tmp_path / "config.toml"
    cfg_toml.write_text(
        f"""
dossier_commandes = "{commandes}"
chemin_archives = "{archives}"
hub = "{hub}"
binaire_signataire = "{signataire}"
cle_publique_signature = "{publique}"
principal_signature = "massi@forge"
delai_signature_s = {delai_signature_s}
fichier_depots = "{depots_toml}"
fichier_idees = "{idees}"
bail_duree_s = 60
""",
        encoding="utf-8",
    )
    cfg = charger_config(cfg_toml)

    # Créer une commande et la mener proprement en état `livree` avec une vraie branche `atelier/<id>`
    cmd = commander(
        "trone",
        "Nouvelle vue Commandes",
        texte="Ajouter la vue des commandes.",
        rapide=True,
        config=cfg,
        lancer_travailleur=False,
    )
    cid = cmd["id"]
    dossier = cfg.dossier_commandes / cid

    # Créer la branche atelier/<id> et y faire un commit propre dans un worktree temporaire
    branche, _ = creer_branche_commande(local, cid, base_sha=base_sha)
    wt_dev = tmp_path / "wt_dev"
    _git(local, "worktree", "add", str(wt_dev), branche)
    cible = wt_dev / fichier_modifie
    cible.parent.mkdir(parents=True, exist_ok=True)
    cible.write_text(contenu_branche, encoding="utf-8")
    _git(wt_dev, "add", fichier_modifie)
    _git(wt_dev, "commit", "-m", "implémentation commande")
    head_sha = _git(wt_dev, "rev-parse", "HEAD")
    _git(local, "worktree", "remove", "--force", str(wt_dev))
    _git(local, "worktree", "prune")

    plan = plan_valide_exemple(depot="trone", taille="petite", nb_taches=1, tests="unit", cartouche=None)
    ecrire_json_atomique(dossier / "plan.json", plan)
    dossier_passe = dossier / "passes" / "1"
    dossier_passe.mkdir(parents=True, exist_ok=True)
    ecrire_json_atomique(
        dossier_passe / "livraison.json",
        {
            "schema_version": 1,
            "commande_id": cid,
            "passe": 1,
            "nombre_passes": 1,
            "titre": cmd["titre"],
            "depot": "trone",
            "voie": "rapide",
            "branche": branche,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "architecte": {
                "schema_version": 1,
                "resume": "Prêt.",
                "points_attention": [],
                "verdict_architecte": "pret",
                "recommandation": "Accepter.",
            },
            "taches": [],
            "relecture": {"bloquants": 0},
            "correction": None,
            "tests": {"statut": "reussi", "reussi": True, "code": 0},
            "banc": {"statut": "non_applicable"},
            "durees_par_etape_s": {},
            "jetons_par_agent": {"antigravity": 100, "codex": 50},
            "apercu_autorise": True,
            "livre_le": horodatage_iso(),
        },
    )

    # Transitions jusqu'à livree
    c2, _ = transitionner(cfg.dossier_commandes, cid, Etat.EN_ATTENTE, revision_attendue=1, action="plan_ok")
    c3, _ = transitionner(cfg.dossier_commandes, cid, Etat.EN_FABRICATION, revision_attendue=c2["revision"], action="fab")
    c4, _ = transitionner(cfg.dossier_commandes, cid, Etat.VERIFICATION, revision_attendue=c3["revision"], action="verif")
    c5, _ = transitionner(
        cfg.dossier_commandes,
        cid,
        Etat.LIVREE,
        revision_attendue=c4["revision"],
        action="livraison_rendue",
        mises_a_jour={
            "branche": branche,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "passes_count": 1,
        },
    )

    return {
        "config": cfg,
        "config_path": cfg_toml,
        "bare": bare,
        "local": local,
        "commande": c5,
        "commande_id": cid,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "trace_signer": trace_signer,
        "cle_privee": privee,
        "cle_publique": publique,
    }


def _retest_ok_capture(appels: list[dict[str, Any]], *, hook: Any = None):
    def _lanceur(**kwargs: Any) -> ResultatEnclume:
        appels.append(kwargs)
        if hook is not None:
            hook(kwargs)
        return ResultatEnclume(
            code=0,
            ident="enc-retest-1",
            dossier=None,
            sortie="8 passed in 0.2s\n",
            erreur=None,
        )

    return _lanceur


class TestAcceptationComplete:
    def test_acceptation_complete_depot_nu_archives_mesures(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        local: Path = env["local"]
        appels_retest: list[dict[str, Any]] = []

        fin = accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture(appels_retest))

        assert fin["etat"] == "acceptee"
        merge_sha = fin["merge_sha"]
        assert isinstance(merge_sha, str) and len(merge_sha) == 40
        assert fin["main_local_mis_a_jour"] is True
        assert fin["alerte_main_local"] is None

        # Le remote nu est exactement sur le commit de fusion
        assert _git(bare, "rev-parse", "refs/heads/main") == merge_sha
        # Le main local était sur base -> avancé proprement avec copie de travail propre
        assert _git(local, "rev-parse", "refs/heads/main") == merge_sha
        assert _git(local, "status", "--porcelain") == ""
        assert (local / "src" / "app.py").read_text(encoding="utf-8") == "VERSION = 2\n"

        # Commit de fusion --no-ff à 2 parents avec titre + identifiant
        parents = _git(bare, "rev-list", "--parents", "-n", "1", merge_sha).split()[1:]
        assert parents == [env["base_sha"], env["head_sha"]]
        msg = _git(bare, "log", "-1", "--format=%s", merge_sha)
        assert "Nouvelle vue Commandes" in msg
        assert cid in msg

        # Le retest Enclume a bien testé le commit de fusion exact
        assert len(appels_retest) == 1
        assert appels_retest[0]["sources"][0].ref == merge_sha

        # Worktree temporaire et ref interne nettoyés
        wt_lignes = [l for l in _git(local, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]
        assert len(wt_lignes) == 1
        assert not branche_existe(local, ref_integration_commande(cid))

        # Mesures mises à jour : accepte_premier_passage = True
        mesures = json.loads((cfg.dossier_commandes / cid / "mesures.json").read_text(encoding="utf-8"))
        assert mesures["accepte_premier_passage"] is True
        assert mesures["sha"]["merge_sha"] == merge_sha

        # Registre des Archives : entrée acceptee avec merge_sha et signature vérifiable
        reg = Registre(cfg.chemin_registre_archives)
        assert reg.verifier() == []
        entrees_acc = [e for e in reg.entrees() if e["donnees"].get("etat_nouveau") == "acceptee"]
        assert len(entrees_acc) == 1
        donnees = entrees_acc[0]["donnees"]
        assert donnees["merge_sha"] == merge_sha
        assert "signature" in donnees
        verif = verifier_enregistrement_signature(
            donnees["signature"],
            config=cfg,
            commande_id_attendu=cid,
            depot_attendu="trone",
            head_sha_attendu=env["head_sha"],
            passe_attendue=1,
        )
        assert verif["valide"] is True

    def test_main_local_avance_seul_laisse_tel_quel_et_signale(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        local: Path = env["local"]

        # Faire un commit local non poussé sur `main` local -> local main != origin/main (base)
        (local / "NOTE_LOCALE.txt").write_text("travail local\n", encoding="utf-8")
        _git(local, "add", "NOTE_LOCALE.txt")
        _git(local, "commit", "-m", "commit local non poussé")
        sha_local_avant = _git(local, "rev-parse", "refs/heads/main")
        assert sha_local_avant != env["base_sha"]

        appels: list[dict[str, Any]] = []
        fin = accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture(appels))

        assert fin["etat"] == "acceptee"
        assert _git(bare, "rev-parse", "refs/heads/main") == fin["merge_sha"]
        # main local laissé tel quel et signalé
        assert _git(local, "rev-parse", "refs/heads/main") == sha_local_avant
        assert fin["main_local_mis_a_jour"] is False
        assert fin["alerte_main_local"] is not None
        assert sha_local_avant[:12] in fin["alerte_main_local"]


class TestAcceptationRefusConflitsEtEchecs:
    def test_tuple_livraison_incomplet_refuse_avant_signature(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        chemin_livraison = cfg.dossier_commandes / cid / "passes" / "1" / "livraison.json"
        livraison = json.loads(chemin_livraison.read_text(encoding="utf-8"))
        livraison.pop("base_sha")
        ecrire_json_atomique(chemin_livraison, livraison)

        with pytest.raises(ErreurIntegration) as exc:
            accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture([]))

        assert exc.value.code == "LIVRAISON_INVALIDE"
        assert not env["trace_signer"].exists()
        assert _git(env["bare"], "rev-parse", "refs/heads/main") == env["base_sha"]

    def test_signature_refusee_laisse_livree_inchangee(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path, mode_signataire="refus")
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        rev_avant = env["commande"]["revision"]
        appels: list[dict[str, Any]] = []

        with pytest.raises(ErreurSignature) as exc:
            accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture(appels))
        assert exc.value.code == "SIGNATURE_REFUSEE"

        cmd_apres = etat(cid, config=cfg)
        assert isinstance(cmd_apres, dict)
        assert cmd_apres["etat"] == "livree"
        assert cmd_apres["revision"] == rev_avant
        assert appels == []
        assert _git(env["bare"], "rev-parse", "refs/heads/main") == env["base_sha"]
        assert not chemin_signature_acceptation(cfg.dossier_commandes / cid, 1).exists()
        assert not chemin_intention_integration(cfg.dossier_commandes / cid, 1).exists()

    def test_signature_delai_depasse_laisse_livree_inchangee(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path, mode_signataire="delai", delai_signature_s=1)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        rev_avant = env["commande"]["revision"]

        with pytest.raises(ErreurSignature) as exc:
            accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture([]))
        assert exc.value.code == "SIGNATURE_DELAI_DEPASSE"

        cmd_apres = etat(cid, config=cfg)
        assert isinstance(cmd_apres, dict)
        assert cmd_apres["etat"] == "livree"
        assert cmd_apres["revision"] == rev_avant

    def test_tete_branche_differente_du_head_sha_livre_refus_avant_signature(
        self, tmp_path: Path
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        local: Path = env["local"]

        # Avancer atelier/<id> avec un commit supplémentaire non livré
        wt_extra = tmp_path / "wt_extra"
        _git(local, "worktree", "add", str(wt_extra), nom_branche_commande(cid))
        (wt_extra / "src" / "app.py").write_text("VERSION = 999\n", encoding="utf-8")
        _git(wt_extra, "add", "src/app.py")
        _git(wt_extra, "commit", "-m", "commit sauvage")
        _git(local, "worktree", "remove", "--force", str(wt_extra))
        _git(local, "worktree", "prune")

        with pytest.raises(ErreurIntegration) as exc:
            accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture([]))
        assert exc.value.code == "TETE_DIVERGENTE"

        # Le signataire n'a JAMAIS été invoqué !
        assert not env["trace_signer"].exists()
        cmd_apres = etat(cid, config=cfg)
        assert isinstance(cmd_apres, dict)
        assert cmd_apres["etat"] == "livree"

    def test_conflit_de_fusion_sans_push_et_worktree_nettoye(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path, fichier_modifie="src/app.py", contenu_branche="VERSION = 2\n")
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        local: Path = env["local"]

        # Pousser un commit conflictuel sur le même fichier dans le remote nu
        sha_distant = _pousser_commit_concurrent(
            bare, tmp_path, "clone_conf", "src/app.py", "VERSION = 42\n", "conflit distant"
        )

        appels: list[dict[str, Any]] = []
        fin = accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture(appels))

        assert fin["etat"] == "conflit"
        assert appels == []  # Retest jamais lancé en cas de conflit de fusion
        # Rien n'a été poussé
        assert _git(bare, "rev-parse", "refs/heads/main") == sha_distant
        # Worktree temporaire nettoyé
        wt_lignes = [l for l in _git(local, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]
        assert len(wt_lignes) == 1

    def test_main_distant_avance_entre_temps_passe_en_conflit(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]

        sha_concurrent_box: list[str] = []

        def _avancer_remote_pendant_retest(_kwargs: dict[str, Any]) -> None:
            sha_c = _pousser_commit_concurrent(
                bare, tmp_path, "clone_race", "AUTRE.txt", "concurrent\n", "avance pendant retest"
            )
            sha_concurrent_box.append(sha_c)

        appels: list[dict[str, Any]] = []
        fin = accepter(
            cid,
            config=cfg,
            lanceur_enclume=_retest_ok_capture(appels, hook=_avancer_remote_pendant_retest),
        )

        assert fin["etat"] == "conflit"
        assert len(sha_concurrent_box) == 1
        assert _git(bare, "rev-parse", "refs/heads/main") == sha_concurrent_box[0]

    def test_retest_echoue_passe_en_echec_avec_sortie_sans_push(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]

        def _retest_ko(**_kwargs: Any) -> ResultatEnclume:
            return ResultatEnclume(
                code=1,
                ident="enc-ko-1",
                dossier=None,
                sortie="FAILED tests/test_app.py::test_merge - AssertionError: boom\n",
                erreur=None,
            )

        fin = accepter(cid, config=cfg, lanceur_enclume=_retest_ko)

        assert fin["etat"] == "echec"
        assert fin["etape_echec"] == "integration"
        assert "AssertionError: boom" in str(fin["motif_echec"])
        # Rien n'a été poussé sur origin
        assert _git(bare, "rev-parse", "refs/heads/main") == env["base_sha"]
        # La sortie est bien tracée dans journal.jsonl
        journal = lire_journal(cfg.dossier_commandes / cid)
        evts_echec = [e for e in journal if e.get("etat_nouveau") == "echec"]
        assert evts_echec and "AssertionError: boom" in evts_echec[-1]["details"]["sortie"]


class TestPushEnAttenteRepriseEtConcurrence:
    def test_ref_deplacee_pendant_retest_passe_en_echec_sans_push(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        local: Path = env["local"]

        def _deplacer_ref(_kwargs: dict[str, Any]) -> None:
            _git(local, "update-ref", ref_branche_commande(cid), env["base_sha"])

        fin = accepter(
            cid,
            config=cfg,
            lanceur_enclume=_retest_ok_capture([], hook=_deplacer_ref),
        )

        assert fin["etat"] == "echec"
        assert fin["etape_echec"] == "integration"
        assert "tête" in fin["motif_echec"].lower()
        assert _git(env["bare"], "rev-parse", "refs/heads/main") == env["base_sha"]

    def test_tuple_livraison_altere_avant_reessai_passe_en_echec_sans_push(
        self, tmp_path: Path
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        bare_off = tmp_path / "remote_tuple_off.git"

        att = accepter(
            cid,
            config=cfg,
            lanceur_enclume=_retest_ok_capture([], hook=lambda _k: bare.rename(bare_off)),
        )
        assert att["etat"] == "push_en_attente"
        bare_off.rename(bare)

        chemin_livraison = cfg.dossier_commandes / cid / "passes" / "1" / "livraison.json"
        livraison = json.loads(chemin_livraison.read_text(encoding="utf-8"))
        livraison["base_sha"] = env["head_sha"]
        ecrire_json_atomique(chemin_livraison, livraison)

        fin = reessayer(cid, config=cfg)

        assert fin["etat"] == "echec"
        assert fin["etape_echec"] == "integration"
        assert _git(bare, "rev-parse", "refs/heads/main") == env["base_sha"]

    def test_abandon_concurrent_attend_reessai_et_est_refuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        bare_off = tmp_path / "remote_concurrence_off.git"

        att = accepter(
            cid,
            config=cfg,
            lanceur_enclume=_retest_ok_capture([], hook=lambda _k: bare.rename(bare_off)),
        )
        assert att["etat"] == "push_en_attente"
        bare_off.rename(bare)

        push_entame = threading.Event()
        liberer_push = threading.Event()
        git_original = acceptation_module._git

        def _git_bloquant(depot: Path, args: list[str], *, timeout: int = 60):
            if args[:2] == ["push", "origin"]:
                push_entame.set()
                assert liberer_push.wait(timeout=10)
            return git_original(depot, args, timeout=timeout)

        monkeypatch.setattr(acceptation_module, "_git", _git_bloquant)
        resultat_reessai: list[dict[str, Any]] = []
        erreurs_abandon: list[BaseException] = []

        t_reessai = threading.Thread(target=lambda: resultat_reessai.append(reessayer(cid, config=cfg)))

        def _abandonner() -> None:
            try:
                abandonner(cid, config=cfg)
            except BaseException as exc:  # noqa: BLE001 - capturé pour assertion inter-thread
                erreurs_abandon.append(exc)

        t_reessai.start()
        assert push_entame.wait(timeout=10)
        t_abandon = threading.Thread(target=_abandonner)
        t_abandon.start()
        time.sleep(0.15)
        assert t_abandon.is_alive(), "abandonner doit attendre la réservation du réessai"

        liberer_push.set()
        t_reessai.join(timeout=10)
        t_abandon.join(timeout=10)

        assert resultat_reessai and resultat_reessai[0]["etat"] == "acceptee"
        assert len(erreurs_abandon) == 1
        assert isinstance(erreurs_abandon[0], TransitionInterdite)

    def test_push_reussi_crash_puis_main_descendant_conclut_acceptee(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        bare_off = tmp_path / "remote_crash_off.git"

        att = accepter(
            cid,
            config=cfg,
            lanceur_enclume=_retest_ok_capture([], hook=lambda _k: bare.rename(bare_off)),
        )
        merge_sha = att["merge_sha_en_attente"]
        bare_off.rename(bare)

        finaliser_original = acceptation_module._finaliser_acceptation
        monkeypatch.setattr(
            acceptation_module,
            "_finaliser_acceptation",
            lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("crash après push")),
        )
        with pytest.raises(RuntimeError, match="crash après push"):
            reessayer(cid, config=cfg)
        assert _git(bare, "rev-parse", "refs/heads/main") == merge_sha
        monkeypatch.setattr(acceptation_module, "_finaliser_acceptation", finaliser_original)

        sha_descendant = _pousser_commit_concurrent(
            bare,
            tmp_path,
            "clone_apres_crash",
            "APRES.txt",
            "suite\n",
            "avance après intégration",
        )
        fin = reessayer(cid, config=cfg)

        assert fin["etat"] == "acceptee"
        assert fin["merge_sha"] == merge_sha
        assert _git(bare, "rev-parse", "refs/heads/main") == sha_descendant

    def test_chemin_worktree_journalise_avant_git_worktree_add(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        git_original = acceptation_module._git
        ordre_verifie: list[bool] = []

        def _git_verifie_journal(depot: Path, args: list[str], *, timeout: int = 60):
            if args[:3] == ["worktree", "add", "--detach"]:
                intention = charger_intention_integration(cfg.dossier_commandes / cid, 1)
                assert intention is not None
                assert intention["worktree_chemin"] == args[3]
                ordre_verifie.append(True)
            return git_original(depot, args, timeout=timeout)

        monkeypatch.setattr(acceptation_module, "_git", _git_verifie_journal)
        fin = accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture([]))

        assert fin["etat"] == "acceptee"
        assert ordre_verifie == [True]

    def test_main_checkout_dans_worktree_sale_n_est_pas_avancee(
        self, tmp_path: Path
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        local: Path = env["local"]
        wt_main = tmp_path / "wt_main_sale"

        _git(local, "checkout", "--detach", env["base_sha"])
        _git(local, "worktree", "add", str(wt_main), "main")
        (wt_main / "NON_COMMIT.txt").write_text("travail en cours\n", encoding="utf-8")

        fin = accepter(cid, config=cfg, lanceur_enclume=_retest_ok_capture([]))

        assert fin["etat"] == "acceptee"
        assert _git(env["bare"], "rev-parse", "refs/heads/main") == fin["merge_sha"]
        assert _git(local, "rev-parse", "refs/heads/main") == env["base_sha"]
        assert fin["main_local_mis_a_jour"] is False
        assert "modifi" in str(fin["alerte_main_local"]).lower()

    def test_push_en_panne_puis_reessayer_repousse_le_meme_sha(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        local: Path = env["local"]
        bare_deplace = tmp_path / "remote_hors_ligne.git"

        def _couper_remote_pendant_retest(_kwargs: dict[str, Any]) -> None:
            bare.rename(bare_deplace)

        appels: list[dict[str, Any]] = []
        att = accepter(
            cid,
            config=cfg,
            lanceur_enclume=_retest_ok_capture(appels, hook=_couper_remote_pendant_retest),
        )

        assert att["etat"] == "push_en_attente"
        merge_sha_attente = att["merge_sha_en_attente"]
        assert isinstance(merge_sha_attente, str) and len(merge_sha_attente) == 40
        assert len(appels) == 1
        assert _git(bare_deplace, "rev-parse", "refs/heads/main") == env["base_sha"]

        # Tant que le remote est hors ligne, reessayer échoue proprement sans quitter push_en_attente
        with pytest.raises(ErreurIntegration) as exc_net:
            reessayer(cid, config=cfg)
        assert exc_net.value.code == "PUSH_ECHEC_RESEAU"
        assert etat(cid, config=cfg)["etat"] == "push_en_attente"  # type: ignore[index]

        # Rétablir le remote puis réessayer -> repousse exactement le MÊME SHA
        bare_deplace.rename(bare)
        cle_re = cle_idempotence_action(cid, att["revision"], "reessayer")
        fin = reessayer(cid, config=cfg, revision=att["revision"], cle_idempotence=cle_re)

        assert fin["etat"] == "acceptee"
        assert fin["merge_sha"] == merge_sha_attente
        assert _git(bare, "rev-parse", "refs/heads/main") == merge_sha_attente
        assert _git(local, "rev-parse", "refs/heads/main") == merge_sha_attente

        # Double clic idempotent sur reessayer avec l'ancienne révision et même clé
        fin_idem = reessayer(cid, config=cfg, revision=att["revision"], cle_idempotence=cle_re)
        assert fin_idem["etat"] == "acceptee"
        assert fin_idem["revision"] == fin["revision"]

        # Le signataire n'a été appelé qu'une seule fois (à l'acceptation initiale)
        lignes_sig = env["trace_signer"].read_text(encoding="utf-8").splitlines()
        assert len(lignes_sig) == 1

    def test_reprise_bail_expire_apres_fusion_avant_retest(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        local: Path = env["local"]
        dossier = cfg.dossier_commandes / cid

        # Préparer manuellement un crash juste après création du commit de fusion (avant retest)
        sig = signer_decision(
            commande_id=cid,
            passe=1,
            depot="trone",
            base_sha=env["base_sha"],
            head_sha=env["head_sha"],
            config=cfg,
        )
        wt = tmp_path / "wt_crash"
        _git(local, "worktree", "add", "--detach", str(wt), env["base_sha"])
        _git(wt, "merge", "--no-ff", "--no-commit", env["head_sha"])
        _git(wt, "commit", "--no-gpg-sign", "-m", f"Nouvelle vue Commandes ({cid})")
        merge_sha_existant = _git(wt, "rev-parse", "HEAD")
        _git(local, "update-ref", ref_integration_commande(cid), merge_sha_existant)
        _git(local, "worktree", "remove", "--force", str(wt))
        _git(local, "worktree", "prune")

        intention = construire_intention_initiale(
            commande_id=cid,
            numero_passe=1,
            depot="trone",
            base_sha_livree=env["base_sha"],
            head_sha=env["head_sha"],
            signature=sig,
        )
        intention["etape"] = "fusion_faite"
        intention["base_remote_sha"] = env["base_sha"]
        intention["merge_sha"] = merge_sha_existant

        transitionner(
            cfg.dossier_commandes,
            cid,
            Etat.INTEGRATION,
            revision_attendue=env["commande"]["revision"],
            action="accepter",
            fichiers_resultat={
                chemin_signature_acceptation(dossier, 1): sig,
                chemin_intention_integration(dossier, 1): intention,
            },
        )
        # Poser un bail expiré
        acquerir_bail(
            dossier,
            cid,
            Etat.INTEGRATION,
            duree_s=10,
            maintenant=datetime.now(PARIS) - timedelta(minutes=10),
        )

        # Détection de bail expiré -> interrompue (etape_interrompue = integration)
        vue = etat(cid, config=cfg)
        assert isinstance(vue, dict)
        assert vue["etat"] == "interrompue"
        assert vue["etape_interrompue"] == "integration"

        # Reprendre : ne recrée pas de fusion, exécute le retest sur merge_sha_existant et pousse
        appels: list[dict[str, Any]] = []
        fin = reprendre(cid, config=cfg, lanceur_enclume=_retest_ok_capture(appels))
        assert fin["etat"] == "acceptee"
        assert fin["merge_sha"] == merge_sha_existant
        assert len(appels) == 1
        assert appels[0]["sources"][0].ref == merge_sha_existant
        assert _git(bare, "rev-parse", "refs/heads/main") == merge_sha_existant

    def test_reprise_bail_expire_apres_push_verifie_remote_sans_repousser_ni_retester(
        self, tmp_path: Path
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        local: Path = env["local"]
        dossier = cfg.dossier_commandes / cid

        sig = signer_decision(
            commande_id=cid,
            passe=1,
            depot="trone",
            base_sha=env["base_sha"],
            head_sha=env["head_sha"],
            config=cfg,
        )
        wt = tmp_path / "wt_crash2"
        _git(local, "worktree", "add", "--detach", str(wt), env["base_sha"])
        _git(wt, "merge", "--no-ff", "--no-commit", env["head_sha"])
        _git(wt, "commit", "--no-gpg-sign", "-m", f"Nouvelle vue Commandes ({cid})")
        merge_sha_pousse = _git(wt, "rev-parse", "HEAD")
        _git(local, "update-ref", ref_integration_commande(cid), merge_sha_pousse)
        _git(local, "worktree", "remove", "--force", str(wt))
        _git(local, "worktree", "prune")
        # Simuler que le push avait DÉJÀ réussi juste avant la coupure !
        _git(local, "push", "origin", f"{merge_sha_pousse}:refs/heads/main")

        intention = construire_intention_initiale(
            commande_id=cid,
            numero_passe=1,
            depot="trone",
            base_sha_livree=env["base_sha"],
            head_sha=env["head_sha"],
            signature=sig,
        )
        intention["etape"] = "retest_reussi"
        intention["base_remote_sha"] = env["base_sha"]
        intention["merge_sha"] = merge_sha_pousse
        intention["retest"] = {"merge_sha": merge_sha_pousse, "reussi": True, "statut": "reussi", "code": 0}
        intention["push_effectue"] = False  # Crash juste avant de mettre à jour le journal

        transitionner(
            cfg.dossier_commandes,
            cid,
            Etat.INTEGRATION,
            revision_attendue=env["commande"]["revision"],
            action="accepter",
            fichiers_resultat={
                chemin_signature_acceptation(dossier, 1): sig,
                chemin_intention_integration(dossier, 1): intention,
            },
        )
        acquerir_bail(
            dossier,
            cid,
            Etat.INTEGRATION,
            duree_s=10,
            maintenant=datetime.now(PARIS) - timedelta(minutes=10),
        )

        # Appel direct à reprendre() : récupère le bail expiré puis reprend sans retester ni repousser
        appels: list[dict[str, Any]] = []
        fin = reprendre(cid, config=cfg, lanceur_enclume=_retest_ok_capture(appels))

        assert fin["etat"] == "acceptee"
        assert fin["merge_sha"] == merge_sha_pousse
        assert appels == []  # Retest déjà fait -> 0 appel !
        assert _git(bare, "rev-parse", "refs/heads/main") == merge_sha_pousse
        assert _git(local, "rev-parse", "refs/heads/main") == merge_sha_pousse

    def test_double_acceptation_simultanee_une_seule_reussit(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]

        appels: list[dict[str, Any]] = []
        barriere = threading.Barrier(2)
        resultats: list[dict[str, Any]] = []
        erreurs: list[ErreurAtelier] = []
        verrou_res = threading.Lock()

        def _retest_lent(**kwargs: Any) -> ResultatEnclume:
            appels.append(kwargs)
            time.sleep(0.25)
            return ResultatEnclume(code=0, ident="enc-sim", dossier=None, sortie="ok\n", erreur=None)

        def _travailleur() -> None:
            barriere.wait()
            try:
                res = accepter(cid, config=cfg, lanceur_enclume=_retest_lent)
                with verrou_res:
                    resultats.append(res)
            except ErreurAtelier as exc:
                with verrou_res:
                    erreurs.append(exc)

        t1 = threading.Thread(target=_travailleur)
        t2 = threading.Thread(target=_travailleur)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert len(resultats) == 1
        assert resultats[0]["etat"] == "acceptee"
        assert len(erreurs) == 1
        assert isinstance(erreurs[0], TransitionInterdite)
        # Signataire et retest exécutés exactement une seule fois
        assert len(appels) == 1
        assert len(env["trace_signer"].read_text(encoding="utf-8").splitlines()) == 1

    def test_double_acceptation_meme_cle_idempotence_sans_double_effet(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        rev = env["commande"]["revision"]
        cle = cle_idempotence_action(cid, rev, "accepter")

        appels: list[dict[str, Any]] = []
        barriere = threading.Barrier(2)
        resultats: list[dict[str, Any]] = []
        verrou_res = threading.Lock()

        def _retest_lent(**kwargs: Any) -> ResultatEnclume:
            appels.append(kwargs)
            time.sleep(0.2)
            return ResultatEnclume(code=0, ident="enc-idem", dossier=None, sortie="ok\n", erreur=None)

        def _travailleur() -> None:
            barriere.wait()
            res = accepter(cid, config=cfg, revision=rev, cle_idempotence=cle, lanceur_enclume=_retest_lent)
            with verrou_res:
                resultats.append(res)

        t1 = threading.Thread(target=_travailleur)
        t2 = threading.Thread(target=_travailleur)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert len(resultats) == 2
        assert all(r["etat"] == "acceptee" for r in resultats)
        assert resultats[0]["merge_sha"] == resultats[1]["merge_sha"]
        assert len(appels) == 1
        assert len(env["trace_signer"].read_text(encoding="utf-8").splitlines()) == 1

    def test_reprise_bail_expire_avant_fusion_nettoie_worktree_residuel(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        local: Path = env["local"]
        dossier = cfg.dossier_commandes / cid

        sig = signer_decision(
            commande_id=cid,
            passe=1,
            depot="trone",
            base_sha=env["base_sha"],
            head_sha=env["head_sha"],
            config=cfg,
        )
        # Simuler un worktree laissé en plan par un crash avant commit de fusion
        wt_stale = tmp_path / "wt_residuel"
        _git(local, "worktree", "add", "--detach", str(wt_stale), env["base_sha"])

        intention = construire_intention_initiale(
            commande_id=cid,
            numero_passe=1,
            depot="trone",
            base_sha_livree=env["base_sha"],
            head_sha=env["head_sha"],
            signature=sig,
        )
        intention["worktree_chemin"] = str(wt_stale)

        transitionner(
            cfg.dossier_commandes,
            cid,
            Etat.INTEGRATION,
            revision_attendue=env["commande"]["revision"],
            action="accepter",
            fichiers_resultat={
                chemin_signature_acceptation(dossier, 1): sig,
                chemin_intention_integration(dossier, 1): intention,
            },
        )
        acquerir_bail(
            dossier,
            cid,
            Etat.INTEGRATION,
            duree_s=10,
            maintenant=datetime.now(PARIS) - timedelta(minutes=10),
        )

        appels: list[dict[str, Any]] = []
        fin = reprendre(cid, config=cfg, lanceur_enclume=_retest_ok_capture(appels))

        assert fin["etat"] == "acceptee"
        assert not wt_stale.exists()
        assert len(appels) == 1
        assert _git(bare, "rev-parse", "refs/heads/main") == fin["merge_sha"]
        wt_lignes = [l for l in _git(local, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]
        assert len(wt_lignes) == 1

    def test_reessayer_push_en_attente_passe_en_conflit_si_remote_a_avance(
        self, tmp_path: Path
    ) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        bare: Path = env["bare"]
        bare_off = tmp_path / "remote_off.git"

        att = accepter(
            cid,
            config=cfg,
            lanceur_enclume=_retest_ok_capture([], hook=lambda _k: bare.rename(bare_off)),
        )
        assert att["etat"] == "push_en_attente"

        # Rétablir le remote et y pousser un autre commit avant reessayer
        bare_off.rename(bare)
        sha_autre = _pousser_commit_concurrent(
            bare, tmp_path, "clone_pendant_panne", "AUTRE2.txt", "avance\n", "commit pendant panne"
        )

        fin = reessayer(cid, config=cfg)
        assert fin["etat"] == "conflit"
        assert _git(bare, "rev-parse", "refs/heads/main") == sha_autre

    def test_retest_acceptation_envoie_voisins_et_enregistre_sha(self, tmp_path: Path) -> None:
        env = _preparer_env_acceptation(tmp_path)
        cfg: Config = env["config"]
        cid: str = env["commande_id"]
        local: Path = env["local"]

        # Préparer un dépôt voisin git et l'ajouter à depots.toml puis recharger la config
        voisin = tmp_path / "calculateur"
        voisin.mkdir()
        _git(voisin, "init", "-b", "main")
        _configurer_git_local(voisin)
        (voisin / "calc.py").write_text("X = 42\n", encoding="utf-8")
        _git(voisin, "add", ".")
        _git(voisin, "commit", "-m", "init voisin")
        sha_voisin = _git(voisin, "rev-parse", "HEAD")

        depots_toml = cfg.fichier_depots
        depots_toml.write_text(
            depots_toml.read_text(encoding="utf-8")
            + f'\n[depots.trone.voisins]\ncalculateur = "{voisin}"\n',
            encoding="utf-8",
        )
        cfg_avec_voisins = charger_config(env["config_path"])

        appels: list[dict[str, Any]] = []
        fin = accepter(cid, config=cfg_avec_voisins, lanceur_enclume=_retest_ok_capture(appels))

        assert fin["etat"] == "acceptee"
        assert len(appels) == 1
        assert appels[0]["commande"] == "cd trone && pytest -q"
        sources = appels[0]["sources"]
        assert len(sources) == 2
        assert sources[0].depot == local.resolve()
        assert sources[0].ref == fin["merge_sha"]
        assert sources[0].cible == "trone"
        assert sources[1].depot == voisin.resolve()
        assert sources[1].ref == sha_voisin
        assert sources[1].cible == "calculateur"

        intention = charger_intention_integration(cfg_avec_voisins.dossier_commandes / cid, 1)
        assert intention is not None
        assert intention["retest"]["voisins"] == {"calculateur": sha_voisin}
        journal = lire_journal(cfg_avec_voisins.dossier_commandes / cid)
        assert journal[-1]["details"]["voisins"] == {"calculateur": sha_voisin}

