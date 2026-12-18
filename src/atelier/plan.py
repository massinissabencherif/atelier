"""Schéma v1 et validateur strict de plan.json (sections 3 et 8)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any

from atelier.config import Config, DepotDeclare
from atelier.erreurs import PlanInvalide

SCHEMA_PLAN_VERSION = 1
AGENTS_VALIDES: frozenset[str] = frozenset({"antigravity", "codex"})
TAILLES_VALIDES: frozenset[str] = frozenset({"petite", "normale", "grande"})
MIN_TACHES = 1
MAX_TACHES = 6
DELAI_MIN_MINUTES = 1
DELAI_MAX_MINUTES = 90

_CLES_PLAN = frozenset({"schema_version", "depot", "taille", "tests", "cartouche", "taches"})
_CLES_TACHE = frozenset({"titre", "agent", "consigne", "fichiers_autorises", "delai"})
_CARACTERES_GLOB = ("*", "?", "[")
_LETTRE_LECTEUR = re.compile(r"^[A-Za-z]:")


def schema_plan_json(
    depot: DepotDeclare | None = None,
    cartouches_connues: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Renvoie le JSON Schema v1 pour plan.json (utilisé avec --json-schema)."""
    prop_depot: dict[str, Any] = {"type": "string", "minLength": 1}
    if depot is not None:
        prop_depot = {"type": "string", "const": depot.nom}

    prop_tests: dict[str, Any] = {"type": "string", "minLength": 1}
    if depot is not None:
        prop_tests = {"type": "string", "enum": sorted(depot.tests.keys())}

    if cartouches_connues:
        prop_cartouche: dict[str, Any] = {
            "anyOf": [
                {"type": "null"},
                {"type": "string", "enum": sorted(cartouches_connues)},
            ]
        }
    else:
        prop_cartouche = {"type": ["string", "null"]}

    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["schema_version", "depot", "taille", "tests", "cartouche", "taches"],
        "properties": {
            "schema_version": {"type": "integer", "const": SCHEMA_PLAN_VERSION},
            "depot": prop_depot,
            "taille": {"type": "string", "enum": sorted(TAILLES_VALIDES)},
            "tests": prop_tests,
            "cartouche": prop_cartouche,
            "taches": {
                "type": "array",
                "minItems": MIN_TACHES,
                "maxItems": MAX_TACHES,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["titre", "agent", "consigne", "fichiers_autorises", "delai"],
                    "properties": {
                        "titre": {"type": "string", "minLength": 1, "maxLength": 200},
                        "agent": {"type": "string", "enum": sorted(AGENTS_VALIDES)},
                        "consigne": {"type": "string", "minLength": 1},
                        "fichiers_autorises": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "string", "minLength": 1},
                        },
                        "delai": {
                            "type": "integer",
                            "minimum": DELAI_MIN_MINUTES,
                            "maximum": DELAI_MAX_MINUTES,
                        },
                    },
                },
            },
        },
    }


def _contient_glob(segment: str) -> bool:
    return any(c in segment for c in _CARACTERES_GLOB)


