"""Acceptation transactionnelle, intégration en worktree temporaire, retest, push et reprise (section 5)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from atelier.branches import nom_branche_commande, ref_branche_commande, resoudre_ref
from atelier.config import Config, DepotDeclare
from atelier.erreurs import (
    BailPerdu,
    ConfigurationInvalide,
    ErreurBranche,
    ErreurIntegration,
    ErreurSignature,
    RevisionPerimee,
    TransitionInterdite,
)
from atelier.etats import Etat
from atelier.fabrication import numero_passe_courante
from atelier.mesures import calculer_mesures_commande
from atelier.plan import valider_plan
from atelier.signature import verifier_enregistrement_signature
from atelier.stockage import (
    cle_idempotence_action,
    dossier_de_commande,
    ecrire_resultat_sous_verrou,
    horodatage_iso,
    lire_commande,
    transitionner,
    verrou_depot,
)
from atelier.verification import executer_enclume

SCHEMA_INTENTION_INTEGRATION_VERSION = 1

_MARQUEURS_CONFLIT_PUSH: tuple[str, ...] = (
    "[rejected]",
    "non-fast-forward",
    "fetch first",
    "stale info",
    "updates were rejected",
)


def ref_integration_commande(commande_id: str) -> str:
    """Référence git interne protégeant le commit de fusion contre le ramasse-miettes."""
    return f"refs/atelier/integration/{commande_id}"


def chemin_intention_integration(dossier_commande: Path, numero_passe: int) -> Path:
    return Path(dossier_commande) / "passes" / str(numero_passe) / "intention_integration.json"


def chemin_signature_acceptation(dossier_commande: Path, numero_passe: int) -> Path:
    return Path(dossier_commande) / "passes" / str(numero_passe) / "signature_acceptation.json"


def charger_intention_integration(
    dossier_commande: Path, numero_passe: int
) -> dict[str, Any] | None:
    chemin = chemin_intention_integration(dossier_commande, numero_passe)
    if not chemin.is_file():
        return None
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return donnees if isinstance(donnees, dict) else None


def charger_tuple_autorise_livraison(
    dossier_commande: Path,
    numero_passe: int,
    *,
    commande_id_attendu: str,
) -> tuple[str, str]:
    """Relit exclusivement dans la livraison le couple base/head autorisé."""
    chemin = Path(dossier_commande) / "passes" / str(numero_passe) / "livraison.json"
    try:
        livraison = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ErreurIntegration(
            f"Livraison illisible pour la passe {numero_passe} : {exc}",
            code="LIVRAISON_INVALIDE",
            details={"commande_id": commande_id_attendu, "passe": numero_passe},
        ) from exc
    if not isinstance(livraison, dict):
        raise ErreurIntegration(
            f"Livraison invalide pour la passe {numero_passe}",
            code="LIVRAISON_INVALIDE",
            details={"commande_id": commande_id_attendu, "passe": numero_passe},
        )

    commande_id = livraison.get("commande_id")
    base_sha = livraison.get("base_sha")
    head_sha = livraison.get("head_sha")
    if (
        commande_id != commande_id_attendu
        or not isinstance(base_sha, str)
        or not base_sha
        or not isinstance(head_sha, str)
        or not head_sha
    ):
        raise ErreurIntegration(
            "Le tuple commande_id/base_sha/head_sha de la livraison est invalide",
            code="LIVRAISON_INVALIDE",
            details={
                "commande_id_attendu": commande_id_attendu,
                "commande_id_livraison": commande_id,
                "base_sha": base_sha,
                "head_sha": head_sha,
            },
        )
    return base_sha, head_sha


def _verifier_decision_signee_depuis_livraison(
    *,
    dossier: Path,
    numero_passe: int,
    commande_id: str,
    depot: DepotDeclare,
    signature: dict[str, Any],
    config: Config,
) -> tuple[str, str]:
    base_sha, head_sha = charger_tuple_autorise_livraison(
        dossier,
        numero_passe,
        commande_id_attendu=commande_id,
    )
    verifier_enregistrement_signature(
        signature,
        config=config,
        commande_id_attendu=commande_id,
        depot_attendu=depot.nom,
        head_sha_attendu=head_sha,
        passe_attendue=numero_passe,
    )
    objet = signature.get("objet") if isinstance(signature, dict) else None
    base_signee = objet.get("base_sha") if isinstance(objet, dict) else None
    if base_signee != base_sha:
        raise ErreurSignature(
            "La signature ne correspond pas au base_sha livré",
            code="SIGNATURE_INVALIDE",
            details={"attendu": base_sha, "recu": base_signee},
        )
    return base_sha, head_sha


def construire_intention_initiale(
    *,
    commande_id: str,
    numero_passe: int,
    depot: str,
    base_sha_livree: str,
    head_sha: str,
    signature: dict[str, Any],
) -> dict[str, Any]:
    """Construit le journal d'intention initial écrit atomiquement lors de `livree -> integration`."""
    return {
        "schema_version": SCHEMA_INTENTION_INTEGRATION_VERSION,
        "commande_id": commande_id,
        "passe": numero_passe,
        "depot": depot,
        "branche": nom_branche_commande(commande_id),
        "base_sha_livree": base_sha_livree,
        "head_sha": head_sha,
        "signature": signature,
        "etape": "initialisee",
        "worktree_chemin": None,
        "base_remote_sha": None,
        "merge_sha": None,
        "ref_integration": ref_integration_commande(commande_id),
        "retest": None,
        "push_effectue": False,
        "main_local_mis_a_jour": None,
        "alerte_main_local": None,
        "derniere_erreur": None,
        "mis_a_jour_le": horodatage_iso(),
    }


