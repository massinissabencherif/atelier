"""Machine à états exhaustive de l'Atelier (conception section 2 + additif 2026-12-18)."""

from __future__ import annotations

from enum import StrEnum

from atelier.erreurs import TransitionInterdite


class Etat(StrEnum):
    """États d'une commande dans l'Atelier v1."""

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
    INTERROMPUE = "interrompue"
    ECHEC = "echec"
    ACCEPTEE = "acceptee"
    ABANDONNEE = "abandonnee"


ETATS_INITIAUX: frozenset[Etat] = frozenset({Etat.SPEC_EN_COURS, Etat.PLAN_EN_COURS})
ETATS_FINAUX: frozenset[Etat] = frozenset({Etat.ACCEPTEE, Etat.ABANDONNEE})
ETATS_ACTIFS: frozenset[Etat] = frozenset(
    {
        Etat.SPEC_EN_COURS,
        Etat.PLAN_EN_COURS,
        Etat.EN_FABRICATION,
        Etat.VERIFICATION,
        Etat.INTEGRATION,
    }
)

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
    Etat.INTERROMPUE: frozenset(
        {
            Etat.SPEC_EN_COURS,
            Etat.PLAN_EN_COURS,
            Etat.EN_FABRICATION,
            Etat.VERIFICATION,
            Etat.INTEGRATION,
            Etat.ABANDONNEE,
        }
    ),
    Etat.ECHEC: frozenset(
        {
            Etat.EN_ATTENTE,  # Réessayer (fabrication/vérification)
            Etat.SPEC_EN_COURS,  # Réessayer (spec)
            Etat.PLAN_EN_COURS,  # Réessayer (voie rapide)
            Etat.ABANDONNEE,
        }
    ),
    Etat.ACCEPTEE: frozenset(),
    Etat.ABANDONNEE: frozenset(),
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


def transitions_possibles(source: Etat | str) -> frozenset[Etat]:
    """Renvoie l'ensemble des états accessibles depuis `source`."""
    etat_source = _normaliser_etat(source, "source")
    return TRANSITIONS[etat_source]


def transition_autorisee(source: Etat | str, cible: Etat | str) -> bool:
    """Indique si la transition `source -> cible` figure dans la table exhaustive."""
    try:
        etat_source = _normaliser_etat(source, "source")
        etat_cible = _normaliser_etat(cible, "cible")
    except TransitionInterdite:
        return False
    return etat_cible in TRANSITIONS[etat_source]


def valider_transition(source: Etat | str, cible: Etat | str) -> tuple[Etat, Etat]:
    """Valide une transition ou lève TransitionInterdite (code TRANSITION_INTERDITE)."""
    etat_source = _normaliser_etat(source, "source")
    etat_cible = _normaliser_etat(cible, "cible")
    if etat_cible not in TRANSITIONS[etat_source]:
        raise TransitionInterdite(
            f"Transition interdite : {etat_source.value} -> {etat_cible.value}",
            details={
                "source": etat_source.value,
                "cible": etat_cible.value,
                "autorisees": sorted(e.value for e in TRANSITIONS[etat_source]),
            },
        )
    return etat_source, etat_cible
