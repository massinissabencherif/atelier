"""Façade du noyau de l'Atelier : cycle de vie d'une commande et étapes détachées."""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

from atelier.architecte import rediger_plan, rediger_spec
from atelier.config import Config, DepotDeclare, charger_config
from atelier.erreurs import (
    ConfigurationInvalide,
    DemandeInvalide,
    ErreurAtelier,
    NonImplemente,
    RevisionPerimee,
    TransitionInterdite,
)
from atelier.etats import ETATS_ACTIFS, Etat
from atelier.registre import inscrire_transition
from atelier.stockage import (
    SCHEMA_BAIL_VERSION,
    cle_idempotence_action,
    creer_commande,
    dossier_de_commande,
    ecrire_json_atomique,
    heure_depart_processus,
    horodatage_iso,
    lire_bail,
    lire_commande,
    lister_commandes,
    maintenant_paris,
    processus_vivant,
    recuperer_interrompues,
    renouveler_bail,
    transitionner,
    verrou_commande,
)
from datetime import timedelta


def _slug(titre: str) -> str:
    ascii_ = unicodedata.normalize("NFKD", titre).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_.lower()).strip("-")[:40] or "commande"


def _generer_id(titre: str) -> str:
    horo = maintenant_paris().strftime("%Y%m%d-%H%M%S")
    return f"{horo}-{_slug(titre)}-{secrets.token_hex(3)}"


def _base_sha_depot(depot: DepotDeclare) -> str | None:
    if not depot.chemin.is_dir():
        return None
    try:
        res = subprocess.run(
            ["git", "-C", str(depot.chemin), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res.returncode == 0:
            sha = res.stdout.strip()
            return sha or None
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


def _verifier_baux_et_recuperer(config: Config) -> list[dict[str, Any]]:
    def _sur_transition(cmd: dict[str, Any], etat_avant: str, etat_apres: str, action: str) -> None:
        _enregistrer_archives(
            config,
            cmd,
            etat_precedent=etat_avant,
            etat_nouveau=etat_apres,
            action=action,
            details={"motif": "bail_expire"},
        )

    return recuperer_interrompues(
        config.dossier_commandes,
        sur_transition=_sur_transition,
    )


def _lancer_etape_detachee(
    config: Config,
    commande_id: str,
    etape: Etat,
    revision: int,
) -> dict[str, Any]:
    """Lance l'étape longue dans un processus détaché et pose son bail sous verrou."""
    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    jeton = secrets.token_hex(16)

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
        jeton,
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
    with verrou_commande(dossier):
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
        moment = maintenant_paris()
        bail: dict[str, Any] = {
            "schema_version": SCHEMA_BAIL_VERSION,
            "commande_id": commande_id,
            "etape": etape.value,
            "pid": proc.pid,
            "heure_depart_processus": heure_depart_processus(proc.pid),
            "jeton": jeton,
            "acquis_le": horodatage_iso(moment),
            "renouvele_le": horodatage_iso(moment),
            "expire_le": horodatage_iso(moment + timedelta(seconds=config.bail_duree_s)),
        }
        ecrire_json_atomique(dossier / "bail.json", bail)
        return bail


def _finaliser_annulation_si_demandee(config: Config, commande_id: str) -> bool:
    cmd = lire_commande(config.dossier_commandes, commande_id)
    if cmd["etat"] != Etat.ANNULATION_DEMANDEE.value:
        return False
    cmd_ab, deja = transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.ABANDONNEE,
        revision_attendue=int(cmd["revision"]),
        action="annulation_terminee",
    )
    if not deja:
        _enregistrer_archives(
            config,
            cmd_ab,
            etat_precedent=Etat.ANNULATION_DEMANDEE.value,
            etat_nouveau=Etat.ABANDONNEE.value,
            action="annulation_terminee",
        )
    return True


def _passer_en_echec(
    config: Config,
    commande_id: str,
    etape: Etat,
    revision_attendue: int,
    erreur: Exception,
) -> dict[str, Any]:
    motif = erreur.message if isinstance(erreur, ErreurAtelier) else str(erreur)
    code_err = erreur.code if isinstance(erreur, ErreurAtelier) else type(erreur).__name__
    cmd_echec, deja = transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.ECHEC,
        revision_attendue=revision_attendue,
        action="etape_echec",
        mises_a_jour={"etape_echec": etape.value, "motif_echec": motif},
        details_journal={"code": code_err, "motif": motif, "etape": etape.value},
    )
    if not deja:
        _enregistrer_archives(
            config,
            cmd_echec,
            etat_precedent=etape.value,
            etat_nouveau=Etat.ECHEC.value,
            action="etape_echec",
            details={"code": code_err, "motif": motif},
        )
    return cmd_echec


