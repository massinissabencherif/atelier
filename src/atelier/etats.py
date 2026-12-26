"""Machine à états exhaustive de l'Atelier (conception section 2, additif 2026-12-18 et plan L1)."""

from __future__ import annotations

from enum import StrEnum

from atelier.erreurs import TransitionInterdite


class Nature(StrEnum):
    """Natures d'une commande dans l'Atelier."""

    MODIFICATION = "modification"
    ANALYSE = "analyse"
    ETUDE = "etude"


NATURE_DEFAUT: Nature = Nature.MODIFICATION


class Etat(StrEnum):
    """États d'une commande dans l'Atelier."""

    SPEC_EN_COURS = "spec_en_cours"
    PLAN_EN_COURS = "plan_en_cours"
    SPEC_PROPOSEE = "spec_proposee"
    EN_ATTENTE = "en_attente"
    EN_FABRICATION = "en_fabrication"
    ANNULATION_DEMANDEE = "annulation_demandee"
    VERIFICATION = "verification"
    LIVREE = "livree"
    INTEGRATION = "integration"
    PUSH_EN_ATTENTE = "push_en_attente"
    CONFLIT = "conflit"
    ANALYSE_EN_COURS = "analyse_en_cours"
    ETUDE_PLAN_EN_COURS = "etude_plan_en_cours"
    ETUDE_PLAN_PROPOSE = "etude_plan_propose"
    ETUDE_FABRICATION = "etude_fabrication"
    ETUDE_EXECUTION = "etude_execution"
    RAPPORT_EN_COURS = "rapport_en_cours"
    RAPPORT_PRET = "rapport_pret"
    INTERROMPUE = "interrompue"
    ECHEC = "echec"
    ACCEPTEE = "acceptee"
    ABANDONNEE = "abandonnee"


ETATS_INITIAUX_PAR_NATURE: dict[Nature, frozenset[Etat]] = {
    Nature.MODIFICATION: frozenset({Etat.SPEC_EN_COURS, Etat.PLAN_EN_COURS}),
    Nature.ANALYSE: frozenset({Etat.ANALYSE_EN_COURS}),
    Nature.ETUDE: frozenset({Etat.ETUDE_PLAN_EN_COURS}),
}
ETATS_INITIAUX: frozenset[Etat] = frozenset().union(*ETATS_INITIAUX_PAR_NATURE.values())
ETATS_FINAUX: frozenset[Etat] = frozenset({Etat.ACCEPTEE, Etat.ABANDONNEE, Etat.RAPPORT_PRET})
ETATS_ACTIFS: frozenset[Etat] = frozenset(
    {
        Etat.SPEC_EN_COURS,
        Etat.PLAN_EN_COURS,
        Etat.EN_FABRICATION,
        Etat.VERIFICATION,
        Etat.INTEGRATION,
        Etat.ANALYSE_EN_COURS,
        Etat.ETUDE_PLAN_EN_COURS,
        Etat.ETUDE_FABRICATION,
        Etat.ETUDE_EXECUTION,
        Etat.RAPPORT_EN_COURS,
    }
)

# Partage du temps dans les mesures d'utilité. Tout état non final est dans un des deux ensembles (test dédié).
ETATS_ATTENTE_MASSI: frozenset[Etat] = frozenset(
    {
        Etat.SPEC_PROPOSEE,
        Etat.EN_ATTENTE,
        Etat.LIVREE,
        Etat.ETUDE_PLAN_PROPOSE,
        Etat.PUSH_EN_ATTENTE,
        Etat.CONFLIT,
        Etat.INTERROMPUE,
        Etat.ECHEC,
    }
)
ETATS_TRAVAIL_FORGE: frozenset[Etat] = ETATS_ACTIFS | frozenset({Etat.ANNULATION_DEMANDEE})

ETATS_COMMUNS: frozenset[Etat] = frozenset(
    {
        Etat.ANNULATION_DEMANDEE,
        Etat.INTERROMPUE,
        Etat.ECHEC,
        Etat.ABANDONNEE,
    }
)

ETATS_PAR_NATURE: dict[Nature, frozenset[Etat]] = {
    Nature.MODIFICATION: ETATS_COMMUNS
    | frozenset(
        {
            Etat.SPEC_EN_COURS,
            Etat.PLAN_EN_COURS,
            Etat.SPEC_PROPOSEE,
            Etat.EN_ATTENTE,
            Etat.EN_FABRICATION,
            Etat.VERIFICATION,
            Etat.LIVREE,
            Etat.INTEGRATION,
            Etat.PUSH_EN_ATTENTE,
            Etat.CONFLIT,
            Etat.ACCEPTEE,
        }
    ),
    Nature.ANALYSE: ETATS_COMMUNS
    | frozenset(
        {
            Etat.ANALYSE_EN_COURS,
            Etat.RAPPORT_EN_COURS,
            Etat.RAPPORT_PRET,
        }
    ),
    Nature.ETUDE: ETATS_COMMUNS
    | frozenset(
        {
            Etat.ETUDE_PLAN_EN_COURS,
            Etat.ETUDE_PLAN_PROPOSE,
            Etat.ETUDE_FABRICATION,
            Etat.ETUDE_EXECUTION,
            Etat.RAPPORT_EN_COURS,
            Etat.RAPPORT_PRET,
        }
    ),
}

