"""Orchestration d'une analyse croisée (plan L1, tâche 2).

Plusieurs stagiaires analysent en parallèle la même cible en lecture seule
(`ia-delegue --lecture`), avec la même consigne préparée par l'architecte confiné,
puis l'architecte consolide leurs comptes rendus (traités comme données) en
`rapport.json` et `rapport.md`.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atelier.architecte import consolider_rapport_analyse, rediger_consigne_analyse
from atelier.config import Config, DepotDeclare
from atelier.erreurs import BailPerdu, ConfigurationInvalide, DemandeInvalide, ErreurDelegation
from atelier.etats import Etat
from atelier.fabrication import (
    _lancer_ia_delegue,
    extraire_chemin_rapport,
    lire_resultat_delegation,
    nom_chantier_delegation,
)
from atelier.quotas import SEUIL_QUOTA_PCT, extraire_pourcentage_5h, lire_quotas_vigie
from atelier.stockage import ecrire_atomique, ecrire_resultat_sous_verrou, horodatage_iso

SCHEMA_COLLECTE_ANALYSE_VERSION = 1
SCHEMA_RAPPORT_ANALYSE_VERSION = 1

AGENTS_ANALYSE_DEFAUT: tuple[str, ...] = ("codex", "antigravity")
AGENTS_ANALYSE_VALIDES: frozenset[str] = frozenset(AGENTS_ANALYSE_DEFAUT)
MAX_CHEMINS_CIBLE = 20
DELAI_ANALYSE_MIN = 20
LIMITE_ACCES_DEPOT = "Les agents ont eu accès à tout le dépôt déclaré."

_CARACTERES_GLOB = ("*", "?", "[")
_LETTRE_LECTEUR = re.compile(r"^[A-Za-z]:")
_ORDRE_GRAVITE: dict[str, int] = {
    "bloquant": 0,
    "important": 1,
    "mineur": 2,
}


@dataclass(frozen=True)
class ResultatCollecteAnalyse:
    """Issue de la phase `analyse_en_cours` (collecte parallèle avant consolidation)."""

    statut: str  # "pret_rapport" | "echec"
    collecte: dict[str, Any] | None = None
    motif: str | None = None
    code_erreur: str | None = None


def _contient_glob(segment: str) -> bool:
    return any(c in segment for c in _CARACTERES_GLOB)


def _est_segment_secret(segment: str) -> bool:
    bas = segment.lower()
    return (
        bas == ".git"
        or bas.startswith(".env")
        or bas.endswith(".pem")
        or bas.endswith(".key")
    )


def _valider_chemin_relatif(
    chemin_brut: Any,
    racine: Path,
    *,
    autoriser_glob: bool,
    contexte: str,
) -> str:
    from pathlib import PurePosixPath

    if not isinstance(chemin_brut, str) or not chemin_brut.strip():
        raise DemandeInvalide(
            f"{contexte} : chemin vide ou non textuel",
            details={"chemin": chemin_brut},
        )
    chemin = chemin_brut.strip()
    if "\x00" in chemin or "\\" in chemin or "\n" in chemin or "\r" in chemin:
        raise DemandeInvalide(
            f"{contexte} : caractères interdits dans le chemin {chemin!r}",
            details={"chemin": chemin},
        )
    if chemin.startswith("/") or chemin.startswith("~") or _LETTRE_LECTEUR.match(chemin):
        raise DemandeInvalide(
            f"{contexte} : chemin absolu interdit ({chemin!r})",
            details={"chemin": chemin},
        )

    posix = PurePosixPath(chemin)
    if posix.is_absolute():
        raise DemandeInvalide(
            f"{contexte} : chemin absolu interdit ({chemin!r})",
            details={"chemin": chemin},
        )

    parties = posix.parts
    if not parties or any(p in ("", ".", "..") for p in parties):
        raise DemandeInvalide(
            f"{contexte} : chemin relatif invalide ou traversée '..' interdite ({chemin!r})",
            details={"chemin": chemin},
        )

    if not autoriser_glob and any(_contient_glob(p) for p in parties):
        raise DemandeInvalide(
            f"{contexte} : motif glob interdit dans le chemin ({chemin!r})",
            details={"chemin": chemin},
        )

    for partie in parties:
        if _est_segment_secret(partie):
            raise DemandeInvalide(
                f"{contexte} : accès interdit au fichier sensible {partie!r} ({chemin!r})",
                details={"chemin": chemin, "segment": partie},
            )

    racine_resolue = racine.resolve()
    courant = racine_resolue
    a_glob = False
    for partie in parties:
        if _contient_glob(partie):
            a_glob = True
            break
        courant = courant / partie
        if courant.is_symlink():
            raise DemandeInvalide(
                f"{contexte} : lien symbolique interdit dans le chemin ({chemin!r})",
                details={"chemin": chemin, "composant": str(courant)},
            )
        if courant.exists() and not courant.resolve().is_relative_to(racine_resolue):
            raise DemandeInvalide(
                f"{contexte} : chemin résolu hors de la racine autorisée ({chemin!r})",
                details={"chemin": chemin},
            )

    if not a_glob:
        final = (racine_resolue / posix.as_posix()).resolve(strict=False)
        if not final.is_relative_to(racine_resolue):
            raise DemandeInvalide(
                f"{contexte} : chemin résolu hors de la racine autorisée ({chemin!r})",
                details={"chemin": chemin},
            )
    elif racine_resolue.is_dir():
        for correspondance in racine_resolue.glob(posix.as_posix()):
            if correspondance.is_symlink():
                raise DemandeInvalide(
                    f"{contexte} : le motif {chemin!r} cible un lien symbolique",
                    details={"chemin": chemin, "cible": str(correspondance)},
                )
            resolu = correspondance.resolve()
            if not resolu.is_relative_to(racine_resolue):
                raise DemandeInvalide(
                    f"{contexte} : le motif {chemin!r} sort de la racine autorisée",
                    details={"chemin": chemin},
                )
            rel_parts = resolu.relative_to(racine_resolue).parts
            if any(_est_segment_secret(p) for p in rel_parts):
                raise DemandeInvalide(
                    f"{contexte} : le motif {chemin!r} cible un fichier sensible",
                    details={"chemin": chemin},
                )

    return posix.as_posix()


def valider_question_analyse(question: Any) -> str:
    """Valide la question soumise pour une analyse croisée."""
    if not isinstance(question, str) or not question.strip():
        raise DemandeInvalide("La question d'analyse ne peut pas être vide")
    return question.strip()


def valider_agents_analyse(agents: Any) -> list[str]:
    """Valide et normalise le sous-ensemble non vide d'agents d'analyse."""
    if agents is None:
        return list(AGENTS_ANALYSE_DEFAUT)
    if isinstance(agents, str) or not isinstance(agents, (list, tuple)):
        raise DemandeInvalide(
            "Le paramètre 'agents' doit être une liste non vide de noms d'agents",
            details={"agents": agents},
        )
    if not agents:
        raise DemandeInvalide(
            "Au moins un agent doit être spécifié pour l'analyse croisée",
            details={"agents": []},
        )
    resultat: list[str] = []
    for item in agents:
        if not isinstance(item, str) or item not in AGENTS_ANALYSE_VALIDES:
            raise DemandeInvalide(
                f"Agent inconnu pour l'analyse croisée : {item!r} "
                f"(attendu : {', '.join(AGENTS_ANALYSE_DEFAUT)})",
                details={"agent": item, "autorises": list(AGENTS_ANALYSE_DEFAUT)},
            )
        if item not in resultat:
            resultat.append(item)
    return resultat


def valider_cible_analyse(
    cible: Any,
    config: Config,
) -> tuple[dict[str, Any], DepotDeclare | None]:
    """Valide strictement la cible d'une analyse croisée (dépôt + chemins ou document du hub)."""
    if not isinstance(cible, dict):
        raise DemandeInvalide("La cible d'analyse doit être un dictionnaire")

    cles = set(cible.keys())
    a_depot = "depot" in cles
    a_document = "document" in cles
    if a_depot == a_document:
        raise DemandeInvalide(
            "La cible doit spécifier exactement 'depot' ou 'document'",
            details={"cles": sorted(cles)},
        )

    if a_depot:
        inconnues = cles - {"depot", "chemins"}
        if inconnues:
            raise DemandeInvalide(
                f"Clés inconnues dans la cible dépôt : {sorted(inconnues)}",
                details={"cles_inconnues": sorted(inconnues)},
            )
        nom_depot = cible["depot"]
        if not isinstance(nom_depot, str) or not nom_depot.strip():
            raise DemandeInvalide("Le nom de dépôt dans la cible ne peut pas être vide")
        nom_depot = nom_depot.strip()
        depot = config.depots.get(nom_depot)
        if depot is None:
            raise ConfigurationInvalide(
                f"Dépôt inconnu ou non déclaré : {nom_depot!r}",
                details={"depot": nom_depot, "depots_connus": sorted(config.depots.keys())},
            )

        chemins_bruts = cible.get("chemins")
        chemins_valides: list[str] = []
        if chemins_bruts is not None:
            if isinstance(chemins_bruts, str) or not isinstance(chemins_bruts, list):
                raise DemandeInvalide(
                    "Le champ 'chemins' de la cible doit être une liste de chemins relatifs"
                )
            if len(chemins_bruts) > MAX_CHEMINS_CIBLE:
                raise DemandeInvalide(
                    f"Trop de chemins dans la cible ({len(chemins_bruts)} > {MAX_CHEMINS_CIBLE})",
                    details={"nb_chemins": len(chemins_bruts), "max": MAX_CHEMINS_CIBLE},
                )
            for item in chemins_bruts:
                chemins_valides.append(
                    _valider_chemin_relatif(
                        item,
                        depot.chemin,
                        autoriser_glob=True,
                        contexte=f"Cible dépôt {nom_depot!r}",
                    )
                )

        return {"depot": nom_depot, "chemins": chemins_valides}, depot

    # Cible document (relatif au hub)
    inconnues = cles - {"document"}
    if inconnues:
        raise DemandeInvalide(
            f"Clés inconnues dans la cible document : {sorted(inconnues)}",
            details={"cles_inconnues": sorted(inconnues)},
        )
    doc_valide = _valider_chemin_relatif(
        cible["document"],
        config.hub,
        autoriser_glob=False,
        contexte="Cible document",
    )
    return {"document": doc_valide}, None


