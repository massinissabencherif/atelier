"""Fixtures partagées pour les tests de l'Atelier (faux binaire claude strict)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from atelier.config import Config, charger_config

FAUX_CLAUDE_SCRIPT = """#!{python}
import fcntl
import json
import os
import sys
import time
from pathlib import Path

cfg_path = Path({chemin_comportement!r})
config_faux = json.loads(cfg_path.read_text(encoding="utf-8"))
argv = sys.argv[1:]
stdin_text = sys.stdin.read()

# Vérification stricte des options de la section 3
attendu_prefixe = [
    "-p",
    "--restricted",
    "--strict-mcp-config",
    "--tools",
    "Read,Glob,Grep",
    "--permission-mode",
    "dontAsk",
    "--permission-prompts",
    "none",
    "--no-session-persistence",
    "--json-schema",
]

if argv[: len(attendu_prefixe)] != attendu_prefixe:
    print(
        f"OPTIONS_INVALIDES prefixe: recu={{argv[:len(attendu_prefixe)]!r}} attendu={{attendu_prefixe!r}}",
        file=sys.stderr,
    )
    sys.exit(99)

if len(argv) < len(attendu_prefixe) + 1:
    print(f"OPTIONS_INVALIDES json-schema manquant: recu={{argv!r}}", file=sys.stderr)
    sys.exit(99)

schema_str = argv[len(attendu_prefixe)]
try:
    schema = json.loads(schema_str)
except json.JSONDecodeError as exc:
    print(f"OPTIONS_INVALIDES json-schema illisible: {{exc}}", file=sys.stderr)
    sys.exit(99)

# Détecter le rôle demandé à partir du schéma JSON
props = set(schema.get("properties", {{}}).keys())
if "spec_markdown" in props:
    role = "spec"
elif "taches" in props:
    role = "plan"
elif "verdict_architecte" in props:
    role = "livraison"
elif props == {{"consigne"}}:
    role = "consigne_analyse"
elif "constats" in props and "desaccords" in props:
    role = "rapport_analyse"
elif "variantes" in props and "executions" in props:
    role = "plan_etude"
elif props == {{"verdict", "tableau", "limites"}}:
    role = "rapport_etude"
else:
    role = "inconnu"

par_role_dirs = config_faux.get("add_dirs_par_role") or {{}}
if role in par_role_dirs:
    dirs_attendus = [str(Path(d).resolve()) for d in par_role_dirs[role]]
else:
    dirs_attendus = [str(Path(d).resolve()) for d in config_faux["add_dirs"]]

n_dirs = len(dirs_attendus)
reste = argv[len(attendu_prefixe) + 1 :]
if n_dirs == 0:
    if len(reste) != 2 or reste[0] != "--settings":
        print(f"OPTIONS_INVALIDES sans add-dir: recu={{reste!r}}", file=sys.stderr)
        sys.exit(99)
    settings_str = reste[1]
else:
    if len(reste) != (1 + n_dirs) + 2:
        print(f"OPTIONS_INVALIDES longueur: recu={{argv!r}}", file=sys.stderr)
        sys.exit(99)
    if reste[0] != "--add-dir":
        print(f"OPTIONS_INVALIDES --add-dir manquant: {{reste!r}}", file=sys.stderr)
        sys.exit(99)
    dirs_recus = [str(Path(d).resolve()) for d in reste[1 : 1 + n_dirs]]
    if dirs_recus != dirs_attendus:
        print(f"OPTIONS_INVALIDES add-dir: recu={{dirs_recus!r}} attendu={{dirs_attendus!r}}", file=sys.stderr)
        sys.exit(99)
    if reste[1 + n_dirs] != "--settings":
        print(f"OPTIONS_INVALIDES --settings manquant: {{reste!r}}", file=sys.stderr)
        sys.exit(99)
    settings_str = reste[2 + n_dirs]

try:
    settings = json.loads(settings_str)
except json.JSONDecodeError as exc:
    print(f"OPTIONS_INVALIDES settings illisible: {{exc}}", file=sys.stderr)
    sys.exit(99)

