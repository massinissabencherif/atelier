"""Orchestration de la fabrication : plan normal, délégations ia-delegue, relecture croisée et correction."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atelier.architecte import rediger_plan
from atelier.branches import (
    avancer_branche_commande,
    creer_branche_commande,
    fichiers_modifies_et_modes,
    nom_branche_commande,
    ref_branche_commande,
    resoudre_ref,
    tete_main,
    verifier_descendance,
    verifier_fichiers_autorises,
)
from atelier.config import Config, DepotDeclare
from atelier.erreurs import BailPerdu, ErreurBranche, ErreurDelegation, RevisionPerimee
from atelier.etats import Etat
from atelier.plan import valider_plan
from atelier.quotas import AUTRE_AGENT, choisir_agent_selon_quotas
from atelier.stockage import (
    _lire_commande_sans_verrou,
    _verifier_bail_verrouille,
    ecrire_json_atomique,
    ecrire_resultat_sous_verrou,
    verrou_commande,
)

SCHEMA_PASSE_VERSION = 1
SCHEMA_INTENTION_AVANCE_VERSION = 1

_LIGNE_RAPPORT = re.compile(r"^(?:Succès|Échec)\s*—\s*rapport\s*:\s*(.+?)\s*$")
_LIGNE_VERDICT = re.compile(r"^VERDICT: bloquants=(\d+)$")
_ANNEXES_IA_DELEGUE = {
    "## Fichiers modifiés",
    "## Erreurs de l'agent",
    "## Espace conservé",
}
_CHAMPS_RESULTAT_DELEGATION = {
    "ok",
    "raison",
    "agent",
    "mode",
    "chantier",
    "titre",
    "branche",
    "duree_s",
    "jetons",
    "rapport",
}


@dataclass(frozen=True)
class ResultatFabrication:
    """Issue d'une exécution (ou reprise) de l'étape `en_fabrication`."""

    statut: str  # "pret_verification" | "en_attente" | "echec" | "annulee"
    numero_passe: int
    branche: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    motif: str | None = None
    code_erreur: str | None = None
    etat_passe: dict[str, Any] | None = None


def nom_chantier_delegation(commande_id: str) -> str:
    """Construit `--chantier atelier-<id>` conforme au motif `^[a-z0-9][a-z0-9-]{0,62}$`."""
    brut = f"atelier-{commande_id}".lower()
    nettoye = re.sub(r"[^a-z0-9-]+", "-", brut)
    nettoye = re.sub(r"-{2,}", "-", nettoye).strip("-")
    if not nettoye:
        nettoye = "atelier"
    return nettoye[:63].rstrip("-") or "atelier"


def extraire_chemin_rapport(sortie_stdout: str) -> Path | None:
    """Retrouve le chemin du rapport depuis la sortie stdout d'`ia-delegue`."""
    for ligne in reversed(sortie_stdout.splitlines()):
        correspondance = _LIGNE_RAPPORT.match(ligne.strip())
        if correspondance:
            return Path(correspondance.group(1).strip())
    return None