def executer_etape(
    config: Config,
    commande_id: str,
    etape: Etat,
    *,
    revision_attendue: int,
    jeton_bail: str | None = None,
    enchainer_spec: bool = True,
) -> dict[str, Any]:
    """Exécute de façon synchrone une étape d'architecte (`spec_en_cours` ou `plan_en_cours`)."""
    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    cmd = lire_commande(config.dossier_commandes, commande_id)
    if int(cmd["revision"]) != revision_attendue or cmd["etat"] != etape.value:
        return cmd

    depot = config.depots.get(cmd["depot"])
    if depot is None:
        return _passer_en_echec(
            config,
            commande_id,
            etape,
            revision_attendue,
            ConfigurationInvalide(f"Dépôt non déclaré : {cmd['depot']!r}"),
        )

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
            )
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(config, commande_id, etape, revision_attendue, exc)

        if _finaliser_annulation_si_demandee(config, commande_id):
            return lire_commande(config.dossier_commandes, commande_id)

        cmd_maj, deja = transitionner(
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
        )
        if not deja:
            _enregistrer_archives(
                config,
                cmd_maj,
                etat_precedent=Etat.SPEC_EN_COURS.value,
                etat_nouveau=Etat.SPEC_PROPOSEE.value,
                action="spec_rendue",
                details={"taille_estimee": resultat["taille_estimee"]},
            )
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
            )
        except Exception as exc:
            if _finaliser_annulation_si_demandee(config, commande_id):
                return lire_commande(config.dossier_commandes, commande_id)
            return _passer_en_echec(config, commande_id, etape, revision_attendue, exc)

        if _finaliser_annulation_si_demandee(config, commande_id):
            return lire_commande(config.dossier_commandes, commande_id)

        taille = plan["taille"]
        trop_grosse = taille in ("normale", "grande") or len(plan["taches"]) > 1
        if trop_grosse:
            motif = (
                f"taille jugée {taille}"
                if taille in ("normale", "grande")
                else f"plan contenant {len(plan['taches'])} tâches (voie rapide limitée à 1)"
            )
            cmd_bascule, deja = transitionner(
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
            )
            if not deja:
                _enregistrer_archives(
                    config,
                    cmd_bascule,
                    etat_precedent=Etat.PLAN_EN_COURS.value,
                    etat_nouveau=Etat.SPEC_EN_COURS.value,
                    action="bascule_voie_normale",
                    details={"motif": motif, "taille": taille},
                )
            if jeton_bail:
                renouveler_bail(
                    dossier, jeton_bail, duree_s=config.bail_duree_s, etape=Etat.SPEC_EN_COURS
                )
            if enchainer_spec:
                return executer_etape(
                    config,
                    commande_id,
                    Etat.SPEC_EN_COURS,
                    revision_attendue=int(cmd_bascule["revision"]),
                    jeton_bail=jeton_bail,
                )
            return cmd_bascule

        # Voie rapide validée (taille petite, 1 tâche) : écriture atomique de plan.json
        ecrire_json_atomique(dossier / "plan.json", plan)
        cmd_attente, deja = transitionner(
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
        )
        if not deja:
            _enregistrer_archives(
                config,
                cmd_attente,
                etat_precedent=Etat.PLAN_EN_COURS.value,
                etat_nouveau=Etat.EN_ATTENTE.value,
                action="plan_rapide_valide",
                details={"taille": taille},
            )
        return cmd_attente

    raise NonImplemente(
        f"L'exécution automatique de l'étape {etape.value!r} n'est pas implémentée dans la livraison 1",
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

    if cle_idempotence is not None:
        for existante in lister_commandes(cfg.dossier_commandes):
            if cle_idempotence in existante.get("cles_idempotence", {}):
                return existante

    depot_obj = cfg.depots[depot]
    commande_id = _generer_id(titre)
    voie = "rapide" if rapide else "normale"
    etat_initial = Etat.PLAN_EN_COURS if rapide else Etat.SPEC_EN_COURS

    demande_md = f"# {titre.strip()}\n\n{contenu}\n"
    cmd = creer_commande(
        cfg.dossier_commandes,
        commande_id=commande_id,
        depot=depot,
        titre=titre.strip(),
        demande_markdown=demande_md,
        voie=voie,
        etat_initial=etat_initial,
        base_sha=_base_sha_depot(depot_obj),
        idee_id=idee_id,
        cle_idempotence=cle_idempotence,
    )
    _enregistrer_archives(
        cfg,
        cmd,
        etat_precedent=None,
        etat_nouveau=etat_initial.value,
        action="commander",
        cle_idempotence=cle_idempotence,
    )
    if lancer_travailleur:
        _lancer_etape_detachee(cfg, commande_id, etat_initial, revision=int(cmd["revision"]))
    return cmd


def etat(
    commande_id: str | None = None,
    *,
    config: Config | None = None,
    verifier_baux: bool = True,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Renvoie l'état d'une commande ou la liste des commandes (après contrôle des baux)."""
    cfg = config or charger_config()
    if verifier_baux:
        _verifier_baux_et_recuperer(cfg)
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

    etat_avant = cmd["etat"]
    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.EN_ATTENTE,
        revision_attendue=rev,
        action="valider_spec",
        cle_idempotence=cle,
    )
    if not deja:
        _enregistrer_archives(
            cfg,
            cmd_maj,
            etat_precedent=etat_avant,
            etat_nouveau=Etat.EN_ATTENTE.value,
            action="valider_spec",
            cle_idempotence=cle,
        )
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
    etat_avant = cmd["etat"]

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        Etat.SPEC_EN_COURS,
        revision_attendue=rev,
        action="corriger_spec",
        cle_idempotence=cle,
        mises_a_jour={"remarques": remarques},
        details_journal={"remarque": remarque.strip()},
    )
    if not deja:
        _enregistrer_archives(
            cfg,
            cmd_maj,
            etat_precedent=etat_avant,
            etat_nouveau=Etat.SPEC_EN_COURS.value,
            action="corriger_spec",
            cle_idempotence=cle,
            details={"remarque": remarque.strip()},
        )
        if lancer_travailleur:
            _lancer_etape_detachee(
                cfg, commande_id, Etat.SPEC_EN_COURS, revision=int(cmd_maj["revision"])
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

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        cible,
        revision_attendue=rev,
        action="abandonner",
        cle_idempotence=cle,
        mises_a_jour=mises_a_jour or None,
        details_journal={"motif": motif.strip()} if motif and motif.strip() else None,
    )
    if not deja:
        _enregistrer_archives(
            cfg,
            cmd_maj,
            etat_precedent=etat_avant,
            etat_nouveau=cible.value,
            action="abandonner",
            cle_idempotence=cle,
            details={"motif": motif.strip()} if motif and motif.strip() else None,
        )
        if cible == Etat.ANNULATION_DEMANDEE:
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
    """Réessaie une commande en `echec` (ou `push_en_attente` en livraison 3)."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "reessayer", revision, cle_idempotence)

    etat_avant = cmd["etat"]
    if etat_avant == Etat.PUSH_EN_ATTENTE.value:
        raise NonImplemente(
            "La reprise d'un push en attente sera implémentée dans la livraison 3 (acceptation)",
            details={"commande_id": commande_id, "etat": etat_avant},
        )

    etape_echec = cmd.get("etape_echec")
    if etat_avant == Etat.ECHEC.value and etape_echec == Etat.SPEC_EN_COURS.value:
        cible = Etat.SPEC_EN_COURS
    elif etat_avant == Etat.ECHEC.value and etape_echec == Etat.PLAN_EN_COURS.value:
        cible = Etat.PLAN_EN_COURS
    else:
        cible = Etat.EN_ATTENTE

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        cible,
        revision_attendue=rev,
        action="reessayer",
        cle_idempotence=cle,
        mises_a_jour={"etape_echec": None, "motif_echec": None},
    )
    if not deja:
        _enregistrer_archives(
            cfg,
            cmd_maj,
            etat_precedent=etat_avant,
            etat_nouveau=cible.value,
            action="reessayer",
            cle_idempotence=cle,
        )
        if lancer_travailleur and cible in (Etat.SPEC_EN_COURS, Etat.PLAN_EN_COURS):
            _lancer_etape_detachee(cfg, commande_id, cible, revision=int(cmd_maj["revision"]))
    return cmd_maj


def reprendre(
    commande_id: str,
    *,
    config: Config | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Reprend une commande `interrompue` à son étape en cours."""
    cfg = config or charger_config()
    _verifier_baux_et_recuperer(cfg)
    cmd = lire_commande(cfg.dossier_commandes, commande_id)
    rev, cle = _resoudre_revision_et_cle(cmd, "reprendre", revision, cle_idempotence)

    if cle in cmd.get("cles_idempotence", {}):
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
    if cible not in (Etat.SPEC_EN_COURS, Etat.PLAN_EN_COURS):
        raise NonImplemente(
            f"La reprise de l'étape {cible.value!r} sera implémentée dans les livraisons 2/3",
            details={"commande_id": commande_id, "etape": cible.value},
        )

    cmd_maj, deja = transitionner(
        cfg.dossier_commandes,
        commande_id,
        cible,
        revision_attendue=rev,
        action="reprendre",
        cle_idempotence=cle,
        mises_a_jour={"etape_interrompue": None},
    )
    if not deja:
        _enregistrer_archives(
            cfg,
            cmd_maj,
            etat_precedent=etat_avant,
            etat_nouveau=cible.value,
            action="reprendre",
            cle_idempotence=cle,
        )
        if lancer_travailleur:
            _lancer_etape_detachee(cfg, commande_id, cible, revision=int(cmd_maj["revision"]))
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
    echeance = time.monotonic() + delai_s
    while True:
        cmd = lire_commande(cfg.dossier_commandes, commande_id)
        try:
            etat_courant = Etat(cmd["etat"])
        except ValueError:
            return cmd
        if etat_courant not in ETATS_ACTIFS:
            return cmd
        if time.monotonic() >= echeance:
            _verifier_baux_et_recuperer(cfg)
            return lire_commande(cfg.dossier_commandes, commande_id)
        time.sleep(intervalle_s)


# --- Points d'entrée réservés aux livraisons 2 (fabrication) et 3 (acceptation) ---


def lancer_fabrication(commande_id: str, *, config: Config | None = None) -> dict[str, Any]:
    """Point d'entrée livraison 2 : délégations, relecture croisée et règle des 70 %."""
    raise NonImplemente(
        "La fabrication (section 4) n'est pas encore implémentée (livraison 2)",
        details={"commande_id": commande_id, "section": 4},
    )


def verifier_commande(commande_id: str, *, config: Config | None = None) -> dict[str, Any]:
    """Point d'entrée livraison 2 : vérification dans l'Enclume et Banc d'essai."""
    raise NonImplemente(
        "La vérification dans l'Enclume (section 4) n'est pas encore implémentée (livraison 2)",
        details={"commande_id": commande_id, "section": 4},
    )


def accepter(commande_id: str, *, config: Config | None = None) -> dict[str, Any]:
    """Point d'entrée livraison 3 : acceptation transactionnelle Touch ID, retest et push."""
    raise NonImplemente(
        "L'acceptation (section 5) n'est pas encore implémentée (livraison 3)",
        details={"commande_id": commande_id, "section": 5},
    )


def renvoyer(commande_id: str, remarque: str, *, config: Config | None = None) -> dict[str, Any]:
    """Point d'entrée livraison 3 : renvoi d'une commande livrée avec remarque (passe N+1)."""
    raise NonImplemente(
        "Le renvoi (section 5) n'est pas encore implémenté (livraison 3)",
        details={"commande_id": commande_id, "section": 5},
    )