def _git(
    depot: Path,
    args: list[str],
    *,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(depot), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            args=["git", "-C", str(depot), *args],
            returncode=124,
            stdout="",
            stderr=f"délai git dépassé ({timeout} s) : {exc}",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(
            args=["git", "-C", str(depot), *args],
            returncode=127,
            stdout="",
            stderr=str(exc),
        )


def _nettoyer_ref_integration(depot_path: Path, commande_id: str) -> None:
    _git(depot_path, ["update-ref", "-d", ref_integration_commande(commande_id)], timeout=15)


def _nettoyer_worktree(depot_path: Path, wt_path: Path | None) -> None:
    try:
        if wt_path is not None:
            _git(depot_path, ["worktree", "remove", "--force", str(wt_path)], timeout=30)
    finally:
        if wt_path is not None:
            shutil.rmtree(wt_path, ignore_errors=True)
        _git(depot_path, ["worktree", "prune"], timeout=15)


def _commit_fusion_present_et_valide(
    depot_path: Path,
    *,
    merge_sha: str | None,
    base_remote_sha: str | None,
    head_sha: str,
) -> bool:
    if not merge_sha or not base_remote_sha:
        return False
    res_type = _git(depot_path, ["cat-file", "-t", merge_sha], timeout=15)
    if res_type.returncode != 0 or res_type.stdout.strip() != "commit":
        return False
    if merge_sha == base_remote_sha:
        # Cas rare : head_sha déjà ancêtre de base_remote_sha
        res_anc = _git(depot_path, ["merge-base", "--is-ancestor", head_sha, merge_sha], timeout=15)
        return res_anc.returncode == 0
    res_parents = _git(depot_path, ["rev-list", "--parents", "-n", "1", merge_sha], timeout=15)
    if res_parents.returncode != 0:
        return False
    jetons = res_parents.stdout.strip().split()
    parents = jetons[1:]
    return base_remote_sha in parents and head_sha in parents


def _ls_remote_main(depot_path: Path, remote: str = "origin") -> tuple[bool, str | None, str]:
    res = _git(depot_path, ["ls-remote", remote, "refs/heads/main"], timeout=30)
    if res.returncode != 0:
        return False, None, (res.stderr or res.stdout).strip()
    for ligne in res.stdout.splitlines():
        morceaux = ligne.strip().split()
        if len(morceaux) >= 2 and morceaux[1] == "refs/heads/main":
            return True, morceaux[0], ""
    return True, None, ""


def _recuperer_tete_distante_et_verifier_ancetre(
    depot_path: Path,
    *,
    merge_sha: str,
    remote: str = "origin",
) -> tuple[bool, str | None, bool, str]:
    """Fetch la tête distante puis indique si `merge_sha` en est un ancêtre."""
    res_fetch = _git(depot_path, ["fetch", remote, "main"], timeout=60)
    if res_fetch.returncode != 0:
        return False, None, False, (res_fetch.stderr or res_fetch.stdout).strip()
    try:
        remote_sha = resoudre_ref(depot_path, "FETCH_HEAD")
    except ErreurBranche as exc:
        return False, None, False, exc.message
    res_ancetre = _git(
        depot_path,
        ["merge-base", "--is-ancestor", merge_sha, remote_sha],
        timeout=15,
    )
    return True, remote_sha, res_ancetre.returncode == 0, ""


def _verifier_tete_branche_avant_push(
    depot_path: Path,
    *,
    commande_id: str,
    head_sha_attendu: str,
) -> None:
    try:
        head_sha_actuel = resoudre_ref(depot_path, ref_branche_commande(commande_id))
    except ErreurBranche as exc:
        raise ErreurIntegration(
            exc.message,
            code="TETE_DIVERGENTE",
            details={"commande_id": commande_id, "head_sha_livre": head_sha_attendu},
        ) from exc
    if head_sha_actuel != head_sha_attendu:
        raise ErreurIntegration(
            f"La tête de atelier/{commande_id} ({head_sha_actuel[:12]}) diffère du head_sha livré ({head_sha_attendu[:12]})",
            code="TETE_DIVERGENTE",
            details={
                "commande_id": commande_id,
                "head_sha_livre": head_sha_attendu,
                "head_sha_branche": head_sha_actuel,
            },
        )


def _classifier_echec_push(
    depot_path: Path,
    stderr: str,
    *,
    merge_sha: str,
    base_remote_sha: str | None,
    remote: str = "origin",
) -> str:
    """Classe un échec de `git push` : `'acceptee'`, `'conflit'` ou `'push_en_attente'`."""
    bas = stderr.lower()
    if any(marqueur in bas for marqueur in _MARQUEURS_CONFLIT_PUSH):
        return "conflit"

    ok, remote_sha, _err = _ls_remote_main(depot_path, remote=remote)
    if not ok:
        return "push_en_attente"
    if remote_sha == merge_sha:
        return "acceptee"
    if remote_sha is not None and base_remote_sha is not None and remote_sha != base_remote_sha:
        return "conflit"
    return "push_en_attente"


def _avancer_main_local_si_sur_base(
    depot_path: Path,
    *,
    base_remote_sha: str | None,
    merge_sha: str,
) -> tuple[bool, str | None]:
    """Avance `refs/heads/main` local seulement s'il pointe encore sur `base_remote_sha`."""
    _git(depot_path, ["update-ref", "refs/remotes/origin/main", merge_sha], timeout=15)

    try:
        local_main = resoudre_ref(depot_path, "refs/heads/main")
    except ErreurBranche:
        return False, "branche main locale introuvable ; laissée telle quelle"

    if local_main == merge_sha:
        return True, None

    if base_remote_sha is None or local_main != base_remote_sha:
        base_txt = base_remote_sha[:12] if base_remote_sha else "inconnue"
        return (
            False,
            f"main local laissé sur {local_main[:12]} (différent de la base {base_txt})",
        )

    res_wt = _git(depot_path, ["worktree", "list", "--porcelain"], timeout=15)
    if res_wt.returncode != 0:
        return False, "main local laissé sur la base : liste des worktrees illisible"

    worktrees_main: list[Path] = []
    chemin_courant: Path | None = None
    for ligne in [*res_wt.stdout.splitlines(), ""]:
        if ligne.startswith("worktree "):
            chemin_courant = Path(ligne.removeprefix("worktree "))
        elif ligne == "":
            chemin_courant = None
        elif ligne == "branch refs/heads/main" and chemin_courant is not None:
            worktrees_main.append(chemin_courant)

    for chemin_main in worktrees_main:
        res_st = _git(chemin_main, ["status", "--porcelain"], timeout=15)
        if res_st.returncode != 0 or res_st.stdout.strip():
            return (
                False,
                f"main local laissé sur la base : worktree modifié ({chemin_main})",
            )

    if not worktrees_main:
        res_upd = _git(
            depot_path,
            ["update-ref", "refs/heads/main", merge_sha, base_remote_sha],
            timeout=15,
        )
        if res_upd.returncode == 0:
            return True, None
        return (
            False,
            f"main local non avancé (course sur refs/heads/main) : {res_upd.stderr.strip()}",
        )

    res_ff = _git(worktrees_main[0], ["merge", "--ff-only", merge_sha], timeout=30)
    if res_ff.returncode == 0:
        return True, None
    return (
        False,
        f"main local non avancé en avance rapide : {res_ff.stderr.strip()}",
    )


def _sauver_intention(
    dossier: Path,
    numero_passe: int,
    intention: dict[str, Any],
    *,
    commande_id: str,
    jeton_bail: str | None = None,
    etat_attendu: Etat | str | None = None,
    revision_attendue: int | None = None,
) -> None:
    intention["mis_a_jour_le"] = horodatage_iso()
    ecrire_resultat_sous_verrou(
        dossier,
        chemin_intention_integration(dossier, numero_passe),
        intention,
        commande_id=commande_id,
        jeton_bail=jeton_bail,
        etat_attendu=etat_attendu,
        revision_attendue=revision_attendue,
    )


def _verifier_arret(evenement_arret: threading.Event | None, commande_id: str, etape: str) -> None:
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu pendant l'intégration ({etape}) pour {commande_id}",
            details={"commande_id": commande_id, "etape": etape},
        )