deny = settings.get("permissions", {{}}).get("deny", [])
attendu_deny = [
    f"{{outil}}({{motif}})"
    for outil in ("Read", "Glob", "Grep")
    for motif in ("//**/.env", "//**/.env.*", "//**/*.pem", "//**/*.key", "//**/.git/**")
]
if deny != attendu_deny:
    print(f"OPTIONS_INVALIDES settings deny: recu={{deny!r}}", file=sys.stderr)
    sys.exit(99)

# Enregistrer la trace de l'appel pour inspection par les tests
trace_path = config_faux.get("trace_path")
if trace_path:
    with open(trace_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({{
            "argv": argv,
            "cwd": str(Path(os.getcwd()).resolve()),
            "stdin": stdin_text,
            "schema_properties": sorted(schema.get("properties", {{}}).keys()),
        }}, ensure_ascii=False) + "\\n")

comportement = config_faux.get("par_role", {{}}).get(role, config_faux.get("defaut", {{}}))
if isinstance(comportement, dict) and "sequence" in comportement:
    seq = comportement["sequence"]
    compteur_path = cfg_path.with_suffix(".compteur.json")
    compteur_path.parent.mkdir(parents=True, exist_ok=True)
    with open(compteur_path, "a+", encoding="utf-8") as cf:
        fcntl.flock(cf.fileno(), fcntl.LOCK_EX)
        try:
            cf.seek(0)
            contenu = cf.read().strip()
            compteurs = json.loads(contenu) if contenu else {{}}
            idx = int(compteurs.get(role, 0))
            compteurs[role] = idx + 1
            cf.seek(0)
            cf.truncate()
            cf.write(json.dumps(compteurs))
            cf.flush()
        finally:
            fcntl.flock(cf.fileno(), fcntl.LOCK_UN)
    comportement = seq[min(idx, len(seq) - 1)]

delai = float(comportement.get("sommeil_s", 0))
if delai > 0:
    time.sleep(delai)

if comportement.get("code_retour", 0) != 0:
    print(comportement.get("stderr", "erreur simulee"), file=sys.stderr)
    sys.exit(int(comportement["code_retour"]))

if "sortie_brute" in comportement:
    sys.stdout.write(str(comportement["sortie_brute"]))
else:
    sys.stdout.write(json.dumps(comportement["json"], ensure_ascii=False))