TRANSITIONS: dict[Etat, frozenset[Etat]] = {
    Etat.SPEC_EN_COURS: frozenset(
        {
            Etat.SPEC_PROPOSEE,
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.PLAN_EN_COURS: frozenset(
        {
            Etat.EN_ATTENTE,
            Etat.SPEC_EN_COURS,  # voie rapide jugée normale ou grande → voie normale
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.SPEC_PROPOSEE: frozenset(
        {
            Etat.SPEC_EN_COURS,  # Corriger
            Etat.EN_ATTENTE,  # Valider
            Etat.ABANDONNEE,
        }
    ),
    Etat.EN_ATTENTE: frozenset(
        {
            Etat.EN_FABRICATION,
            Etat.ABANDONNEE,
        }
    ),
    Etat.EN_FABRICATION: frozenset(
        {
            Etat.VERIFICATION,
            Etat.EN_ATTENTE,  # quota dépassé ou Vigie injoignable avant une délégation
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.ANNULATION_DEMANDEE: frozenset(
        {
            Etat.ABANDONNEE,
        }
    ),
    Etat.VERIFICATION: frozenset(
        {
            Etat.LIVREE,
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.LIVREE: frozenset(
        {
            Etat.INTEGRATION,  # Accepter
            Etat.EN_ATTENTE,  # Renvoyer
            Etat.ABANDONNEE,
        }
    ),
    Etat.INTEGRATION: frozenset(
        {
            Etat.ACCEPTEE,
            Etat.CONFLIT,
            Etat.PUSH_EN_ATTENTE,
            Etat.INTERROMPUE,
            Etat.ECHEC,
        }
    ),
    Etat.PUSH_EN_ATTENTE: frozenset(
        {
            Etat.ACCEPTEE,  # Réessayer push
            Etat.CONFLIT,
            Etat.ECHEC,  # invariant de sécurité invalide lors d'une reprise
            Etat.ABANDONNEE,
        }
    ),
    Etat.CONFLIT: frozenset(
        {
            Etat.EN_ATTENTE,  # nouvelle passe
            Etat.ABANDONNEE,
        }
    ),
    Etat.ANALYSE_EN_COURS: frozenset(
        {
            Etat.RAPPORT_EN_COURS,
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.ETUDE_PLAN_EN_COURS: frozenset(
        {
            Etat.ETUDE_PLAN_PROPOSE,
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.ETUDE_PLAN_PROPOSE: frozenset(
        {
            Etat.ETUDE_FABRICATION,  # Valider (avec variantes)
            Etat.ETUDE_EXECUTION,  # Valider (sans variante)
            Etat.ETUDE_PLAN_EN_COURS,  # Corriger
            Etat.ABANDONNEE,
        }
    ),
    Etat.ETUDE_FABRICATION: frozenset(
        {
            Etat.ETUDE_EXECUTION,
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.ETUDE_EXECUTION: frozenset(
        {
            Etat.RAPPORT_EN_COURS,
            Etat.ECHEC,
            Etat.INTERROMPUE,
            Etat.ANNULATION_DEMANDEE,
        }
    ),
    Etat.RAPPORT_EN_COURS: frozenset(
        {
            Etat.RAPPORT_PRET,
            Etat.ECHEC,
            Etat.INTERROMPUE,
        }
    ),
    Etat.INTERROMPUE: frozenset(
        {
            Etat.SPEC_EN_COURS,
            Etat.PLAN_EN_COURS,
            Etat.EN_FABRICATION,
            Etat.VERIFICATION,
            Etat.INTEGRATION,
            Etat.ANALYSE_EN_COURS,
            Etat.ETUDE_PLAN_EN_COURS,
            Etat.ETUDE_FABRICATION,
            Etat.ETUDE_EXECUTION,
            Etat.RAPPORT_EN_COURS,
            Etat.ABANDONNEE,
        }
    ),
    Etat.ECHEC: frozenset(
        {
            Etat.EN_ATTENTE,  # Réessayer (fabrication/vérification)
            Etat.SPEC_EN_COURS,  # Réessayer (spec)
            Etat.PLAN_EN_COURS,  # Réessayer (voie rapide)
            Etat.ANALYSE_EN_COURS,  # Réessayer (analyse)
            Etat.ETUDE_PLAN_EN_COURS,  # Réessayer (plan d'étude)
            Etat.ETUDE_FABRICATION,  # Réessayer (fabrication d'étude)
            Etat.ETUDE_EXECUTION,  # Réessayer (exécution d'étude)
            Etat.RAPPORT_EN_COURS,  # Réessayer (rapport)
            Etat.ABANDONNEE,
        }
    ),
    Etat.ACCEPTEE: frozenset(),
    Etat.ABANDONNEE: frozenset(),
    Etat.RAPPORT_PRET: frozenset(),
}


def _normaliser_etat(valeur: Etat | str, role: str) -> Etat:
    if isinstance(valeur, Etat):
        return valeur
    try:
        return Etat(valeur)
    except ValueError as exc:
        raise TransitionInterdite(
            f"État {role} inconnu : {valeur!r}",
            details={role: valeur},
        ) from exc


def _normaliser_nature(valeur: Nature | str) -> Nature:
    if isinstance(valeur, Nature):
        return valeur
    try:
        return Nature(valeur)
    except ValueError as exc:
        raise TransitionInterdite(
            f"Nature de commande inconnue : {valeur!r}",
            details={"nature": valeur},
        ) from exc


def etat_appartient_a_nature(etat: Etat | str, nature: Nature | str) -> bool:
    """Indique si `etat` est permis pour une commande de la nature donnée."""
    try:
        etat_norm = _normaliser_etat(etat, "etat")
        nature_norm = _normaliser_nature(nature)
    except TransitionInterdite:
        return False
    return etat_norm in ETATS_PAR_NATURE[nature_norm]


def transitions_possibles(
    source: Etat | str,
    *,
    nature: Nature | str | None = None,
) -> frozenset[Etat]:
    """Renvoie l'ensemble des états accessibles depuis `source` (filtré par `nature` si fournie)."""
    etat_source = _normaliser_etat(source, "source")
    if nature is None:
        return TRANSITIONS[etat_source]
    nature_norm = _normaliser_nature(nature)
    autorises_nature = ETATS_PAR_NATURE[nature_norm]
    if etat_source not in autorises_nature:
        return frozenset()
    return TRANSITIONS[etat_source] & autorises_nature


def transition_autorisee(
    source: Etat | str,
    cible: Etat | str,
    *,
    nature: Nature | str | None = None,
) -> bool:
    """Indique si la transition `source -> cible` est autorisée (y compris pour `nature` si fournie)."""
    try:
        etat_source = _normaliser_etat(source, "source")
        etat_cible = _normaliser_etat(cible, "cible")
        nature_norm = _normaliser_nature(nature) if nature is not None else None
    except TransitionInterdite:
        return False
    if nature_norm is not None:
        autorises_nature = ETATS_PAR_NATURE[nature_norm]
        if etat_source not in autorises_nature or etat_cible not in autorises_nature:
            return False
    return etat_cible in TRANSITIONS[etat_source]


def valider_transition(
    source: Etat | str,
    cible: Etat | str,
    *,
    nature: Nature | str | None = None,
) -> tuple[Etat, Etat]:
    """Valide une transition ou lève TransitionInterdite (code TRANSITION_INTERDITE)."""
    etat_source = _normaliser_etat(source, "source")
    etat_cible = _normaliser_etat(cible, "cible")
    nature_norm = _normaliser_nature(nature) if nature is not None else None

    if nature_norm is not None:
        autorises_nature = ETATS_PAR_NATURE[nature_norm]
        if etat_source not in autorises_nature:
            raise TransitionInterdite(
                f"État source {etat_source.value!r} incompatible avec la nature {nature_norm.value!r}",
                details={
                    "source": etat_source.value,
                    "cible": etat_cible.value,
                    "nature": nature_norm.value,
                    "autorisees": [],
                },
            )
        if etat_cible not in autorises_nature:
            raise TransitionInterdite(
                f"Transition interdite entre natures ({nature_norm.value}) : "
                f"{etat_source.value} -> {etat_cible.value}",
                details={
                    "source": etat_source.value,
                    "cible": etat_cible.value,
                    "nature": nature_norm.value,
                    "autorisees": sorted(
                        e.value for e in (TRANSITIONS[etat_source] & autorises_nature)
                    ),
                },
            )

    if etat_cible not in TRANSITIONS[etat_source]:
        possibles = (
            TRANSITIONS[etat_source] & ETATS_PAR_NATURE[nature_norm]
            if nature_norm is not None
            else TRANSITIONS[etat_source]
        )
        details: dict[str, object] = {
            "source": etat_source.value,
            "cible": etat_cible.value,
            "autorisees": sorted(e.value for e in possibles),
        }
        if nature_norm is not None:
            details["nature"] = nature_norm.value
        raise TransitionInterdite(
            f"Transition interdite : {etat_source.value} -> {etat_cible.value}",
            details=details,
        )
    return etat_source, etat_cible