def _charger_plan_commande(dossier: Path, numero_passe: int, config: Config, depot: DepotDeclare) -> dict[str, Any]:
    chemin_passe = dossier / "passes" / str(numero_passe) / "plan.json"
    chemin_plan = chemin_passe if chemin_passe.is_file() else dossier / "plan.json"
    if not chemin_plan.is_file():
        raise ErreurIntegration(
            f"plan.json introuvable pour le retest de la passe {numero_passe}",
            code="PLAN_ABSENT",
            details={"passe": numero_passe},
        )
    try:
        brut = json.loads(chemin_plan.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ErreurIntegration(
            f"Impossible de lire plan.json : {exc}",
            code="PLAN_ILLISIBLE",
        ) from exc
    return valider_plan(brut, config, depot_attendu=depot.nom)


def _finaliser_acceptation(
    *,
    config: Config,
    commande_id: str,
    cmd: dict[str, Any],
    depot: DepotDeclare,
    numero_passe: int,
    intention: dict[str, Any],
    revision_attendue: int,
    etat_source: Etat,
    action: str,
    cle_idempotence: str | None = None,
    jeton_bail: str | None = None,
    reconcilier_fn: Callable[[Config, str], int] | None = None,
) -> dict[str, Any]:
    dossier = dossier_de_commande(config.dossier_commandes, commande_id)
    merge_sha = str(intention["merge_sha"])
    base_remote_sha = intention.get("base_remote_sha")
    remote_head_sha = intention.get("remote_head_sha") or merge_sha
    signature_rec = intention["signature"]

    main_maj, alerte_main = _avancer_main_local_si_sur_base(
        depot.chemin,
        base_remote_sha=str(base_remote_sha) if base_remote_sha else None,
        merge_sha=str(remote_head_sha),
    )
    _nettoyer_ref_integration(depot.chemin, commande_id)

    intention["etape"] = "acceptee"
    intention["push_effectue"] = True
    intention["main_local_mis_a_jour"] = main_maj
    intention["alerte_main_local"] = alerte_main
    intention["derniere_erreur"] = None
    _sauver_intention(
        dossier,
        numero_passe,
        intention,
        commande_id=commande_id,
        jeton_bail=jeton_bail,
        etat_attendu=etat_source,
        revision_attendue=revision_attendue,
    )

    horo = horodatage_iso()
    cmd_apercu = dict(cmd)
    cmd_apercu["merge_sha"] = merge_sha
    cmd_apercu["passes_count"] = max(numero_passe, int(cmd.get("passes_count", 0)))
    mesures = calculer_mesures_commande(
        cmd_apercu,
        dossier,
        depot=depot,
        horodatage_courant=horo,
        etat_cible_imminent=Etat.ACCEPTEE.value,
    )

    retest_voisins = (
        (intention.get("retest") or {}).get("voisins")
        if isinstance(intention.get("retest"), dict)
        else None
    )
    extra_voisins = {"voisins": dict(retest_voisins)} if retest_voisins else {}

    cmd_acc, _deja = transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.ACCEPTEE,
        revision_attendue=revision_attendue,
        action=action,
        cle_idempotence=cle_idempotence,
        mises_a_jour={
            "merge_sha": merge_sha,
            "merge_sha_en_attente": None,
            "signature_acceptation": signature_rec,
            "main_local_mis_a_jour": main_maj,
            "alerte_main_local": alerte_main,
            "motif_attente": None,
            "etape_echec": None,
            "motif_echec": None,
            "etape_interrompue": None,
        },
        details_journal={
            "passe": numero_passe,
            "merge_sha": merge_sha,
            "base_remote_sha": base_remote_sha,
            "head_sha": intention["head_sha"],
            "main_local_mis_a_jour": main_maj,
            "alerte_main_local": alerte_main,
            "signature_principal": signature_rec.get("principal"),
            "signature_ts_utc": (signature_rec.get("objet") or {}).get("ts_utc"),
            **extra_voisins,
        },
        details_archives={
            "passe": numero_passe,
            "merge_sha": merge_sha,
            "base_remote_sha": base_remote_sha,
            "head_sha": intention["head_sha"],
            "main_local_mis_a_jour": main_maj,
            "alerte_main_local": alerte_main,
            "signature": signature_rec,
            **extra_voisins,
        },
        jeton_bail=jeton_bail,
        etat_attendu=etat_source,
        fichiers_resultat={dossier / "mesures.json": mesures},
    )
    if reconcilier_fn is not None:
        reconcilier_fn(config, commande_id)
    return cmd_acc