def _valider_chemin_autorise(chemin_brut: Any, racine_depot: Path, index_tache: int) -> str:
    if not isinstance(chemin_brut, str) or not chemin_brut.strip():
        raise PlanInvalide(
            f"Tâche #{index_tache} : chemin autorisé vide ou non textuel",
            details={"tache": index_tache, "chemin": chemin_brut},
        )
    chemin = chemin_brut.strip()
    if "\x00" in chemin or "\\" in chemin:
        raise PlanInvalide(
            f"Tâche #{index_tache} : caractères interdits dans le chemin {chemin!r}",
            details={"tache": index_tache, "chemin": chemin},
        )
    if chemin.startswith("/") or chemin.startswith("~") or _LETTRE_LECTEUR.match(chemin):
        raise PlanInvalide(
            f"Tâche #{index_tache} : chemin absolu interdit ({chemin!r})",
            details={"tache": index_tache, "chemin": chemin},
        )

    posix = PurePosixPath(chemin)
    if posix.is_absolute():
        raise PlanInvalide(
            f"Tâche #{index_tache} : chemin absolu interdit ({chemin!r})",
            details={"tache": index_tache, "chemin": chemin},
        )

    parties = posix.parts
    if not parties or any(p in ("", ".", "..") for p in parties):
        raise PlanInvalide(
            f"Tâche #{index_tache} : chemin relatif invalide ou traversée '..' interdite ({chemin!r})",
            details={"tache": index_tache, "chemin": chemin},
        )

    # Interdire l'accès direct à .git et aux fichiers .env
    for p in parties:
        if p == ".git" or p == ".env" or p.startswith(".env."):
            raise PlanInvalide(
                f"Tâche #{index_tache} : accès interdit à {p!r} dans {chemin!r}",
                details={"tache": index_tache, "chemin": chemin},
            )

    # Vérification anti-liens symboliques et confinement dans la racine du dépôt
    racine = racine_depot.resolve()
    courant = racine
    a_glob = False
    for partie in parties:
        if _contient_glob(partie):
            a_glob = True
            break
        courant = courant / partie
        if courant.is_symlink():
            raise PlanInvalide(
                f"Tâche #{index_tache} : lien symbolique interdit dans le chemin {chemin!r}",
                details={"tache": index_tache, "chemin": chemin, "composant": str(courant)},
            )

    if courant.exists():
        resolu = courant.resolve()
        if not resolu.is_relative_to(racine):
            raise PlanInvalide(
                f"Tâche #{index_tache} : chemin résolu hors du dépôt ({chemin!r})",
                details={"tache": index_tache, "chemin": chemin},
            )

    if a_glob and racine.is_dir():
        for correspondance in racine.glob(chemin):
            if correspondance.is_symlink():
                raise PlanInvalide(
                    f"Tâche #{index_tache} : le motif {chemin!r} cible un lien symbolique",
                    details={"tache": index_tache, "chemin": chemin, "cible": str(correspondance)},
                )
            if not correspondance.resolve().is_relative_to(racine):
                raise PlanInvalide(
                    f"Tâche #{index_tache} : le motif {chemin!r} sort du dépôt",
                    details={"tache": index_tache, "chemin": chemin},
                )

    return chemin


def _valider_tache(brut: Any, racine_depot: Path, index: int) -> dict[str, Any]:
    if not isinstance(brut, dict):
        raise PlanInvalide(
            f"Tâche #{index} : objet JSON attendu",
            details={"tache": index},
        )
    inconnues = set(brut.keys()) - _CLES_TACHE
    if inconnues:
        raise PlanInvalide(
            f"Tâche #{index} : clés inconnues {sorted(inconnues)}",
            details={"tache": index, "cles_inconnues": sorted(inconnues)},
        )
    manquantes = _CLES_TACHE - set(brut.keys())
    if manquantes:
        raise PlanInvalide(
            f"Tâche #{index} : clés manquantes {sorted(manquantes)}",
            details={"tache": index, "cles_manquantes": sorted(manquantes)},
        )

    titre = brut["titre"]
    if not isinstance(titre, str) or not titre.strip() or len(titre.strip()) > 200:
        raise PlanInvalide(
            f"Tâche #{index} : titre invalide (1 à 200 caractères requis)",
            details={"tache": index},
        )

    agent = brut["agent"]
    if not isinstance(agent, str) or agent not in AGENTS_VALIDES:
        raise PlanInvalide(
            f"Tâche #{index} : agent inconnu {agent!r} (attendu : {', '.join(sorted(AGENTS_VALIDES))})",
            details={"tache": index, "agent": agent},
        )

    consigne = brut["consigne"]
    if not isinstance(consigne, str) or not consigne.strip():
        raise PlanInvalide(
            f"Tâche #{index} : consigne vide",
            details={"tache": index},
        )

    delai = brut["delai"]
    if isinstance(delai, bool) or not isinstance(delai, int) or not (DELAI_MIN_MINUTES <= delai <= DELAI_MAX_MINUTES):
        raise PlanInvalide(
            f"Tâche #{index} : délai invalide {delai!r} (entier entre {DELAI_MIN_MINUTES} et {DELAI_MAX_MINUTES} min)",
            details={"tache": index, "delai": delai},
        )

    fichiers = brut["fichiers_autorises"]
    if not isinstance(fichiers, list) or not fichiers:
        raise PlanInvalide(
            f"Tâche #{index} : 'fichiers_autorises' doit être une liste non vide",
            details={"tache": index},
        )
    fichiers_valides = [
        _valider_chemin_autorise(f, racine_depot, index) for f in fichiers
    ]

    return {
        "titre": titre.strip(),
        "agent": agent,
        "consigne": consigne.strip(),
        "fichiers_autorises": fichiers_valides,
        "delai": delai,
    }