def lire_resultat_delegation(
    chemin_rapport: Path,
    *,
    agent_attendu: str,
    mode_attendu: str,
    chantier_attendu: str,
    titre_attendu: str,
) -> dict[str, Any]:
    """Lit `resultat.json`, valide tout son contrat et sa concordance avec l'appel."""
    chemin_res = Path(chemin_rapport).parent / "resultat.json"
    if not chemin_res.is_file():
        raise ErreurDelegation(
            f"Fichier resultat.json introuvable à côté du rapport : {chemin_res}",
            code="RESULTAT_DELEGATION_ABSENT",
            details={"rapport": str(chemin_rapport), "resultat_json": str(chemin_res)},
        )
    try:
        donnees = json.loads(chemin_res.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ErreurDelegation(
            f"Impossible de lire resultat.json ({chemin_res}) : {exc}",
            code="RESULTAT_DELEGATION_INVALIDE",
            details={"resultat_json": str(chemin_res)},
        ) from exc

    def _invalide(message: str, *, champ: str | None = None) -> None:
        raise ErreurDelegation(
            f"resultat.json invalide : {message} ({chemin_res})",
            code="RESULTAT_DELEGATION_INVALIDE",
            details={"resultat_json": str(chemin_res), "champ": champ},
        )

    if not isinstance(donnees, dict):
        _invalide("la racine doit être un objet JSON")
    champs = set(donnees)
    if champs != _CHAMPS_RESULTAT_DELEGATION:
        manquants = sorted(_CHAMPS_RESULTAT_DELEGATION - champs)
        inconnus = sorted(champs - _CHAMPS_RESULTAT_DELEGATION)
        _invalide(f"champs manquants={manquants}, champs inconnus={inconnus}")

    if not isinstance(donnees["ok"], bool):
        _invalide("le champ 'ok' doit être booléen", champ="ok")
    if donnees["raison"] is not None and not isinstance(donnees["raison"], str):
        _invalide("le champ 'raison' doit être une chaîne ou null", champ="raison")
    for champ in ("agent", "mode", "chantier", "titre", "rapport"):
        if not isinstance(donnees[champ], str) or not donnees[champ]:
            _invalide(f"le champ {champ!r} doit être une chaîne non vide", champ=champ)
    if donnees["branche"] is not None and (
        not isinstance(donnees["branche"], str) or not donnees["branche"]
    ):
        _invalide("le champ 'branche' doit être une chaîne non vide ou null", champ="branche")
    for champ in ("duree_s", "jetons"):
        valeur = donnees[champ]
        if not isinstance(valeur, int) or isinstance(valeur, bool) or valeur < 0:
            _invalide(f"le champ {champ!r} doit être un entier positif ou nul", champ=champ)

    attendus = {
        "agent": agent_attendu,
        "mode": mode_attendu,
        "chantier": chantier_attendu,
        "titre": titre_attendu,
    }
    for champ, attendu in attendus.items():
        if donnees[champ] != attendu:
            _invalide(
                f"le champ {champ!r} ne concorde pas avec l'appel "
                f"(attendu {attendu!r}, reçu {donnees[champ]!r})",
                champ=champ,
            )
    if donnees["rapport"] != Path(chemin_rapport).name:
        _invalide("le champ 'rapport' ne désigne pas le rapport lu", champ="rapport")

    if donnees["ok"]:
        if donnees["raison"] is not None:
            _invalide("un succès doit avoir raison=null", champ="raison")
        if mode_attendu == "developpement":
            branche = donnees["branche"]
            if branche is None:
                _invalide("aucune branche livrée pour un succès en développement", champ="branche")
            prefixe_attendu = f"ia/{agent_attendu}/"
            if not branche.startswith(prefixe_attendu):
                _invalide(
                    f"branche inattendue pour {agent_attendu!r} (préfixe requis {prefixe_attendu!r})",
                    champ="branche",
                )
        elif donnees["branche"] is not None:
            _invalide("une relecture ne doit pas livrer de branche", champ="branche")
    else:
        if not donnees["raison"]:
            _invalide("un échec doit fournir une raison non vide", champ="raison")
        if donnees["branche"] is not None:
            _invalide("un échec ne doit pas livrer de branche", champ="branche")
    return donnees


def analyser_verdict_relecture(texte_rapport: str) -> tuple[int | str, str | None]:
    """Analyse la dernière ligne non vide du compte rendu de relecture.

    Exige exactement `VERDICT: bloquants=<N>`. En cas d'absence, renvoie `("inconnu", None)`.
    """
    lignes = texte_rapport.splitlines()
    # Isoler la section `## Compte rendu` si le rapport suit le format standard d'ia-delegue
    debut_cr: int | None = None
    for idx, ligne in enumerate(lignes):
        if ligne.strip() == "## Compte rendu":
            debut_cr = idx + 1
            break
    section = lignes[debut_cr:] if debut_cr is not None else lignes
    # Les sous-titres appartiennent au compte rendu. Seules les annexes standard ajoutées
    # par ia-delegue en sont exclues.
    for idx, ligne in enumerate(section):
        if ligne in _ANNEXES_IA_DELEGUE:
            section = section[:idx]
            break

    derniere = ""
    for ligne in reversed(section):
        if ligne.strip():
            derniere = ligne
            break

    if not derniere:
        return "inconnu", None

    correspondance = _LIGNE_VERDICT.fullmatch(derniere)
    if not correspondance:
        return "inconnu", None
    return int(correspondance.group(1)), derniere


def construire_consigne_tache(
    tache: dict[str, Any],
    *,
    commande: dict[str, Any],
    passe: int,
    index_tache: int,
    total_taches: int,
) -> str:
    fichiers_md = "\n".join(f"- `{f}`" for f in tache["fichiers_autorises"])
    return (
        f"# Commande {commande['id']} — {commande['titre']} (passe {passe}, tâche {index_tache}/{total_taches})\n\n"
        f"## Tâche : {tache['titre']}\n\n"
        f"{tache['consigne']}\n\n"
        f"## Fichiers autorisés\n\n"
        f"Ne modifier que les fichiers correspondant à ces motifs :\n"
        f"{fichiers_md}\n"
    )


def construire_consigne_relecture(
    *,
    commande: dict[str, Any],
    passe: int,
    branche: str,
    base_sha: str,
    head_sha: str,
    taches_executees: list[dict[str, Any]],
    spec_markdown: str | None,
) -> str:
    resume_taches = "\n".join(
        f"- Tâche {t['index']} ({t['agent_effectif']}) : {t['titre']} — fichiers : {', '.join(t.get('fichiers_modifies', [])) or '(aucun)'}"
        for t in taches_executees
    )
    sections = [
        f"# Relecture croisée — Commande {commande['id']} ({commande['titre']}, passe {passe})",
        "",
        f"- Branche relue : `{branche}`",
        f"- Base : `{base_sha}`",
        f"- Tête : `{head_sha}`",
        "",
        "## Tâches réalisées",
        "",
        resume_taches or "- (aucune tâche)",
        "",
    ]
    if spec_markdown:
        sections += [
            "## Spécification validée",
            "",
            "<donnees_spec>",
            spec_markdown.strip(),
            "</donnees_spec>",
            "",
        ]
    sections += [
        "## Consignes de relecture",
        "",
        "Relis l'ensemble des changements sur la branche par rapport à la base ci-dessus : "
        "correction fonctionnelle, sécurité, gestion d'erreurs, couverture de tests et respect du périmètre.",
        "Classe les constats en bloquants, importants et mineurs.",
        "",
        "OBLIGATOIRE : la toute dernière ligne de ton compte rendu doit être exactement :",
        "VERDICT: bloquants=<N>",
        "où <N> est un entier (0 s'il n'y a aucun bloquant).",
    ]
    return "\n".join(sections) + "\n"


def construire_consigne_correction(
    *,
    commande: dict[str, Any],
    passe: int,
    rapport_relecture: str,
    fichiers_autorises: list[str],
    nb_bloquants: int,
) -> str:
    fichiers_md = "\n".join(f"- `{f}`" for f in fichiers_autorises)
    return (
        f"# Passe de correction unique — Commande {commande['id']} ({commande['titre']}, passe {passe})\n\n"
        f"La relecture croisée a signalé {nb_bloquants} point(s) bloquant(s). "
        "Corrige tous les bloquants ci-dessous en respectant strictement les fichiers autorisés.\n\n"
        f"## Rapport de relecture\n\n"
        f"<donnees_rapport_relecture>\n"
        f"{rapport_relecture.strip()}\n"
        f"</donnees_rapport_relecture>\n\n"
        f"## Fichiers autorisés\n\n"
        f"{fichiers_md}\n"
    )


def _tuer_groupe(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


_BRANCHE_COMMANDE_DEFAUT = object()


def _lancer_ia_delegue(
    *,
    config: Config,
    depot: DepotDeclare | None = None,
    commande_id: str,
    agent: str,
    titre: str,
    chemin_consigne: Path,
    delai_min: int,
    lecture: bool = False,
    chemin_repo: Path | None = None,
    depuis: str | None | object = _BRANCHE_COMMANDE_DEFAUT,
    evenement_arret: threading.Event | None = None,
) -> tuple[int, str, str]:
    """Exécute `ia-delegue` en sous-processus en surveillant `evenement_arret` (perte de bail)."""
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Délégation annulée avant lancement : bail perdu pour {commande_id}",
            details={"commande_id": commande_id},
        )

    if chemin_repo is not None:
        repo_cible = Path(chemin_repo)
    elif depot is not None:
        repo_cible = depot.chemin
    else:
        raise ErreurDelegation(
            "Aucun dépôt ou chemin cible fourni pour lancer ia-delegue",
            code="DEPOT_DELEGATION_ABSENT",
            details={"commande_id": commande_id},
        )

    depuis_eff = (
        nom_branche_commande(commande_id) if depuis is _BRANCHE_COMMANDE_DEFAUT else depuis
    )

    cmd = [
        config.binaire_ia_delegue,
        agent,
        "--chantier",
        nom_chantier_delegation(commande_id),
        "--titre",
        titre,
        "--consigne",
        str(chemin_consigne),
        "--repo",
        str(repo_cible),
    ]
    if depuis_eff is not None:
        cmd.extend(["--depuis", str(depuis_eff)])
    cmd.extend(["--delai", f"{delai_min}m"])
    if lecture:
        cmd.append("--lecture")

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(chemin_consigne.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise ErreurDelegation(
            f"Impossible de lancer le binaire ia-delegue ({config.binaire_ia_delegue}) : {exc}",
            code="IA_DELEGUE_INTROUVABLE",
            details={"binaire": config.binaire_ia_delegue},
        ) from exc

    delai_s = delai_min * 60 + 60
    tampon_out: list[str] = []
    tampon_err: list[str] = []

    def _lire_flux(flux: Any, cible: list[str]) -> None:
        if flux is None:
            return
        try:
            cible.append(flux.read())
        except OSError:
            pass
        finally:
            try:
                flux.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_lire_flux, args=(proc.stdout, tampon_out), daemon=True)
    t_err = threading.Thread(target=_lire_flux, args=(proc.stderr, tampon_err), daemon=True)
    t_out.start()
    t_err.start()

    echeance = time.monotonic() + delai_s
    try:
        while proc.poll() is None:
            if evenement_arret is not None and evenement_arret.is_set():
                _tuer_groupe(proc.pid)
                proc.wait()
                raise BailPerdu(
                    f"Délégation interrompue : bail perdu pour {commande_id}",
                    details={"commande_id": commande_id},
                )
            reste = echeance - time.monotonic()
            if reste <= 0:
                _tuer_groupe(proc.pid)
                proc.wait()
                raise ErreurDelegation(
                    f"Délégation dépassée ({delai_min} min) pour {titre!r}",
                    code="DELEGATION_DELAI",
                    details={"titre": titre, "delai_min": delai_min},
                )
            if evenement_arret is not None:
                evenement_arret.wait(min(0.05, reste))
            else:
                time.sleep(min(0.05, reste))
    except BaseException:
        if proc.poll() is None:
            _tuer_groupe(proc.pid)
            proc.wait()
        raise
    finally:
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Délégation interrompue juste au retour : bail perdu pour {commande_id}",
            details={"commande_id": commande_id},
        )

    return proc.returncode, "".join(tampon_out), "".join(tampon_err)


