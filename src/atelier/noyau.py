"""Façade du noyau de l'Atelier : cycle de vie d'une commande et étapes détachées."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Callable
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from typing import Any

from atelier.acceptation import (
    charger_tuple_autorise_livraison,
    chemin_intention_integration,
    chemin_signature_acceptation,
    construire_intention_initiale,
    executer_integration,
    reessayer_push,
)
from atelier.analyse import (
    executer_collecte_analyse,
    executer_consolidation_analyse,
    titre_depuis_question,
    valider_agents_analyse,
    valider_cible_analyse,
    valider_question_analyse,
)
from atelier.architecte import rediger_livraison, rediger_plan, rediger_spec
from atelier.branches import ref_branche_commande, resoudre_ref, supprimer_branches_etude
from atelier.config import Config, DepotDeclare, charger_config
from atelier.erreurs import (
    BailPerdu,
    ConfigurationInvalide,
    DemandeInvalide,
    ErreurAtelier,
    ErreurBranche,
    ErreurIntegration,
    ErreurVerification,
    NonImplemente,
    PlanInvalide,
    RevisionPerimee,
    TransitionInterdite,
)
from atelier.etats import ETATS_ACTIFS, NATURE_DEFAUT, Etat, Nature
from atelier.etude import (
    empreinte_environnement,
    executer_executions_etude,
    executer_fabrication_etude,
    executer_planification_etude,
    executer_rapport_etude,
    valider_plan_etude as valider_contenu_plan_etude,
    valider_question_etude,
    verifier_environnement_inchange,
)
from atelier.fabrication import charger_etat_passe, executer_fabrication, numero_passe_courante
from atelier.livraison import (
    construire_carte_livraison,
    construire_contexte_livraison,
    rendre_livraison_markdown,
)
from atelier.mesures import calculer_mesures_commande
from atelier.plan import valider_plan
from atelier.registre import inscrire_transition
from atelier.signature import signer_decision
from atelier.stockage import (
    BAIL_STATUT_ACTIF,
    SCHEMA_BAIL_VERSION,
    _lire_commande_sans_verrou,
    activer_bail,
    bail_est_expire,
    classer_commande,
    cle_idempotence_action,
    creer_commande_idempotente,
    dossier_de_commande,
    ecrire_json_atomique,
    ecrire_resultat_sous_verrou,
    heure_depart_processus,
    horodatage_iso,
    horodatage_precise_iso,
    liberer_bail,
    lire_bail,
    lire_commande,
    lister_commandes,
    maintenant_paris,
    processus_vivant,
    reconcilier_outbox_commande,
    recuperer_interrompues,
    renouveler_bail,
    transitionner,
    verrou_commande,
    verrou_depot,
)
from atelier.verification import verifier_passe


def _slug(titre: str) -> str:
    ascii_ = unicodedata.normalize("NFKD", titre).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_.lower()).strip("-")[:40] or "commande"


def _generer_id(titre: str) -> str:
    horo = maintenant_paris().strftime("%Y%m%d-%H%M%S")
    return f"{horo}-{_slug(titre)}-{secrets.token_hex(3)}"


def _base_sha_depot(depot: DepotDeclare) -> str | None:
    if not depot.chemin.is_dir():
        return None
    for ref in ("refs/heads/main^{commit}", "HEAD"):
        try:
            res = subprocess.run(
                ["git", "-C", str(depot.chemin), "rev-parse", "--verify", ref],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if res.returncode == 0:
                sha = res.stdout.strip()
                if sha:
                    return sha
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def _lire_idee(config: Config, idee_id: str) -> str:
    chemin = config.fichier_idees
    if not chemin.is_file():
        raise DemandeInvalide(
            f"Fichier des idées introuvable : {chemin}",
            details={"idee_id": idee_id, "chemin": str(chemin)},
        )
    try:
        lignes = chemin.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise DemandeInvalide(
            f"Impossible de lire les idées ({chemin}) : {exc}",
            details={"idee_id": idee_id},
        ) from exc

    for ligne in lignes:
        texte = ligne.strip()
        if not texte:
            continue
        try:
            obj = json.loads(texte)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ident = str(obj.get("id") or obj.get("identifiant") or "")
        if ident == idee_id:
            corps = (
                obj.get("texte")
                or obj.get("contenu")
                or obj.get("description")
                or obj.get("titre")
            )
            if isinstance(corps, str) and corps.strip():
                return corps.strip()
            raise DemandeInvalide(
                f"L'idée {idee_id!r} ne contient aucun texte exploitable",
                details={"idee_id": idee_id},
            )
    raise DemandeInvalide(
        f"Idée introuvable : {idee_id!r}",
        details={"idee_id": idee_id},
    )


def _enregistrer_archives(
    config: Config,
    commande: dict[str, Any],
    *,
    etat_precedent: str | None,
    etat_nouveau: str,
    action: str,
    cle_idempotence: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    dossier = dossier_de_commande(config.dossier_commandes, str(commande["id"]))
    inscrire_transition(
        config.chemin_registre_archives,
        dossier,
        commande,
        etat_precedent=etat_precedent,
        etat_nouveau=etat_nouveau,
        action=action,
        cle_idempotence=cle_idempotence,
        details=details,
    )


def reconcilier_commande(config: Config, commande_id: str) -> int:
    """Réconcilie de manière idempotente l'outbox d'une commande vers journal.jsonl et Archives."""
    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    if not dossier.is_dir():
        return 0

    def _publier(entree_outbox: dict[str, Any]) -> None:
        arch = entree_outbox["archives"]
        inscrire_transition(
            config.chemin_registre_archives,
            dossier,
            arch["commande"],
            etat_precedent=arch["etat_precedent"],
            etat_nouveau=arch["etat_nouveau"],
            action=arch["action"],
            cle_idempotence=arch.get("cle_idempotence"),
            details=arch.get("details"),
        )

    return reconcilier_outbox_commande(dossier, publier_archives=_publier)


def reconcilier_commandes(config: Config) -> int:
    """Réconcilie l'outbox de toutes les commandes présentes dans dossier_commandes."""
    racine = Path(config.dossier_commandes)
    if not racine.is_dir():
        return 0
    total = 0
    for entree in sorted(racine.iterdir()):
        if not entree.is_dir() or entree.name.startswith("."):
            continue
        total += reconcilier_commande(config, entree.name)
    return total


def _verifier_baux_et_recuperer(config: Config) -> list[dict[str, Any]]:
    reconcilier_commandes(config)

    def _sur_transition(cmd: dict[str, Any], _etat_avant: str, _etat_apres: str, _action: str) -> None:
        reconcilier_commande(config, str(cmd["id"]))

    return recuperer_interrompues(
        config.dossier_commandes,
        sur_transition=_sur_transition,
    )


def _lancer_etape_detachee(
    config: Config,
    commande_id: str,
    etape: Etat,
    revision: int,
    *,
    jeton: str | None = None,
) -> dict[str, Any] | None:
    """Lance l'étape longue dans un processus détaché et active son bail sous verrou."""
    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    jeton_eff = jeton or secrets.token_hex(16)

    args = [
        sys.executable,
        "-m",
        "atelier._travailleur",
        "--commande",
        commande_id,
        "--etape",
        etape.value,
        "--revision",
        str(revision),
        "--jeton",
        jeton_eff,
    ]
    if config.chemin_config is not None:
        args.extend(["--config", str(config.chemin_config)])

    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parent.parent)
    py_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{py_path}" if py_path else src_dir
    if config.chemin_config is not None:
        env["ATELIER_CONFIG"] = str(config.chemin_config)

    log_path = dossier / "travailleur.log"
    annulation_a_finaliser = False
    with verrou_commande(dossier):
        cmd = _lire_commande_sans_verrou(dossier, commande_id)
        if cmd["etat"] != etape.value or int(cmd["revision"]) != revision:
            if cmd["etat"] == Etat.ANNULATION_DEMANDEE.value:
                annulation_a_finaliser = True
            bail_ex = lire_bail(dossier)
            if bail_ex is not None and bail_ex.get("jeton") == jeton_eff:
                (dossier / "bail.json").unlink(missing_ok=True)
            bail_retour = None
        else:
            if jeton is not None:
                bail_ex = lire_bail(dossier)
                if (
                    bail_ex is None
                    or bail_ex.get("jeton") != jeton_eff
                    or bail_est_expire(bail_ex)
                ):
                    return None

            try:
                with log_path.open("a", encoding="utf-8") as log_f:
                    proc = subprocess.Popen(
                        args,
                        cwd=str(dossier),
                        stdin=subprocess.DEVNULL,
                        stdout=log_f,
                        stderr=subprocess.STDOUT,
                        env=env,
                        start_new_session=True,
                        close_fds=True,
                    )
            except OSError:
                bail_ex = lire_bail(dossier)
                if bail_ex is not None and bail_ex.get("jeton") == jeton_eff:
                    (dossier / "bail.json").unlink(missing_ok=True)
                raise

            moment = maintenant_paris()
            bail_retour = {
                "schema_version": SCHEMA_BAIL_VERSION,
                "commande_id": commande_id,
                "etape": etape.value,
                "statut": BAIL_STATUT_ACTIF,
                "pid": proc.pid,
                "heure_depart_processus": heure_depart_processus(proc.pid),
                "jeton": jeton_eff,
                "acquis_le": horodatage_iso(moment),
                "renouvele_le": horodatage_iso(moment),
                "expire_le": horodatage_precise_iso(moment + timedelta(seconds=config.bail_duree_s)),
            }
            ecrire_json_atomique(dossier / "bail.json", bail_retour)

    if annulation_a_finaliser:
        _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_eff)
    return bail_retour