def titre_depuis_question(question: str, *, max_len: int = 120) -> str:
    """Dérive un titre court et propre à partir de la question d'analyse."""
    condense = " ".join(question.split())
    if len(condense) <= max_len:
        return condense
    return condense[: max_len - 1].rstrip() + "…"


def filtrer_agents_selon_quotas(
    agents_demandes: list[str],
    *,
    config: Config,
    seuil_pct: float = SEUIL_QUOTA_PCT,
    lecteur_quotas: Callable[[], dict[str, Any]] | None = None,
    delai_s: float = 5.0,
) -> tuple[list[str], list[dict[str, Any]], dict[str, float | None]]:
    """Applique la règle des 70 % sur la fenêtre 5 h indépendamment pour chaque agent retenu."""
    quotas_5h: dict[str, float | None] = {agent: None for agent in agents_demandes}
    try:
        donnees = (
            lecteur_quotas()
            if lecteur_quotas is not None
            else lire_quotas_vigie(config.url_vigie, delai_s=delai_s)
        )
    except Exception as exc:  # noqa: BLE001 — toute erreur Vigie exclut les agents proprement
        raison = f"quotas inconnus (Vigie injoignable : {exc})"
        absents = [{"agent": agent, "raison": raison} for agent in agents_demandes]
        return [], absents, quotas_5h

    if not isinstance(donnees, dict):
        raison = "quotas inconnus (réponse Vigie invalide)"
        absents = [{"agent": agent, "raison": raison} for agent in agents_demandes]
        return [], absents, quotas_5h

    retenus: list[str] = []
    absents: list[dict[str, Any]] = []
    for agent in agents_demandes:
        pct = extraire_pourcentage_5h(donnees, agent)
        quotas_5h[agent] = pct
        if pct is None:
            absents.append(
                {
                    "agent": agent,
                    "raison": f"quota inconnu (fenêtre 5 h absente pour {agent})",
                }
            )
        elif pct > seuil_pct:
            absents.append(
                {
                    "agent": agent,
                    "raison": f"quota dépassé ({pct:.1f} % > {seuil_pct:.0f} % sur 5 h)",
                }
            )
        else:
            retenus.append(agent)

    return retenus, absents, quotas_5h