def _est_annulation_demandee(dossier_commande: Path, commande_id: str) -> bool:
    with verrou_commande(dossier_commande):
        cmd = _lire_commande_sans_verrou(dossier_commande, commande_id)
        return cmd.get("etat") == Etat.ANNULATION_DEMANDEE.value


def _ecrire_garde(
    dossier_commande: Path,
    chemin_cible: Path,
    contenu: str | dict[str, Any],
    *,
    commande_id: str,
    jeton_bail: str | None,
    revision_attendue: int,
    evenement_arret: threading.Event | None,
) -> None:
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu avant écriture de {chemin_cible.name} pour {commande_id}",
            details={"commande_id": commande_id, "fichier": str(chemin_cible)},
        )
    ecrire_resultat_sous_verrou(
        dossier_commande,
        chemin_cible,
        contenu,
        commande_id=commande_id,
        jeton_bail=jeton_bail,
        etat_attendu=Etat.EN_FABRICATION,
        revision_attendue=revision_attendue,
    )


def _avancer_et_sauvegarder_sous_verrou(
    *,
    dossier_commande: Path,
    depot: DepotDeclare,
    commande_id: str,
    ancien_sha_attendu: str,
    nouvelle_ref: str | None,
    fichiers_autorises: list[str],
    chemin_etat_passe: Path,
    mutateur_etat: Callable[[tuple[str, ...], str], dict[str, Any]],
    jeton_bail: str | None,
    revision_attendue: int,
    evenement_arret: threading.Event | None,
) -> tuple[str, tuple[str, ...], dict[str, Any]]:
    """Journalise l'avance, effectue le CAS puis persiste son point de reprise."""
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu avant avance de branche pour {commande_id}",
            details={"commande_id": commande_id},
        )
    with verrou_commande(dossier_commande):
        if jeton_bail is not None:
            _verifier_bail_verrouille(dossier_commande, commande_id, jeton_bail)
        cmd = _lire_commande_sans_verrou(dossier_commande, commande_id)
        if int(cmd["revision"]) != revision_attendue:
            raise RevisionPerimee(
                f"Révision périmée pour {commande_id} : attendue {revision_attendue}, actuelle {cmd['revision']}",
                details={"commande_id": commande_id},
            )
        if cmd["etat"] != Etat.EN_FABRICATION.value:
            raise BailPerdu(
                f"État modifié pendant la fabrication de {commande_id} ({cmd['etat']!r})",
                details={"commande_id": commande_id, "etat_actuel": cmd["etat"]},
            )
        # Préparer et valider une première fois pour connaître exactement la nouvelle tête et
        # l'état à journaliser avant le CAS. L'appel d'avance répète les validations et reçoit
        # le SHA épinglé, jamais une ref d'agent susceptible de bouger entre-temps.
        if nouvelle_ref is None:
            nouveau_sha_prepare = ancien_sha_attendu
            fichiers_prepares: tuple[str, ...] = ()
        else:
            nouveau_sha_prepare = resoudre_ref(depot.chemin, nouvelle_ref)
            verifier_descendance(depot.chemin, ancien_sha_attendu, nouveau_sha_prepare)
            modifies, liens = fichiers_modifies_et_modes(
                depot.chemin, ancien_sha_attendu, nouveau_sha_prepare
            )
            verifier_fichiers_autorises(
                modifies,
                fichiers_autorises,
                liens_symboliques=liens,
            )
            fichiers_prepares = tuple(modifies)

        etat_maj_prepare = mutateur_etat(fichiers_prepares, nouveau_sha_prepare)
        chemin_intention = chemin_etat_passe.with_name("intention_avance.json")
        ecrire_json_atomique(
            chemin_intention,
            {
                "schema_version": SCHEMA_INTENTION_AVANCE_VERSION,
                "commande_id": commande_id,
                "branche": nom_branche_commande(commande_id),
                "ancien_sha_attendu": ancien_sha_attendu,
                "nouveau_sha_attendu": nouveau_sha_prepare,
                "etat_passe_apres": etat_maj_prepare,
            },
        )

        avance = avancer_branche_commande(
            depot.chemin,
            commande_id,
            ancien_sha_attendu=ancien_sha_attendu,
            nouvelle_ref=nouveau_sha_prepare if nouvelle_ref is not None else None,
            fichiers_autorises=fichiers_autorises,
        )
        ecrire_json_atomique(chemin_etat_passe, etat_maj_prepare)
        _supprimer_intention_avance(chemin_intention)
        return avance.nouveau_sha, avance.fichiers_modifies, etat_maj_prepare