def _finaliser_annulation_si_demandee(
    config: Config,
    commande_id: str,
    *,
    jeton_bail: str | None = None,
) -> bool:
    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    if jeton_bail is not None:
        bail = lire_bail(dossier)
        if bail is not None and bail.get("jeton") != jeton_bail:
            return False
    cmd = lire_commande(config.dossier_commandes, commande_id)
    if cmd["etat"] != Etat.ANNULATION_DEMANDEE.value:
        return False
    transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.ABANDONNEE,
        revision_attendue=int(cmd["revision"]),
        action="annulation_terminee",
        avant_transition=lambda c: _nettoyer_branches_etude_verifie(
            config, commande_id, c, action_label="annuler"
        ),
    )
    reconcilier_commande(config, commande_id)
    return True


def _passer_en_echec(
    config: Config,
    commande_id: str,
    etape: Etat,
    revision_attendue: int,
    erreur: Exception,
    *,
    jeton_bail: str | None = None,
    mises_a_jour_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    motif = erreur.message if isinstance(erreur, ErreurAtelier) else str(erreur)
    code_err = erreur.code if isinstance(erreur, ErreurAtelier) else type(erreur).__name__
    maj: dict[str, Any] = {"etape_echec": etape.value, "motif_echec": motif}
    if mises_a_jour_extra:
        maj.update(mises_a_jour_extra)
    cmd_echec, _deja = transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.ECHEC,
        revision_attendue=revision_attendue,
        action="etape_echec",
        mises_a_jour=maj,
        details_journal={"code": code_err, "motif": motif, "etape": etape.value},
        details_archives={"code": code_err, "motif": motif},
        jeton_bail=jeton_bail,
        etat_attendu=etape,
    )
    reconcilier_commande(config, commande_id)
    return cmd_echec