def valider_plan(
    donnees: Any,
    config: Config,
    *,
    depot_attendu: str | None = None,
) -> dict[str, Any]:
    """Valide strictement un plan.json (sections 3 et 8) et renvoie la version normalisée."""
    if not isinstance(donnees, dict):
        raise PlanInvalide("plan.json doit être un objet JSON")

    inconnues = set(donnees.keys()) - _CLES_PLAN
    if inconnues:
        raise PlanInvalide(
            f"plan.json : clés inconnues {sorted(inconnues)}",
            details={"cles_inconnues": sorted(inconnues)},
        )
    requises = _CLES_PLAN - {"cartouche"}
    manquantes = requises - set(donnees.keys())
    if manquantes:
        raise PlanInvalide(
            f"plan.json : clés manquantes {sorted(manquantes)}",
            details={"cles_manquantes": sorted(manquantes)},
        )

    version = donnees["schema_version"]
    if isinstance(version, bool) or version != SCHEMA_PLAN_VERSION:
        raise PlanInvalide(
            f"plan.json : schema_version invalide {version!r} (attendu : {SCHEMA_PLAN_VERSION})",
            details={"schema_version": version},
        )

    nom_depot = donnees["depot"]
    if not isinstance(nom_depot, str) or nom_depot not in config.depots:
        raise PlanInvalide(
            f"plan.json : dépôt inconnu ou non déclaré ({nom_depot!r})",
            details={"depot": nom_depot, "depots_connus": sorted(config.depots.keys())},
        )
    if depot_attendu is not None and nom_depot != depot_attendu:
        raise PlanInvalide(
            f"plan.json : dépôt {nom_depot!r} différent du dépôt de la commande ({depot_attendu!r})",
            details={"depot": nom_depot, "depot_attendu": depot_attendu},
        )
    depot = config.depots[nom_depot]

    taille = donnees["taille"]
    if not isinstance(taille, str) or taille not in TAILLES_VALIDES:
        raise PlanInvalide(
            f"plan.json : taille invalide {taille!r} (attendu : {', '.join(sorted(TAILLES_VALIDES))})",
            details={"taille": taille},
        )

    nom_test = donnees["tests"]
    if not isinstance(nom_test, str) or nom_test not in depot.tests:
        raise PlanInvalide(
            f"plan.json : commande de test non déclarée pour {nom_depot!r} ({nom_test!r})",
            details={"tests": nom_test, "tests_declares": sorted(depot.tests.keys())},
        )

    cartouche = donnees.get("cartouche")
    if cartouche is not None:
        if not isinstance(cartouche, str) or cartouche not in config.cartouches_connues:
            raise PlanInvalide(
                f"plan.json : cartouche inconnue ({cartouche!r})",
                details={"cartouche": cartouche, "cartouches_connues": list(config.cartouches_connues)},
            )

    taches_brutes = donnees["taches"]
    if not isinstance(taches_brutes, list) or not (MIN_TACHES <= len(taches_brutes) <= MAX_TACHES):
        raise PlanInvalide(
            f"plan.json : le nombre de tâches doit être compris entre {MIN_TACHES} et {MAX_TACHES}",
            details={"nb_taches": len(taches_brutes) if isinstance(taches_brutes, list) else None},
        )

    taches = [
        _valider_tache(t, depot.chemin, idx) for idx, t in enumerate(taches_brutes, start=1)
    ]

    return {
        "schema_version": SCHEMA_PLAN_VERSION,
        "depot": nom_depot,
        "taille": taille,
        "tests": nom_test,
        "cartouche": cartouche,
        "taches": taches,
    }