def executer_integration(
    *,
    config: Config,
    commande_id: str,
    revision_attendue: int,
    jeton_bail: str | None = None,
    evenement_arret: threading.Event | None = None,
    lanceur_enclume: Callable[..., Any] | None = None,
    verrou_depot_deja_tenu: bool = False,
    reconcilier_fn: Callable[[Config, str], int] | None = None,
) -> dict[str, Any]:
    """Exécute ou reprend l'intégration transactionnelle d'une commande en état `integration`.

    Journal d'intention (`passes/<n>/intention_integration.json`) :
    - saute fetch + fusion si `merge_sha` est déjà présent et valide ;
    - saute le retest si `retest` a déjà réussi pour ce `merge_sha` ;
    - vérifie `origin` avant de pousser pour ne jamais repousser un SHA déjà présent.
    """
    _verifier_arret(evenement_arret, commande_id, "demarrage")
    cmd_init = lire_commande(config.dossier_commandes, commande_id)
    nom_depot = str(cmd_init["depot"])
    ctx_verrou = (
        nullcontext()
        if verrou_depot_deja_tenu
        else verrou_depot(config.dossier_commandes, nom_depot)
    )

    with ctx_verrou:
        _verifier_arret(evenement_arret, commande_id, "apres_verrou_depot")
        cmd = lire_commande(config.dossier_commandes, commande_id)
        if int(cmd["revision"]) != revision_attendue or cmd["etat"] != Etat.INTEGRATION.value:
            return cmd

        depot = config.depots.get(nom_depot)
        if depot is None:
            return _passer_echec_integration(
                config,
                commande_id,
                revision_attendue,
                motif=f"Dépôt non déclaré : {nom_depot!r}",
                code="DEPOT_INCONNU",
                jeton_bail=jeton_bail,
                reconcilier_fn=reconcilier_fn,
            )

        dossier = dossier_de_commande(config.dossier_commandes, commande_id)
        numero_passe = numero_passe_courante(cmd)
        intention = charger_intention_integration(dossier, numero_passe)
        if intention is None:
            return _passer_echec_integration(
                config,
                commande_id,
                revision_attendue,
                motif=f"Journal d'intention d'intégration absent pour la passe {numero_passe}",
                code="INTENTION_ABSENTE",
                jeton_bail=jeton_bail,
                reconcilier_fn=reconcilier_fn,
            )

        # Le tuple autorisé vient toujours de la livraison, jamais du journal d'intention.
        try:
            base_sha_livree, head_sha = _verifier_decision_signee_depuis_livraison(
                dossier=dossier,
                numero_passe=numero_passe,
                commande_id=commande_id,
                depot=depot,
                signature=intention.get("signature") or {},
                config=config,
            )
            if (
                intention.get("base_sha_livree") != base_sha_livree
                or intention.get("head_sha") != head_sha
            ):
                raise ErreurSignature(
                    "Le journal d'intégration ne correspond pas au tuple signé de la livraison",
                    code="SIGNATURE_INVALIDE",
                )
        except (ErreurSignature, ErreurIntegration) as exc:
            return _passer_echec_integration(
                config,
                commande_id,
                revision_attendue,
                motif=exc.message,
                code=exc.code,
                jeton_bail=jeton_bail,
                reconcilier_fn=reconcilier_fn,
            )

        # Pruner au redémarrage, même si le dossier du worktree a déjà disparu.
        _nettoyer_worktree(depot.chemin, None)
        # Nettoyer un éventuel worktree résiduel d'un crash précédent.
        ancien_wt = intention.get("worktree_chemin")
        if isinstance(ancien_wt, str) and ancien_wt:
            _nettoyer_worktree(depot.chemin, Path(ancien_wt))
            intention["worktree_chemin"] = None
            _sauver_intention(
                dossier,
                numero_passe,
                intention,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                etat_attendu=Etat.INTEGRATION,
                revision_attendue=revision_attendue,
            )

        # --- Étape 1 : Fetch + Fusion dans un worktree temporaire (sautée si déjà faite) ---
        fusion_deja_faite = _commit_fusion_present_et_valide(
            depot.chemin,
            merge_sha=intention.get("merge_sha"),
            base_remote_sha=intention.get("base_remote_sha"),
            head_sha=head_sha,
        )
        if not fusion_deja_faite:
            intention["merge_sha"] = None
            intention["retest"] = None

            _verifier_arret(evenement_arret, commande_id, "fetch")
            res_fetch = _git(depot.chemin, ["fetch", "origin", "main"], timeout=60)
            if res_fetch.returncode != 0:
                motif_fetch = f"Échec de git fetch origin main : {(res_fetch.stderr or res_fetch.stdout).strip()}"
                intention["etape"] = "echec"
                intention["derniere_erreur"] = motif_fetch
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
                return _passer_echec_integration(
                    config,
                    commande_id,
                    revision_attendue,
                    motif=motif_fetch,
                    code="FETCH_ECHEC",
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )

            try:
                base_remote_sha = resoudre_ref(depot.chemin, "refs/remotes/origin/main")
            except ErreurBranche as exc:
                return _passer_echec_integration(
                    config,
                    commande_id,
                    revision_attendue,
                    motif=exc.message,
                    code=exc.code,
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )

            _verifier_arret(evenement_arret, commande_id, "worktree")
            wt_parent = Path(tempfile.mkdtemp(prefix="atelier-integration-"))
            wt_path = wt_parent / "worktree"
            try:
                # Un crash juste après l'ajout reste récupérable au prochain démarrage.
                intention["worktree_chemin"] = str(wt_path)
                intention["base_remote_sha"] = base_remote_sha
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
                res_wt = _git(
                    depot.chemin,
                    ["worktree", "add", "--detach", str(wt_path), base_remote_sha],
                    timeout=60,
                )
                if res_wt.returncode != 0:
                    raise ErreurIntegration(
                        f"Impossible de créer le worktree temporaire : {(res_wt.stderr or res_wt.stdout).strip()}",
                        code="WORKTREE_ECHEC",
                    )

                _verifier_arret(evenement_arret, commande_id, "merge")
                res_merge = _git(
                    wt_path,
                    ["merge", "--no-ff", "--no-commit", head_sha],
                    timeout=60,
                )
                if res_merge.returncode != 0:
                    res_conf = _git(wt_path, ["diff", "--name-only", "--diff-filter=U"], timeout=15)
                    fichiers_conflit = [
                        l.strip() for l in res_conf.stdout.splitlines() if l.strip()
                    ]
                    motif_conflit = (
                        f"Conflit de fusion entre origin/main ({base_remote_sha[:12]}) "
                        f"et atelier/{commande_id} ({head_sha[:12]})"
                    )
                    intention["etape"] = "conflit_fusion"
                    intention["derniere_erreur"] = motif_conflit
                    intention["worktree_chemin"] = None
                    _sauver_intention(
                        dossier,
                        numero_passe,
                        intention,
                        commande_id=commande_id,
                        jeton_bail=jeton_bail,
                        etat_attendu=Etat.INTEGRATION,
                        revision_attendue=revision_attendue,
                    )
                    # Le worktree sera nettoyé dans le bloc finally avant de rendre la main
                    cmd_conflit, _deja = transitionner(
                        config.dossier_commandes,
                        commande_id,
                        Etat.CONFLIT,
                        revision_attendue=revision_attendue,
                        action="conflit_fusion",
                        mises_a_jour={
                            "motif_attente": motif_conflit,
                            "etape_interrompue": None,
                        },
                        details_journal={
                            "passe": numero_passe,
                            "motif": motif_conflit,
                            "base_remote_sha": base_remote_sha,
                            "head_sha": head_sha,
                            "fichiers_conflit": fichiers_conflit,
                        },
                        details_archives={
                            "passe": numero_passe,
                            "motif": motif_conflit,
                            "fichiers_conflit": fichiers_conflit,
                        },
                        jeton_bail=jeton_bail,
                        etat_attendu=Etat.INTEGRATION,
                    )
                    if reconcilier_fn is not None:
                        reconcilier_fn(config, commande_id)
                    return cmd_conflit

                # Commit de fusion (titre + identifiant), sans exiger de signature GPG sur le commit
                res_merge_head = _git(wt_path, ["rev-parse", "-q", "--verify", "MERGE_HEAD"], timeout=15)
                if res_merge_head.returncode == 0:
                    message_commit = f"{cmd['titre']} ({commande_id})"
                    res_commit = _git(
                        wt_path,
                        ["commit", "--no-gpg-sign", "-m", message_commit],
                        timeout=60,
                    )
                    if res_commit.returncode != 0:
                        raise ErreurIntegration(
                            f"Échec du commit de fusion : {(res_commit.stderr or res_commit.stdout).strip()}",
                            code="COMMIT_FUSION_ECHEC",
                        )
                    merge_sha = resoudre_ref(wt_path, "HEAD")
                else:
                    # Déjà fusionné / ancêtre de origin/main
                    merge_sha = base_remote_sha

                # Épingler merge_sha dans une ref interne afin qu'il survive à tout nettoyage/reprise
                res_pin = _git(
                    depot.chemin,
                    ["update-ref", ref_integration_commande(commande_id), merge_sha],
                    timeout=15,
                )
                if res_pin.returncode != 0:
                    raise ErreurIntegration(
                        f"Impossible d'épingler le commit de fusion {merge_sha[:12]} : {res_pin.stderr.strip()}",
                        code="REF_INTEGRATION_ECHEC",
                    )

                intention["etape"] = "fusion_faite"
                intention["base_remote_sha"] = base_remote_sha
                intention["merge_sha"] = merge_sha
                intention["worktree_chemin"] = None
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
            except BailPerdu:
                raise
            except ErreurIntegration as exc:
                intention["etape"] = "echec"
                intention["worktree_chemin"] = None
                intention["derniere_erreur"] = exc.message
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
                return _passer_echec_integration(
                    config,
                    commande_id,
                    revision_attendue,
                    motif=exc.message,
                    code=exc.code,
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )
            finally:
                _nettoyer_worktree(depot.chemin, wt_path)
                shutil.rmtree(wt_parent, ignore_errors=True)

        merge_sha = str(intention["merge_sha"])
        base_remote_sha = str(intention["base_remote_sha"])

        # --- Étape 2 : Retest dans l'Enclume du commit exact (sauté si déjà réussi pour ce merge_sha) ---
        retest_existant = intention.get("retest")
        retest_deja_ok = (
            isinstance(retest_existant, dict)
            and retest_existant.get("merge_sha") == merge_sha
            and retest_existant.get("reussi") is True
        )
        if not retest_deja_ok:
            _verifier_arret(evenement_arret, commande_id, "retest")
            try:
                plan = _charger_plan_commande(dossier, numero_passe, config, depot)
                res_retest = executer_enclume(
                    commande_id=commande_id,
                    depot=depot,
                    plan=plan,
                    head_sha_attendu=merge_sha,
                    ref_cible=merge_sha,
                    titre_suffixe="retest",
                    lanceur_enclume=lanceur_enclume,
                    evenement_arret=evenement_arret,
                )
            except BailPerdu:
                raise
            except Exception as exc:  # noqa: BLE001
                _nettoyer_ref_integration(depot.chemin, commande_id)
                motif_err = getattr(exc, "message", str(exc))
                code_err = getattr(exc, "code", "RETEST_ERREUR")
                intention["etape"] = "retest_echoue"
                intention["derniere_erreur"] = motif_err
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
                return _passer_echec_integration(
                    config,
                    commande_id,
                    revision_attendue,
                    motif=motif_err,
                    code=code_err,
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )

            retest_record = dict(res_retest)
            retest_record["merge_sha"] = merge_sha
            intention["retest"] = retest_record
            if not res_retest.get("reussi"):
                _nettoyer_ref_integration(depot.chemin, commande_id)
                sortie = str(res_retest.get("sortie") or "").strip()
                err_infra = res_retest.get("erreur")
                resume = err_infra or f"Retest Enclume échoué (code {res_retest.get('code')})"
                motif_complet = f"{resume}\n{sortie}".strip() if sortie else str(resume)
                intention["etape"] = "retest_echoue"
                intention["derniere_erreur"] = motif_complet
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
                return _passer_echec_integration(
                    config,
                    commande_id,
                    revision_attendue,
                    motif=motif_complet,
                    code=(
                        "ENCLUME_INFRASTRUCTURE"
                        if res_retest.get("infrastructure_en_echec")
                        else "RETEST_ECHEC"
                    ),
                    details_extra={
                        "merge_sha": merge_sha,
                        "statut": res_retest.get("statut"),
                        "code_retour": res_retest.get("code"),
                        "sortie": sortie,
                        "erreur": err_infra,
                        **({"voisins": dict(res_retest["voisins"])} if res_retest.get("voisins") else {}),
                    },
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )

            intention["etape"] = "retest_reussi"
            intention["derniere_erreur"] = None
            _sauver_intention(
                dossier,
                numero_passe,
                intention,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                etat_attendu=Etat.INTEGRATION,
                revision_attendue=revision_attendue,
            )

        # --- Étape 3 : Vérifier le remote avant de pousser, puis push explicite <merge_sha>:refs/heads/main ---
        _verifier_arret(evenement_arret, commande_id, "verification_remote")
        ok_remote, remote_sha, err_remote = _ls_remote_main(depot.chemin, remote="origin")
        if not ok_remote:
            motif_net = f"Remote origin injoignable avant push : {err_remote}"
            return _passer_push_en_attente(
                config=config,
                commande_id=commande_id,
                dossier=dossier,
                numero_passe=numero_passe,
                intention=intention,
                revision_attendue=revision_attendue,
                motif=motif_net,
                jeton_bail=jeton_bail,
                reconcilier_fn=reconcilier_fn,
            )

        if remote_sha == merge_sha:
            # Push déjà présent sur origin (cas typique d'une reprise après coupure juste après push)
            intention["push_effectue"] = True
            intention["etape"] = "push_fait"
            intention["remote_head_sha"] = merge_sha
            _sauver_intention(
                dossier,
                numero_passe,
                intention,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                etat_attendu=Etat.INTEGRATION,
                revision_attendue=revision_attendue,
            )
        elif remote_sha is not None and remote_sha != base_remote_sha:
            ok_fetch, remote_fetch_sha, contient_merge, err_fetch = (
                _recuperer_tete_distante_et_verifier_ancetre(
                    depot.chemin,
                    merge_sha=merge_sha,
                )
            )
            if not ok_fetch:
                return _passer_push_en_attente(
                    config=config,
                    commande_id=commande_id,
                    dossier=dossier,
                    numero_passe=numero_passe,
                    intention=intention,
                    revision_attendue=revision_attendue,
                    motif=f"Impossible de récupérer main distant avant reprise : {err_fetch}",
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )
            if contient_merge:
                intention["push_effectue"] = True
                intention["etape"] = "push_fait"
                intention["remote_head_sha"] = remote_fetch_sha
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
            else:
                _nettoyer_ref_integration(depot.chemin, commande_id)
                motif_av = (
                    f"main distant a avancé pendant l'intégration "
                    f"(base {base_remote_sha[:12]}, distant {str(remote_fetch_sha)[:12]})"
                )
                return _passer_conflit_push(
                    config=config,
                    commande_id=commande_id,
                    dossier=dossier,
                    numero_passe=numero_passe,
                    intention=intention,
                    revision_attendue=revision_attendue,
                    etat_source=Etat.INTEGRATION,
                    motif=motif_av,
                    remote_sha=remote_fetch_sha,
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )
        else:
            _verifier_arret(evenement_arret, commande_id, "push")
            try:
                _verifier_tete_branche_avant_push(
                    depot.chemin,
                    commande_id=commande_id,
                    head_sha_attendu=head_sha,
                )
            except ErreurIntegration as exc:
                _nettoyer_ref_integration(depot.chemin, commande_id)
                return _passer_echec_integration(
                    config,
                    commande_id,
                    revision_attendue,
                    motif=exc.message,
                    code=exc.code,
                    jeton_bail=jeton_bail,
                    reconcilier_fn=reconcilier_fn,
                )
            res_push = _git(
                depot.chemin,
                ["push", "origin", f"{merge_sha}:refs/heads/main"],
                timeout=60,
            )
            if res_push.returncode == 0:
                intention["push_effectue"] = True
                intention["etape"] = "push_fait"
                intention["remote_head_sha"] = merge_sha
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )
            else:
                stderr_push = (res_push.stderr or res_push.stdout).strip()
                issue = _classifier_echec_push(
                    depot.chemin,
                    stderr_push,
                    merge_sha=merge_sha,
                    base_remote_sha=base_remote_sha,
                    remote="origin",
                )
                if issue == "conflit":
                    _nettoyer_ref_integration(depot.chemin, commande_id)
                    motif_rej = f"Push refusé car main distant a avancé : {stderr_push}"
                    return _passer_conflit_push(
                        config=config,
                        commande_id=commande_id,
                        dossier=dossier,
                        numero_passe=numero_passe,
                        intention=intention,
                        revision_attendue=revision_attendue,
                        etat_source=Etat.INTEGRATION,
                        motif=motif_rej,
                        remote_sha=None,
                        jeton_bail=jeton_bail,
                        reconcilier_fn=reconcilier_fn,
                    )
                if issue == "push_en_attente":
                    motif_net = f"Push échoué (panne réseau / remote) : {stderr_push}"
                    return _passer_push_en_attente(
                        config=config,
                        commande_id=commande_id,
                        dossier=dossier,
                        numero_passe=numero_passe,
                        intention=intention,
                        revision_attendue=revision_attendue,
                        motif=motif_net,
                        jeton_bail=jeton_bail,
                        reconcilier_fn=reconcilier_fn,
                    )
                # issue == "acceptee" : le remote a bien reçu merge_sha
                intention["push_effectue"] = True
                intention["etape"] = "push_fait"
                intention["remote_head_sha"] = merge_sha
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    jeton_bail=jeton_bail,
                    etat_attendu=Etat.INTEGRATION,
                    revision_attendue=revision_attendue,
                )

        # --- Étape 4 : Finalisation (`acceptee` + main local si sur base + mesures + Archives) ---
        return _finaliser_acceptation(
            config=config,
            commande_id=commande_id,
            cmd=cmd,
            depot=depot,
            numero_passe=numero_passe,
            intention=intention,
            revision_attendue=revision_attendue,
            etat_source=Etat.INTEGRATION,
            action="acceptation_terminee",
            jeton_bail=jeton_bail,
            reconcilier_fn=reconcilier_fn,
        )


