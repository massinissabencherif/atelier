"""Tests TDD de bout en bout pour la fabrication (livraison 2).

Couvre tous les critères d'acceptation :
- plan normal après spec validée (avec bail) ;
- quotas > 70 % → bascule d'agent, les deux > 70 % → en_attente ;
- Vigie injoignable → en_attente (« quotas inconnus ») ;
- délégation hors fichiers_autorises → échec sans avance de la branche ;
- course sur atelier/<id> (tête bougée) → refus CAS ;
- relecture bloquants=2 → une passe de correction, pas deux ;
- verdict relecture absent → bloquants=inconnu, pas de passe de correction ;
- Enclume en panne d'infrastructure ≠ tests échoués ;
- livraison complète écrite (livraison.json, livraison.md, mesures.json, Archives valides) ;
- bail perdu en cours de fabrication → rien n'avance ;
- reprise après interrompue à la tâche en cours (sans rejouer la tâche 1) ;
- renvoyer(id, remarque) → passe N+1 depuis le dernier head_sha avec tâche de correction.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from archives.registre import Registre

from atelier.branches import resoudre_ref, tete_main
from atelier.config import charger_config
from atelier.erreurs import BailPerdu, ErreurDelegation
from atelier.fabrication import analyser_verdict_relecture, lire_resultat_delegation
from atelier.etats import Etat
from atelier.noyau import (
    attendre_etape,
    commander,
    etat,
    executer_etape,
    lancer_fabrication,
    reessayer,
    renvoyer,
    reprendre,
    valider_spec,
)
from atelier.stockage import (
    BAIL_STATUT_ACTIF,
    acquerir_bail,
    ecrire_json_atomique,
    horodatage_iso,
    lire_bail,
    lire_commande,
    processus_vivant,
)
from atelier.verification import ResultatEnclume
from tests.conftest import (
    creer_faux_claude,
    livraison_valide_exemple,
    plan_valide_exemple,
    spec_valide_exemple,
)

PARIS = ZoneInfo("Europe/Paris")

FAUX_IA_DELEGUE_SCRIPT = """#!{python}
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

cfg_path = Path({chemin_scenario!r})
trace_path = Path({chemin_trace!r})
rapports_dir = Path({dossier_rapports!r})
rapports_dir.mkdir(parents=True, exist_ok=True)

parser = argparse.ArgumentParser(prog="ia-delegue")
parser.add_argument("agent")
parser.add_argument("--chantier", required=True)
parser.add_argument("--titre", required=True)
parser.add_argument("--consigne", required=True)
parser.add_argument("--repo", required=True)
parser.add_argument("--depuis", default=None)
parser.add_argument("--delai", default="30m")
parser.add_argument("--lecture", action="store_true")
args = parser.parse_args()

# Numéro d'appel persistant
compteur_path = cfg_path.parent / "ia_delegue_count.txt"
idx = int(compteur_path.read_text(encoding="utf-8")) if compteur_path.exists() else 0
compteur_path.write_text(str(idx + 1), encoding="utf-8")

scenario = json.loads(cfg_path.read_text(encoding="utf-8"))
etapes = scenario.get("etapes", [])
etape = etapes[idx] if idx < len(etapes) else scenario.get("defaut", {{}})

consigne_txt = Path(args.consigne).read_text(encoding="utf-8")
with open(trace_path, "a", encoding="utf-8") as f:
    f.write(json.dumps({{
        "index": idx,
        "agent": args.agent,
        "chantier": args.chantier,
        "titre": args.titre,
        "depuis": args.depuis,
        "delai": args.delai,
        "lecture": args.lecture,
        "consigne": consigne_txt,
    }}, ensure_ascii=False) + "\\n")

sommeil = float(etape.get("sommeil_s", 0.0))
if sommeil > 0:
    time.sleep(sommeil)

def git(repo, *gargs):
    return subprocess.run(
        ["git", "-C", str(repo), *gargs],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

ok = bool(etape.get("ok", True))
raison = etape.get("raison")
branche = None
repo = Path(args.repo)

# Option de simulation d'une course concurrente sur atelier/<id> pendant la délégation
if etape.get("simuler_course") and args.depuis:
    wt_race = rapports_dir / f"wt-race-{{idx}}"
    git(repo, "worktree", "add", "--detach", str(wt_race), args.depuis)
    try:
        (wt_race / "src" / "app.py").write_text(f"# course {{idx}}\\n", encoding="utf-8")
        git(wt_race, "add", "-A")
        git(wt_race, "commit", "-m", f"course concurrente {{idx}}")
        sha_race = git(wt_race, "rev-parse", "HEAD")
        git(repo, "update-ref", f"refs/heads/{{args.depuis}}", sha_race)
    finally:
        git(repo, "worktree", "remove", "--force", str(wt_race))

if ok and not args.lecture and etape.get("modifications"):
    depuis_ref = etape.get("depuis_override") or args.depuis or "main"
    branche = f"ia/{{args.agent}}/appel-{{idx}}"
    wt = rapports_dir / f"wt-{{idx}}"
    git(repo, "worktree", "add", "-b", branche, str(wt), depuis_ref)
    try:
        for rel, contenu in etape["modifications"].items():
            cible = wt / rel
            cible.parent.mkdir(parents=True, exist_ok=True)
            cible.write_text(contenu, encoding="utf-8")
        git(wt, "add", "-A")
        git(wt, "commit", "-m", f"faux ia-delegue {{idx}}")
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))

dossier_rep = rapports_dir / f"appel-{{idx:02d}}-{{args.agent}}"
dossier_rep.mkdir(parents=True, exist_ok=True)
rapport_path = dossier_rep / "rapport.md"
compte_rendu = etape.get("compte_rendu")
if compte_rendu is None:
    if args.lecture:
        compte_rendu = "Relecture terminée.\\n\\nVERDICT: bloquants=0"
    else:
        compte_rendu = f"Tâche {{args.titre}} terminée."

rapport_md = (
    f"# Rapport de délégation — {{args.titre}}\\n\\n"
    "## Compte rendu\\n\\n"
    f"{{compte_rendu}}\\n"
)
rapport_path.write_text(rapport_md, encoding="utf-8")