def _supprimer_intention_avance(chemin: Path) -> None:
    """Supprime durablement une intention achevée."""
    chemin.unlink(missing_ok=True)
    try:
        fd = os.open(chemin.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _recuperer_intention_avance_sous_verrou(
    *,
    dossier_commande: Path,
    depot: DepotDeclare,
    commande_id: str,
    chemin_etat_passe: Path,
    etat_passe: dict[str, Any],
    jeton_bail: str | None,
    revision_attendue: int,
) -> dict[str, Any]:
    """Achève le checkpoint si le CAS journalisé a précédé un crash du processus."""
    chemin_intention = chemin_etat_passe.with_name("intention_avance.json")
    if not chemin_intention.is_file():
        return etat_passe

    with verrou_commande(dossier_commande):
        if jeton_bail is not None:
            _verifier_bail_verrouille(dossier_commande, commande_id, jeton_bail)
        cmd = _lire_commande_sans_verrou(dossier_commande, commande_id)
        if int(cmd["revision"]) != revision_attendue:
            raise RevisionPerimee(
                f"Révision périmée pour {commande_id} : attendue {revision_attendue}, actuelle {cmd['revision']}",
                details={"commande_id": commande_id},
            )
        if cmd["etat"] != Etat.EN_FABRICATION.value:
            raise BailPerdu(
                f"État modifié pendant la reprise de {commande_id} ({cmd['etat']!r})",
                details={"commande_id": commande_id, "etat_actuel": cmd["etat"]},
            )
        try:
            intention = json.loads(chemin_intention.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ErreurBranche(
                f"Journal d'intention illisible pour {commande_id} : {exc}",
                code="BRANCHE_COURSE",
                details={"intention": str(chemin_intention)},
            ) from exc

        ancien = intention.get("ancien_sha_attendu") if isinstance(intention, dict) else None
        nouveau = intention.get("nouveau_sha_attendu") if isinstance(intention, dict) else None
        etat_apres = intention.get("etat_passe_apres") if isinstance(intention, dict) else None
        checkpoint_avant = etat_passe.get("head_sha") == ancien
        checkpoint_apres = etat_passe == etat_apres
        valide = (
            isinstance(intention, dict)
            and intention.get("schema_version") == SCHEMA_INTENTION_AVANCE_VERSION
            and intention.get("commande_id") == commande_id
            and intention.get("branche") == nom_branche_commande(commande_id)
            and isinstance(ancien, str)
            and isinstance(nouveau, str)
            and isinstance(etat_apres, dict)
            and etat_apres.get("branche") == etat_passe.get("branche")
            and etat_apres.get("head_sha") == nouveau
            and (checkpoint_avant or checkpoint_apres)
        )
        if not valide:
            raise ErreurBranche(
                f"Journal d'intention incohérent pour {commande_id}",
                code="BRANCHE_COURSE",
                details={"intention": str(chemin_intention)},
            )

        sha_actuel = resoudre_ref(depot.chemin, ref_branche_commande(commande_id))
        if checkpoint_apres:
            if sha_actuel != nouveau:
                raise ErreurBranche(
                    f"Course détectée sur {nom_branche_commande(commande_id)} après checkpoint : "
                    f"attendu {nouveau[:12]}, actuel {sha_actuel[:12]}",
                    code="BRANCHE_COURSE",
                    details={
                        "branche": nom_branche_commande(commande_id),
                        "nouveau_sha_attendu": nouveau,
                        "sha_actuel": sha_actuel,
                    },
                )
            _supprimer_intention_avance(chemin_intention)
            return etat_passe
        if sha_actuel == nouveau:
            ecrire_json_atomique(chemin_etat_passe, etat_apres)
            _supprimer_intention_avance(chemin_intention)
            return etat_apres
        if sha_actuel == ancien:
            # L'intention a été durablement écrite mais le CAS n'a pas eu lieu : la tâche sera rejouée.
            _supprimer_intention_avance(chemin_intention)
            return etat_passe
        raise ErreurBranche(
            f"Course détectée sur {nom_branche_commande(commande_id)} pendant la reprise : "
            f"attendu {ancien[:12]} ou {nouveau[:12]}, actuel {sha_actuel[:12]}",
            code="BRANCHE_COURSE",
            details={
                "branche": nom_branche_commande(commande_id),
                "ancien_sha_attendu": ancien,
                "nouveau_sha_attendu": nouveau,
                "sha_actuel": sha_actuel,
            },
        )


def _creer_branche_sous_verrou(
    *,
    dossier_commande: Path,
    depot: DepotDeclare,
    commande_id: str,
    base_sha: str | None,
    jeton_bail: str | None,
    revision_attendue: int,
    evenement_arret: threading.Event | None,
) -> tuple[str, str]:
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu avant création de branche pour {commande_id}",
            details={"commande_id": commande_id},
        )
    with verrou_commande(dossier_commande):
        if jeton_bail is not None:
            _verifier_bail_verrouille(dossier_commande, commande_id, jeton_bail)
        cmd = _lire_commande_sans_verrou(dossier_commande, commande_id)
        if int(cmd["revision"]) != revision_attendue:
            raise RevisionPerimee(
                f"Révision périmée pour {commande_id} : attendue {revision_attendue}, actuelle {cmd['revision']}",
                details={"commande_id": commande_id},
            )
        if cmd["etat"] != Etat.EN_FABRICATION.value:
            raise BailPerdu(
                f"État modifié avant création de branche pour {commande_id} ({cmd['etat']!r})",
                details={"commande_id": commande_id, "etat_actuel": cmd["etat"]},
            )
        return creer_branche_commande(depot.chemin, commande_id, base_sha=base_sha)


def _ajouter_jetons(etat_passe: dict[str, Any], agent: str, jetons: Any) -> int:
    val = int(jetons) if isinstance(jetons, int) and not isinstance(jetons, bool) and jetons >= 0 else 0
    par_agent = dict(etat_passe.get("jetons_par_agent", {}))
    par_agent[agent] = int(par_agent.get(agent, 0)) + val
    etat_passe["jetons_par_agent"] = par_agent
    return val


def _union_fichiers_autorises(plan: dict[str, Any]) -> list[str]:
    vus: set[str] = set()
    resultat: list[str] = []
    for tache in plan["taches"]:
        for motif in tache["fichiers_autorises"]:
            if motif not in vus:
                vus.add(motif)
                resultat.append(motif)
    return resultat


def _determiner_agent_relecture(etat_passe: dict[str, Any]) -> str:
    taches = etat_passe.get("taches", [])
    for tache in reversed(taches):
        agent_eff = tache.get("agent_effectif")
        if agent_eff in AUTRE_AGENT:
            return AUTRE_AGENT[agent_eff]
    return "codex"


def _executer_une_delegation(
    *,
    config: Config,
    depot: DepotDeclare,
    commande_id: str,
    agent: str,
    titre: str,
    chemin_consigne: Path,
    delai_min: int,
    lecture: bool,
    evenement_arret: threading.Event | None,
    depuis: str | None | object = _BRANCHE_COMMANDE_DEFAUT,
) -> tuple[dict[str, Any], Path, float]:
    debut = time.monotonic()
    code_retour, stdout, stderr = _lancer_ia_delegue(
        config=config,
        depot=depot,
        commande_id=commande_id,
        agent=agent,
        titre=titre,
        chemin_consigne=chemin_consigne,
        delai_min=delai_min,
        lecture=lecture,
        depuis=depuis,
        evenement_arret=evenement_arret,
    )
    duree_wall = round(time.monotonic() - debut, 3)

    chemin_rapport = extraire_chemin_rapport(stdout)
    if chemin_rapport is None:
        extrait = (stderr or stdout).strip()[:500]
        raise ErreurDelegation(
            f"Sortie d'ia-delegue sans ligne de rapport (code {code_retour}) : {extrait}",
            code="RAPPORT_INTROUVABLE",
            details={"code_retour": code_retour, "extrait": extrait},
        )
    resultat = lire_resultat_delegation(
        chemin_rapport,
        agent_attendu=agent,
        mode_attendu="relecture" if lecture else "developpement",
        chantier_attendu=nom_chantier_delegation(commande_id),
        titre_attendu=titre,
    )
    if code_retour != 0 and resultat.get("ok") is True:
        resultat = dict(resultat, ok=False, raison=resultat.get("raison") or f"code de retour {code_retour}")
    return resultat, chemin_rapport, duree_wall


def charger_etat_passe(dossier_commande: Path, numero_passe: int) -> dict[str, Any] | None:
    chemin = Path(dossier_commande) / "passes" / str(numero_passe) / "etat_passe.json"
    if not chemin.is_file():
        return None
    donnees = json.loads(chemin.read_text(encoding="utf-8"))
    return donnees if isinstance(donnees, dict) else None


def numero_passe_courante(commande: dict[str, Any]) -> int:
    renvoi = commande.get("renvoi_en_attente")
    if isinstance(renvoi, dict) and isinstance(renvoi.get("passe_cible"), int):
        return int(renvoi["passe_cible"])
    passes = int(commande.get("passes_count", 0))
    return passes if passes >= 1 else 1


def executer_fabrication(
    *,
    config: Config,
    commande_id: str,
    commande: dict[str, Any],
    depot: DepotDeclare,
    revision_attendue: int,
    jeton_bail: str | None = None,
    evenement_arret: threading.Event | None = None,
    lecteur_quotas: Callable[[], dict[str, Any]] | None = None,
) -> ResultatFabrication:
    """Exécute (ou reprend) toute l'étape `en_fabrication` jusqu'à `verification`, `en_attente` ou `echec`."""
    dossier = Path(config.dossier_commandes) / commande_id
    num_passe = numero_passe_courante(commande)
    dossier_passe = dossier / "passes" / str(num_passe)
    chemin_etat_passe = dossier_passe / "etat_passe.json"
    chemin_plan_passe = dossier_passe / "plan.json"
    chemin_plan_racine = dossier / "plan.json"

    renvoi = commande.get("renvoi_en_attente")
    est_renvoi = isinstance(renvoi, dict) and int(renvoi.get("passe_cible", 0)) == num_passe
    remarque_renvoi = str(renvoi["remarque"]) if est_renvoi and renvoi.get("remarque") else None

    demande = (dossier / "demande.md").read_text(encoding="utf-8")
    spec_path = dossier / "spec.md"
    spec_markdown = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else None

    duree_plan_s = 0.0

    # 1. Plan : voie normale (après spec validée), renvoi (tâche de correction) ou plan existant (voie rapide/reprise)
    if chemin_plan_passe.is_file():
        plan = valider_plan(
            json.loads(chemin_plan_passe.read_text(encoding="utf-8")),
            config,
            depot_attendu=depot.nom,
        )
    elif est_renvoi or not chemin_plan_racine.is_file():
        if not est_renvoi and spec_markdown is None:
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                motif="Impossible de rédiger le plan normal : spec.md absent",
                code_erreur="SPEC_ABSENTE",
            )
        debut_plan = time.monotonic()
        plan = rediger_plan(
            dossier_commande=dossier,
            depot=depot,
            demande=demande,
            spec_markdown=spec_markdown,
            config=config,
            voie_rapide=False,
            remarque_renvoi=remarque_renvoi,
            ecrire_fichier=False,
            evenement_arret=evenement_arret,
        )
        duree_plan_s = round(time.monotonic() - debut_plan, 3)
        if _est_annulation_demandee(dossier, commande_id):
            return ResultatFabrication(statut="annulee", numero_passe=num_passe)
        _ecrire_garde(
            dossier,
            chemin_plan_passe,
            plan,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )
        _ecrire_garde(
            dossier,
            chemin_plan_racine,
            plan,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )
    else:
        plan = valider_plan(
            json.loads(chemin_plan_racine.read_text(encoding="utf-8")),
            config,
            depot_attendu=depot.nom,
        )
        _ecrire_garde(
            dossier,
            chemin_plan_passe,
            plan,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )

    # 2. Initialisation ou reprise de l'état de passe et de la branche atelier/<id>
    etat_passe = charger_etat_passe(dossier, num_passe)
    if etat_passe is None:
        if est_renvoi and isinstance(renvoi, dict) and renvoi.get("depuis_sha"):
            base_depart = str(renvoi["depuis_sha"])
        else:
            base_depart = commande.get("base_sha") or tete_main(depot.chemin)

        branche, sha_depart = _creer_branche_sous_verrou(
            dossier_commande=dossier,
            depot=depot,
            commande_id=commande_id,
            base_sha=base_depart,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )
        if est_renvoi and isinstance(renvoi, dict) and renvoi.get("depuis_sha"):
            sha_attendu = resoudre_ref(depot.chemin, str(renvoi["depuis_sha"]))
            if sha_depart != sha_attendu:
                return ResultatFabrication(
                    statut="echec",
                    numero_passe=num_passe,
                    branche=branche,
                    base_sha=sha_attendu,
                    head_sha=sha_depart,
                    motif=(
                        f"La branche {branche} ne pointe plus sur le dernier head_sha livré "
                        f"({sha_attendu[:12]} != {sha_depart[:12]})"
                    ),
                    code_erreur="BRANCHE_COURSE",
                )

        etat_passe = {
            "schema_version": SCHEMA_PASSE_VERSION,
            "passe": num_passe,
            "branche": branche,
            "base_sha": sha_depart,
            "head_sha": sha_depart,
            "statut": "en_cours",
            "index_tache_suivante": 0,
            "taches": [],
            "relecture_faite": False,
            "relecture": None,
            "correction_faite": False,
            "correction": None,
            "remarque_renvoi": remarque_renvoi,
            "durees_etapes_s": {
                "plan": duree_plan_s,
                "fabrication": 0.0,
                "relecture": 0.0,
                "correction": 0.0,
            },
            "jetons_par_agent": {"antigravity": 0, "codex": 0},
        }
        _ecrire_garde(
            dossier,
            chemin_etat_passe,
            etat_passe,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )
    else:
        branche = str(etat_passe["branche"])
        try:
            etat_passe = _recuperer_intention_avance_sous_verrou(
                dossier_commande=dossier,
                depot=depot,
                commande_id=commande_id,
                chemin_etat_passe=chemin_etat_passe,
                etat_passe=etat_passe,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
            )
        except ErreurBranche as exc:
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=branche,
                base_sha=etat_passe.get("base_sha"),
                head_sha=etat_passe.get("head_sha"),
                motif=exc.message,
                code_erreur=exc.code,
                etat_passe=etat_passe,
            )
        if duree_plan_s > 0:
            etat_passe.setdefault("durees_etapes_s", {})["plan"] = round(
                float(etat_passe["durees_etapes_s"].get("plan", 0.0)) + duree_plan_s, 3
            )
        # Vérifier que la tête de atelier/<id> n'a pas divergé hors Atelier depuis le dernier point de reprise
        sha_actuel = resoudre_ref(depot.chemin, ref_branche_commande(commande_id))
        if sha_actuel != etat_passe["head_sha"]:
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=branche,
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                motif=(
                    f"Course détectée sur {branche} avant reprise : "
                    f"attendu {etat_passe['head_sha'][:12]}, actuel {sha_actuel[:12]}"
                ),
                code_erreur="BRANCHE_COURSE",
                etat_passe=etat_passe,
            )

    # Si fabrication déjà terminée (ex. reprise après échec Enclume), filer directement en vérification
    if etat_passe.get("statut") == "fabrication_terminee":
        return ResultatFabrication(
            statut="pret_verification",
            numero_passe=num_passe,
            branche=etat_passe["branche"],
            base_sha=etat_passe["base_sha"],
            head_sha=etat_passe["head_sha"],
            etat_passe=etat_passe,
        )

    taches_plan = plan["taches"]
    total_taches = len(taches_plan)

    # 3. Exécution séquentielle des tâches à partir de `index_tache_suivante` (reprise exacte)
    while int(etat_passe["index_tache_suivante"]) < total_taches:
        if _est_annulation_demandee(dossier, commande_id):
            return ResultatFabrication(
                statut="annulee",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                etat_passe=etat_passe,
            )
        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant la tâche {etat_passe['index_tache_suivante'] + 1} pour {commande_id}",
                details={"commande_id": commande_id},
            )

        idx = int(etat_passe["index_tache_suivante"])
        tache = taches_plan[idx]
        num_tache = idx + 1

        # Contrôle des quotas avant chaque délégation
        decision = choisir_agent_selon_quotas(
            tache["agent"],
            url_vigie=config.url_vigie,
            lecteur=lecteur_quotas,
        )
        if not decision.autorise or decision.agent_choisi is None:
            etat_passe["statut"] = "en_attente"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="en_attente",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                motif=decision.motif or "quotas indisponibles",
                etat_passe=etat_passe,
            )

        agent_effectif = decision.agent_choisi
        nom_consigne = f"tache-{num_tache:02d}-consigne.md"
        chemin_consigne = dossier_passe / nom_consigne
        texte_consigne = construire_consigne_tache(
            tache,
            commande=commande,
            passe=num_passe,
            index_tache=num_tache,
            total_taches=total_taches,
        )
        _ecrire_garde(
            dossier,
            chemin_consigne,
            texte_consigne,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )

        depuis_sha = str(etat_passe["head_sha"])
        try:
            res_del, chemin_rapport, duree_wall = _executer_une_delegation(
                config=config,
                depot=depot,
                commande_id=commande_id,
                agent=agent_effectif,
                titre=tache["titre"],
                chemin_consigne=chemin_consigne,
                delai_min=int(tache["delai"]),
                lecture=False,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except ErreurDelegation as exc:
            etat_passe["statut"] = "echec"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=depuis_sha,
                motif=exc.message,
                code_erreur=exc.code,
                etat_passe=etat_passe,
            )

        jetons = _ajouter_jetons(etat_passe, agent_effectif, res_del.get("jetons"))
        duree_del = res_del.get("duree_s")
        duree_eff = float(duree_del) if isinstance(duree_del, (int, float)) and not isinstance(duree_del, bool) else duree_wall
        etat_passe["durees_etapes_s"]["fabrication"] = round(
            float(etat_passe["durees_etapes_s"].get("fabrication", 0.0)) + duree_eff, 3
        )

        if not res_del.get("ok"):
            raison = str(res_del.get("raison") or f"échec de la délégation pour {tache['titre']!r}")
            etat_passe["statut"] = "echec"
            etat_passe.setdefault("echecs", []).append(
                {
                    "index": num_tache,
                    "titre": tache["titre"],
                    "agent_prevu": tache["agent"],
                    "agent_effectif": agent_effectif,
                    "bascule_quota": decision.bascule,
                    "motif_quota": decision.motif,
                    "consigne_fichier": nom_consigne,
                    "depuis_sha": depuis_sha,
                    "branche_agent": res_del.get("branche"),
                    "ok": False,
                    "raison": raison,
                    "duree_s": duree_eff,
                    "jetons": jetons,
                    "rapport": str(chemin_rapport),
                    "resultat_json": str(chemin_rapport.parent / "resultat.json"),
                }
            )
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=depuis_sha,
                motif=raison,
                code_erreur="DELEGATION_ECHEC",
                etat_passe=etat_passe,
            )

        branche_agent = res_del.get("branche")
        if branche_agent is not None and not isinstance(branche_agent, str):
            branche_agent = None

        def _maj_tache(fichiers_mod: tuple[str, ...], nouveau_sha: str) -> dict[str, Any]:
            etat_copie = dict(etat_passe)
            liste_taches = list(etat_passe["taches"])
            liste_taches.append(
                {
                    "index": num_tache,
                    "titre": tache["titre"],
                    "agent_prevu": tache["agent"],
                    "agent_effectif": agent_effectif,
                    "bascule_quota": decision.bascule,
                    "motif_quota": decision.motif,
                    "consigne_fichier": nom_consigne,
                    "depuis_sha": depuis_sha,
                    "nouveau_sha": nouveau_sha,
                    "branche_agent": branche_agent,
                    "fichiers_modifies": list(fichiers_mod),
                    "ok": True,
                    "raison": None,
                    "duree_s": duree_eff,
                    "jetons": jetons,
                    "rapport": str(chemin_rapport),
                    "resultat_json": str(chemin_rapport.parent / "resultat.json"),
                }
            )
            etat_copie["taches"] = liste_taches
            etat_copie["head_sha"] = nouveau_sha
            etat_copie["index_tache_suivante"] = idx + 1
            return etat_copie

        try:
            _nouveau_sha, _mods, etat_passe = _avancer_et_sauvegarder_sous_verrou(
                dossier_commande=dossier,
                depot=depot,
                commande_id=commande_id,
                ancien_sha_attendu=depuis_sha,
                nouvelle_ref=branche_agent,
                fichiers_autorises=list(tache["fichiers_autorises"]),
                chemin_etat_passe=chemin_etat_passe,
                mutateur_etat=_maj_tache,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except ErreurBranche as exc:
            etat_passe["statut"] = "echec"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=depuis_sha,
                motif=exc.message,
                code_erreur=exc.code,
                etat_passe=etat_passe,
            )

    # 4. Relecture croisée (une fois, par l'autre agent)
    if not etat_passe.get("relecture_faite"):
        if _est_annulation_demandee(dossier, commande_id):
            return ResultatFabrication(
                statut="annulee",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                etat_passe=etat_passe,
            )
        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant la relecture croisée pour {commande_id}",
                details={"commande_id": commande_id},
            )

        agent_relecture_prevu = _determiner_agent_relecture(etat_passe)
        dec_rel = choisir_agent_selon_quotas(
            agent_relecture_prevu,
            url_vigie=config.url_vigie,
            lecteur=lecteur_quotas,
        )
        if not dec_rel.autorise or dec_rel.agent_choisi is None:
            etat_passe["statut"] = "en_attente"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="en_attente",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                motif=dec_rel.motif or "quotas indisponibles pour relecture",
                etat_passe=etat_passe,
            )

        agent_rel_eff = dec_rel.agent_choisi
        chemin_consigne_rel = dossier_passe / "relecture-consigne.md"
        texte_consigne_rel = construire_consigne_relecture(
            commande=commande,
            passe=num_passe,
            branche=etat_passe["branche"],
            base_sha=etat_passe["base_sha"],
            head_sha=etat_passe["head_sha"],
            taches_executees=list(etat_passe["taches"]),
            spec_markdown=spec_markdown,
        )
        _ecrire_garde(
            dossier,
            chemin_consigne_rel,
            texte_consigne_rel,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )

        delai_rel = min(90, max(int(t["delai"]) for t in taches_plan))
        try:
            res_rel, chemin_rapport_rel, duree_wall_rel = _executer_une_delegation(
                config=config,
                depot=depot,
                commande_id=commande_id,
                agent=agent_rel_eff,
                titre=f"Relecture croisée passe {num_passe}",
                chemin_consigne=chemin_consigne_rel,
                delai_min=delai_rel,
                lecture=True,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except ErreurDelegation as exc:
            etat_passe["statut"] = "echec"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                motif=exc.message,
                code_erreur=exc.code,
                etat_passe=etat_passe,
            )

        jetons_rel = _ajouter_jetons(etat_passe, agent_rel_eff, res_rel.get("jetons"))
        duree_rel = res_rel.get("duree_s")
        duree_rel_eff = (
            float(duree_rel)
            if isinstance(duree_rel, (int, float)) and not isinstance(duree_rel, bool)
            else duree_wall_rel
        )
        etat_passe["durees_etapes_s"]["relecture"] = round(
            float(etat_passe["durees_etapes_s"].get("relecture", 0.0)) + duree_rel_eff, 3
        )

        if not res_rel.get("ok"):
            raison = str(res_rel.get("raison") or "échec de la relecture croisée")
            etat_passe["statut"] = "echec"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                motif=raison,
                code_erreur="RELECTURE_ECHEC",
                etat_passe=etat_passe,
            )

        texte_rapport_rel = (
            chemin_rapport_rel.read_text(encoding="utf-8", errors="replace")
            if chemin_rapport_rel.is_file()
            else ""
        )
        bloquants, verdict_brut = analyser_verdict_relecture(texte_rapport_rel)
        if bloquants == "inconnu":
            verdict_statut = "inconnu"
        elif bloquants == 0:
            verdict_statut = "ok"
        else:
            verdict_statut = "bloquants"

        etat_passe["relecture"] = {
            "agent_prevu": agent_relecture_prevu,
            "agent_effectif": agent_rel_eff,
            "bascule_quota": dec_rel.bascule,
            "motif_quota": dec_rel.motif,
            "consigne_fichier": "relecture-consigne.md",
            "ok": True,
            "raison": None,
            "duree_s": duree_rel_eff,
            "jetons": jetons_rel,
            "rapport": str(chemin_rapport_rel),
            "resultat_json": str(chemin_rapport_rel.parent / "resultat.json"),
            "verdict_brut": verdict_brut,
            "bloquants": bloquants,
            "verdict_statut": verdict_statut,
        }
        etat_passe["relecture_faite"] = True
        _ecrire_garde(
            dossier,
            chemin_etat_passe,
            etat_passe,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )

    # 5. Au plus UNE passe de correction si bloquants est un entier > 0 (jamais sur "inconnu", jamais de 2e relecture)
    relecture = etat_passe.get("relecture") or {}
    bloquants_rel = relecture.get("bloquants")
    doit_corriger = (
        isinstance(bloquants_rel, int)
        and not isinstance(bloquants_rel, bool)
        and bloquants_rel > 0
        and not etat_passe.get("correction_faite")
    )

    if doit_corriger:
        if _est_annulation_demandee(dossier, commande_id):
            return ResultatFabrication(
                statut="annulee",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                etat_passe=etat_passe,
            )
        if evenement_arret is not None and evenement_arret.is_set():
            raise BailPerdu(
                f"Bail perdu avant la passe de correction pour {commande_id}",
                details={"commande_id": commande_id},
            )

        agent_rel = str(relecture.get("agent_effectif") or "codex")
        agent_corr_prevu = AUTRE_AGENT.get(agent_rel, "antigravity")
        dec_corr = choisir_agent_selon_quotas(
            agent_corr_prevu,
            url_vigie=config.url_vigie,
            lecteur=lecteur_quotas,
        )
        if not dec_corr.autorise or dec_corr.agent_choisi is None:
            etat_passe["statut"] = "en_attente"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="en_attente",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=etat_passe["head_sha"],
                motif=dec_corr.motif or "quotas indisponibles pour correction",
                etat_passe=etat_passe,
            )

        agent_corr_eff = dec_corr.agent_choisi
        fichiers_union = _union_fichiers_autorises(plan)
        rapport_rel_path = Path(str(relecture.get("rapport", "")))
        texte_rel = (
            rapport_rel_path.read_text(encoding="utf-8", errors="replace")
            if rapport_rel_path.is_file()
            else "(rapport de relecture indisponible)"
        )
        chemin_consigne_corr = dossier_passe / "correction-consigne.md"
        texte_consigne_corr = construire_consigne_correction(
            commande=commande,
            passe=num_passe,
            rapport_relecture=texte_rel,
            fichiers_autorises=fichiers_union,
            nb_bloquants=int(bloquants_rel),
        )
        _ecrire_garde(
            dossier,
            chemin_consigne_corr,
            texte_consigne_corr,
            commande_id=commande_id,
            jeton_bail=jeton_bail,
            revision_attendue=revision_attendue,
            evenement_arret=evenement_arret,
        )

        depuis_sha_corr = str(etat_passe["head_sha"])
        delai_corr = min(90, max(int(t["delai"]) for t in taches_plan))
        try:
            res_corr, chemin_rapport_corr, duree_wall_corr = _executer_une_delegation(
                config=config,
                depot=depot,
                commande_id=commande_id,
                agent=agent_corr_eff,
                titre=f"Correction relecture passe {num_passe}",
                chemin_consigne=chemin_consigne_corr,
                delai_min=delai_corr,
                lecture=False,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except ErreurDelegation as exc:
            etat_passe["statut"] = "echec"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=depuis_sha_corr,
                motif=exc.message,
                code_erreur=exc.code,
                etat_passe=etat_passe,
            )

        jetons_corr = _ajouter_jetons(etat_passe, agent_corr_eff, res_corr.get("jetons"))
        duree_corr = res_corr.get("duree_s")
        duree_corr_eff = (
            float(duree_corr)
            if isinstance(duree_corr, (int, float)) and not isinstance(duree_corr, bool)
            else duree_wall_corr
        )
        etat_passe["durees_etapes_s"]["correction"] = round(
            float(etat_passe["durees_etapes_s"].get("correction", 0.0)) + duree_corr_eff, 3
        )

        if not res_corr.get("ok"):
            raison = str(res_corr.get("raison") or "échec de la passe de correction")
            etat_passe["statut"] = "echec"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=depuis_sha_corr,
                motif=raison,
                code_erreur="CORRECTION_ECHEC",
                etat_passe=etat_passe,
            )

        branche_corr = res_corr.get("branche")
        if branche_corr is not None and not isinstance(branche_corr, str):
            branche_corr = None

        def _maj_corr(fichiers_mod: tuple[str, ...], nouveau_sha: str) -> dict[str, Any]:
            etat_copie = dict(etat_passe)
            etat_copie["correction"] = {
                "agent_prevu": agent_corr_prevu,
                "agent_effectif": agent_corr_eff,
                "bascule_quota": dec_corr.bascule,
                "motif_quota": dec_corr.motif,
                "consigne_fichier": "correction-consigne.md",
                "depuis_sha": depuis_sha_corr,
                "nouveau_sha": nouveau_sha,
                "branche_agent": branche_corr,
                "fichiers_modifies": list(fichiers_mod),
                "ok": True,
                "raison": None,
                "duree_s": duree_corr_eff,
                "jetons": jetons_corr,
                "rapport": str(chemin_rapport_corr),
                "resultat_json": str(chemin_rapport_corr.parent / "resultat.json"),
            }
            etat_copie["correction_faite"] = True
            etat_copie["head_sha"] = nouveau_sha
            return etat_copie

        try:
            _nouveau_sha_c, _mods_c, etat_passe = _avancer_et_sauvegarder_sous_verrou(
                dossier_commande=dossier,
                depot=depot,
                commande_id=commande_id,
                ancien_sha_attendu=depuis_sha_corr,
                nouvelle_ref=branche_corr,
                fichiers_autorises=fichiers_union,
                chemin_etat_passe=chemin_etat_passe,
                mutateur_etat=_maj_corr,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
        except BailPerdu:
            raise
        except ErreurBranche as exc:
            etat_passe["statut"] = "echec"
            _ecrire_garde(
                dossier,
                chemin_etat_passe,
                etat_passe,
                commande_id=commande_id,
                jeton_bail=jeton_bail,
                revision_attendue=revision_attendue,
                evenement_arret=evenement_arret,
            )
            return ResultatFabrication(
                statut="echec",
                numero_passe=num_passe,
                branche=etat_passe["branche"],
                base_sha=etat_passe["base_sha"],
                head_sha=depuis_sha_corr,
                motif=exc.message,
                code_erreur=exc.code,
                etat_passe=etat_passe,
            )

    etat_passe["statut"] = "fabrication_terminee"
    _ecrire_garde(
        dossier,
        chemin_etat_passe,
        etat_passe,
        commande_id=commande_id,
        jeton_bail=jeton_bail,
        revision_attendue=revision_attendue,
        evenement_arret=evenement_arret,
    )
    return ResultatFabrication(
        statut="pret_verification",
        numero_passe=num_passe,
        branche=etat_passe["branche"],
        base_sha=etat_passe["base_sha"],
        head_sha=etat_passe["head_sha"],
        etat_passe=etat_passe,
    )
