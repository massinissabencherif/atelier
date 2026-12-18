"""Lecture des quotas Vigie et règle des 70 % sur la fenêtre de 5 h (section 3)."""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from atelier.erreurs import ErreurQuotas

SEUIL_QUOTA_PCT: float = 70.0
AUTRE_AGENT: dict[str, str] = {
    "antigravity": "codex",
    "codex": "antigravity",
}


@dataclass(frozen=True)
class DecisionQuota:
    """Décision déterministe issue du contrôle des quotas avant une délégation."""

    autorise: bool
    agent_choisi: str | None
    agent_prevu: str
    bascule: bool
    motif: str | None
    quotas_5h: dict[str, float | None]


def _est_fenetre_5h(nom: Any) -> bool:
    if not isinstance(nom, str):
        return False
    return "".join(nom.lower().split()) == "5h"


def _valeur_fenetre(fenetre: Any) -> float | None:
    if not isinstance(fenetre, dict):
        return None
    if not _est_fenetre_5h(fenetre.get("nom")):
        return None
    if fenetre.get("reinitialisee") is True:
        return 0.0
    brut = fenetre.get("utilise")
    if isinstance(brut, bool) or not isinstance(brut, (int, float)):
        return None
    val = float(brut)
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def extraire_pourcentage_5h(donnees: Any, agent: str) -> float | None:
    """Extrait le pourcentage d'utilisation sur la fenêtre de 5 h pour un agent.

    Supporte les deux formes renvoyées par la Vigie :
    - `donnees[agent]["fenetres"]` (ex. codex) ;
    - `donnees[agent]["groupes"][*]["fenetres"]` (ex. antigravity : max des groupes).
    """
    if not isinstance(donnees, dict):
        return None
    bloc = donnees.get(agent)
    if not isinstance(bloc, dict):
        return None

    valeurs: list[float] = []

    fenetres = bloc.get("fenetres")
    if isinstance(fenetres, list):
        for fen in fenetres:
            val = _valeur_fenetre(fen)
            if val is not None:
                valeurs.append(val)

    groupes = bloc.get("groupes")
    if isinstance(groupes, list):
        for groupe in groupes:
            if not isinstance(groupe, dict):
                continue
            fen_g = groupe.get("fenetres")
            if isinstance(fen_g, list):
                for fen in fen_g:
                    val = _valeur_fenetre(fen)
                    if val is not None:
                        valeurs.append(val)

    if not valeurs:
        return None
    return max(valeurs)