resultat = {{
    "ok": ok,
    "raison": raison,
    "agent": args.agent,
    "mode": "relecture" if args.lecture else "developpement",
    "chantier": args.chantier,
    "titre": args.titre,
    "branche": branche,
    "duree_s": int(etape.get("duree_s", 5)),
    "jetons": int(etape.get("jetons", 1000)),
    "rapport": "rapport.md",
}}
resultat.update(etape.get("resultat_override", {{}}))
(dossier_rep / "resultat.json").write_text(json.dumps(resultat, ensure_ascii=False, indent=2), encoding="utf-8")

prefixe = "Succès" if ok else "Échec"
print(f"{{prefixe}} — rapport : {{rapport_path}}")
if branche:
    print(f"Branche à relire : {{branche}}")
sys.exit(0 if ok else 1)
"""


def _git(depot: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(depot), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _vigie_json(pct_agy: float, pct_codex: float) -> dict[str, Any]:
    return {
        "codex": {
            "releve": "2026-12-18T16:24:31Z",
            "fenetres": [
                {"nom": "5 h", "utilise": pct_codex, "reinitialisee": False},
                {"nom": "7 j", "utilise": 20.0, "reinitialisee": False},
            ],
        },
        "antigravity": {
            "releve": "2026-12-18T19:30:08+0100",
            "groupes": [
                {
                    "nom": "Gemini",
                    "fenetres": [
                        {"nom": "5 h", "utilise": pct_agy},
                        {"nom": "7 j", "utilise": 25.0},
                    ],
                }
            ],
        },
    }


def _creer_env_fabrication(
    tmp_path: Path,
    *,
    etapes_delegue: list[dict[str, Any]],
    par_role_claude: dict[str, dict[str, Any]] | None = None,
    cartouche: str | None = None,
    url_vigie: str = "http://127.0.0.1:8765/api/usage",
    bail_duree_s: int = 60,
) -> dict[str, Any]:
    depot_dir = tmp_path / "depots" / "trone"
    (depot_dir / "src").mkdir(parents=True)
    (depot_dir / "tests").mkdir()
    (depot_dir / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (depot_dir / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (depot_dir / "secrets.txt").write_text("confidentiel\n", encoding="utf-8")
    _git(depot_dir, "init", "-b", "main")
    _git(depot_dir, "config", "user.email", "test@atelier.local")
    _git(depot_dir, "config", "user.name", "Test Atelier")
    _git(depot_dir, "config", "commit.gpgsign", "false")
    _git(depot_dir, "config", "tag.gpgsign", "false")
    _git(depot_dir, "add", ".")
    _git(depot_dir, "commit", "-m", "initial")

    hub_dir = tmp_path / "hub"
    hub_dir.mkdir()
    archives_dir = tmp_path / "archives"
    archives_dir.mkdir()
    commandes_dir = tmp_path / "commandes"
    commandes_dir.mkdir()
    idees_path = tmp_path / "idees.jsonl"
    trace_claude = tmp_path / "claude_trace.jsonl"
    trace_delegue = tmp_path / "ia_delegue_trace.jsonl"
    scenario_path = tmp_path / "ia_delegue_scenario.json"
    rapports_dir = tmp_path / "rapports_delegue"

    scenario_path.write_text(json.dumps({"etapes": etapes_delegue}, ensure_ascii=False, indent=2), encoding="utf-8")
    faux_delegue = tmp_path / "faux_ia_delegue"
    faux_delegue.write_text(
        FAUX_IA_DELEGUE_SCRIPT.format(
            python=sys.executable,
            chemin_scenario=str(scenario_path),
            chemin_trace=str(trace_delegue),
            dossier_rapports=str(rapports_dir),
        ),
        encoding="utf-8",
    )
    faux_delegue.chmod(0o755)

    roles = par_role_claude or {
        "spec": {"json": spec_valide_exemple()},
        "plan": {"json": plan_valide_exemple(taille="normale", nb_taches=2, cartouche=cartouche)},
        "livraison": {"json": livraison_valide_exemple()},
    }
    binaire_claude, comportement_claude_path = creer_faux_claude(
        tmp_path,
        add_dirs=[depot_dir, hub_dir, archives_dir],
        par_role=roles,
        trace_path=trace_claude,
    )

    ligne_cartouche = f'cartouche = "{cartouche}"\n' if cartouche else ""
    depots_toml = tmp_path / "depots.toml"
    depots_toml.write_text(
        f"""
[depots.trone]
chemin = "{depot_dir}"
visibilite = "public"
image = "enclume-python"
reseau = "paquets"
{ligne_cartouche}
[depots.trone.tests]
unit = "pytest -q"

[depots.trone.limites]
duree_s = 300
memoire_mo = 1024
cpus = 1.0
""",
        encoding="utf-8",
    )

    cfg_toml = tmp_path / "config.toml"
    cfg_toml.write_text(
        f"""