def executer_etape(
    config: Config,
    commande_id: str,
    etape: Etat,
    *,
    revision_attendue: int,
    jeton_bail: str | None = None,
    enchainer_spec: bool = True,
    enchainer_verification: bool = True,
    enchainer_execution: bool = True,
    enchainer_rapport: bool = True,
    evenement_arret: threading.Event | None = None,
    lecteur_quotas: Callable[[], dict[str, Any]] | None = None,
    lanceur_enclume: Callable[..., Any] | None = None,
    lanceur_banc: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Exécute de façon synchrone une étape longue (modification, analyse ou étude)."""
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu avant l'exécution de {etape.value} pour {commande_id}",
            details={"commande_id": commande_id, "etape": etape.value},
        )

    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    cmd = lire_commande(config.dossier_commandes, commande_id)
    if int(cmd["revision"]) != revision_attendue or cmd["etat"] != etape.value:
        return cmd

    if etape == Etat.ANALYSE_EN_COURS:
        try:
            cible_valide, depot_analyse = valider_cible_analyse(cmd.get("cible"), config)
            res_collecte = executer_collecte_analyse(
                config=config,
                commande_id=commande_id,
                commande=cmd,
                depot=depot_analyse,
                cible=cible_valide,
                revision_attendue=revision_attendue,
                jeton_bail=jeton_bail,
                evenement_arret=evenement_arret,
                lecteur_quotas=lecteur_quotas,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu en fin de collecte d'analyse pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
            return lire_commande(config.dossier_commandes, commande_id)

        if res_collecte.statut != "pret_rapport" or res_collecte.collecte is None:
            err = ErreurAtelier(
                res_collecte.motif or "Échec de l'analyse croisée",
                code=res_collecte.code_erreur or "ANALYSE_ECHEC",
            )
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, err, jeton_bail=jeton_bail
            )

        collecte = res_collecte.collecte
        cmd_rapport, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.RAPPORT_EN_COURS,
            revision_attendue=revision_attendue,
            action="collecte_analyse_terminee",
            mises_a_jour={
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={
                "agents_presents": list(collecte.get("agents_presents", [])),
                "agents_absents": [a["agent"] for a in collecte.get("agents_absents", [])],
            },
            details_archives={
                "agents_presents": list(collecte.get("agents_presents", [])),
                "agents_absents": [a["agent"] for a in collecte.get("agents_absents", [])],
            },
            jeton_bail=jeton_bail,
            etat_attendu=Etat.ANALYSE_EN_COURS,
            fichiers_resultat={dossier / "analyse" / "collecte.json": collecte},
            renouveler_bail_duree_s=config.bail_duree_s if jeton_bail else None,
        )
        reconcilier_commande(config, commande_id)
        if enchainer_rapport:
            return executer_etape(
                config,
                commande_id,
                Etat.RAPPORT_EN_COURS,
                revision_attendue=int(cmd_rapport["revision"]),
                jeton_bail=jeton_bail,
                evenement_arret=evenement_arret,
                lecteur_quotas=lecteur_quotas,
            )
        return cmd_rapport

    if etape == Etat.RAPPORT_EN_COURS:
        nature_cmd = str(cmd.get("nature") or NATURE_DEFAUT.value)
        if nature_cmd == Nature.ETUDE.value:
            depot_etude = config.depots.get(cmd["depot"])
            if depot_etude is None:
                return _passer_en_echec(
                    config,
                    commande_id,
                    etape,
                    revision_attendue,
                    ConfigurationInvalide(f"Dépôt non déclaré : {cmd['depot']!r}"),
                    jeton_bail=jeton_bail,
                )
            try:
                rapport_json, rapport_md = executer_rapport_etude(
                    config=config,
                    commande_id=commande_id,
                    commande=cmd,
                    depot=depot_etude,
                    evenement_arret=evenement_arret,
                )
            except BailPerdu:
                raise
            except Exception as exc:
                return _passer_en_echec(
                    config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
                )

            if evenement_arret is not None and evenement_arret.is_set():
                raise BailPerdu(
                    f"Bail perdu avant l'écriture du rapport d'étude pour {commande_id}",
                    details={"commande_id": commande_id},
                )

            cmd_pret, _deja = transitionner(
                config.dossier_commandes,
                commande_id,
                Etat.RAPPORT_PRET,
                revision_attendue=revision_attendue,
                action="rapport_etude_rendu",
                mises_a_jour={
                    "etape_echec": None,
                    "motif_echec": None,
                    "etape_interrompue": None,
                },
                details_journal={
                    "nb_executions_effectuees": rapport_json["nb_executions_effectuees"],
                    "temps_consomme_s": rapport_json["temps_consomme_s"],
                    "arret_plafond": rapport_json["arret_plafond"],
                },
                details_archives={
                    "nature": Nature.ETUDE.value,
                    "nb_executions_effectuees": rapport_json["nb_executions_effectuees"],
                    "temps_consomme_s": rapport_json["temps_consomme_s"],
                    "arret_plafond": rapport_json["arret_plafond"],
                },
                jeton_bail=jeton_bail,
                etat_attendu=Etat.RAPPORT_EN_COURS,
                fichiers_resultat={
                    dossier / "rapport.json": rapport_json,
                    dossier / "rapport.md": rapport_md,
                },
            )
            reconcilier_commande(config, commande_id)
            return cmd_pret

        if nature_cmd != Nature.ANALYSE.value:
            raise NonImplemente(
                f"La rédaction de rapport pour la nature {nature_cmd!r} n'est pas encore implémentée",
                details={"etape": etape.value, "nature": nature_cmd},
            )
        chemin_collecte = dossier / "analyse" / "collecte.json"
        if not chemin_collecte.is_file():
            return _passer_en_echec(
                config,
                commande_id,
                etape,
                revision_attendue,
                ErreurAtelier(
                    f"Collecte d'analyse introuvable pour {commande_id}",
                    code="COLLECTE_ANALYSE_ABSENTE",
                ),
                jeton_bail=jeton_bail,
            )
        try:
            cible_valide, depot_analyse = valider_cible_analyse(cmd.get("cible"), config)
            collecte = json.loads(chemin_collecte.read_text(encoding="utf-8"))
            rapport_json, rapport_md = executer_consolidation_analyse(
                config=config,
                commande_id=commande_id,
                commande=cmd,
                depot=depot_analyse,
                cible=cible_valide,
                collecte=collecte,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant l'écriture du rapport pour {commande_id}",
                details={"commande_id": commande_id},
            )

        cmd_pret, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.RAPPORT_PRET,
            revision_attendue=revision_attendue,
            action="rapport_analyse_rendu",
            mises_a_jour={
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={
                "agents_presents": list(rapport_json["agents_presents"]),
                "agents_absents": [a["agent"] for a in rapport_json["agents_absents"]],
                "nb_constats": len(rapport_json["constats"]),
            },
            details_archives={
                "nature": Nature.ANALYSE.value,
                "agents_presents": list(rapport_json["agents_presents"]),
                "agents_absents": [a["agent"] for a in rapport_json["agents_absents"]],
                "nb_constats": len(rapport_json["constats"]),
            },
            jeton_bail=jeton_bail,
            etat_attendu=Etat.RAPPORT_EN_COURS,
            fichiers_resultat={
                dossier / "rapport.json": rapport_json,
                dossier / "rapport.md": rapport_md,
            },
        )
        reconcilier_commande(config, commande_id)
        return cmd_pret

    depot = config.depots.get(cmd["depot"])
    if depot is None:
        return _passer_en_echec(
            config,
            commande_id,
            etape,
            revision_attendue,
            ConfigurationInvalide(f"Dépôt non déclaré : {cmd['depot']!r}"),
            jeton_bail=jeton_bail,
        )

    if etape == Etat.ETUDE_PLAN_EN_COURS:
        try:
            plan_etude, plan_etude_md, plan_etude_bytes, sha_plan_propose = (
                executer_planification_etude(
                    config=config,
                    commande_id=commande_id,
                    commande=cmd,
                    depot=depot,
                    revision_attendue=revision_attendue,
                    jeton_bail=jeton_bail,
                    evenement_arret=evenement_arret,
                )
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant l'écriture du plan d'étude pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
            return lire_commande(config.dossier_commandes, commande_id)

        cmd_prop, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.ETUDE_PLAN_PROPOSE,
            revision_attendue=revision_attendue,
            action="plan_etude_propose",
            mises_a_jour={
                "plan_etude_valide": False,
                "plan_etude_propose_sha256": sha_plan_propose,
                "environnement_etude_sha256": empreinte_environnement(depot),
                "plan_etude_sha256": None,
                "plan_etude_valide_le": None,
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={
                "nb_variantes": len(plan_etude["variantes"]),
                "nb_executions": len(plan_etude["executions"]),
                "duree_max_min": plan_etude["duree_max_min"],
                "plan_etude_propose_sha256": sha_plan_propose,
            },
            details_archives={
                "nb_variantes": len(plan_etude["variantes"]),
                "nb_executions": len(plan_etude["executions"]),
                "duree_max_min": plan_etude["duree_max_min"],
                "plan_etude_propose_sha256": sha_plan_propose,
            },
            jeton_bail=jeton_bail,
            etat_attendu=Etat.ETUDE_PLAN_EN_COURS,
            fichiers_resultat={
                dossier / "plan_etude.json": plan_etude_bytes,
                dossier / "plan_etude.md": plan_etude_md,
            },
        )
        reconcilier_commande(config, commande_id)
        return cmd_prop

    if etape == Etat.ETUDE_FABRICATION:
        try:
            res_fab_etude = executer_fabrication_etude(
                config=config,
                commande_id=commande_id,
                commande=cmd,
                depot=depot,
                revision_attendue=revision_attendue,
                jeton_bail=jeton_bail,
                evenement_arret=evenement_arret,
                lecteur_quotas=lecteur_quotas,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu en fin de fabrication d'étude pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if res_fab_etude.statut == "annulee" or _finaliser_annulation_si_demandee(
            config, commande_id, jeton_bail=jeton_bail
        ):
            return lire_commande(config.dossier_commandes, commande_id)

        if res_fab_etude.statut != "pret_execution":
            err = ErreurAtelier(
                res_fab_etude.motif or "Échec de fabrication des variantes d'étude",
                code=res_fab_etude.code_erreur or "ETUDE_FABRICATION_ECHEC",
            )
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, err, jeton_bail=jeton_bail
            )

        variantes_shas = dict(res_fab_etude.variantes_head_sha or {})
        cmd_exec, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.ETUDE_EXECUTION,
            revision_attendue=revision_attendue,
            action="fabrication_etude_terminee",
            mises_a_jour={
                "variantes_head_sha": variantes_shas,
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={"variantes": sorted(variantes_shas.keys())},
            details_archives={"variantes_head_sha": variantes_shas},
            jeton_bail=jeton_bail,
            etat_attendu=Etat.ETUDE_FABRICATION,
            renouveler_bail_duree_s=config.bail_duree_s if jeton_bail else None,
        )
        reconcilier_commande(config, commande_id)
        if enchainer_execution:
            return executer_etape(
                config,
                commande_id,
                Etat.ETUDE_EXECUTION,
                revision_attendue=int(cmd_exec["revision"]),
                jeton_bail=jeton_bail,
                enchainer_rapport=enchainer_rapport,
                evenement_arret=evenement_arret,
                lecteur_quotas=lecteur_quotas,
                lanceur_enclume=lanceur_enclume,
                lanceur_banc=lanceur_banc,
            )
        return cmd_exec

    if etape == Etat.ETUDE_EXECUTION:
        try:
            res_exec_etude = executer_executions_etude(
                config=config,
                commande_id=commande_id,
                commande=cmd,
                depot=depot,
                revision_attendue=revision_attendue,
                jeton_bail=jeton_bail,
                evenement_arret=evenement_arret,
                lanceur_enclume=lanceur_enclume,
                lanceur_banc=lanceur_banc,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu en fin d'exécution d'étude pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if res_exec_etude.statut == "annulee" or _finaliser_annulation_si_demandee(
            config, commande_id, jeton_bail=jeton_bail
        ):
            return lire_commande(config.dossier_commandes, commande_id)

        if res_exec_etude.statut != "pret_rapport" or res_exec_etude.executions_etat is None:
            err = ErreurAtelier(
                res_exec_etude.motif or "Échec des exécutions d'étude",
                code=res_exec_etude.code_erreur or "ETUDE_EXECUTION_ECHEC",
            )
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, err, jeton_bail=jeton_bail
            )

        etat_ex = res_exec_etude.executions_etat
        cmd_rap, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.RAPPORT_EN_COURS,
            revision_attendue=revision_attendue,
            action="execution_etude_terminee",
            mises_a_jour={
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={
                "nb_executions_effectuees": etat_ex["nb_executions_effectuees"],
                "temps_consomme_s": etat_ex["temps_consomme_s"],
                "arret_plafond": etat_ex.get("arret_plafond"),
            },
            details_archives={
                "nb_executions_effectuees": etat_ex["nb_executions_effectuees"],
                "temps_consomme_s": etat_ex["temps_consomme_s"],
                "arret_plafond": etat_ex.get("arret_plafond"),
            },
            jeton_bail=jeton_bail,
            etat_attendu=Etat.ETUDE_EXECUTION,
            renouveler_bail_duree_s=config.bail_duree_s if jeton_bail else None,
        )
        reconcilier_commande(config, commande_id)
        if enchainer_rapport:
            return executer_etape(
                config,
                commande_id,
                Etat.RAPPORT_EN_COURS,
                revision_attendue=int(cmd_rap["revision"]),
                jeton_bail=jeton_bail,
                evenement_arret=evenement_arret,
                lecteur_quotas=lecteur_quotas,
            )
        return cmd_rap

    demande = (dossier / "demande.md").read_text(encoding="utf-8")

    if etape == Etat.SPEC_EN_COURS:
        spec_prec_path = dossier / "spec.md"
        spec_prec = spec_prec_path.read_text(encoding="utf-8") if spec_prec_path.is_file() else None
        try:
            resultat = rediger_spec(
                dossier_commande=dossier,
                depot=depot,
                demande=demande,
                config=config,
                remarques=list(cmd.get("remarques", [])),
                spec_precedente=spec_prec,
                ecrire_fichier=False,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant l'écriture de spec.md pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
            return lire_commande(config.dossier_commandes, commande_id)

        cmd_maj, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.SPEC_PROPOSEE,
            revision_attendue=revision_attendue,
            action="spec_rendue",
            mises_a_jour={
                "spec_resume": resultat["resume"],
                "taille_estimee": resultat["taille_estimee"],
                "criteres_acceptation": resultat["criteres_acceptation"],
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={"taille_estimee": resultat["taille_estimee"]},
            jeton_bail=jeton_bail,
            etat_attendu=Etat.SPEC_EN_COURS,
            fichiers_resultat={dossier / "spec.md": resultat["spec_markdown"].rstrip() + "\n"},
        )
        reconcilier_commande(config, commande_id)
        return cmd_maj

    if etape == Etat.PLAN_EN_COURS:
        try:
            plan = rediger_plan(
                dossier_commande=dossier,
                depot=depot,
                demande=demande,
                spec_markdown=None,
                config=config,
                voie_rapide=True,
                ecrire_fichier=False,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant l'écriture de plan.json pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
            return lire_commande(config.dossier_commandes, commande_id)

        taille = plan["taille"]
        trop_grosse = taille in ("normale", "grande") or len(plan["taches"]) > 1
        if trop_grosse:
            motif = (
                f"taille jugée {taille}"
                if taille in ("normale", "grande")
                else f"plan contenant {len(plan['taches'])} tâches (voie rapide limitée à 1)"
            )
            cmd_bascule, _deja = transitionner(
                config.dossier_commandes,
                commande_id,
                Etat.SPEC_EN_COURS,
                revision_attendue=revision_attendue,
                action="bascule_voie_normale",
                mises_a_jour={
                    "voie": "normale",
                    "bascule_voie_normale": True,
                    "motif_bascule": motif,
                    "taille_estimee": taille,
                    "etape_echec": None,
                    "motif_echec": None,
                },
                details_journal={"motif": motif, "taille": taille},
                jeton_bail=jeton_bail,
                etat_attendu=Etat.PLAN_EN_COURS,
                renouveler_bail_duree_s=config.bail_duree_s if jeton_bail else None,
            )
            reconcilier_commande(config, commande_id)
            if enchainer_spec:
                return executer_etape(
                    config,
                    commande_id,
                    Etat.SPEC_EN_COURS,
                    revision_attendue=int(cmd_bascule["revision"]),
                    jeton_bail=jeton_bail,
                    evenement_arret=evenement_arret,
                )
            return cmd_bascule

        # Voie rapide validée (taille petite, 1 tâche) : écriture atomique de plan.json sous verrou vérifié
        cmd_attente, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.EN_ATTENTE,
            revision_attendue=revision_attendue,
            action="plan_rapide_valide",
            mises_a_jour={
                "taille_estimee": taille,
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={"taille": taille, "nb_taches": len(plan["taches"])},
            details_archives={"taille": taille},
            jeton_bail=jeton_bail,
            etat_attendu=Etat.PLAN_EN_COURS,
            fichiers_resultat={dossier / "plan.json": plan},
        )
        reconcilier_commande(config, commande_id)
        return cmd_attente

    if etape == Etat.EN_FABRICATION:
        try:
            res_fab = executer_fabrication(
                config=config,
                commande_id=commande_id,
                commande=cmd,
                depot=depot,
                revision_attendue=revision_attendue,
                jeton_bail=jeton_bail,
                evenement_arret=evenement_arret,
                lecteur_quotas=lecteur_quotas,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, etape, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu en fin de fabrication pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if res_fab.statut == "annulee" or _finaliser_annulation_si_demandee(
            config, commande_id, jeton_bail=jeton_bail
        ):
            return lire_commande(config.dossier_commandes, commande_id)

        passes_maj = max(int(cmd.get("passes_count", 0)), res_fab.numero_passe)
        maj_communes: dict[str, Any] = {"passes_count": passes_maj}
        if res_fab.branche is not None:
            maj_communes["branche"] = res_fab.branche
        if res_fab.base_sha is not None and cmd.get("base_sha") is None:
            maj_communes["base_sha"] = res_fab.base_sha
        if res_fab.head_sha is not None:
            maj_communes["head_sha"] = res_fab.head_sha

        if res_fab.statut == "en_attente":
            maj_attente = dict(maj_communes)
            maj_attente["motif_attente"] = res_fab.motif
            cmd_att, _deja = transitionner(
                config.dossier_commandes,
                commande_id,
                Etat.EN_ATTENTE,
                revision_attendue=revision_attendue,
                action="quota_en_attente",
                mises_a_jour=maj_attente,
                details_journal={"motif": res_fab.motif, "passe": res_fab.numero_passe},
                details_archives={"motif": res_fab.motif},
                jeton_bail=jeton_bail,
                etat_attendu=Etat.EN_FABRICATION,
            )
            reconcilier_commande(config, commande_id)
            return cmd_att

        if res_fab.statut == "echec":
            err = ErreurAtelier(
                res_fab.motif or "Échec de la fabrication",
                code=res_fab.code_erreur or "FABRICATION_ECHEC",
            )
            return _passer_en_echec(
                config,
                commande_id,
                Etat.EN_FABRICATION,
                revision_attendue,
                err,
                jeton_bail=jeton_bail,
                mises_a_jour_extra=maj_communes,
            )

        # Fabrication terminée → passage en vérification
        maj_verif = dict(maj_communes)
        maj_verif.update(
            {
                "renvoi_en_attente": None,
                "motif_attente": None,
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            }
        )
        cmd_verif, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.VERIFICATION,
            revision_attendue=revision_attendue,
            action="fabrication_terminee",
            mises_a_jour=maj_verif,
            details_journal={"passe": res_fab.numero_passe, "head_sha": res_fab.head_sha},
            details_archives={"passe": res_fab.numero_passe},
            jeton_bail=jeton_bail,
            etat_attendu=Etat.EN_FABRICATION,
            renouveler_bail_duree_s=config.bail_duree_s if jeton_bail else None,
        )
        reconcilier_commande(config, commande_id)
        if enchainer_verification:
            return executer_etape(
                config,
                commande_id,
                Etat.VERIFICATION,
                revision_attendue=int(cmd_verif["revision"]),
                jeton_bail=jeton_bail,
                evenement_arret=evenement_arret,
                lecteur_quotas=lecteur_quotas,
                lanceur_enclume=lanceur_enclume,
                lanceur_banc=lanceur_banc,
            )
        return cmd_verif

    if etape == Etat.VERIFICATION:
        num_passe = numero_passe_courante(cmd)
        dossier_passe = dossier / "passes" / str(num_passe)
        etat_passe = charger_etat_passe(dossier, num_passe)
        chemin_plan = (
            dossier_passe / "plan.json"
            if (dossier_passe / "plan.json").is_file()
            else dossier / "plan.json"
        )
        if etat_passe is None or not chemin_plan.is_file():
            return _passer_en_echec(
                config,
                commande_id,
                Etat.VERIFICATION,
                revision_attendue,
                ErreurVerification(
                    f"État de passe ou plan introuvable pour vérifier la passe {num_passe}",
                    code="DONNEES_VERIFICATION_ABSENTES",
                ),
                jeton_bail=jeton_bail,
            )

        try:
            plan = valider_plan(
                json.loads(chemin_plan.read_text(encoding="utf-8")),
                config,
                depot_attendu=depot.nom,
            )
            verif = verifier_passe(
                config=config,
                commande_id=commande_id,
                depot=depot,
                plan=plan,
                numero_passe=num_passe,
                base_sha=str(etat_passe["base_sha"]),
                head_sha=str(etat_passe["head_sha"]),
                lanceur_enclume=lanceur_enclume,
                lanceur_banc=lanceur_banc,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, Etat.VERIFICATION, revision_attendue, exc, jeton_bail=jeton_bail
            )

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant écriture de verification.json pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
            return lire_commande(config.dossier_commandes, commande_id)

        ecrire_resultat_sous_verrou(
            dossier,
            dossier_passe / "verification.json",
            verif,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            etat_attendu=Etat.VERIFICATION,
            revision_attendue=revision_attendue,
        )

        # Panne d'infrastructure Enclume ≠ tests échoués : on s'arrête en `echec` (réessayable).
        if verif["tests"]["infrastructure_en_echec"]:
            return _passer_en_echec(
                config,
                commande_id,
                Etat.VERIFICATION,
                revision_attendue,
                ErreurVerification(
                    str(verif["tests"].get("erreur") or "Enclume en panne d'infrastructure"),
                    code="ENCLUME_INFRASTRUCTURE",
                    details={"passe": num_passe},
                ),
                jeton_bail=jeton_bail,
            )

        # Rédaction de la livraison par l'architecte confiné (tests réussis OU échoués : la carte le dit)
        contexte_liv = construire_contexte_livraison(
            commande=cmd,
            etat_passe=etat_passe,
            verification=verif,
        )
        debut_liv = time.monotonic()
        try:
            livraison_arch = rediger_livraison(
                dossier_commande=dossier,
                depot=depot,
                contexte_passe=contexte_liv,
                config=config,
                passe=num_passe,
                ecrire_fichier=False,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(
                config, commande_id, Etat.VERIFICATION, revision_attendue, exc, jeton_bail=jeton_bail
            )
        duree_liv = round(time.monotonic() - debut_liv, 3)

        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant écriture de la livraison pour {commande_id}",
                details={"commande_id": commande_id},
            )
        if _finaliser_annulation_si_demandee(config, commande_id, jeton_bail=jeton_bail):
            return lire_commande(config.dossier_commandes, commande_id)

        horo_liv = horodatage_iso()
        carte = construire_carte_livraison(
            commande=cmd,
            etat_passe=etat_passe,
            verification=verif,
            livraison_architecte=livraison_arch,
            duree_livraison_s=duree_liv,
            livre_le=horo_liv,
        )
        livraison_md = rendre_livraison_markdown(carte)
        etat_passe_liv = dict(etat_passe)
        etat_passe_liv["statut"] = "livree"
        etat_passe_liv["durees_etapes_s"] = dict(carte["durees_par_etape_s"])

        cmd_pour_mesures = dict(cmd)
        cmd_pour_mesures["head_sha"] = etat_passe_liv["head_sha"]
        cmd_pour_mesures["passes_count"] = carte["nombre_passes"]
        mesures = calculer_mesures_commande(
            cmd_pour_mesures,
            dossier,
            depot=depot,
            etat_passe_courant=etat_passe_liv,
            horodatage_courant=horo_liv,
            etat_cible_imminent=Etat.LIVREE.value,
        )

        cmd_livree, _deja = transitionner(
            config.dossier_commandes,
            commande_id,
            Etat.LIVREE,
            revision_attendue=revision_attendue,
            action="livraison_rendue",
            mises_a_jour={
                "branche": etat_passe_liv["branche"],
                "head_sha": etat_passe_liv["head_sha"],
                "passes_count": carte["nombre_passes"],
                "verdict_architecte": livraison_arch["verdict_architecte"],
                "tests_reussis": verif["tests"]["reussi"],
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={
                "passe": num_passe,
                "tests_statut": verif["tests"]["statut"],
                "verdict_architecte": livraison_arch["verdict_architecte"],
                "banc_statut": verif["banc"]["statut"],
                **({"voisins": dict(verif["tests"]["voisins"])} if verif["tests"].get("voisins") else {}),
            },
            details_archives={
                "passe": num_passe,
                "tests_statut": verif["tests"]["statut"],
                "verdict_architecte": livraison_arch["verdict_architecte"],
                **({"voisins": dict(verif["tests"]["voisins"])} if verif["tests"].get("voisins") else {}),
            },
            jeton_bail=jeton_bail,
            etat_attendu=Etat.VERIFICATION,
            fichiers_resultat={
                dossier_passe / "livraison.json": carte,
                dossier_passe / "livraison.md": livraison_md,
                dossier_passe / "etat_passe.json": etat_passe_liv,
                dossier / "mesures.json": mesures,
            },
        )
        reconcilier_commande(config, commande_id)
        return cmd_livree

    if etape == Etat.INTEGRATION:
        return executer_integration(
            config=config,
            commande_id=commande_id,
            revision_attendue=revision_attendue,
            jeton_bail=jeton_bail,
            evenement_arret=evenement_arret,
            lanceur_enclume=lanceur_enclume,
            verrou_depot_deja_tenu=False,
            reconcilier_fn=reconcilier_commande,
        )

    raise NonImplemente(
        f"L'exécution automatique de l'étape {etape.value!r} n'est pas encore implémentée",
        details={"etape": etape.value},
    )


# --- Façade publique ---


def commander(
    depot: str,
    titre: str,
    *,
    texte: str | None = None,
    idee: str | None = None,
    rapide: bool = False,
    conversation_id: str | None = None,
    config: Config | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Crée une nouvelle commande et lance l'architecte confiné en processus détaché."""
    cfg = config or charger_config()
    if depot not in cfg.depots:
        raise ConfigurationInvalide(
            f"Dépôt inconnu ou non déclaré : {depot!r}",
            details={"depot": depot, "depots_connus": sorted(cfg.depots.keys())},
        )
    if not isinstance(titre, str) or not titre.strip():
        raise DemandeInvalide("Le titre de la commande ne peut pas être vide")

    a_texte = texte is not None and bool(texte.strip())
    a_idee = idee is not None and bool(idee.strip())
    if a_texte == a_idee:
        raise DemandeInvalide(
            "Fournir exactement une source : 'texte' ou 'idee'",
            details={"a_texte": a_texte, "a_idee": a_idee},
        )

    if a_idee:
        assert idee is not None
        contenu = _lire_idee(cfg, idee.strip())
        idee_id: str | None = idee.strip()
    else:
        assert texte is not None
        contenu = texte.strip()
        idee_id = None

    depot_obj = cfg.depots[depot]
    voie = "rapide" if rapide else "normale"
    etat_initial = Etat.PLAN_EN_COURS if rapide else Etat.SPEC_EN_COURS
    demande_md = f"# {titre.strip()}\n\n{contenu}\n"

    cmd, deja_existante, jeton_bail = creer_commande_idempotente(
        cfg.dossier_commandes,
        generer_id=lambda: _generer_id(titre),
        depot=depot,
        titre=titre.strip(),
        demande_markdown=demande_md,
        voie=voie,
        etat_initial=etat_initial,
        nature=Nature.MODIFICATION,
        conversation_id=conversation_id,
        base_sha=_base_sha_depot(depot_obj),
        idee_id=idee_id,
        cle_idempotence=cle_idempotence,
        creer_bail_demarrage=lancer_travailleur,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, str(cmd["id"]))
    if not deja_existante and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            str(cmd["id"]),
            etat_initial,
            revision=int(cmd["revision"]),
            jeton=jeton_bail,
        )
    return cmd