def limite_agent_non_participant(agent: str) -> str:
    """Phrase ajoutée par le programme quand le rapport cite un agent qui n'a pas participé."""
    return (
        f"{agent.capitalize()} n'a pas participé à cette analyse : "
        "toute confirmation qui lui serait attribuée est à ignorer."
    )


def id_court_commande(commande_id: str) -> str:
    """Dérive un identifiant court déterministe et sans collision pour une commande."""
    return hashlib.sha256(commande_id.encode("utf-8")).hexdigest()[:10]


def titre_delegation_analyse(commande_id: str, agent: str) -> str:
    """Construit un titre de délégation unique par agent : `analyse-<id court>-<agent>`."""
    return f"analyse-{id_court_commande(commande_id)}-{agent}"


def _integrer_chemins_focus(consigne: str, cible: dict[str, Any]) -> str:
    """Garantit que les chemins de focus fournis sont explicitement cités dans la consigne."""
    chemins = cible.get("chemins") if "depot" in cible else None
    if not chemins:
        return consigne.rstrip() + "\n"
    manquants = [c for c in chemins if c not in consigne]
    if not manquants:
        return consigne.rstrip() + "\n"
    lignes_chemins = "\n".join(f"- `{c}`" for c in chemins)
    return (
        f"{consigne.rstrip()}\n\n"
        "## Chemins de focus\n\n"
        "Concentre l'analyse en priorité sur les chemins suivants :\n"
        f"{lignes_chemins}\n"
    )


