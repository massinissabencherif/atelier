"""Tests TDD pour verification.py (Enclume + Banc), livraison.py (carte + MD) et mesures.py (section 6)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from atelier.branches import creer_branche_commande, tete_main
from atelier.config import Config, DepotDeclare, LimitesDepot, VoisinDepot
from atelier.erreurs import ConfigurationInvalide, ErreurBranche, ErreurVerification
from atelier.livraison import (
    construire_carte_livraison,
    construire_contexte_livraison,
    rendre_livraison_markdown,
)
from atelier.mesures import aggreger_mesures, calculer_mesures_commande, centile
from atelier.verification import (
    ResultatEnclume,
    executer_banc,
    executer_enclume,
    tronquer_sortie,
    verifier_passe,
)


def _git(depot: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(depot), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@atelier.local")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "tag.gpgsign", "false")
    (path / "app.py").write_text("print(1)\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")
    return path


def _depot_exemple(chemin: Path, *, cartouche: str | None = None) -> DepotDeclare:
    return DepotDeclare(
        nom="trone",
        chemin=chemin,
        visibilite="public",
        tests={"unit": "pytest -q", "rapide": "pytest -q -m fast"},
        image="enclume-python",
        reseau="paquets",
        limites=LimitesDepot(duree_s=300, memoire_mo=1024, cpus=2.0),
        cartouche=cartouche,
    )


def _config_minimale(tmp_path: Path, depot: DepotDeclare, *, binaire_banc: str = "banc") -> Config:
    return Config(
        dossier_commandes=tmp_path / "commandes",
        chemin_archives=tmp_path / "archives",
        hub=tmp_path / "hub",
        binaire_claude="claude",
        url_vigie="http://127.0.0.1:8765/api/usage",
        fichier_depots=tmp_path / "depots.toml",
        fichier_idees=tmp_path / "idees.jsonl",
        delai_architecte_s=30,
        bail_duree_s=60,
        depots={depot.nom: depot},
        cartouches_connues=("tests-python",),
        binaire_banc=binaire_banc,
    )


class TestVerificationEnclumeEtBanc:
    def test_tronquer_sortie(self) -> None:
        court, flag = tronquer_sortie("ok", limite=100)
        assert court == "ok" and flag is False
        long_txt = "A" * 500 + "B" * 500
        tronq, flag2 = tronquer_sortie(long_txt, limite=200)
        assert flag2 is True
        assert len(tronq) <= 200
        assert "tronquée" in tronq

    def test_enclume_passe_parametres_exacts_et_reussit(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo")
        _, sha0 = creer_branche_commande(repo, "cmd-v1")
        depot = _depot_exemple(repo, cartouche=None)
        appels: list[dict[str, Any]] = []

        def _faux_enclume(**kwargs: Any) -> ResultatEnclume:
            appels.append(kwargs)
            return ResultatEnclume(
                code=0,
                ident="enc-42",
                dossier=None,
                sortie="12 passed in 0.4s\n",
                erreur=None,
            )

        res = executer_enclume(
            commande_id="cmd-v1",
            depot=depot,
            plan={"tests": "unit"},
            head_sha_attendu=sha0,
            lanceur_enclume=_faux_enclume,
        )
        assert len(appels) == 1
        assert appels[0]["commande"] == "pytest -q"
        assert appels[0]["image"] == "enclume-python"
        assert appels[0]["reseau"] == "paquets"
        assert appels[0]["duree_s"] == 300
        assert appels[0]["memoire_mo"] == 1024
        assert appels[0]["cpus"] == 2.0
        assert appels[0]["sources"][0].depot == repo
        assert appels[0]["sources"][0].ref == "atelier/cmd-v1"
        assert appels[0]["sources"][0].cible == "."

        assert res["statut"] == "reussi"
        assert res["reussi"] is True
        assert res["code"] == 0
        assert res["infrastructure_en_echec"] is False
        assert res["ident_enclume"] == "enc-42"
        assert res["erreur"] is None
        assert res["voisins"] == {}

    def test_enclume_avec_voisins_sources_cibles_cd_et_sha(self, tmp_path: Path) -> None:
        repo_banc = _init_repo(tmp_path / "banc")
        repo_calc = _init_repo(tmp_path / "calculateur")
        # Placer le voisin calculateur sur une branche courante distincte de main
        _git(repo_calc, "checkout", "-b", "branche-locale")
        (repo_calc / "calc.py").write_text("VAL = 2\n", encoding="utf-8")
        _git(repo_calc, "add", "calc.py")
        _git(repo_calc, "commit", "-m", "commit sur branche locale")
        sha_calc_main = _git(repo_calc, "rev-parse", "main")
        sha_calc = _git(repo_calc, "rev-parse", "HEAD")
        assert sha_calc != sha_calc_main

        repo_encl = _init_repo(tmp_path / "enclume")
        sha_encl = _git(repo_encl, "rev-parse", "HEAD")
        _, sha_banc = creer_branche_commande(repo_banc, "cmd-voisins")

        depot = DepotDeclare(
            nom="banc",
            chemin=repo_banc,
            visibilite="public",
            tests={"unit": "pytest -q"},
            image="python",
            reseau="paquets",
            limites=LimitesDepot(duree_s=300, memoire_mo=1024, cpus=1.0),
            voisins={
                "enclume": VoisinDepot(nom="enclume", chemin=repo_encl, visibilite="public"),
                "calculateur": VoisinDepot(nom="calculateur", chemin=repo_calc, visibilite="public"),
            },
        )

        appels: list[dict[str, Any]] = []

        def _faux_enclume(**kwargs: Any) -> ResultatEnclume:
            appels.append(kwargs)
            return ResultatEnclume(code=0, ident="enc-v", dossier=None, sortie="5 passed\n", erreur=None)

        cfg = _config_minimale(tmp_path, depot)
        verif = verifier_passe(
            config=cfg,
            commande_id="cmd-voisins",
            depot=depot,
            plan={"tests": "unit"},
            numero_passe=1,
            base_sha=sha_banc,
            head_sha=sha_banc,
            lanceur_enclume=_faux_enclume,
        )

        assert len(appels) == 1
        assert appels[0]["commande"] == "cd banc && pytest -q"
        sources = appels[0]["sources"]
        assert len(sources) == 3
        assert sources[0].depot == repo_banc
        assert sources[0].ref == "atelier/cmd-voisins"
        assert sources[0].cible == "banc"
        assert sources[1].depot == repo_calc
        assert sources[1].ref == sha_calc
        assert sources[1].cible == "calculateur"
        assert sources[2].depot == repo_encl
        assert sources[2].ref == sha_encl
        assert sources[2].cible == "enclume"

        attendu_voisins = {"calculateur": sha_calc, "enclume": sha_encl}
        assert verif["tests"]["voisins"] == attendu_voisins
        assert verif["voisins"] == attendu_voisins
        assert verif["tests"]["commande"] == "cd banc && pytest -q"

    def test_enclume_voisin_sans_commit_ou_prive_avec_paquets_refuse(self, tmp_path: Path) -> None:
        repo_banc = _init_repo(tmp_path / "banc")
        _, sha_banc = creer_branche_commande(repo_banc, "cmd-v-err")

        # 1. Voisin git vide (HEAD introuvable)
        repo_vide = tmp_path / "vide"
        repo_vide.mkdir()
        _git(repo_vide, "init", "-b", "main")
        depot_vide = DepotDeclare(
            nom="banc",
            chemin=repo_banc,
            visibilite="public",
            tests={"unit": "pytest -q"},
            image="python",
            reseau="aucun",
            limites=LimitesDepot(),
            voisins={"vide": VoisinDepot(nom="vide", chemin=repo_vide, visibilite="public")},
        )
        with pytest.raises(ErreurVerification) as exc_head:
            executer_enclume(
                commande_id="cmd-v-err",
                depot=depot_vide,
                plan={"tests": "unit"},
                head_sha_attendu=sha_banc,
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "id", None, "ok", None),
            )
        assert exc_head.value.code == "VOISIN_HEAD_INTROUVABLE"
        assert "vide" in exc_head.value.message

        # 2. Défense en profondeur : voisin privé + réseau paquets construit en Python
        repo_prive = _init_repo(tmp_path / "prive")
        depot_prive_v = DepotDeclare(
            nom="banc",
            chemin=repo_banc,
            visibilite="public",
            tests={"unit": "pytest -q"},
            image="python",
            reseau="paquets",
            limites=LimitesDepot(),
            voisins={"secret": VoisinDepot(nom="secret", chemin=repo_prive, visibilite="prive")},
        )
        with pytest.raises(ConfigurationInvalide):
            executer_enclume(
                commande_id="cmd-v-err",
                depot=depot_prive_v,
                plan={"tests": "unit"},
                head_sha_attendu=sha_banc,
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "id", None, "ok", None),
            )

    def test_distinction_echec_tests_vs_panne_infrastructure(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo")
        _, sha0 = creer_branche_commande(repo, "cmd-v2")
        depot = _depot_exemple(repo)

        # 1. Échec des tests (code=1, erreur=None)
        res_tests_ko = executer_enclume(
            commande_id="cmd-v2",
            depot=depot,
            plan={"tests": "unit"},
            head_sha_attendu=sha0,
            lanceur_enclume=lambda **_kw: ResultatEnclume(
                code=1, ident="enc-ko", dossier=None, sortie="FAILED test_x.py", erreur=None
            ),
        )
        assert res_tests_ko["statut"] == "echec_tests"
        assert res_tests_ko["reussi"] is False
        assert res_tests_ko["code"] == 1
        assert res_tests_ko["infrastructure_en_echec"] is False
        assert res_tests_ko["erreur"] is None

        # 2. Panne d'infrastructure Enclume (erreur renseignée, code=None)
        res_infra = executer_enclume(
            commande_id="cmd-v2",
            depot=depot,
            plan={"tests": "unit"},
            head_sha_attendu=sha0,
            lanceur_enclume=lambda **_kw: ResultatEnclume(
                code=None, ident=None, dossier=None, sortie="", erreur="Connexion VPS refusée"
            ),
        )
        assert res_infra["statut"] == "infrastructure_en_echec"
        assert res_infra["reussi"] is False
        assert res_infra["code"] is None
        assert res_infra["infrastructure_en_echec"] is True
        assert "VPS" in str(res_infra["erreur"])

    def test_enclume_refuse_si_branche_a_bouge(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo")
        creer_branche_commande(repo, "cmd-v3")
        depot = _depot_exemple(repo)

        with pytest.raises(ErreurBranche) as exc:
            executer_enclume(
                commande_id="cmd-v3",
                depot=depot,
                plan={"tests": "unit"},
                head_sha_attendu="a" * 40,
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "id", None, "ok", None),
            )
        assert exc.value.code == "BRANCHE_COURSE"

    def test_banc_hors_v1_sans_cartouche_et_comparer_avec_cartouche(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo")
        sha_main = tete_main(repo)
        creer_branche_commande(repo, "cmd-b1")

        # Sans cartouche → non_applicable
        depot_sans = _depot_exemple(repo, cartouche=None)
        cfg_sans = _config_minimale(tmp_path, depot_sans)
        verif_sans = verifier_passe(
            config=cfg_sans,
            commande_id="cmd-b1",
            depot=depot_sans,
            plan={"tests": "unit"},
            numero_passe=1,
            base_sha=sha_main,
            head_sha=sha_main,
            lanceur_enclume=lambda **_kw: ResultatEnclume(0, "e1", None, "ok", None),
        )
        assert verif_sans["banc"]["statut"] == "non_applicable"
        assert verif_sans["banc"]["cartouche"] is None

        # Avec cartouche → lance faux binaire `banc comparer`
        faux_banc = tmp_path / "faux_banc"
        trace_banc = tmp_path / "banc_trace.json"
        faux_banc.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"open({str(trace_banc)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n"
            'print(json.dumps({"verdict": "meilleur", "score": 0.95}))\n',
            encoding="utf-8",
        )
        faux_banc.chmod(0o755)

        depot_avec = _depot_exemple(repo, cartouche="tests-python")
        cfg_avec = _config_minimale(tmp_path, depot_avec, binaire_banc=str(faux_banc))
        res_banc = executer_banc(
            config=cfg_avec,
            commande_id="cmd-b1",
            depot=depot_avec,
            ref_champion=sha_main,
            ref_candidat="atelier/cmd-b1",
        )
        assert res_banc["statut"] == "ok"
        assert res_banc["cartouche"] == "tests-python"
        assert res_banc["verdict"] == "meilleur"
        argv_recus = json.loads(trace_banc.read_text(encoding="utf-8"))
        assert argv_recus[0] == "comparer"
        assert "--cartouche" in argv_recus and "tests-python" in argv_recus
        assert "--champion" in argv_recus and sha_main in argv_recus
        assert "--candidat" in argv_recus and "atelier/cmd-b1" in argv_recus


class TestLivraisonEtMesures:
    def test_carte_livraison_et_markdown_complets(self) -> None:
        cmd = {"id": "cmd-1", "titre": "Onglet Commandes", "depot": "trone", "voie": "normale", "passes_count": 1}
        etat_passe = {
            "passe": 1,
            "branche": "atelier/cmd-1",
            "base_sha": "1111" * 10,
            "head_sha": "2222" * 10,
            "taches": [
                {
                    "index": 1,
                    "titre": "Ajouter vue",
                    "agent_effectif": "antigravity",
                    "bascule_quota": False,
                    "fichiers_modifies": ["src/app.py"],
                    "duree_s": 12.0,
                    "jetons": 5000,
                }
            ],
            "relecture": {"agent_effectif": "codex", "bloquants": 0, "duree_s": 6.0, "jetons": 2000},
            "correction": None,
            "durees_etapes_s": {"plan": 2.0, "fabrication": 12.0, "relecture": 6.0, "correction": 0.0},
            "jetons_par_agent": {"antigravity": 5000, "codex": 2000},
        }
        verif = {
            "tests": {
                "nom": "unit",
                "commande": "pytest -q",
                "image": "enclume-python",
                "reseau": "paquets",
                "statut": "reussi",
                "reussi": True,
                "code": 0,
                "duree_s": 3.5,
                "sortie": "10 passed",
                "sortie_tronquee": False,
                "infrastructure_en_echec": False,
                "erreur": None,
            },
            "banc": {"statut": "non_applicable", "cartouche": None, "verdict": None},
            "duree_totale_s": 3.5,
        }
        arch = {
            "schema_version": 1,
            "resume": "Tout est vert et conforme.",
            "points_attention": ["Aucun."],
            "verdict_architecte": "pret",
            "recommandation": "Accepter.",
        }
        ctx = construire_contexte_livraison(commande=cmd, etat_passe=etat_passe, verification=verif)
        assert ctx["branche"] == "atelier/cmd-1"

        carte = construire_carte_livraison(
            commande=cmd,
            etat_passe=etat_passe,
            verification=verif,
            livraison_architecte=arch,
            duree_livraison_s=1.5,
        )
        assert carte["branche"] == "atelier/cmd-1"
        assert carte["head_sha"] == "2222" * 10
        assert carte["nombre_passes"] == 1
        assert carte["apercu_autorise"] is True
        assert carte["jetons_par_agent"] == {"antigravity": 5000, "codex": 2000}
        assert carte["durees_par_etape_s"]["verification"] == 3.5
        assert carte["durees_par_etape_s"]["livraison"] == 1.5

        md = rendre_livraison_markdown(carte)
        assert "Onglet Commandes" in md
        assert "atelier/cmd-1" in md
        assert "Tout est vert et conforme." in md
        assert "10 passed" in md
        assert "Dépôts voisins" not in md

    def test_carte_et_resume_affichent_sha_voisins(self) -> None:
        sha_calc = "a" * 40
        sha_encl = "b" * 40
        cmd = {"id": "cmd-v", "titre": "Tests banc", "depot": "banc", "voie": "rapide", "passes_count": 1}
        etat_passe = {
            "passe": 1,
            "branche": "atelier/cmd-v",
            "base_sha": "1" * 40,
            "head_sha": "2" * 40,
            "taches": [],
            "relecture": {"agent_effectif": "codex", "bloquants": 0, "duree_s": 2.0, "jetons": 500},
            "correction": None,
            "durees_etapes_s": {"fabrication": 5.0},
            "jetons_par_agent": {"codex": 500},
        }
        verif = {
            "voisins": {"calculateur": sha_calc, "enclume": sha_encl},
            "tests": {
                "nom": "unit",
                "commande": "cd banc && pytest -q",
                "image": "python",
                "reseau": "paquets",
                "statut": "reussi",
                "reussi": True,
                "code": 0,
                "duree_s": 2.5,
                "sortie": "4 passed",
                "sortie_tronquee": False,
                "infrastructure_en_echec": False,
                "erreur": None,
                "voisins": {"calculateur": sha_calc, "enclume": sha_encl},
            },
            "banc": {"statut": "non_applicable", "cartouche": None, "verdict": None},
            "duree_totale_s": 2.5,
        }
        arch = {
            "schema_version": 1,
            "resume": "OK avec voisins.",
            "points_attention": [],
            "verdict_architecte": "pret",
            "recommandation": "Accepter.",
        }
        ctx = construire_contexte_livraison(commande=cmd, etat_passe=etat_passe, verification=verif)
        assert ctx["tests"]["voisins"] == {"calculateur": sha_calc, "enclume": sha_encl}

        carte = construire_carte_livraison(
            commande=cmd,
            etat_passe=etat_passe,
            verification=verif,
            livraison_architecte=arch,
        )
        assert carte["tests"]["voisins"] == {"calculateur": sha_calc, "enclume": sha_encl}

        md = rendre_livraison_markdown(carte)
        assert "Dépôts voisins" in md
        assert f"`calculateur` @ `{sha_calc}`" in md
        assert f"`enclume` @ `{sha_encl}`" in md

    def test_mesures_commande_et_agregation_mediane_p90_taux_echec(self, tmp_path: Path) -> None:
        dossier = tmp_path / "cmd-m1"
        (dossier / "passes" / "1").mkdir(parents=True)
        (dossier / "passes" / "1" / "etat_passe.json").write_text(
            json.dumps({"jetons_par_agent": {"antigravity": 3000, "codex": 1500}}),
            encoding="utf-8",
        )
        cmd = {
            "id": "cmd-m1",
            "depot": "trone",
            "voie": "normale",
            "etat": "livree",
            "passes_count": 1,
            "base_sha": "aaa",
            "head_sha": "bbb",
            "merge_sha": None,
            "remarques_renvoi": [],
            "historique_etats": [
                {"etat": "spec_en_cours", "ts": "2026-12-18T10:00:00+01:00"},
                {"etat": "spec_proposee", "ts": "2026-12-18T10:00:30+01:00"},
                {"etat": "en_attente", "ts": "2026-12-18T10:05:30+01:00"},
                {"etat": "en_fabrication", "ts": "2026-12-18T10:06:00+01:00"},
                {"etat": "verification", "ts": "2026-12-18T10:10:00+01:00"},
                {"etat": "livree", "ts": "2026-12-18T10:11:00+01:00"},
            ],
        }
        mes = calculer_mesures_commande(cmd, dossier)
        assert mes["duree_par_etat_s"]["spec_en_cours"] == 30.0
        assert mes["duree_par_etat_s"]["spec_proposee"] == 300.0
        assert mes["temps_attente_massi_s"]["spec_proposee"] == 300.0
        assert mes["temps_attente_massi_s"]["livree"] is None
        assert mes["jetons_par_agent"] == {"antigravity": 3000, "codex": 1500}
        assert mes["accepte_premier_passage"] is None

        assert centile([10.0, 20.0, 30.0, 40.0, 100.0], 50.0) == 30.0
        assert centile([10.0, 20.0, 30.0, 40.0, 100.0], 90.0) == 76.0

        ag = aggreger_mesures(
            [
                {"etat": "acceptee", "accepte_premier_passage": True, "raisons_echec": [], "duree_totale_s": 100.0, "duree_par_etat_s": {"en_fabrication": 60.0}, "jetons_par_agent": {"antigravity": 1000}},
                {"etat": "echec", "accepte_premier_passage": None, "raisons_echec": [{"motif": "boom"}], "duree_totale_s": 200.0, "duree_par_etat_s": {"en_fabrication": 120.0}, "jetons_par_agent": {"antigravity": 500}},
                {"etat": "acceptee", "accepte_premier_passage": False, "raisons_echec": [], "duree_totale_s": 300.0, "duree_par_etat_s": {"en_fabrication": 180.0}, "jetons_par_agent": {"codex": 800}},
            ]
        )
        assert ag["total"] == 3
        assert ag["taux_echec"] == round(1 / 3, 4)
        assert ag["taux_accepte_premier_passage"] == 0.5
        assert ag["duree_totale_mediane_s"] == 200.0
        assert ag["duree_totale_p90_s"] == 280.0
        assert ag["jetons_par_agent_total"] == {"antigravity": 1500, "codex": 800}


class TestRevalidationExecution:
    """Relecture Codex : la validation de la configuration est rejouée juste avant l'Enclume."""

    def _executer(self, depot: DepotDeclare, sha: str) -> list[dict[str, Any]]:
        appels: list[dict[str, Any]] = []

        def _faux(**kw: Any) -> ResultatEnclume:
            appels.append(kw)
            return ResultatEnclume(0, "id", None, "ok", None)

        executer_enclume(
            commande_id="cmd-rv", depot=depot, plan={"tests": "unit"},
            head_sha_attendu=sha, lanceur_enclume=_faux,
        )
        return appels

    def _depot(self, repo: Path, **kw: Any) -> DepotDeclare:
        base: dict[str, Any] = dict(
            nom="banc", chemin=repo, visibilite="public", tests={"unit": "pytest -q"},
            image="python", reseau="paquets", limites=LimitesDepot(),
        )
        base.update(kw)
        return DepotDeclare(**base)

    def test_depot_principal_prive_avec_paquets_refuse(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "banc")
        _, sha = creer_branche_commande(repo, "cmd-rv")
        with pytest.raises(ConfigurationInvalide):
            self._executer(self._depot(repo, visibilite="prive"), sha)

    def test_nom_de_depot_avec_metacaracteres_refuse(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "banc")
        _, sha = creer_branche_commande(repo, "cmd-rv")
        calc = _init_repo(tmp_path / "calc")
        depot = self._depot(
            repo, nom="banc;touch x", reseau="aucun",
            voisins={"calc": VoisinDepot(nom="calc", chemin=calc)},
        )
        with pytest.raises(ConfigurationInvalide):
            self._executer(depot, sha)

    def test_voisin_sous_dossier_git_refuse(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "banc")
        _, sha = creer_branche_commande(repo, "cmd-rv")
        calc = _init_repo(tmp_path / "calc")
        sous = calc / "sous"
        sous.mkdir()
        depot = self._depot(repo, voisins={"calc": VoisinDepot(nom="calc", chemin=sous)})
        with pytest.raises(ConfigurationInvalide):
            self._executer(depot, sha)

    def test_cle_et_nom_de_voisin_discordants_refuses(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "banc")
        _, sha = creer_branche_commande(repo, "cmd-rv")
        calc = _init_repo(tmp_path / "calc")
        depot = self._depot(repo, voisins={"calc": VoisinDepot(nom="autre", chemin=calc)})
        with pytest.raises(ConfigurationInvalide):
            self._executer(depot, sha)

    def test_voisins_en_doublon_refuses(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "banc")
        _, sha = creer_branche_commande(repo, "cmd-rv")
        calc = _init_repo(tmp_path / "calc")
        depot = self._depot(repo, voisins={
            "calc": VoisinDepot(nom="calc", chemin=calc),
            "calc2": VoisinDepot(nom="calc2", chemin=calc),
        })
        with pytest.raises(ConfigurationInvalide):
            self._executer(depot, sha)