def _passer_echec_integration(
    config: Config,
    commande_id: str,
    revision_attendue: int,
    *,
    motif: str,
    code: str,
    details_extra: dict[str, Any] | None = None,
    jeton_bail: str | None = None,
    etat_source: Etat = Etat.INTEGRATION,
    cle_idempotence: str | None = None,
    reconcilier_fn: Callable[[Config, str], int] | None = None,
) -> dict[str, Any]:
    details_j: dict[str, Any] = {"code": code, "motif": motif, "etape": Etat.INTEGRATION.value}
    if details_extra:
        details_j.update(details_extra)
    cmd_echec, _deja = transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.ECHEC,
        revision_attendue=revision_attendue,
        action="integration_echec",
        cle_idempotence=cle_idempotence,
        mises_a_jour={
            "etape_echec": Etat.INTEGRATION.value,
            "motif_echec": motif,
            "etape_interrompue": None,
        },
        details_journal=details_j,
        details_archives={"code": code, "motif": motif},
        jeton_bail=jeton_bail,
        etat_attendu=etat_source,
    )
    if reconcilier_fn is not None:
        reconcilier_fn(config, commande_id)
    return cmd_echec


def _passer_push_en_attente(
    *,
    config: Config,
    commande_id: str,
    dossier: Path,
    numero_passe: int,
    intention: dict[str, Any],
    revision_attendue: int,
    motif: str,
    jeton_bail: str | None = None,
    reconcilier_fn: Callable[[Config, str], int] | None = None,
) -> dict[str, Any]:
    merge_sha = str(intention["merge_sha"])
    intention["etape"] = "push_en_attente"
    intention["derniere_erreur"] = motif
    _sauver_intention(
        dossier,
        numero_passe,
        intention,
        commande_id=commande_id,
        jeton_bail=jeton_bail,
        etat_attendu=Etat.INTEGRATION,
        revision_attendue=revision_attendue,
    )
    cmd_att, _deja = transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.PUSH_EN_ATTENTE,
        revision_attendue=revision_attendue,
        action="push_en_attente",
        mises_a_jour={
            "merge_sha_en_attente": merge_sha,
            "motif_attente": motif,
            "etape_interrompue": None,
        },
        details_journal={
            "passe": numero_passe,
            "merge_sha": merge_sha,
            "motif": motif,
        },
        details_archives={"passe": numero_passe, "merge_sha": merge_sha, "motif": motif},
        jeton_bail=jeton_bail,
        etat_attendu=Etat.INTEGRATION,
    )
    if reconcilier_fn is not None:
        reconcilier_fn(config, commande_id)
    return cmd_att