def commander_analyse(
    question: str,
    cible: dict[str, Any],
    *,
    agents: list[str] | None = None,
    conversation_id: str | None = None,
    config: Config | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Crée une commande d'analyse croisée et lance le travailleur détaché."""
    cfg = config or charger_config()
    question_nette = valider_question_analyse(question)
    cible_valide, depot_obj = valider_cible_analyse(cible, cfg)
    agents_valides = valider_agents_analyse(agents)

    depot_nom = depot_obj.nom if depot_obj is not None else "hub"
    base_sha = _base_sha_depot(depot_obj) if depot_obj is not None else None
    titre = titre_depuis_question(question_nette)

    if depot_obj is not None:
        chemins = cible_valide.get("chemins") or []
        cible_txt = f"Dépôt `{depot_obj.nom}`" + (
            f" ({', '.join(f'`{c}`' for c in chemins)})" if chemins else ""
        )
    else:
        cible_txt = f"Document `{cible_valide['document']}`"

    demande_md = (
        f"# Analyse croisée : {titre}\n\n"
        f"{question_nette}\n\n"
        f"- Cible : {cible_txt}\n"
        f"- Agents : {', '.join(agents_valides)}\n"
    )

    cmd, deja_existante, jeton_bail = creer_commande_idempotente(
        cfg.dossier_commandes,
        generer_id=lambda: _generer_id(f"analyse-{titre}"),
        depot=depot_nom,
        titre=titre,
        demande_markdown=demande_md,
        voie="normale",
        etat_initial=Etat.ANALYSE_EN_COURS,
        nature=Nature.ANALYSE,
        conversation_id=conversation_id,
        base_sha=base_sha,
        cle_idempotence=cle_idempotence,
        champs_extra={
            "question": question_nette,
            "cible": cible_valide,
            "agents": agents_valides,
        },
        creer_bail_demarrage=lancer_travailleur,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, str(cmd["id"]))
    if not deja_existante and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            str(cmd["id"]),
            Etat.ANALYSE_EN_COURS,
            revision=int(cmd["revision"]),
            jeton=jeton_bail,
        )
    return cmd