dossier_commandes = "{commandes_dir}"
chemin_archives = "{archives_dir}"
hub = "{hub_dir}"
binaire_claude = "{binaire_claude}"
binaire_ia_delegue = "{faux_delegue}"
url_vigie = "{url_vigie}"
fichier_depots = "{depots_toml}"
fichier_idees = "{idees_path}"
delai_architecte_s = 10
bail_duree_s = {bail_duree_s}
""",
        encoding="utf-8",
    )
    cfg = charger_config(cfg_toml)

    def lire_traces_delegue() -> list[dict[str, Any]]:
        if not trace_delegue.is_file():
            return []
        return [json.loads(l) for l in trace_delegue.read_text(encoding="utf-8").splitlines() if l.strip()]

    def lire_traces_claude() -> list[dict[str, Any]]:
        if not trace_claude.is_file():
            return []
        return [json.loads(l) for l in trace_claude.read_text(encoding="utf-8").splitlines() if l.strip()]

    def maj_scenario(nouvelles_etapes: list[dict[str, Any]]) -> None:
        scenario_path.write_text(
            json.dumps({"etapes": nouvelles_etapes}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def maj_claude(par_role: dict[str, dict[str, Any]]) -> None:
        courant = json.loads(comportement_claude_path.read_text(encoding="utf-8"))
        courant["par_role"] = par_role
        comportement_claude_path.write_text(json.dumps(courant, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "config": cfg,
        "config_path": cfg_toml,
        "depot_dir": depot_dir,
        "commandes_dir": commandes_dir,
        "lire_traces_delegue": lire_traces_delegue,
        "lire_traces_claude": lire_traces_claude,
        "maj_scenario": maj_scenario,
        "maj_claude": maj_claude,
    }


def _preparer_commande_en_attente(env: dict[str, Any], *, rapide: bool = False) -> dict[str, Any]:
    cfg = env["config"]
    cmd = commander("trone", "Commande fabrication", texte="Implémenter le module.", rapide=rapide, config=cfg, lancer_travailleur=False)
    dossier = cfg.dossier_commandes / cmd["id"]
    if rapide:
        bail = acquerir_bail(dossier, cmd["id"], Etat.PLAN_EN_COURS, duree_s=60)
        cmd_att = executer_etape(cfg, cmd["id"], Etat.PLAN_EN_COURS, revision_attendue=int(cmd["revision"]), jeton_bail=bail["jeton"])
        (dossier / "bail.json").unlink(missing_ok=True)
        return cmd_att
    bail = acquerir_bail(dossier, cmd["id"], Etat.SPEC_EN_COURS, duree_s=60)
    cmd_spec = executer_etape(cfg, cmd["id"], Etat.SPEC_EN_COURS, revision_attendue=int(cmd["revision"]), jeton_bail=bail["jeton"])
    (dossier / "bail.json").unlink(missing_ok=True)
    return valider_spec(cmd_spec["id"], config=cfg)


def _executer_fabrication_synchrone(
    env: dict[str, Any],
    commande_id: str,
    *,
    lecteur_quotas: Any = None,
    lanceur_enclume: Any = None,
    lanceur_banc: Any = None,
    enchainer_verification: bool = True,
) -> dict[str, Any]:
    cfg = env["config"]
    cmd_fab = lancer_fabrication(commande_id, config=cfg, lancer_travailleur=False)
    dossier = cfg.dossier_commandes / commande_id
    bail = acquerir_bail(dossier, commande_id, Etat.EN_FABRICATION, duree_s=60)
    try:
        return executer_etape(
            cfg,
            commande_id,
            Etat.EN_FABRICATION,
            revision_attendue=int(cmd_fab["revision"]),
            jeton_bail=bail["jeton"],
            enchainer_verification=enchainer_verification,
            lecteur_quotas=lecteur_quotas or (lambda: _vigie_json(30.0, 20.0)),
            lanceur_enclume=lanceur_enclume
            or (lambda **_kw: ResultatEnclume(0, "enc-ok", None, "all green", None)),
            lanceur_banc=lanceur_banc,
        )
    finally:
        (dossier / "bail.json").unlink(missing_ok=True)


class TestFabricationBoutEnBout:
    def test_voie_normale_plan_delegations_relecture_enclume_livraison_complete(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 2\n"}, "duree_s": 10, "jetons": 4000},
                {"ok": True, "modifications": {"tests/test_app.py": "def test_ok(): assert 2 == 2\n"}, "duree_s": 8, "jetons": 3000},
                {"ok": True, "compte_rendu": "RAS.\n\nVERDICT: bloquants=0", "duree_s": 5, "jetons": 1500},
            ],
        )
        cfg = env["config"]
        sha_main = tete_main(env["depot_dir"])
        cmd_att = _preparer_commande_en_attente(env, rapide=False)
        dossier = cfg.dossier_commandes / cmd_att["id"]
        # Voie normale : plan.json n'existe pas encore avant la fabrication
        assert not (dossier / "plan.json").exists()

        fin = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert fin["etat"] == "livree"
        assert fin["branche"] == f"atelier/{cmd_att['id']}"
        assert fin["base_sha"] == sha_main
        assert fin["head_sha"] != sha_main
        assert fin["passes_count"] == 1
        assert fin["tests_reussis"] is True
        assert fin["verdict_architecte"] == "pret"

        # plan.json produit par l'architecte en voie normale
        assert (dossier / "plan.json").is_file()
        assert (dossier / "passes" / "1" / "tache-01-consigne.md").is_file()
        assert (dossier / "passes" / "1" / "tache-02-consigne.md").is_file()
        assert (dossier / "passes" / "1" / "relecture-consigne.md").is_file()
        assert (dossier / "passes" / "1" / "verification.json").is_file()
        assert (dossier / "passes" / "1" / "livraison.json").is_file()
        assert (dossier / "passes" / "1" / "livraison.md").is_file()
        assert (dossier / "mesures.json").is_file()

        carte = json.loads((dossier / "passes" / "1" / "livraison.json").read_text(encoding="utf-8"))
        assert carte["branche"] == f"atelier/{cmd_att['id']}"
        assert carte["head_sha"] == fin["head_sha"]
        assert len(carte["taches"]) == 2
        assert carte["relecture"]["bloquants"] == 0
        assert carte["correction"] is None
        assert carte["tests"]["reussi"] is True
        assert carte["banc"]["statut"] == "non_applicable"
        assert carte["nombre_passes"] == 1
        assert carte["apercu_autorise"] is True
        assert carte["jetons_par_agent"]["antigravity"] == 5500  # tâche 1 (4000) + relecture (1500, inverse de tâche 2 codex)
        assert carte["jetons_par_agent"]["codex"] == 3000

        traces = env["lire_traces_delegue"]()
        assert len(traces) == 3
        assert traces[0]["depuis"] == f"atelier/{cmd_att['id']}"
        assert traces[1]["depuis"] == f"atelier/{cmd_att['id']}"
        assert traces[2]["lecture"] is True
        assert "VERDICT: bloquants=<N>" in traces[2]["consigne"]

        # main intact & chaîne des Archives intègre
        assert tete_main(env["depot_dir"]) == sha_main
        reg = Registre(cfg.chemin_registre_archives)
        assert reg.verifier() == []
        assert reg.entrees()[-1]["donnees"]["etat_nouveau"] == "livree"


class TestQuotasEnFabrication:
    def test_quota_depasse_bascule_vers_autre_agent(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 9\n"}, "jetons": 1200},
                {"ok": True, "compte_rendu": "Bon.\nVERDICT: bloquants=0", "jetons": 500},
            ],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        # Tâche 1 prévue sur antigravity, mais antigravity=82 % > 70 %, codex=25 % → bascule vers codex
        # Relecture prévue sur antigravity (autre de codex), mais antigravity=82 % → bascule aussi sur codex !
        fin = _executer_fabrication_synchrone(
            env, cmd_att["id"], lecteur_quotas=lambda: _vigie_json(82.0, 25.0)
        )
        assert fin["etat"] == "livree"
        traces = env["lire_traces_delegue"]()
        assert traces[0]["agent"] == "codex"
        carte = json.loads(
            (env["commandes_dir"] / cmd_att["id"] / "passes" / "1" / "livraison.json").read_text(encoding="utf-8")
        )
        assert carte["taches"][0]["agent_prevu"] == "antigravity"
        assert carte["taches"][0]["agent_effectif"] == "codex"
        assert carte["taches"][0]["bascule_quota"] is True

    def test_les_deux_au_dela_70_passe_en_attente_avec_motif(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        res = _executer_fabrication_synchrone(
            env, cmd_att["id"], lecteur_quotas=lambda: _vigie_json(78.0, 91.0)
        )
        assert res["etat"] == "en_attente"
        assert "quotas dépassés" in str(res["motif_attente"])
        assert env["lire_traces_delegue"]() == []

    def test_vigie_injoignable_passe_en_attente_quotas_inconnus(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=True)

        def _vigie_morte() -> dict[str, Any]:
            raise ConnectionRefusedError("Vigie arrêtée")

        res = _executer_fabrication_synchrone(env, cmd_att["id"], lecteur_quotas=_vigie_morte)
        assert res["etat"] == "en_attente"
        assert "quotas inconnus" in str(res["motif_attente"])
        assert env["lire_traces_delegue"]() == []


class TestSecuriteBranchesEtRelecture:
    @staticmethod
    def _resultat_delegation_valide() -> dict[str, Any]:
        return {
            "ok": True,
            "raison": None,
            "agent": "codex",
            "mode": "developpement",
            "chantier": "atelier-cmd",
            "titre": "Tâche",
            "branche": "ia/codex/tache",
            "duree_s": 1,
            "jetons": 10,
            "rapport": "rapport.md",
        }

    @staticmethod
    def _lire_resultat_test(rapport: Path) -> dict[str, Any]:
        return lire_resultat_delegation(
            rapport,
            agent_attendu="codex",
            mode_attendu="developpement",
            chantier_attendu="atelier-cmd",
            titre_attendu="Tâche",
        )

    def test_verdict_est_derniere_ligne_du_compte_rendu_malgre_les_sous_titres(self) -> None:
        rapport = """# Rapport de délégation — Relecture