def _passer_conflit_push(
    *,
    config: Config,
    commande_id: str,
    dossier: Path,
    numero_passe: int,
    intention: dict[str, Any],
    revision_attendue: int,
    etat_source: Etat,
    motif: str,
    remote_sha: str | None = None,
    cle_idempotence: str | None = None,
    jeton_bail: str | None = None,
    reconcilier_fn: Callable[[Config, str], int] | None = None,
) -> dict[str, Any]:
    intention["etape"] = "conflit_push"
    intention["derniere_erreur"] = motif
    _sauver_intention(
        dossier,
        numero_passe,
        intention,
        commande_id=commande_id,
        jeton_bail=jeton_bail,
        etat_attendu=etat_source,
        revision_attendue=revision_attendue,
    )
    details: dict[str, Any] = {
        "passe": numero_passe,
        "motif": motif,
        "base_remote_sha": intention.get("base_remote_sha"),
        "merge_sha": intention.get("merge_sha"),
    }
    if remote_sha is not None:
        details["remote_sha_actuel"] = remote_sha
    cmd_conf, _deja = transitionner(
        config.dossier_commandes,
        commande_id,
        Etat.CONFLIT,
        revision_attendue=revision_attendue,
        action="conflit_push",
        cle_idempotence=cle_idempotence,
        mises_a_jour={
            "merge_sha_en_attente": None,
            "motif_attente": motif,
            "etape_interrompue": None,
        },
        details_journal=details,
        details_archives=details,
        jeton_bail=jeton_bail,
        etat_attendu=etat_source,
    )
    if reconcilier_fn is not None:
        reconcilier_fn(config, commande_id)
    return cmd_conf