def commander_etude(
    question: str,
    depot: str,
    *,
    conversation_id: str | None = None,
    config: Config | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Crée une commande d'étude, fige `base_sha` à la création et lance la planification."""
    cfg = config or charger_config()
    question_nette = valider_question_etude(question)
    if not isinstance(depot, str) or depot not in cfg.depots:
        raise ConfigurationInvalide(
            f"Dépôt inconnu ou non déclaré : {depot!r}",
            details={"depot": depot, "depots_connus": sorted(cfg.depots.keys())},
        )
    depot_obj = cfg.depots[depot]
    base_sha = _base_sha_depot(depot_obj)
    if not base_sha:
        raise ErreurBranche(
            f"Impossible de figer base_sha pour le dépôt {depot!r} ({depot_obj.chemin})",
            code="REF_INTROUVABLE",
            details={"depot": depot, "chemin": str(depot_obj.chemin)},
        )

    titre = titre_depuis_question(question_nette)
    demande_md = (
        f"# Étude : {titre}\n\n"
        f"{question_nette}\n\n"
        f"- Dépôt : `{depot}`\n"
        f"- Base SHA : `{base_sha}`\n"
    )

    cmd, deja_existante, jeton_bail = creer_commande_idempotente(
        cfg.dossier_commandes,
        generer_id=lambda: _generer_id(f"etude-{titre}"),
        depot=depot,
        titre=titre,
        demande_markdown=demande_md,
        voie="normale",
        etat_initial=Etat.ETUDE_PLAN_EN_COURS,
        nature=Nature.ETUDE,
        conversation_id=conversation_id,
        base_sha=base_sha,
        cle_idempotence=cle_idempotence,
        champs_extra={
            "question": question_nette,
            "plan_etude_valide": False,
            "plan_etude_sha256": None,
            "plan_etude_valide_le": None,
            "variantes_head_sha": {},
        },
        creer_bail_demarrage=lancer_travailleur,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, str(cmd["id"]))
    if not deja_existante and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            str(cmd["id"]),
            Etat.ETUDE_PLAN_EN_COURS,
            revision=int(cmd["revision"]),
            jeton=jeton_bail,
        )
    return cmd


