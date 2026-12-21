"""Erreurs structurées de l'Atelier ({code, message, details})."""

from __future__ import annotations

from typing import Any


class ErreurAtelier(Exception):
    """Erreur métier structurée conforme au contrat API de l'Atelier."""

    code_par_defaut: str = "ERREUR_ATELIER"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code or self.code_par_defaut
        self.message: str = message
        self.details: dict[str, Any] = dict(details) if details else {}

    def en_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }


class TransitionInterdite(ErreurAtelier):
    code_par_defaut = "TRANSITION_INTERDITE"


class RevisionPerimee(ErreurAtelier):
    code_par_defaut = "REVISION_PERIMEE"


class ConfigurationInvalide(ErreurAtelier):
    code_par_defaut = "CONFIGURATION_INVALIDE"


class PlanInvalide(ErreurAtelier):
    code_par_defaut = "PLAN_INVALIDE"


class CommandeIntrouvable(ErreurAtelier):
    code_par_defaut = "COMMANDE_INTROUVABLE"


class ErreurArchitecte(ErreurAtelier):
    code_par_defaut = "ERREUR_ARCHITECTE"


class ErreurStockage(ErreurAtelier):
    code_par_defaut = "ERREUR_STOCKAGE"


class CommandeCorrompue(ErreurStockage):
    code_par_defaut = "COMMANDE_CORROMPUE"


class BailPerdu(ErreurAtelier):
    code_par_defaut = "BAIL_PERDU"


class DemandeInvalide(ErreurAtelier):
    code_par_defaut = "DEMANDE_INVALIDE"


class NonImplemente(ErreurAtelier):
    code_par_defaut = "NON_IMPLEMENTE"


class ErreurQuotas(ErreurAtelier):
    code_par_defaut = "ERREUR_QUOTAS"


class ErreurBranche(ErreurAtelier):
    code_par_defaut = "ERREUR_BRANCHE"


class ErreurDelegation(ErreurAtelier):
    code_par_defaut = "ERREUR_DELEGATION"


class ErreurVerification(ErreurAtelier):
    code_par_defaut = "ERREUR_VERIFICATION"


class ErreurSignature(ErreurAtelier):
    code_par_defaut = "ERREUR_SIGNATURE"


class ErreurIntegration(ErreurAtelier):
    code_par_defaut = "ERREUR_INTEGRATION"