def _deleguer_un_agent_lecture(
    *,
    config: Config,
    depot: DepotDeclare | None,
    repo_cible: Path,
    commande_id: str,
    agent: str,
    chemin_consigne: Path,
    delai_min: int,
    evenement_arret: threading.Event | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Lance une délégation `--lecture` pour un agent.

    Renvoie `(compte_rendu, None)` en cas de succès ou `(None, absence)` en cas d'échec.
    Propage `BailPerdu` sans l'avaler.
    """
    titre_delegation = titre_delegation_analyse(commande_id, agent)
    try:
        code_retour, stdout, stderr = _lancer_ia_delegue(
            config=config,
            depot=depot,
            chemin_repo=repo_cible,
            depuis=None,
            commande_id=commande_id,
            agent=agent,
            titre=titre_delegation,
            chemin_consigne=chemin_consigne,
            delai_min=delai_min,
            lecture=True,
            evenement_arret=evenement_arret,
        )
    except BailPerdu:
        raise
    except Exception as exc:  # noqa: BLE001
        return None, {"agent": agent, "raison": f"échec d'exécution : {exc}"}

    chemin_rapport = extraire_chemin_rapport(stdout)
    if chemin_rapport is None:
        extrait = (stderr or stdout).strip()[:300]
        detail = f" ({extrait})" if extrait else ""
        return None, {
            "agent": agent,
            "raison": f"rapport introuvable après délégation (code {code_retour}){detail}",
        }

    try:
        resultat = lire_resultat_delegation(
            chemin_rapport,
            agent_attendu=agent,
            mode_attendu="relecture",
            chantier_attendu=nom_chantier_delegation(commande_id),
            titre_attendu=titre_delegation,
        )
    except ErreurDelegation as exc:
        return None, {"agent": agent, "raison": exc.message}

    if not resultat["ok"] or code_retour != 0:
        raison = str(resultat.get("raison") or f"code de retour {code_retour}")
        return None, {"agent": agent, "raison": raison}

    try:
        texte_rapport = chemin_rapport.read_text(encoding="utf-8")
    except OSError as exc:
        return None, {"agent": agent, "raison": f"impossible de lire le rapport : {exc}"}

    if not texte_rapport.strip():
        return None, {"agent": agent, "raison": "compte rendu vide"}

    return (
        {
            "agent": agent,
            "compte_rendu": texte_rapport,
            "rapport_path": str(chemin_rapport),
            "duree_s": int(resultat["duree_s"]),
            "jetons": int(resultat["jetons"]),
        },
        None,
    )


def executer_collecte_analyse(
    *,
    config: Config,
    commande_id: str,
    commande: dict[str, Any],
    depot: DepotDeclare | None,
    cible: dict[str, Any],
    revision_attendue: int,
    jeton_bail: str | None = None,
    evenement_arret: threading.Event | None = None,
    lecteur_quotas: Callable[[], dict[str, Any]] | None = None,
    delai_min: int = DELAI_ANALYSE_MIN,
) -> ResultatCollecteAnalyse:
    """Exécute la phase `analyse_en_cours` : quotas, consigne architecte, délégations en parallèle."""
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu avant l'analyse croisée de {commande_id}",
            details={"commande_id": commande_id},
        )

    dossier = Path(config.dossier_commandes) / commande_id
    question = valider_question_analyse(commande.get("question"))
    agents_demandes = valider_agents_analyse(commande.get("agents"))

    # 1. Règle des 70 % : écarter immédiatement les agents indisponibles avant de dépenser des jetons
    agents_retenus, agents_absents_quota, quotas_5h = filtrer_agents_selon_quotas(
        agents_demandes,
        config=config,
        lecteur_quotas=lecteur_quotas,
    )
    if not agents_retenus:
        resume_absents = "; ".join(f"{a['agent']} ({a['raison']})" for a in agents_absents_quota)
        return ResultatCollecteAnalyse(
            statut="echec",
            motif=f"Aucun agent disponible pour l'analyse croisée : {resume_absents}",
            code_erreur="AUCUN_AGENT_DISPONIBLE",
        )

    # 2. L'architecte confiné rédige l'unique consigne d'analyse (<= 8 000 caractères)
    sortie_consigne = rediger_consigne_analyse(
        dossier_commande=dossier,
        depot=depot,
        question=question,
        cible=cible,
        config=config,
        evenement_arret=evenement_arret,
    )
    consigne_texte = sortie_consigne["consigne"]
    chemin_consigne = dossier / "analyse" / "consigne.md"
    contenu_consigne = _integrer_chemins_focus(consigne_texte, cible)
    consigne_effective = contenu_consigne.rstrip()
    if jeton_bail is not None:
        ecrire_resultat_sous_verrou(
            dossier,
            chemin_consigne,
            contenu_consigne,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            etat_attendu=Etat.ANALYSE_EN_COURS,
            revision_attendue=revision_attendue,
        )
    else:
        ecrire_atomique(chemin_consigne, contenu_consigne)

    # 3. Délégations `ia-delegue --lecture` en parallèle, même consigne, même délai
    repo_cible = depot.chemin if depot is not None else config.hub
    resultats_par_agent: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
    erreur_bail: BailPerdu | None = None

    with ThreadPoolExecutor(max_workers=len(agents_retenus)) as pool:
        futurs = {
            agent: pool.submit(
                _deleguer_un_agent_lecture,
                config=config,
                depot=depot,
                repo_cible=repo_cible,
                commande_id=commande_id,
                agent=agent,
                chemin_consigne=chemin_consigne,
                delai_min=delai_min,
                evenement_arret=evenement_arret,
            )
            for agent in agents_retenus
        }
        for agent, futur in futurs.items():
            try:
                resultats_par_agent[agent] = futur.result()
            except BailPerdu as exc:
                if erreur_bail is None:
                    erreur_bail = exc

    if erreur_bail is not None:
        raise erreur_bail
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu pendant l'analyse croisée de {commande_id}",
            details={"commande_id": commande_id},
        )

    # Assembler dans l'ordre déterministe des agents demandés
    absents_par_agent: dict[str, dict[str, Any]] = {
        a["agent"]: a for a in agents_absents_quota
    }
    comptes_rendus: list[dict[str, Any]] = []
    agents_absents: list[dict[str, Any]] = []
    jetons_par_agent: dict[str, int] = {}

    for agent in agents_demandes:
        if agent in absents_par_agent:
            agents_absents.append(absents_par_agent[agent])
            continue
        cr, absence = resultats_par_agent[agent]
        if cr is not None:
            comptes_rendus.append(cr)
            jetons_par_agent[agent] = int(cr["jetons"])
        elif absence is not None:
            agents_absents.append(absence)

    if not comptes_rendus:
        resume_absents = "; ".join(f"{a['agent']} ({a['raison']})" for a in agents_absents)
        return ResultatCollecteAnalyse(
            statut="echec",
            motif=f"Aucun agent n'a produit de compte rendu exploitable : {resume_absents}",
            code_erreur="AUCUN_AGENT_DISPONIBLE",
        )

    collecte = {
        "schema_version": SCHEMA_COLLECTE_ANALYSE_VERSION,
        "commande_id": commande_id,
        "question": question,
        "cible": cible,
        "agents_demandes": agents_demandes,
        "agents_presents": [cr["agent"] for cr in comptes_rendus],
        "agents_absents": agents_absents,
        "quotas_5h": quotas_5h,
        "consigne": consigne_effective,
        "delai_min": delai_min,
        "comptes_rendus": comptes_rendus,
        "jetons_par_agent": jetons_par_agent,
        "collecte_le": horodatage_iso(),
    }
    return ResultatCollecteAnalyse(statut="pret_rapport", collecte=collecte)


def construire_rapport_analyse(
    *,
    commande_id: str,
    question: str,
    cible: dict[str, Any],
    collecte: dict[str, Any],
    consolidation: dict[str, Any],
    produit_le: str | None = None,
) -> dict[str, Any]:
    """Assemble le dictionnaire complet de `rapport.json`."""
    limites = list(consolidation["limites"])
    if "depot" in cible and LIMITE_ACCES_DEPOT not in limites:
        limites.append(LIMITE_ACCES_DEPOT)
    # Un agent peut être cité comme sujet sans avoir participé : le programme le dit, quoi qu'affirme le texte du modèle.
    presents = set(collecte.get("agents_presents", []))
    textes = [
        consolidation["resume"],
        *(c["texte"] for c in consolidation["constats"]),
        *consolidation["desaccords"],
        *consolidation["limites"],
    ]
    for agent in sorted(AGENTS_ANALYSE_VALIDES - presents):
        if any(re.search(rf"\b{re.escape(agent)}\b", t, re.IGNORECASE) for t in textes):
            limites.append(limite_agent_non_participant(agent))

    return {
        "schema_version": SCHEMA_RAPPORT_ANALYSE_VERSION,
        "nature": "analyse",
        "commande_id": commande_id,
        "question": question,
        "cible": cible,
        "agents_demandes": list(collecte.get("agents_demandes", [])),
        "agents_presents": list(collecte.get("agents_presents", [])),
        "agents_absents": list(collecte.get("agents_absents", [])),
        "resume": consolidation["resume"],
        "constats": list(consolidation["constats"]),
        "desaccords": list(consolidation["desaccords"]),
        "limites": limites,
        "jetons_par_agent": dict(collecte.get("jetons_par_agent", {})),
        "produit_le": produit_le or horodatage_iso(),
    }


def _cle_tri_constat(constat: dict[str, Any]) -> tuple[int, int]:
    grav = _ORDRE_GRAVITE.get(str(constat.get("gravite", "")), 99)
    return (grav, -len(constat.get("agents", [])))


def _formater_constat_md(constat: dict[str, Any]) -> str:
    gravite = str(constat["gravite"])
    texte = str(constat["texte"])
    agents = list(constat.get("agents", []))
    sources = list(constat.get("sources", []))

    etiq_agents = "agents" if len(agents) > 1 else "agent"
    meta: list[str] = [f"{etiq_agents} : {', '.join(agents)}"]
    if sources:
        sources_fmt = ", ".join(f"`{s}`" for s in sources)
        meta.append(f"sources : {sources_fmt}")
    return f"- **[{gravite}]** {texte} ({' ; '.join(meta)})"


def rendre_rapport_analyse_markdown(rapport: dict[str, Any]) -> str:
    """Rend `rapport.md` dans l'ordre imposé : agents_absents en tête, confirmés, isolés, désaccords."""
    lignes: list[str] = [
        "# Rapport d'analyse croisée",
        "",
        f"- **Commande** : `{rapport.get('commande_id', '')}`",
        f"- **Question** : {rapport.get('question', '')}",
    ]
    cible = rapport.get("cible") or {}
    if "depot" in cible:
        chemins = cible.get("chemins") or []
        suffixe = f" ({', '.join(f'`{c}`' for c in chemins)})" if chemins else ""
        lignes.append(f"- **Cible** : dépôt `{cible['depot']}`{suffixe}")
    elif "document" in cible:
        lignes.append(f"- **Cible** : document `{cible['document']}`")

    presents = list(rapport.get("agents_presents") or [])
    if presents:
        lignes.append(f"- **Agents présents** : {', '.join(presents)}")
    lignes.append("")

    # 1. Agents absents en tête s'il y en a
    absents = list(rapport.get("agents_absents") or [])
    if absents:
        lignes.append("## Agents absents")
        lignes.append("")
        for absent in absents:
            lignes.append(f"- **{absent['agent']}** : {absent['raison']}")
        lignes.append("")

    # 2. Résumé
    lignes.append("## Résumé")
    lignes.append("")
    lignes.append(str(rapport.get("resume", "")).strip())
    lignes.append("")

    constats = list(rapport.get("constats") or [])
    confirmes = sorted(
        [c for c in constats if len(c.get("agents") or []) >= 2],
        key=_cle_tri_constat,
    )
    isoles = sorted(
        [c for c in constats if len(c.get("agents") or []) <= 1],
        key=_cle_tri_constat,
    )

    # 3. Constats confirmés par plusieurs agents d'abord
    lignes.append("## Constats confirmés")
    lignes.append("")
    if confirmes:
        for constat in confirmes:
            lignes.append(_formater_constat_md(constat))
    else:
        lignes.append("_Aucun constat confirmé par plusieurs agents._")
    lignes.append("")

    # 4. Constats isolés ensuite
    lignes.append("## Constats isolés")
    lignes.append("")
    if isoles:
        for constat in isoles:
            lignes.append(_formater_constat_md(constat))
    else:
        lignes.append("_Aucun constat isolé._")
    lignes.append("")

    # 5. Désaccords
    desaccords = list(rapport.get("desaccords") or [])
    lignes.append("## Désaccords")
    lignes.append("")
    if desaccords:
        for item in desaccords:
            lignes.append(f"- {item}")
    else:
        lignes.append("_Aucun désaccord relevé._")
    lignes.append("")

    # 6. Limites
    limites = list(rapport.get("limites") or [])
    if limites:
        lignes.append("## Limites")
        lignes.append("")
        for item in limites:
            lignes.append(f"- {item}")
        lignes.append("")

    return "\n".join(lignes)


def executer_consolidation_analyse(
    *,
    config: Config,
    commande_id: str,
    commande: dict[str, Any],
    depot: DepotDeclare | None,
    cible: dict[str, Any],
    collecte: dict[str, Any],
    evenement_arret: threading.Event | None = None,
) -> tuple[dict[str, Any], str]:
    """Consolide la collecte d'une analyse croisée et produit `(rapport_json, rapport_md)`."""
    question = valider_question_analyse(commande.get("question") or collecte.get("question"))
    consolidation = consolider_rapport_analyse(
        dossier_commande=Path(config.dossier_commandes) / commande_id,
        depot=depot,
        question=question,
        cible=cible,
        comptes_rendus=list(collecte.get("comptes_rendus", [])),
        agents_absents=list(collecte.get("agents_absents", [])),
        config=config,
        evenement_arret=evenement_arret,
    )
    rapport_json = construire_rapport_analyse(
        commande_id=commande_id,
        question=question,
        cible=cible,
        collecte=collecte,
        consolidation=consolidation,
    )
    rapport_md = rendre_rapport_analyse_markdown(rapport_json)
    return rapport_json, rapport_md