def valider_plan_etude(
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    config: Config | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Valide le plan d'étude proposé, fige son empreinte SHA-256 et lance fabrication ou exécution."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "valider_plan_etude", revision, cle_idempotence)

    if cle in cmd.get("cles_idempotence", {}):
        reconcilier_commande(cfg, commande_id)
        return cmd

    if int(cmd["revision"]) != rev:
        raise RevisionPerimee(
            f"Révision périmée pour {commande_id} : attendue {rev}, actuelle {cmd['revision']}",
            details={
                "commande_id": commande_id,
                "revision_attendue": rev,
                "revision_actuelle": int(cmd["revision"]),
                "etat_actuel": cmd["etat"],
            },
        )

    if cmd["etat"] != Etat.ETUDE_PLAN_PROPOSE.value:
        raise TransitionInterdite(
            f"La validation du plan d'étude requiert l'état 'etude_plan_propose' "
            f"(actuel : {cmd['etat']!r})",
            details={
                "commande_id": commande_id,
                "source": cmd["etat"],
                "cible": Etat.ETUDE_FABRICATION.value,
            },
        )

    dossier = dossier_de_commande(cfg.dossier_commandes, commande_id)
    chemin_plan = dossier / "plan_etude.json"
    if not chemin_plan.is_file():
        raise DemandeInvalide(
            f"Impossible de valider : plan_etude.json absent pour {commande_id}",
            details={"commande_id": commande_id},
        )

    try:
        brut_bytes = chemin_plan.read_bytes()
        donnees_plan = json.loads(brut_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DemandeInvalide(
            f"Impossible de lire plan_etude.json pour {commande_id} : {exc}",
            details={"commande_id": commande_id},
        ) from exc

    plan_valide = valider_contenu_plan_etude(
        donnees_plan,
        cfg,
        depot_attendu=str(cmd["depot"]),
    )
    sha_plan = f"sha256:{hashlib.sha256(brut_bytes).hexdigest()}"
    sha_propose = cmd.get("plan_etude_propose_sha256")
    if isinstance(sha_propose, str) and sha_propose and sha_plan != sha_propose:
        raise PlanInvalide(
            "Le fichier plan_etude.json a été modifié entre sa proposition et sa validation "
            f"(empreinte proposée {sha_propose[:19]}…, actuelle {sha_plan[:19]}…)",
            code="PLAN_ETUDE_MODIFIE",
            details={
                "commande_id": commande_id,
                "sha_propose": sha_propose,
                "sha_actuel": sha_plan,
            },
        )
    verifier_environnement_inchange(
        cfg.depots[str(cmd["depot"])], cmd.get("environnement_etude_sha256")
    )
    cible = Etat.ETUDE_FABRICATION if plan_valide["variantes"] else Etat.ETUDE_EXECUTION
    jeton_bail = secrets.token_hex(16) if lancer_travailleur else None

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        cible,
        revision_attendue=rev,
        action="valider_plan_etude",
        cle_idempotence=cle,
        mises_a_jour={
            "plan_etude_valide": True,
            "plan_etude_sha256": sha_plan,
            "plan_etude_valide_le": horodatage_iso(),
            "etape_echec": None,
            "motif_echec": None,
        },
        details_journal={
            "plan_etude_sha256": sha_plan,
            "nb_variantes": len(plan_valide["variantes"]),
            "nb_executions": len(plan_valide["executions"]),
        },
        details_archives={
            "plan_etude_sha256": sha_plan,
            "nb_variantes": len(plan_valide["variantes"]),
            "nb_executions": len(plan_valide["executions"]),
        },
        bail_demarrage_jeton=jeton_bail,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, commande_id)
    if not deja and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            commande_id,
            cible,
            revision=int(cmd_maj["revision"]),
            jeton=jeton_bail,
        )
    return cmd_maj


def corriger_plan_etude(
    commande_id: str,
    remarque: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    config: Config | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Demande une correction du plan d'étude (`etude_plan_propose -> etude_plan_en_cours`)."""
    if not isinstance(remarque, str) or not remarque.strip():
        raise DemandeInvalide("La remarque de correction ne peut pas être vide")
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "corriger_plan_etude", revision, cle_idempotence)

    remarques = list(cmd.get("remarques", []))
    remarques.append(remarque.strip())
    jeton_bail = secrets.token_hex(16) if lancer_travailleur else None

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.ETUDE_PLAN_EN_COURS,
        revision_attendue=rev,
        action="corriger_plan_etude",
        cle_idempotence=cle,
        mises_a_jour={
            "remarques": remarques,
            "plan_etude_valide": False,
            "plan_etude_propose_sha256": None,
            "environnement_etude_sha256": None,
            "plan_etude_sha256": None,
            "plan_etude_valide_le": None,
        },
        details_journal={"remarque": remarque.strip()},
        bail_demarrage_jeton=jeton_bail,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, commande_id)
    if not deja and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            commande_id,
            Etat.ETUDE_PLAN_EN_COURS,
            revision=int(cmd_maj["revision"]),
            jeton=jeton_bail,
        )
    return cmd_maj


def etat(
    commande_id: str | None = None,
    *,
    config: Config | None = None,
    verifier_baux: bool = True,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Renvoie l'état d'une commande ou la liste des commandes (après réconciliation et contrôle des baux)."""
    cfg = config or charger_config()
    if verifier_baux:
        _verifier_baux_et_recuperer(cfg)
    else:
        reconcilier_commandes(cfg)
    if commande_id is None:
        return lister_commandes(cfg.dossier_commandes)
    return lire_commande(cfg.dossier_commandes, commande_id)


def _resoudre_revision_et_cle(
    cmd: dict[str, Any],
    action: str,
    revision: int | None,
    cle_idempotence: str | None,
) -> tuple[int, str]:
    rev = revision if revision is not None else int(cmd["revision"])
    cle = cle_idempotence or cle_idempotence_action(str(cmd["id"]), rev, action)
    return rev, cle


def valider_spec(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Valide la spécification proposée (`spec_proposee -> en_attente`)."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "valider_spec", revision, cle_idempotence)

    dossier = dossier_de_commande(cfg.dossier_commandes, commande_id)
    if cle not in cmd.get("cles_idempotence", {}) and cmd["etat"] == Etat.SPEC_PROPOSEE.value:
        if not (dossier / "spec.md").is_file():
            raise DemandeInvalide(
                f"Impossible de valider : spec.md absent pour {commande_id}",
                details={"commande_id": commande_id},
            )

    cmd_maj, _deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.EN_ATTENTE,
        revision_attendue=rev,
        action="valider_spec",
        cle_idempotence=cle,
    )
    reconcilier_commande(cfg, commande_id)
    return cmd_maj


def corriger_spec(
    commande_id: str,
    remarque: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Demande une correction de la spec (`spec_proposee -> spec_en_cours`) et relance l'architecte."""
    if not isinstance(remarque, str) or not remarque.strip():
        raise DemandeInvalide("La remarque de correction ne peut pas être vide")
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "corriger_spec", revision, cle_idempotence)

    remarques = list(cmd.get("remarques", []))
    remarques.append(remarque.strip())
    jeton_bail = secrets.token_hex(16) if lancer_travailleur else None

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.SPEC_EN_COURS,
        revision_attendue=rev,
        action="corriger_spec",
        cle_idempotence=cle,
        mises_a_jour={"remarques": remarques},
        details_journal={"remarque": remarque.strip()},
        bail_demarrage_jeton=jeton_bail,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, commande_id)
    if not deja and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            commande_id,
            Etat.SPEC_EN_COURS,
            revision=int(cmd_maj["revision"]),
            jeton=jeton_bail,
        )
    return cmd_maj