"""


def creer_faux_claude(
    tmp_path: Path,
    *,
    add_dirs: list[Path],
    add_dirs_par_role: dict[str, list[Path]] | None = None,
    par_role: dict[str, dict[str, Any]] | None = None,
    defaut: dict[str, Any] | None = None,
    trace_path: Path | None = None,
) -> tuple[Path, Path]:
    """Crée un faux binaire `claude` exécutable et renvoie (binaire, fichier_comportement)."""
    comportement_path = tmp_path / "faux_claude_config.json"
    donnees = {
        "add_dirs": [str(d.resolve()) for d in add_dirs],
        "add_dirs_par_role": {
            role: [str(d.resolve()) for d in dirs]
            for role, dirs in (add_dirs_par_role or {}).items()
        },
        "par_role": par_role or {},
        "defaut": defaut or {},
        "trace_path": str(trace_path) if trace_path else None,
    }
    comportement_path.write_text(json.dumps(donnees, ensure_ascii=False, indent=2), encoding="utf-8")

    binaire = tmp_path / "faux_claude"
    binaire.write_text(
        FAUX_CLAUDE_SCRIPT.format(python=sys.executable, chemin_comportement=str(comportement_path)),
        encoding="utf-8",
    )
    binaire.chmod(0o755)
    return binaire, comportement_path


def spec_valide_exemple(titre: str = "Spec exemple", taille: str = "normale") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "titre": titre,
        "resume": "Résumé de la spécification.",
        "taille_estimee": taille,
        "spec_markdown": f"# {titre}\n\n## Objectif\n\nRéaliser la fonctionnalité.\n",
        "criteres_acceptation": ["Les tests unitaires passent."],
        "risques": ["Aucun risque majeur."],
    }


def plan_valide_exemple(
    depot: str = "trone",
    taille: str = "petite",
    nb_taches: int = 1,
    tests: str = "unit",
    cartouche: str | None = "tests-python",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "depot": depot,
        "taille": taille,
        "tests": tests,
        "cartouche": cartouche,
        "taches": [
            {
                "titre": f"Tâche {i}",
                "agent": "antigravity" if i % 2 else "codex",
                "consigne": f"Implémenter la tâche {i}.",
                "fichiers_autorises": ["src/app.py", "tests/**"],
                "delai": 20,
            }
            for i in range(1, nb_taches + 1)
        ],
    }


def livraison_valide_exemple() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "resume": "Branche prête et tests verts.",
        "points_attention": ["Vérifier l'affichage mobile."],
        "verdict_architecte": "pret",
        "recommandation": "Acceptable en l'état.",
    }


@pytest.fixture
def env_atelier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Environnement isolé complet pour tests de l'Atelier avec faux binaire `claude`."""
    depot_dir = tmp_path / "depots" / "trone"
    (depot_dir / "src").mkdir(parents=True)
    (depot_dir / "src" / "app.py").write_text("print('trone')\n", encoding="utf-8")
    (depot_dir / "tests").mkdir()

    hub_dir = tmp_path / "hub"
    hub_dir.mkdir()
    archives_dir = tmp_path / "archives"
    archives_dir.mkdir()
    commandes_dir = tmp_path / "commandes"
    commandes_dir.mkdir()
    idees_path = tmp_path / "idees.jsonl"
    trace_path = tmp_path / "claude_trace.jsonl"

    binaire, comportement_path = creer_faux_claude(
        tmp_path,
        add_dirs=[depot_dir, hub_dir, archives_dir],
        par_role={
            "spec": {"json": spec_valide_exemple()},
            "plan": {"json": plan_valide_exemple()},
            "livraison": {"json": livraison_valide_exemple()},
        },
        trace_path=trace_path,
    )

    depots_toml = tmp_path / "depots.toml"
    depots_toml.write_text(
        f"""
[depots.trone]
chemin = "{depot_dir}"
visibilite = "public"
image = "enclume-python"
reseau = "paquets"
cartouche = "tests-python"

[depots.trone.tests]
unit = "pytest -q"

[depots.trone.limites]
duree_s = 600
memoire_mo = 2048
""",
        encoding="utf-8",
    )

    cfg_toml = tmp_path / "config.toml"
    cfg_toml.write_text(
        f"""
dossier_commandes = "{commandes_dir}"
chemin_archives = "{archives_dir}"
hub = "{hub_dir}"
binaire_claude = "{binaire}"
url_vigie = "http://127.0.0.1:8765/api/usage"
fichier_depots = "{depots_toml}"
fichier_idees = "{idees_path}"
delai_architecte_s = 10
bail_duree_s = 60
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ATELIER_CONFIG", str(cfg_toml))

    cfg: Config = charger_config(cfg_toml)

    def definir_comportement(par_role: dict[str, dict[str, Any]]) -> None:
        courant = json.loads(comportement_path.read_text(encoding="utf-8"))
        courant["par_role"] = par_role
        comportement_path.write_text(json.dumps(courant, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "config": cfg,
        "config_path": cfg_toml,
        "depot_dir": depot_dir,
        "hub_dir": hub_dir,
        "archives_dir": archives_dir,
        "commandes_dir": commandes_dir,
        "idees_path": idees_path,
        "trace_path": trace_path,
        "binaire_claude": binaire,
        "definir_comportement": definir_comportement,
    }


@pytest.fixture(autouse=True)
def _git_local_autorise(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dans l'Enclume, `GIT_ALLOW_PROTOCOL=https` interdit les dépôts locaux (`file`).

    Les tests poussent vers des dépôts nus temporaires : on lève cette restriction pour eux seuls.
    """
    monkeypatch.delenv("GIT_ALLOW_PROTOCOL", raising=False)