def reessayer_push(
    *,
    config: Config,
    commande_id: str,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    reconcilier_fn: Callable[[Config, str], int] | None = None,
) -> dict[str, Any]:
    """Repousse exactement le même `merge_sha` depuis l'état `push_en_attente` (verrou par dépôt)."""
    cmd_init = lire_commande(config.dossier_commandes, commande_id)
    nom_depot = str(cmd_init["depot"])

    with verrou_depot(config.dossier_commandes, nom_depot):
        cmd = lire_commande(config.dossier_commandes, commande_id)
        rev = revision if revision is not None else int(cmd["revision"])
        cle = cle_idempotence or cle_idempotence_action(commande_id, rev, "reessayer")

        if cle in cmd.get("cles_idempotence", {}):
            if reconcilier_fn is not None:
                reconcilier_fn(config, commande_id)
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

        if cmd["etat"] != Etat.PUSH_EN_ATTENTE.value:
            raise TransitionInterdite(
                f"Impossible de réessayer le push dans l'état {cmd['etat']!r} (attendu : push_en_attente)",
                details={"commande_id": commande_id, "etat": cmd["etat"]},
            )

        depot = config.depots.get(nom_depot)
        if depot is None:
            raise ConfigurationInvalide(
                f"Dépôt non déclaré : {nom_depot!r}",
                details={"depot": nom_depot},
            )

        dossier = dossier_de_commande(config.dossier_commandes, commande_id)
        numero_passe = numero_passe_courante(cmd)
        intention = charger_intention_integration(dossier, numero_passe)
        if intention is None or not intention.get("merge_sha"):
            raise ErreurIntegration(
                f"Commit de fusion en attente introuvable pour {commande_id}",
                code="MERGE_SHA_ABSENT",
                details={"commande_id": commande_id, "passe": numero_passe},
            )

        merge_sha = str(intention["merge_sha"])
        base_remote_sha = intention.get("base_remote_sha")
        try:
            base_sha_livree, head_sha = _verifier_decision_signee_depuis_livraison(
                dossier=dossier,
                numero_passe=numero_passe,
                commande_id=commande_id,
                depot=depot,
                signature=intention.get("signature") or {},
                config=config,
            )
            if (
                intention.get("base_sha_livree") != base_sha_livree
                or intention.get("head_sha") != head_sha
            ):
                raise ErreurSignature(
                    "Le journal d'intégration ne correspond pas au tuple signé de la livraison",
                    code="SIGNATURE_INVALIDE",
                )
        except (ErreurSignature, ErreurIntegration) as exc:
            _nettoyer_ref_integration(depot.chemin, commande_id)
            return _passer_echec_integration(
                config,
                commande_id,
                rev,
                motif=exc.message,
                code=exc.code,
                etat_source=Etat.PUSH_EN_ATTENTE,
                cle_idempotence=cle,
                reconcilier_fn=reconcilier_fn,
            )

        if not _commit_fusion_present_et_valide(
            depot.chemin,
            merge_sha=merge_sha,
            base_remote_sha=str(base_remote_sha) if base_remote_sha else None,
            head_sha=head_sha,
        ):
            raise ErreurIntegration(
                f"Le commit de fusion {merge_sha[:12]} est introuvable dans le dépôt local",
                code="MERGE_SHA_INTROUVABLE",
                details={"commande_id": commande_id, "merge_sha": merge_sha},
            )

        # Vérifier le remote avant de repousser
        ok_remote, remote_sha, err_remote = _ls_remote_main(depot.chemin, remote="origin")
        if not ok_remote:
            intention["derniere_erreur"] = f"Remote origin toujours injoignable : {err_remote}"
            _sauver_intention(
                dossier,
                numero_passe,
                intention,
                commande_id=commande_id,
                etat_attendu=Etat.PUSH_EN_ATTENTE,
                revision_attendue=rev,
            )
            raise ErreurIntegration(
                f"Push toujours impossible (remote injoignable) : {err_remote}",
                code="PUSH_ECHEC_RESEAU",
                details={"commande_id": commande_id, "merge_sha": merge_sha},
            )

        if remote_sha == merge_sha:
            intention["remote_head_sha"] = merge_sha
            return _finaliser_acceptation(
                config=config,
                commande_id=commande_id,
                cmd=cmd,
                depot=depot,
                numero_passe=numero_passe,
                intention=intention,
                revision_attendue=rev,
                etat_source=Etat.PUSH_EN_ATTENTE,
                action="reessayer",
                cle_idempotence=cle,
                reconcilier_fn=reconcilier_fn,
            )

        if remote_sha is not None and base_remote_sha is not None and remote_sha != base_remote_sha:
            ok_fetch, remote_fetch_sha, contient_merge, err_fetch = (
                _recuperer_tete_distante_et_verifier_ancetre(
                    depot.chemin,
                    merge_sha=merge_sha,
                )
            )
            if not ok_fetch:
                raise ErreurIntegration(
                    f"Impossible de récupérer main distant avant reprise : {err_fetch}",
                    code="PUSH_ECHEC_RESEAU",
                    details={"commande_id": commande_id, "merge_sha": merge_sha},
                )
            if contient_merge:
                intention["remote_head_sha"] = remote_fetch_sha
                intention["push_effectue"] = True
                intention["etape"] = "push_fait"
                _sauver_intention(
                    dossier,
                    numero_passe,
                    intention,
                    commande_id=commande_id,
                    etat_attendu=Etat.PUSH_EN_ATTENTE,
                    revision_attendue=rev,
                )
                return _finaliser_acceptation(
                    config=config,
                    commande_id=commande_id,
                    cmd=cmd,
                    depot=depot,
                    numero_passe=numero_passe,
                    intention=intention,
                    revision_attendue=rev,
                    etat_source=Etat.PUSH_EN_ATTENTE,
                    action="reessayer",
                    cle_idempotence=cle,
                    reconcilier_fn=reconcilier_fn,
                )
            _nettoyer_ref_integration(depot.chemin, commande_id)
            motif_av = (
                f"main distant a avancé avant la reprise du push "
                f"(base {str(base_remote_sha)[:12]}, distant {str(remote_fetch_sha)[:12]})"
            )
            return _passer_conflit_push(
                config=config,
                commande_id=commande_id,
                dossier=dossier,
                numero_passe=numero_passe,
                intention=intention,
                revision_attendue=rev,
                etat_source=Etat.PUSH_EN_ATTENTE,
                motif=motif_av,
                remote_sha=remote_fetch_sha,
                cle_idempotence=cle,
                reconcilier_fn=reconcilier_fn,
            )

        try:
            _verifier_tete_branche_avant_push(
                depot.chemin,
                commande_id=commande_id,
                head_sha_attendu=head_sha,
            )
        except ErreurIntegration as exc:
            _nettoyer_ref_integration(depot.chemin, commande_id)
            return _passer_echec_integration(
                config,
                commande_id,
                rev,
                motif=exc.message,
                code=exc.code,
                etat_source=Etat.PUSH_EN_ATTENTE,
                cle_idempotence=cle,
                reconcilier_fn=reconcilier_fn,
            )
        res_push = _git(
            depot.chemin,
            ["push", "origin", f"{merge_sha}:refs/heads/main"],
            timeout=60,
        )
        if res_push.returncode == 0:
            intention["remote_head_sha"] = merge_sha
            return _finaliser_acceptation(
                config=config,
                commande_id=commande_id,
                cmd=cmd,
                depot=depot,
                numero_passe=numero_passe,
                intention=intention,
                revision_attendue=rev,
                etat_source=Etat.PUSH_EN_ATTENTE,
                action="reessayer",
                cle_idempotence=cle,
                reconcilier_fn=reconcilier_fn,
            )

        stderr_push = (res_push.stderr or res_push.stdout).strip()
        issue = _classifier_echec_push(
            depot.chemin,
            stderr_push,
            merge_sha=merge_sha,
            base_remote_sha=str(base_remote_sha) if base_remote_sha else None,
            remote="origin",
        )
        if issue == "acceptee":
            intention["remote_head_sha"] = merge_sha
            return _finaliser_acceptation(
                config=config,
                commande_id=commande_id,
                cmd=cmd,
                depot=depot,
                numero_passe=numero_passe,
                intention=intention,
                revision_attendue=rev,
                etat_source=Etat.PUSH_EN_ATTENTE,
                action="reessayer",
                cle_idempotence=cle,
                reconcilier_fn=reconcilier_fn,
            )
        if issue == "conflit":
            _nettoyer_ref_integration(depot.chemin, commande_id)
            return _passer_conflit_push(
                config=config,
                commande_id=commande_id,
                dossier=dossier,
                numero_passe=numero_passe,
                intention=intention,
                revision_attendue=rev,
                etat_source=Etat.PUSH_EN_ATTENTE,
                motif=f"Push refusé car main distant a avancé : {stderr_push}",
                cle_idempotence=cle,
                reconcilier_fn=reconcilier_fn,
            )

        intention["derniere_erreur"] = f"Push échoué (réseau) : {stderr_push}"
        _sauver_intention(
            dossier,
            numero_passe,
            intention,
            commande_id=commande_id,
            etat_attendu=Etat.PUSH_EN_ATTENTE,
            revision_attendue=rev,
        )
        raise ErreurIntegration(
            f"Push toujours en échec (panne réseau) : {stderr_push}",
            code="PUSH_ECHEC_RESEAU",
            details={"commande_id": commande_id, "merge_sha": merge_sha},
        )