def abandonner(
    commande_id: str,
    *,
    motif: str | None = None,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Abandonne une commande (ou demande l'annulation si une étape active tourne)."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd_avant_verrou = lire_commande(cfg.dossier_commandes, commande_id)
    contexte_reservation = (
        verrou_depot(cfg.dossier_commandes, str(cmd_avant_verrou["depot"]))
        if cmd_avant_verrou["etat"] == Etat.PUSH_EN_ATTENTE.value
        else nullcontext()
    )
    # Un réessai de push tient ce même verrou jusqu'à sa finalisation. L'abandon
    # attend donc la fin de la tentative puis revalide atomiquement l'état.
    with contexte_reservation:
        cmd = lire_commande(cfg.dossier_commandes, commande_id)
        rev, cle = _resoudre_revision_et_cle(cmd, "abandonner", revision, cle_idempotence)

        etat_avant = cmd["etat"]
        try:
            etat_courant = Etat(etat_avant)
        except ValueError:
            etat_courant = None

        cible = Etat.ANNULATION_DEMANDEE if etat_courant in ETATS_ACTIFS else Etat.ABANDONNEE
        mises_a_jour: dict[str, Any] = {}
        if motif is not None and motif.strip():
            mises_a_jour["motif_abandon"] = motif.strip()

        avant_abandon = (
            (
                lambda c: _nettoyer_branches_etude_verifie(
                    cfg, commande_id, c, action_label="annuler"
                )
            )
            if cible == Etat.ABANDONNEE
            else None
        )
        cmd_maj, deja = transitionner(
            cfg.dossier_commandes,
            commande_id,
            cible,
            revision_attendue=rev,
            action="abandonner",
            cle_idempotence=cle,
            mises_a_jour=mises_a_jour or None,
            details_journal={"motif": motif.strip()} if motif and motif.strip() else None,
            avant_transition=avant_abandon,
        )
    reconcilier_commande(cfg, commande_id)
    if not deja and cible == Etat.ANNULATION_DEMANDEE:
        dossier = dossier_de_commande(cfg.dossier_commandes, commande_id)
        bail = lire_bail(dossier)
        if bail and isinstance(bail.get("pid"), int) and processus_vivant(bail["pid"]):
            depart = bail.get("heure_depart_processus")
            if depart is None or heure_depart_processus(bail["pid"]) == depart:
                try:
                    os.killpg(bail["pid"], signal.SIGTERM)
                except OSError:
                    pass
    return cmd_maj


def reessayer(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Réessaie une commande en `echec`, `conflit` ou `push_en_attente`."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "reessayer", revision, cle_idempotence)

    if cle in cmd.get("cles_idempotence", {}):
        reconcilier_commande(cfg, commande_id)
        return cmd

    etat_avant = cmd["etat"]
    if etat_avant == Etat.PUSH_EN_ATTENTE.value:
        return reessayer_push(
            config=cfg,
            commande_id=commande_id,
            revision=rev,
            cle_idempotence=cle,
            reconcilier_fn=reconcilier_commande,
        )

    nature = str(cmd.get("nature") or NATURE_DEFAUT.value)
    etape_echec = cmd.get("etape_echec")
    if nature == Nature.ANALYSE.value:
        if etat_avant == Etat.ECHEC.value and etape_echec == Etat.RAPPORT_EN_COURS.value:
            cible = Etat.RAPPORT_EN_COURS
        else:
            cible = Etat.ANALYSE_EN_COURS
    elif nature == Nature.ETUDE.value:
        if etat_avant == Etat.ECHEC.value and etape_echec in (
            Etat.ETUDE_PLAN_EN_COURS.value,
            Etat.ETUDE_FABRICATION.value,
            Etat.ETUDE_EXECUTION.value,
            Etat.RAPPORT_EN_COURS.value,
        ):
            cible = Etat(str(etape_echec))
        else:
            cible = Etat.ETUDE_PLAN_EN_COURS
    elif etat_avant == Etat.ECHEC.value and etape_echec == Etat.SPEC_EN_COURS.value:
        cible = Etat.SPEC_EN_COURS
    elif etat_avant == Etat.ECHEC.value and etape_echec == Etat.PLAN_EN_COURS.value:
        cible = Etat.PLAN_EN_COURS
    else:
        cible = Etat.EN_ATTENTE

    va_lancer = lancer_travailleur and cible in ETATS_ACTIFS
    jeton_bail = secrets.token_hex(16) if va_lancer else None

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        cible,
        revision_attendue=rev,
        action="reessayer",
        cle_idempotence=cle,
        mises_a_jour={"etape_echec": None, "motif_echec": None},
        bail_demarrage_jeton=jeton_bail,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, commande_id)
    if not deja and va_lancer:
        _lancer_etape_detachee(
            cfg,
            commande_id,
            cible,
            revision=int(cmd_maj["revision"]),
            jeton=jeton_bail,
        )
    return cmd_maj


def _executer_integration_avec_bail(
    config: Config,
    commande_id: str,
    *,
    revision_attendue: int,
    jeton_bail: str,
    lanceur_enclume: Callable[..., Any] | None = None,
    verrou_depot_deja_tenu: bool = False,
) -> dict[str, Any]:
    """Exécute `executer_integration` dans le processus courant sous bail renouvelé."""
    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    pid = os.getpid()
    active = activer_bail(
        dossier,
        jeton_bail,
        pid=pid,
        duree_s=config.bail_duree_s,
        etape=Etat.INTEGRATION,
    )
    if active is None:
        raise BailPerdu(
            f"Impossible d'activer le bail d'intégration pour {commande_id}",
            details={"commande_id": commande_id},
        )

    arret = threading.Event()
    bail_perdu = threading.Event()
    intervalle = max(0.1, min(30.0, config.bail_duree_s / 3.0))

    def _battement() -> None:
        while not arret.wait(intervalle):
            if not renouveler_bail(
                dossier, jeton_bail, duree_s=config.bail_duree_s, pid=pid
            ):
                bail_perdu.set()
                break

    fil = threading.Thread(target=_battement, daemon=True)
    fil.start()
    try:
        return executer_integration(
            config=config,
            commande_id=commande_id,
            revision_attendue=revision_attendue,
            jeton_bail=jeton_bail,
            evenement_arret=bail_perdu,
            lanceur_enclume=lanceur_enclume,
            verrou_depot_deja_tenu=verrou_depot_deja_tenu,
            reconcilier_fn=reconcilier_commande,
        )
    finally:
        arret.set()
        fil.join(timeout=2.0)
        liberer_bail(dossier, jeton_bail)


def reprendre(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
    lanceur_enclume: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Reprend une commande `interrompue` à son étape en cours (y compris `integration`)."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "reprendre", revision, cle_idempotence)

    if cle in cmd.get("cles_idempotence", {}):
        reconcilier_commande(cfg, commande_id)
        return cmd

    etat_avant = cmd["etat"]
    if etat_avant != Etat.INTERROMPUE.value:
        raise TransitionInterdite(
            f"Impossible de reprendre une commande dans l'état {etat_avant!r} (attendu : interrompue)",
            details={"commande_id": commande_id, "etat": etat_avant},
        )

    etape_nom = cmd.get("etape_interrompue")
    if not isinstance(etape_nom, str):
        raise TransitionInterdite(
            f"Aucune étape interrompue enregistrée pour {commande_id}",
            details={"commande_id": commande_id},
        )
    cible = Etat(etape_nom)
    if cible not in ETATS_ACTIFS:
        raise TransitionInterdite(
            f"Impossible de reprendre l'étape {cible.value!r}",
            details={"commande_id": commande_id, "etape": cible.value},
        )

    executer_integration_sync = cible == Etat.INTEGRATION and lanceur_enclume is not None
    besoin_bail = lancer_travailleur or executer_integration_sync
    jeton_bail = secrets.token_hex(16) if besoin_bail else None

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        cible,
        revision_attendue=rev,
        action="reprendre",
        cle_idempotence=cle,
        mises_a_jour={"etape_interrompue": None},
        bail_demarrage_jeton=jeton_bail,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, commande_id)
    if not deja:
        if executer_integration_sync and jeton_bail is not None:
            return _executer_integration_avec_bail(
                cfg,
                commande_id,
                revision_attendue=int(cmd_maj["revision"]),
                jeton_bail=jeton_bail,
                lanceur_enclume=lanceur_enclume,
                verrou_depot_deja_tenu=False,
            )
        if lancer_travailleur:
            _lancer_etape_detachee(
                cfg,
                commande_id,
                cible,
                revision=int(cmd_maj["revision"]),
                jeton=jeton_bail,
            )
    return cmd_maj


def attendre_etape(
    commande_id: str,
    *,
    config: Config | None = None,
    delai_s: float = 15.0,
    intervalle_s: float = 0.05,
) -> dict[str, Any]:
    """Attend que le processus détaché d'une commande quitte son état actif."""
    cfg = config or charger_config()
    dossier = dossier_de_commande(cfg.dossier_commandes, commande_id)
    echeance = time.monotonic() + delai_s
    while True:
        cmd = lire_commande(cfg.dossier_commandes, commande_id)
        try:
            etat_courant = Etat(cmd["etat"])
        except ValueError:
            return cmd
        if etat_courant not in ETATS_ACTIFS:
            reconcilier_commande(cfg, commande_id)
            bail = lire_bail(dossier)
            if bail is None or bail_est_expire(bail) or time.monotonic() >= echeance:
                return cmd
            time.sleep(min(intervalle_s, 0.02))
            continue
        if time.monotonic() >= echeance:
            _verifier_baux_et_recuperer(cfg)
            return lire_commande(cfg.dossier_commandes, commande_id)
        time.sleep(intervalle_s)


# --- Fabrication, vérification, renvoi (livraison 2) et acceptation (livraison 3) ---


def lancer_fabrication(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Lance la fabrication (`en_attente -> en_fabrication`) dans le processus détaché avec bail."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "lancer_fabrication", revision, cle_idempotence)

    jeton_bail = secrets.token_hex(16) if lancer_travailleur else None
    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.EN_FABRICATION,
        revision_attendue=rev,
        action="lancer_fabrication",
        cle_idempotence=cle,
        mises_a_jour={
            "motif_attente": None,
            "etape_echec": None,
            "motif_echec": None,
        },
        bail_demarrage_jeton=jeton_bail,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, commande_id)
    if not deja and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            commande_id,
            Etat.EN_FABRICATION,
            revision=int(cmd_maj["revision"]),
            jeton=jeton_bail,
        )
    return cmd_maj


def verifier_commande(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Lance la vérification Enclume + livraison (`en_fabrication -> verification`) avec bail."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "verifier_commande", revision, cle_idempotence)

    jeton_bail = secrets.token_hex(16) if lancer_travailleur else None
    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.VERIFICATION,
        revision_attendue=rev,
        action="verifier_commande",
        cle_idempotence=cle,
        bail_demarrage_jeton=jeton_bail,
        delai_grace_s=cfg.bail_grace_demarrage_s,
    )
    reconcilier_commande(cfg, commande_id)
    if not deja and lancer_travailleur:
        _lancer_etape_detachee(
            cfg,
            commande_id,
            Etat.VERIFICATION,
            revision=int(cmd_maj["revision"]),
            jeton=jeton_bail,
        )
    return cmd_maj


def renvoyer(
    commande_id: str,
    remarque: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Renvoie une commande livrée (`livree -> en_attente`) pour préparer la passe N+1 depuis `head_sha`."""
    if not isinstance(remarque, str) or not remarque.strip():
        raise DemandeInvalide("La remarque de renvoi ne peut pas être vide")
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "renvoyer", revision, cle_idempotence)

    passe_actuelle = max(1, int(cmd.get("passes_count", 1)))
    passe_cible = passe_actuelle + 1
    remarque_nette = remarque.strip()
    head_sha = cmd.get("head_sha")

    remarques_renvoi = list(cmd.get("remarques_renvoi", []))
    remarques_renvoi.append(
        {
            "passe_source": passe_actuelle,
            "passe_cible": passe_cible,
            "remarque": remarque_nette,
            "head_sha": head_sha,
            "ts": horodatage_iso(),
        }
    )

    cmd_maj, _deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.EN_ATTENTE,
        revision_attendue=rev,
        action="renvoyer",
        cle_idempotence=cle,
        mises_a_jour={
            "remarques_renvoi": remarques_renvoi,
            "renvoi_en_attente": {
                "passe_cible": passe_cible,
                "remarque": remarque_nette,
                "depuis_sha": head_sha,
            },
            "motif_attente": f"Renvoi passe {passe_cible} : {remarque_nette}",
        },
        details_journal={
            "remarque": remarque_nette,
            "passe_source": passe_actuelle,
            "passe_cible": passe_cible,
            "depuis_sha": head_sha,
        },
        details_archives={"passe_cible": passe_cible, "remarque": remarque_nette},
    )
    reconcilier_commande(cfg, commande_id)
    return cmd_maj


def accepter(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lanceur_enclume: Callable[..., Any] | None = None,
    lancer_travailleur: bool = False,
) -> dict[str, Any]:
    """Accepte une commande livrée (verrou par dépôt, Touch ID, fusion, retest Enclume et push)."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd_init = lire_commande(cfg.dossier_commandes, commande_id)
    nom_depot = str(cmd_init["depot"])

    with verrou_depot(cfg.dossier_commandes, nom_depot):
        cmd = lire_commande(cfg.dossier_commandes, commande_id)
        rev, cle = _resoudre_revision_et_cle(cmd, "accepter", revision, cle_idempotence)

        if cle in cmd.get("cles_idempotence", {}):
            reconcilier_commande(cfg, commande_id)
            return cmd

        if int(cmd["revision"]) != rev:
            raise RevisionPerimee(
                f"Révision périmée pour {commande_id} : attendue {rev}, actuelle {cmd['revision']}",
                details={
                    "commande_id": commande_id,
                    "revision_attendue": rev,
                    "revision_actuelle": int(cmd["revision"]),
                    "etat_actuel": cmd["etat"],
                },
            )

        if cmd["etat"] != Etat.LIVREE.value:
            raise TransitionInterdite(
                f"L'acceptation requiert l'état 'livree' (actuel : {cmd['etat']!r})",
                details={
                    "commande_id": commande_id,
                    "source": cmd["etat"],
                    "cible": Etat.INTEGRATION.value,
                },
            )

        depot = cfg.depots.get(nom_depot)
        if depot is None:
            raise ConfigurationInvalide(
                f"Dépôt non déclaré : {nom_depot!r}",
                details={"depot": nom_depot},
            )

        dossier = dossier_de_commande(cfg.dossier_commandes, commande_id)
        numero_passe = numero_passe_courante(cmd)
        base_sha, head_sha_livre = charger_tuple_autorise_livraison(
            dossier,
            numero_passe,
            commande_id_attendu=commande_id,
        )
        head_cmd = cmd.get("head_sha")
        if head_cmd and head_cmd != head_sha_livre:
            raise ErreurIntegration(
                f"Incohérence de head_sha livré pour {commande_id}",
                code="TETE_DIVERGENTE",
                details={"head_commande": head_cmd, "head_livraison": head_sha_livre},
            )

        # Contrôle obligatoire AVANT signature : la tête de atelier/<id> doit égaler head_sha livré
        sha_branche = resoudre_ref(depot.chemin, ref_branche_commande(commande_id))
        if sha_branche != head_sha_livre:
            raise ErreurIntegration(
                f"La tête de atelier/{commande_id} ({sha_branche[:12]}) diffère du head_sha livré ({head_sha_livre[:12]})",
                code="TETE_DIVERGENTE",
                details={
                    "commande_id": commande_id,
                    "head_sha_livre": head_sha_livre,
                    "head_sha_branche": sha_branche,
                },
            )

        # Signature Touch ID sur la décision avant tout changement d'état
        signature_rec = signer_decision(
            commande_id=commande_id,
            passe=numero_passe,
            depot=nom_depot,
            base_sha=str(base_sha),
            head_sha=head_sha_livre,
            config=cfg,
        )

        intention_init = construire_intention_initiale(
            commande_id=commande_id,
            numero_passe=numero_passe,
            depot=nom_depot,
            base_sha_livree=str(base_sha),
            head_sha=head_sha_livre,
            signature=signature_rec,
        )

        jeton_bail = secrets.token_hex(16)
        cmd_int, deja = transitionner(
            cfg.dossier_commandes,
            commande_id,
            Etat.INTEGRATION,
            revision_attendue=rev,
            action="accepter",
            cle_idempotence=cle,
            mises_a_jour={
                "signature_acceptation": signature_rec,
                "etape_echec": None,
                "motif_echec": None,
                "etape_interrompue": None,
            },
            details_journal={
                "passe": numero_passe,
                "head_sha": head_sha_livre,
                "principal": signature_rec["principal"],
                "ts_utc": signature_rec["objet"]["ts_utc"],
            },
            details_archives={
                "passe": numero_passe,
                "head_sha": head_sha_livre,
                "signature": signature_rec,
            },
            fichiers_resultat={
                chemin_signature_acceptation(dossier, numero_passe): signature_rec,
                chemin_intention_integration(dossier, numero_passe): intention_init,
            },
            bail_demarrage_jeton=jeton_bail,
            delai_grace_s=cfg.bail_grace_demarrage_s,
        )
        reconcilier_commande(cfg, commande_id)
        if deja:
            return cmd_int

        if lancer_travailleur:
            _lancer_etape_detachee(
                cfg,
                commande_id,
                Etat.INTEGRATION,
                revision=int(cmd_int["revision"]),
                jeton=jeton_bail,
            )
            return cmd_int

        return _executer_integration_avec_bail(
            cfg,
            commande_id,
            revision_attendue=int(cmd_int["revision"]),
            jeton_bail=jeton_bail,
            lanceur_enclume=lanceur_enclume,
            verrou_depot_deja_tenu=True,
        )


def _est_depot_git(chemin: Path) -> bool:
    if not chemin.is_dir():
        return False
    try:
        cible = chemin.resolve()
        res_top = subprocess.run(
            ["git", "-C", str(chemin), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res_top.returncode == 0 and res_top.stdout.strip():
            return Path(res_top.stdout.strip()).resolve() == cible
        res_bare = subprocess.run(
            ["git", "-C", str(chemin), "rev-parse", "--is-bare-repository"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res_bare.returncode == 0 and res_bare.stdout.strip() == "true":
            res_gd = subprocess.run(
                ["git", "-C", str(chemin), "rev-parse", "--git-dir"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if res_gd.returncode == 0 and res_gd.stdout.strip():
                gd = Path(res_gd.stdout.strip())
                if not gd.is_absolute():
                    gd = chemin / gd
                return gd.resolve() == cible
        return False
    except (OSError, subprocess.SubprocessError):
        return False


def _nettoyer_branches_etude_verifie(
    cfg: Config,
    commande_id: str,
    cmd_verrouillee: dict[str, Any],
    *,
    action_label: str,
) -> dict[str, Any] | None:
    """Supprime localement et vérifie la disparition des branches `etude/<id>/*` pour une étude."""
    if str(cmd_verrouillee.get("nature") or NATURE_DEFAUT.value) != Nature.ETUDE.value:
        return None
    nom_depot = str(cmd_verrouillee["depot"])
    depot = cfg.depots.get(nom_depot)
    if depot is None:
        raise ConfigurationInvalide(
            f"Impossible de {action_label} l'étude {commande_id} : dépôt {nom_depot!r} non déclaré",
            details={"commande_id": commande_id, "depot": nom_depot},
        )
    if not depot.chemin.is_dir():
        raise ErreurBranche(
            f"Impossible de {action_label} l'étude {commande_id} : "
            f"dépôt local {nom_depot!r} absent ({depot.chemin})",
            code="DEPOT_ABSENT",
            details={
                "commande_id": commande_id,
                "depot": nom_depot,
                "chemin": str(depot.chemin),
            },
        )
    if not _est_depot_git(depot.chemin):
        raise ErreurBranche(
            f"Impossible de {action_label} l'étude {commande_id} : "
            f"{depot.chemin} n'est pas reconnu comme dépôt Git",
            code="DEPOT_GIT_INVALIDE",
            details={
                "commande_id": commande_id,
                "depot": nom_depot,
                "chemin": str(depot.chemin),
            },
        )
    branches_supprimees = supprimer_branches_etude(depot.chemin, commande_id)
    return {"branches_supprimees": branches_supprimees} if branches_supprimees else None


def classer(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Classe une commande dont le rapport est prêt (`rapport_pret`, idempotent).

    Pour une commande de nature `etude`, vérifie la présence du dépôt Git local,
    supprime localement ses branches `etude/<id>/*` sans jamais pousser ni toucher
    au dépôt distant, et vérifie la suppression avant de poser `classee=true`.
    """
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)

    cmd_maj, _deja = classer_commande(
        cfg.dossier_commandes,
        commande_id,
        revision_attendue=revision,
        cle_idempotence=cle_idempotence,
        avant_classement=lambda c: _nettoyer_branches_etude_verifie(
            cfg, commande_id, c, action_label="classer"
        ),
    )
    reconcilier_commande(cfg, commande_id)
    return cmd_maj