## Compte rendu

## Verdict : à reprendre

### Bloquants

- premier constat

## Autres observations

- détail utile

VERDICT: bloquants=1

## Fichiers modifiés

```
src/app.py | 2 +-
```

## Espace conservé

`/tmp/espace`
"""
        assert analyser_verdict_relecture(rapport) == (1, "VERDICT: bloquants=1")
        assert analyser_verdict_relecture(
            "## Compte rendu\n\nVERDICT: bloquants=1 "
        ) == ("inconnu", None)

    def test_resultat_json_incoherent_avec_appel_est_refuse(self, tmp_path: Path) -> None:
        rapport = tmp_path / "rapport.md"
        rapport.write_text("rapport\n", encoding="utf-8")
        resultat = self._resultat_delegation_valide()
        (tmp_path / "resultat.json").write_text(json.dumps(resultat), encoding="utf-8")

        with pytest.raises(ErreurDelegation) as exc:
            lire_resultat_delegation(
                rapport,
                agent_attendu="antigravity",
                mode_attendu="developpement",
                chantier_attendu="atelier-cmd",
                titre_attendu="Tâche",
            )

        assert exc.value.code == "RESULTAT_DELEGATION_INVALIDE"
        assert "agent" in exc.value.message

    def test_resultat_json_exige_tous_les_champs_et_leurs_types(self, tmp_path: Path) -> None:
        rapport = tmp_path / "rapport.md"
        rapport.write_text("rapport\n", encoding="utf-8")
        chemin_resultat = tmp_path / "resultat.json"
        valide = self._resultat_delegation_valide()

        for champ in valide:
            incomplet = dict(valide)
            incomplet.pop(champ)
            chemin_resultat.write_text(json.dumps(incomplet), encoding="utf-8")
            with pytest.raises(ErreurDelegation, match="champs manquants"):
                self._lire_resultat_test(rapport)

        valeurs_invalides = {
            "ok": 1,
            "raison": [],
            "agent": None,
            "mode": None,
            "chantier": None,
            "titre": None,
            "branche": 12,
            "duree_s": True,
            "jetons": -1,
            "rapport": None,
        }
        for champ, valeur in valeurs_invalides.items():
            mal_type = dict(valide, **{champ: valeur})
            chemin_resultat.write_text(json.dumps(mal_type), encoding="utf-8")
            with pytest.raises(ErreurDelegation) as exc:
                self._lire_resultat_test(rapport)
            assert exc.value.details["champ"] == champ

    @pytest.mark.parametrize("champ", ["agent", "mode", "chantier", "titre"])
    def test_resultat_json_concorde_avec_chaque_parametre_appel(
        self, tmp_path: Path, champ: str
    ) -> None:
        rapport = tmp_path / "rapport.md"
        rapport.write_text("rapport\n", encoding="utf-8")
        resultat = self._resultat_delegation_valide()
        resultat[champ] = "inattendu"
        (tmp_path / "resultat.json").write_text(json.dumps(resultat), encoding="utf-8")

        with pytest.raises(ErreurDelegation) as exc:
            self._lire_resultat_test(rapport)

        assert exc.value.details["champ"] == champ

    def test_resultat_json_refuse_branche_d_un_autre_agent(self, tmp_path: Path) -> None:
        rapport = tmp_path / "rapport.md"
        rapport.write_text("rapport\n", encoding="utf-8")
        resultat = self._resultat_delegation_valide()
        resultat["branche"] = "ia/antigravity/tache"
        (tmp_path / "resultat.json").write_text(json.dumps(resultat), encoding="utf-8")

        with pytest.raises(ErreurDelegation, match="branche inattendue"):
            self._lire_resultat_test(rapport)

    def test_succes_developpement_sans_branche_livree_est_un_echec(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[{"ok": True}],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=True)

        res = _executer_fabrication_synchrone(env, cmd_att["id"])

        assert res["etat"] == "echec"
        assert "aucune branche livrée" in str(res["motif_echec"])

    def test_delegation_hors_fichiers_autorises_echoue_sans_avancer_branche(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 2\n", "secrets.txt": "pirate!\n"}},
            ],
        )
        sha_main = tete_main(env["depot_dir"])
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        res = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert res["etat"] == "echec"
        assert res["etape_echec"] == "en_fabrication"
        assert "secrets.txt" in str(res["motif_echec"])
        # La branche atelier/<id> n'a pas avancé
        assert resoudre_ref(env["depot_dir"], f"refs/heads/atelier/{cmd_att['id']}") == sha_main

    def test_course_sur_branche_atelier_refusee(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {
                    "ok": True,
                    "simuler_course": True,
                    "depuis_override": "main",
                    "modifications": {"src/app.py": "x = 42\n"},
                },
            ],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        res = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert res["etat"] == "echec"
        assert "Course" in str(res["motif_echec"]) or "descend pas" in str(res["motif_echec"])

    def test_relecture_bloquants_2_une_seule_passe_correction_pas_deux(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                # 1. Tâche 1
                {"ok": True, "modifications": {"src/app.py": "x = 2\n"}, "jetons": 2000},
                # 2. Relecture croisée : 2 bloquants !
                {
                    "ok": True,
                    "compte_rendu": "- Bloquant 1 : valider entrée\n- Bloquant 2 : gérer None\n\nVERDICT: bloquants=2",
                    "jetons": 1000,
                },
                # 3. Passe de correction unique
                {"ok": True, "modifications": {"src/app.py": "x = 3  # corrigé\n"}, "jetons": 1500},
            ],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        fin = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert fin["etat"] == "livree"

        traces = env["lire_traces_delegue"]()
        # Exactement 3 appels : tâche 1, relecture, correction unique (PAS de 2e relecture ni 2e correction)
        assert len(traces) == 3
        assert traces[0]["lecture"] is False
        assert traces[1]["lecture"] is True
        assert traces[2]["lecture"] is False
        assert "Bloquant 1" in traces[2]["consigne"]
        assert "Bloquant 2" in traces[2]["consigne"]

        carte = json.loads(
            (env["commandes_dir"] / cmd_att["id"] / "passes" / "1" / "livraison.json").read_text(encoding="utf-8")
        )
        assert carte["relecture"]["bloquants"] == 2
        assert carte["correction"] is not None
        assert carte["correction"]["ok"] is True
        # Aperçu non autorisé tant que bloquants != 0 (pas de seconde relecture)
        assert carte["apercu_autorise"] is False

    def test_relecture_sans_verdict_traitee_comme_inconnu_sans_correction(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 2\n"}},
                {"ok": True, "compte_rendu": "Quelques remarques sans ligne finale normalisée."},
            ],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        fin = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert fin["etat"] == "livree"

        traces = env["lire_traces_delegue"]()
        assert len(traces) == 2  # tâche 1 + relecture uniquement, PAS de correction

        dossier = env["commandes_dir"] / cmd_att["id"]
        carte = json.loads((dossier / "passes" / "1" / "livraison.json").read_text(encoding="utf-8"))
        assert carte["relecture"]["bloquants"] == "inconnu"
        assert carte["relecture"]["verdict_statut"] == "inconnu"
        assert carte["correction"] is None
        assert carte["apercu_autorise"] is False
        assert "bloquants=inconnu" in (dossier / "passes" / "1" / "livraison.md").read_text(encoding="utf-8")

    def test_crash_apres_update_ref_est_repris_sans_rejouer_la_tache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 77\n"}},
                {"ok": True, "compte_rendu": "RAS\nVERDICT: bloquants=0"},
            ],
        )
        cfg = env["config"]
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        dossier = cfg.dossier_commandes / cmd_att["id"]
        cmd_fab = lancer_fabrication(cmd_att["id"], config=cfg, lancer_travailleur=False)
        bail1 = acquerir_bail(dossier, cmd_att["id"], Etat.EN_FABRICATION, duree_s=60)

        import atelier.fabrication as fabrication

        ecrire_original = fabrication.ecrire_json_atomique
        crash_effectue = False

        class _CrashSimule(BaseException):
            pass

        def _ecrire_avec_crash(chemin: Path, donnees: dict[str, Any]) -> None:
            nonlocal crash_effectue
            if (
                not crash_effectue
                and chemin.name == "etat_passe.json"
                and donnees.get("index_tache_suivante") == 1
            ):
                crash_effectue = True
                raise _CrashSimule("crash simulé après update-ref")
            ecrire_original(chemin, donnees)

        monkeypatch.setattr(fabrication, "ecrire_json_atomique", _ecrire_avec_crash)
        with pytest.raises(_CrashSimule, match="crash simulé"):
            executer_etape(
                cfg,
                cmd_att["id"],
                Etat.EN_FABRICATION,
                revision_attendue=int(cmd_fab["revision"]),
                jeton_bail=bail1["jeton"],
                lecteur_quotas=lambda: _vigie_json(20.0, 20.0),
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "e", None, "ok", None),
            )
        (dossier / "bail.json").unlink(missing_ok=True)
        monkeypatch.setattr(fabrication, "ecrire_json_atomique", ecrire_original)

        etat_avant_reprise = json.loads(
            (dossier / "passes" / "1" / "etat_passe.json").read_text(encoding="utf-8")
        )
        assert etat_avant_reprise["index_tache_suivante"] == 0
        assert (dossier / "passes" / "1" / "intention_avance.json").is_file()

        bail2 = acquerir_bail(dossier, cmd_att["id"], Etat.EN_FABRICATION, duree_s=60)
        try:
            fin = executer_etape(
                cfg,
                cmd_att["id"],
                Etat.EN_FABRICATION,
                revision_attendue=int(cmd_fab["revision"]),
                jeton_bail=bail2["jeton"],
                lecteur_quotas=lambda: _vigie_json(20.0, 20.0),
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "e", None, "ok", None),
            )
        finally:
            (dossier / "bail.json").unlink(missing_ok=True)

        assert fin["etat"] == "livree"
        assert len(env["lire_traces_delegue"]()) == 2
        assert not (dossier / "passes" / "1" / "intention_avance.json").exists()


class TestEnclumeInfraVsTestsEtRenvoi:
    def test_enclume_panne_infrastructure_passe_en_echec_alors_que_tests_echoues_livrent(
        self, tmp_path: Path
    ) -> None:
        # 1. Panne d'infrastructure Enclume → echec (puis réessayer saute la fabrication déjà faite)
        env1 = _creer_env_fabrication(
            tmp_path / "infra",
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 5\n"}},
                {"ok": True, "compte_rendu": "OK\nVERDICT: bloquants=0"},
            ],
        )
        cmd1 = _preparer_commande_en_attente(env1, rapide=True)
        res_infra = _executer_fabrication_synchrone(
            env1,
            cmd1["id"],
            lanceur_enclume=lambda **_kw: ResultatEnclume(
                code=None, ident=None, dossier=None, sortie="", erreur="VPS injoignable"
            ),
        )
        assert res_infra["etat"] == "echec"
        assert res_infra["etape_echec"] == "verification"
        assert not (env1["commandes_dir"] / cmd1["id"] / "passes" / "1" / "livraison.json").exists()

        # Réessayer quand l'Enclume revient : ne relance pas ia-delegue, livre directement !
        reessayer(cmd1["id"], config=env1["config"], lancer_travailleur=False)
        res_ok = _executer_fabrication_synchrone(
            env1,
            cmd1["id"],
            lanceur_enclume=lambda **_kw: ResultatEnclume(0, "enc-2", None, "3 passed", None),
        )
        assert res_ok["etat"] == "livree"
        assert len(env1["lire_traces_delegue"]()) == 2  # aucun nouvel appel ia-delegue !

        # 2. Tests échoués dans l'Enclume (code=1, erreur=None) → livree avec carte signalant l'échec
        env2 = _creer_env_fabrication(
            tmp_path / "tests_ko",
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 6\n"}},
                {"ok": True, "compte_rendu": "OK\nVERDICT: bloquants=0"},
            ],
        )
        cmd2 = _preparer_commande_en_attente(env2, rapide=True)
        res_tests_ko = _executer_fabrication_synchrone(
            env2,
            cmd2["id"],
            lanceur_enclume=lambda **_kw: ResultatEnclume(
                code=1, ident="enc-ko", dossier=None, sortie="1 failed in test_app.py", erreur=None
            ),
        )
        assert res_tests_ko["etat"] == "livree"
        assert res_tests_ko["tests_reussis"] is False
        carte2 = json.loads(
            (env2["commandes_dir"] / cmd2["id"] / "passes" / "1" / "livraison.json").read_text(encoding="utf-8")
        )
        assert carte2["tests"]["statut"] == "echec_tests"
        assert carte2["tests"]["code"] == 1
        assert carte2["tests"]["infrastructure_en_echec"] is False
        assert carte2["apercu_autorise"] is False

    def test_renvoyer_cree_passe_2_depuis_dernier_head_sha_et_preserve_passe_1(
        self, tmp_path: Path
    ) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                # Passe 1 : tâche 1 + relecture
                {"ok": True, "modifications": {"src/app.py": "x = 10\n"}, "jetons": 1000},
                {"ok": True, "compte_rendu": "OK\nVERDICT: bloquants=0", "jetons": 500},
                # Passe 2 (renvoi) : tâche de correction + relecture
                {"ok": True, "modifications": {"src/app.py": "x = 11  # renvoi\n"}, "jetons": 800},
                {"ok": True, "compte_rendu": "Parfait\nVERDICT: bloquants=0", "jetons": 400},
            ],
        )
        cfg = env["config"]
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        liv1 = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert liv1["etat"] == "livree"
        assert liv1["passes_count"] == 1
        sha_passe_1 = liv1["head_sha"]
        dossier = cfg.dossier_commandes / cmd_att["id"]
        liv1_json_avant = (dossier / "passes" / "1" / "livraison.json").read_text(encoding="utf-8")

        # Renvoi par Massi
        renv = renvoyer(cmd_att["id"], "Ajouter la gestion des valeurs négatives.", config=cfg)
        assert renv["etat"] == "en_attente"
        assert renv["renvoi_en_attente"]["passe_cible"] == 2
        assert renv["renvoi_en_attente"]["depuis_sha"] == sha_passe_1

        # Passe 2 : l'architecte reçoit la remarque et ajoute une tâche de correction depuis sha_passe_1
        liv2 = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert liv2["etat"] == "livree"
        assert liv2["passes_count"] == 2
        assert liv2["head_sha"] != sha_passe_1

        # Passe 1 strictement intacte
        assert (dossier / "passes" / "1" / "livraison.json").read_text(encoding="utf-8") == liv1_json_avant

        # Passe 2 partie du dernier head_sha livré
        carte2 = json.loads((dossier / "passes" / "2" / "livraison.json").read_text(encoding="utf-8"))
        assert carte2["passe"] == 2
        assert carte2["nombre_passes"] == 2
        assert carte2["base_sha"] == sha_passe_1
        assert carte2["head_sha"] == liv2["head_sha"]

        # L'architecte a bien reçu la remarque de renvoi
        traces_claude = env["lire_traces_claude"]()
        appels_plan = [t for t in traces_claude if "taches" in t["schema_properties"]]
        assert len(appels_plan) == 2
        assert "valeurs négatives" in appels_plan[1]["stdin"]

        # Mesures cumulées sur les 2 passes (section 6)
        mesures = json.loads((dossier / "mesures.json").read_text(encoding="utf-8"))
        assert mesures["nombre_passes"] == 2
        assert len(mesures["raisons_renvoi"]) == 1
        assert mesures["jetons_par_agent"]["antigravity"] == 1800
        assert mesures["jetons_par_agent"]["codex"] == 900

    def test_echec_delegation_arrete_la_passe_avec_raison(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="normale", nb_taches=2, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": False, "raison": "délai dépassé (1800 s)", "jetons": 400},
                {"ok": True, "modifications": {"src/app.py": "jamais atteint\n"}},
            ],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=False)
        res = _executer_fabrication_synchrone(env, cmd_att["id"])
        assert res["etat"] == "echec"
        assert res["etape_echec"] == "en_fabrication"
        assert "délai dépassé" in str(res["motif_echec"])
        # Tâche 2 n'a jamais été lancée
        assert len(env["lire_traces_delegue"]()) == 1

    def test_quota_depasse_en_milieu_de_passe_puis_reprise_sans_rejouer_tache_1(
        self, tmp_path: Path
    ) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="normale", nb_taches=2, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 7\n"}},
                {"ok": True, "modifications": {"tests/test_app.py": "def test_7(): assert 7\n"}},
                {"ok": True, "compte_rendu": "OK\nVERDICT: bloquants=0"},
            ],
        )
        cmd_att = _preparer_commande_en_attente(env, rapide=False)
        appels_vigie = {"n": 0}

        def _vigie_variable() -> dict[str, Any]:
            appels_vigie["n"] += 1
            if appels_vigie["n"] == 1:
                return _vigie_json(20.0, 20.0)  # OK pour tâche 1
            return _vigie_json(80.0, 85.0)  # Bloqué avant tâche 2

        pause = _executer_fabrication_synchrone(env, cmd_att["id"], lecteur_quotas=_vigie_variable)
        assert pause["etat"] == "en_attente"
        assert "quotas dépassés" in str(pause["motif_attente"])
        assert len(env["lire_traces_delegue"]()) == 1

        # Quotas revenus sous 70 % : reprise à tâche 2 sans rejouer tâche 1
        fin = _executer_fabrication_synchrone(
            env, cmd_att["id"], lecteur_quotas=lambda: _vigie_json(30.0, 30.0)
        )
        assert fin["etat"] == "livree"
        traces = env["lire_traces_delegue"]()
        assert len(traces) == 3
        assert traces[0]["titre"] == "Tâche 1"
        assert traces[1]["titre"] == "Tâche 2"
        assert traces[2]["lecture"] is True

    def test_reprise_apres_interrompue_en_verification(self, tmp_path: Path) -> None:
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                {"ok": True, "modifications": {"src/app.py": "x = 55\n"}},
                {"ok": True, "compte_rendu": "OK\nVERDICT: bloquants=0"},
            ],
        )
        cfg = env["config"]
        cmd_att = _preparer_commande_en_attente(env, rapide=True)
        dossier = cfg.dossier_commandes / cmd_att["id"]

        # Aller jusqu'à verification sans enchaîner
        cmd_verif = _executer_fabrication_synchrone(env, cmd_att["id"], enchainer_verification=False)
        assert cmd_verif["etat"] == "verification"

        # Simuler un bail expiré pendant verification -> interrompue
        acquerir_bail(
            dossier,
            cmd_att["id"],
            Etat.VERIFICATION,
            duree_s=30,
            maintenant=datetime.now(PARIS) - timedelta(minutes=5),
        )
        vue = etat(cmd_att["id"], config=cfg)
        assert isinstance(vue, dict) and vue["etat"] == "interrompue"
        assert vue["etape_interrompue"] == "verification"

        # reprendre() relance verification et livre sans relancer la fabrication
        cmd_rep = reprendre(cmd_att["id"], config=cfg, lancer_travailleur=False)
        assert cmd_rep["etat"] == "verification"
        bail = acquerir_bail(dossier, cmd_att["id"], Etat.VERIFICATION, duree_s=60)
        try:
            fin = executer_etape(
                cfg,
                cmd_att["id"],
                Etat.VERIFICATION,
                revision_attendue=int(cmd_rep["revision"]),
                jeton_bail=bail["jeton"],
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "enc-rep", None, "passed", None),
            )
        finally:
            (dossier / "bail.json").unlink(missing_ok=True)

        assert fin["etat"] == "livree"
        assert len(env["lire_traces_delegue"]()) == 2  # fabrication non rejouée !


class TestBailPerduEtRepriseEnFabrication:
    def _demarrer_vigie_locale(self, pct_agy: float = 20.0, pct_codex: float = 20.0) -> tuple[HTTPServer, str]:
        payload = _vigie_json(pct_agy, pct_codex)

        class _H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                corps = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(corps)))
                self.end_headers()
                self.wfile.write(corps)

            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

        serveur = HTTPServer(("127.0.0.1", 0), _H)
        port = serveur.server_address[1]
        threading.Thread(target=serveur.serve_forever, daemon=True).start()
        return serveur, f"http://127.0.0.1:{port}/api/usage"

    def test_bail_perdu_en_cours_de_fabrication_rien_n_avance(self, tmp_path: Path) -> None:
        """Critère d'acceptation : bail perdu pendant une délégation lente → arrêt immédiat, rien n'avance."""
        serveur, url_vigie = self._demarrer_vigie_locale()
        try:
            env = _creer_env_fabrication(
                tmp_path,
                par_role_claude={
                    "spec": {"json": spec_valide_exemple()},
                    "plan": {"json": plan_valide_exemple(taille="petite", nb_taches=1, cartouche=None)},
                    "livraison": {"json": livraison_valide_exemple()},
                },
                etapes_delegue=[
                    # Délégation lente : 5 s de sommeil avant de commiter
                    {"ok": True, "sommeil_s": 5.0, "modifications": {"src/app.py": "x = 999\n"}},
                ],
                url_vigie=url_vigie,
                bail_duree_s=1,
            )
            cfg = env["config"]
            sha_main = tete_main(env["depot_dir"])
            cmd_att = _preparer_commande_en_attente(env, rapide=True)
            dossier = cfg.dossier_commandes / cmd_att["id"]

            # Lancer le vrai processus détaché
            lancer_fabrication(cmd_att["id"], config=cfg)

            # Attendre que le travailleur ait activé son bail et lancé la délégation lente
            echeance = time.monotonic() + 5.0
            bail: dict[str, Any] | None = None
            while time.monotonic() < echeance:
                b = lire_bail(dossier)
                if b and b.get("statut") == BAIL_STATUT_ACTIF and len(env["lire_traces_delegue"]()) >= 1:
                    bail = b
                    break
                time.sleep(0.05)
            assert bail is not None
            ancien_pid = int(bail["pid"])

            # Simuler l'expiration du bail → etat() passe à interrompue et supprime bail.json
            ecrire_json_atomique(
                dossier / "bail.json",
                dict(bail, expire_le=horodatage_iso(datetime.now(PARIS) - timedelta(minutes=5))),
            )
            vue = etat(cmd_att["id"], config=cfg)
            assert isinstance(vue, dict) and vue["etat"] == "interrompue"
            assert vue["etape_interrompue"] == "en_fabrication"

            # Attendre la mort rapide du travailleur (bien avant les 5 s)
            fin_wait = time.monotonic() + 3.0
            while time.monotonic() < fin_wait:
                try:
                    os.waitpid(ancien_pid, os.WNOHANG)
                except ChildProcessError:
                    pass
                if not processus_vivant(ancien_pid):
                    break
                time.sleep(0.05)
            assert not processus_vivant(ancien_pid)

            # RIEN n'a avancé sur atelier/<id> !
            assert resoudre_ref(env["depot_dir"], f"refs/heads/atelier/{cmd_att['id']}") == sha_main
            assert lire_commande(cfg.dossier_commandes, cmd_att["id"])["etat"] == "interrompue"
        finally:
            serveur.shutdown()
            serveur.server_close()

    def test_reprise_apres_interrompue_a_la_tache_en_cours(self, tmp_path: Path) -> None:
        """Critère d'acceptation : interruption pendant la tâche 2 → reprise directement à la tâche 2."""
        env = _creer_env_fabrication(
            tmp_path,
            par_role_claude={
                "spec": {"json": spec_valide_exemple()},
                "plan": {"json": plan_valide_exemple(taille="normale", nb_taches=2, cartouche=None)},
                "livraison": {"json": livraison_valide_exemple()},
            },
            etapes_delegue=[
                # Appel 0 : tâche 1 réussit vite
                {"ok": True, "modifications": {"src/app.py": "x = 100\n"}, "jetons": 1000},
                # Appel 1 : tâche 2 lente (pendant laquelle le bail sera volé)
                {"ok": True, "sommeil_s": 0.4, "modifications": {"tests/test_app.py": "def test_v(): assert 1\n"}},
                # Appel 2 : tâche 2 après reprise !
                {"ok": True, "modifications": {"tests/test_app.py": "def test_reprise(): assert True\n"}, "jetons": 1200},
                # Appel 3 : relecture croisée
                {"ok": True, "compte_rendu": "Bien repris.\nVERDICT: bloquants=0", "jetons": 600},
            ],
        )
        cfg = env["config"]
        sha_main = tete_main(env["depot_dir"])
        cmd_att = _preparer_commande_en_attente(env, rapide=False)
        dossier = cfg.dossier_commandes / cmd_att["id"]

        # Lancer fabrication synchrone ; un thread révoque le bail dès que tâche 2 démarre
        cmd_fab = lancer_fabrication(cmd_att["id"], config=cfg, lancer_travailleur=False)
        bail1 = acquerir_bail(dossier, cmd_att["id"], Etat.EN_FABRICATION, duree_s=60)
        arret = threading.Event()

        def _couper_a_tache_2() -> None:
            echeance = time.monotonic() + 5.0
            while time.monotonic() < echeance:
                if len(env["lire_traces_delegue"]()) >= 2:
                    # Expirer le bail et signaler perte de bail au worker
                    ecrire_json_atomique(
                        dossier / "bail.json",
                        dict(bail1, expire_le=horodatage_iso(datetime.now(PARIS) - timedelta(minutes=5))),
                    )
                    arret.set()
                    return
                time.sleep(0.02)

        fil = threading.Thread(target=_couper_a_tache_2, daemon=True)
        fil.start()
        with pytest.raises(BailPerdu):
            executer_etape(
                cfg,
                cmd_att["id"],
                Etat.EN_FABRICATION,
                revision_attendue=int(cmd_fab["revision"]),
                jeton_bail=bail1["jeton"],
                evenement_arret=arret,
                lecteur_quotas=lambda: _vigie_json(20.0, 20.0),
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "e", None, "ok", None),
            )
        fil.join(timeout=2.0)

        # Tâche 1 a bien avancé atelier/<id>, mais pas tâche 2
        sha_apres_t1 = resoudre_ref(env["depot_dir"], f"refs/heads/atelier/{cmd_att['id']}")
        assert sha_apres_t1 != sha_main
        etat_passe_inter = json.loads((dossier / "passes" / "1" / "etat_passe.json").read_text(encoding="utf-8"))
        assert etat_passe_inter["index_tache_suivante"] == 1
        assert etat_passe_inter["head_sha"] == sha_apres_t1

        # etat() détecte le bail expiré -> interrompue (etape_interrompue="en_fabrication")
        vue = etat(cmd_att["id"], config=cfg)
        assert isinstance(vue, dict) and vue["etat"] == "interrompue"
        assert vue["etape_interrompue"] == "en_fabrication"

        # reprendre() passe à en_fabrication et reprend directement à la tâche 2 (sans relancer tâche 1 ni rediger_plan !)
        cmd_rep = reprendre(cmd_att["id"], config=cfg, lancer_travailleur=False)
        assert cmd_rep["etat"] == "en_fabrication"
        bail2 = acquerir_bail(dossier, cmd_att["id"], Etat.EN_FABRICATION, duree_s=60)
        try:
            fin = executer_etape(
                cfg,
                cmd_att["id"],
                Etat.EN_FABRICATION,
                revision_attendue=int(cmd_rep["revision"]),
                jeton_bail=bail2["jeton"],
                lecteur_quotas=lambda: _vigie_json(20.0, 20.0),
                lanceur_enclume=lambda **_kw: ResultatEnclume(0, "e-ok", None, "ok", None),
            )
        finally:
            (dossier / "bail.json").unlink(missing_ok=True)

        assert fin["etat"] == "livree"
        traces = env["lire_traces_delegue"]()
        # 4 appels au total : T1, T2(interrompue), T2(reprise), Relecture — T1 n'a JAMAIS été rejouée !
        assert len(traces) == 4
        assert traces[0]["titre"] == "Tâche 1"
        assert traces[1]["titre"] == "Tâche 2"
        assert traces[2]["titre"] == "Tâche 2"
        assert traces[3]["lecture"] is True

        # Et rediger_plan n'a été appelé qu'une seule fois !
        appels_plan = [t for t in env["lire_traces_claude"]() if "taches" in t["schema_properties"]]
        assert len(appels_plan) == 1