def lire_quotas_vigie(url_vigie: str, *, delai_s: float = 5.0) -> dict[str, Any]:
    """Interroge l'API HTTP de la Vigie (`/api/usage`) et renvoie le JSON décodé."""
    requete = urllib.request.Request(
        url_vigie,
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(requete, timeout=delai_s) as reponse:
            statut = getattr(reponse, "status", 200)
            if statut != 200:
                raise ErreurQuotas(
                    f"La Vigie a répondu avec le statut HTTP {statut}",
                    code="VIGIE_INJOIGNABLE",
                    details={"url": url_vigie, "statut": statut},
                )
            brut = reponse.read().decode("utf-8", errors="replace")
    except ErreurQuotas:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ErreurQuotas(
            f"Vigie injoignable ({url_vigie}) : {exc}",
            code="VIGIE_INJOIGNABLE",
            details={"url": url_vigie},
        ) from exc

    try:
        donnees = json.loads(brut)
    except json.JSONDecodeError as exc:
        raise ErreurQuotas(
            f"Réponse JSON invalide de la Vigie : {exc}",
            code="VIGIE_REPONSE_INVALIDE",
            details={"url": url_vigie},
        ) from exc
    if not isinstance(donnees, dict):
        raise ErreurQuotas(
            "Réponse Vigie invalide (objet JSON attendu)",
            code="VIGIE_REPONSE_INVALIDE",
            details={"url": url_vigie},
        )
    return donnees


def choisir_agent_selon_quotas(
    agent_prevu: str,
    *,
    url_vigie: str,
    seuil_pct: float = SEUIL_QUOTA_PCT,
    lecteur: Callable[[], dict[str, Any]] | None = None,
    delai_s: float = 5.0,
) -> DecisionQuota:
    """Applique la règle des 70 % sur la fenêtre 5 h avant une délégation.

    - Agent prévu <= 70 % → conservé ;
    - Agent prévu > 70 % et autre agent <= 70 % → bascule sur l'autre agent ;
    - Les deux > 70 % → `autorise=False` avec motif (passage à `en_attente`) ;
    - Vigie injoignable ou données absentes → `autorise=False` (« quotas inconnus »).
    """
    if agent_prevu not in AUTRE_AGENT:
        raise ErreurQuotas(
            f"Agent inconnu pour contrôle de quota : {agent_prevu!r}",
            code="AGENT_INCONNU",
            details={"agent": agent_prevu},
        )
    autre = AUTRE_AGENT[agent_prevu]

    try:
        donnees = lecteur() if lecteur is not None else lire_quotas_vigie(url_vigie, delai_s=delai_s)
    except Exception as exc:  # noqa: BLE001 — toute erreur Vigie mène à "quotas inconnus"
        return DecisionQuota(
            autorise=False,
            agent_choisi=None,
            agent_prevu=agent_prevu,
            bascule=False,
            motif=f"quotas inconnus (Vigie injoignable : {exc})",
            quotas_5h={agent_prevu: None, autre: None},
        )

    if not isinstance(donnees, dict):
        return DecisionQuota(
            autorise=False,
            agent_choisi=None,
            agent_prevu=agent_prevu,
            bascule=False,
            motif="quotas inconnus (réponse Vigie invalide)",
            quotas_5h={agent_prevu: None, autre: None},
        )

    pct_prevu = extraire_pourcentage_5h(donnees, agent_prevu)
    pct_autre = extraire_pourcentage_5h(donnees, autre)
    quotas_5h = {agent_prevu: pct_prevu, autre: pct_autre}

    if pct_prevu is None:
        return DecisionQuota(
            autorise=False,
            agent_choisi=None,
            agent_prevu=agent_prevu,
            bascule=False,
            motif=f"quotas inconnus (fenêtre 5 h absente pour {agent_prevu})",
            quotas_5h=quotas_5h,
        )

    if pct_prevu <= seuil_pct:
        return DecisionQuota(
            autorise=True,
            agent_choisi=agent_prevu,
            agent_prevu=agent_prevu,
            bascule=False,
            motif=None,
            quotas_5h=quotas_5h,
        )

    # Agent prévu au-delà du seuil (> 70 %) : tenter l'autre agent
    if pct_autre is None:
        return DecisionQuota(
            autorise=False,
            agent_choisi=None,
            agent_prevu=agent_prevu,
            bascule=False,
            motif=(
                f"quotas inconnus pour {autre} "
                f"({agent_prevu} au-delà de {seuil_pct:.0f} % : {pct_prevu:.1f} %)"
            ),
            quotas_5h=quotas_5h,
        )

    if pct_autre <= seuil_pct:
        return DecisionQuota(
            autorise=True,
            agent_choisi=autre,
            agent_prevu=agent_prevu,
            bascule=True,
            motif=(
                f"{agent_prevu} au-delà de {seuil_pct:.0f} % ({pct_prevu:.1f} %), "
                f"bascule vers {autre} ({pct_autre:.1f} %)"
            ),
            quotas_5h=quotas_5h,
        )

    return DecisionQuota(
        autorise=False,
        agent_choisi=None,
        agent_prevu=agent_prevu,
        bascule=False,
        motif=(
            f"quotas dépassés (> {seuil_pct:.0f} % sur 5 h) : "
            f"{agent_prevu} à {pct_prevu:.1f} %, {autre} à {pct_autre:.1f} %"
        ),
        quotas_5h=quotas_5h,
    )
