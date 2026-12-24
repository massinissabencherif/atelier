"""Vérification dans l'Enclume et comparaison éventuelle au Banc d'essai (section 4)."""

from __future__ import annotations

import importlib
import inspect
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atelier.branches import nom_branche_commande, ref_branche_commande, resoudre_ref
from atelier.config import Config, DepotDeclare, verifier_depot_pour_execution
from atelier.erreurs import BailPerdu, ConfigurationInvalide, ErreurBranche, ErreurVerification

SCHEMA_VERIFICATION_VERSION = 1
TAILLE_SORTIE_MAX = 8000
_CLE_ENV_RE = re.compile(r"\A[A-Z][A-Z0-9_]{0,31}\Z")
_MAX_ENV_VARS = 10
_MAX_VALEUR_ENV = 200
MAX_LONGUEUR_VERDICT_BANC = 200


@dataclass(frozen=True)
class SourceEnclume:
    """Représentation compatible avec `enclume.client.Source`."""

    depot: Path
    ref: str = "HEAD"
    cible: str = "."
    chemin: str = "."


@dataclass(frozen=True)
class ResultatEnclume:
    """Représentation compatible avec `enclume.client.Resultat`."""

    code: int | None
    ident: str | None
    dossier: Path | None
    sortie: str
    erreur: str | None

    @property
    def infrastructure_en_echec(self) -> bool:
        return self.erreur is not None


def _importer_client_enclume() -> tuple[Any, Any] | None:
    """Importe dynamiquement `(enclume.client.Source, enclume.client.lancer)` si installé."""
    try:
        mod = importlib.import_module("enclume.client")
    except ModuleNotFoundError:
        return None
    return mod.Source, mod.lancer


def tronquer_sortie(texte: str, limite: int = TAILLE_SORTIE_MAX) -> tuple[str, bool]:
    """Tronque une sortie trop longue en conservant le début et la fin."""
    if len(texte) <= limite:
        return texte, False
    marqueur = "\n[... sortie tronquée ...]\n"
    disponible = max(0, limite - len(marqueur))
    debut = disponible // 2
    fin = disponible - debut
    if debut == 0:
        return texte[-limite:], True
    return texte[:debut] + marqueur + texte[-fin:], True


def _valider_et_formater_affectations_env(env_vars: dict[str, str] | None) -> list[str]:
    """Valide strictement et quote les variables d'environnement `K=<shlex.quote(v)>`."""
    if not env_vars:
        return []
    if not isinstance(env_vars, dict) or len(env_vars) > _MAX_ENV_VARS:
        raise ErreurVerification(
            f"Variables d'environnement invalides (au plus {_MAX_ENV_VARS} autorisées)",
            code="ENV_INVALIDE",
        )
    affectations: list[str] = []
    for cle, valeur in sorted(env_vars.items()):
        if not isinstance(cle, str) or not _CLE_ENV_RE.fullmatch(cle):
            raise ErreurVerification(
                f"Clé d'environnement invalide : {cle!r}",
                code="ENV_INVALIDE",
                details={"cle": cle},
            )
        if not isinstance(valeur, str) or len(valeur) > _MAX_VALEUR_ENV:
            raise ErreurVerification(
                f"Valeur d'environnement invalide pour {cle!r}",
                code="ENV_INVALIDE",
                details={"cle": cle},
            )
        if any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in valeur):
            raise ErreurVerification(
                f"Caractère de contrôle interdit dans la valeur d'environnement {cle!r}",
                code="ENV_INVALIDE",
                details={"cle": cle},
            )
        affectations.append(f"{cle}={shlex.quote(valeur)}")
    return affectations


def construire_commande_enclume(
    depot: DepotDeclare,
    nom_test: str,
    env_vars: dict[str, str] | None = None,
) -> str:
    """Construit la commande Enclume exacte (fonction unique partagée avec les études).

    - Sans variable d'environnement : `<test déclaré>` (ou `cd <depot> && <test déclaré>` si voisins).
    - Avec variables d'environnement : `env K1=<shlex.quote(v1)> ... sh -c <shlex.quote(test déclaré)>`
      afin que les variables atteignent toutes les sous-commandes d'une chaîne `a && b`.
    """
    if nom_test not in depot.tests:
        raise ErreurVerification(
            f"Commande de test {nom_test!r} non déclarée pour le dépôt {depot.nom!r}",
            code="TEST_NON_DECLARE",
            details={"depot": depot.nom, "test": nom_test},
        )
    commande_test = depot.tests[nom_test]
    affectations = _valider_et_formater_affectations_env(env_vars)
    if affectations:
        commande_test_eff = f"env {' '.join(affectations)} sh -c {shlex.quote(commande_test)}"
    else:
        commande_test_eff = commande_test
    if depot.voisins:
        return f"cd {shlex.quote(depot.nom)} && {commande_test_eff}"
    return commande_test_eff


def executer_enclume(
    *,
    commande_id: str,
    depot: DepotDeclare,
    plan: dict[str, Any],
    head_sha_attendu: str | None = None,
    ref_cible: str | None = None,
    ref_verif_attendue: str | None = None,
    env_vars: dict[str, str] | None = None,
    duree_s_max: int | None = None,
    titre_suffixe: str | None = None,
    lanceur_enclume: Callable[..., Any] | None = None,
    evenement_arret: threading.Event | None = None,
    limite_sortie: int = TAILLE_SORTIE_MAX,
) -> dict[str, Any]:
    """Lance la commande de test nommée du plan dans l'Enclume sur la tête de `atelier/<id>`.

    Distingue explicitement `infrastructure_en_echec` d'un échec des tests (`code != 0`).
    """
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Vérification Enclume annulée : bail perdu pour {commande_id}",
            details={"commande_id": commande_id},
        )

    verifier_depot_pour_execution(depot)
    nom_test = str(plan["tests"])
    commande_enclume = construire_commande_enclume(depot, nom_test, env_vars)
    duree_s_eff = (
        max(1, min(depot.limites.duree_s, int(duree_s_max)))
        if duree_s_max is not None
        else depot.limites.duree_s
    )
    branche = nom_branche_commande(commande_id)
    ref_source = ref_cible if ref_cible is not None else branche
    ref_verif = (
        ref_verif_attendue
        if ref_verif_attendue is not None
        else (ref_cible if ref_cible is not None else ref_branche_commande(commande_id))
    )

    if head_sha_attendu is not None:
        sha_actuel = resoudre_ref(depot.chemin, ref_verif)
        if sha_actuel != head_sha_attendu:
            raise ErreurBranche(
                f"La tête de {ref_source} a bougé avant vérification "
                f"(attendu {head_sha_attendu[:12]}, actuel {sha_actuel[:12]})",
                code="BRANCHE_COURSE",
                details={
                    "branche": ref_source,
                    "head_sha_attendu": head_sha_attendu,
                    "head_sha_actuel": sha_actuel,
                },
            )

    voisins_shas: dict[str, str] = {}
    if depot.voisins:
        for nom_voisin, voisin in sorted(depot.voisins.items()):
            if nom_voisin == depot.nom:
                raise ConfigurationInvalide(
                    f"dépôt {depot.nom!r} : un voisin ne peut pas porter le nom du dépôt lui-même ({nom_voisin!r})",
                    details={"depot": depot.nom, "voisin": nom_voisin},
                )
            if depot.reseau == "paquets" and voisin.visibilite != "public":
                raise ConfigurationInvalide(
                    f"dépôt {depot.nom!r} : le voisin privé {nom_voisin!r} est interdit avec le réseau 'paquets'",
                    details={
                        "depot": depot.nom,
                        "voisin": nom_voisin,
                        "visibilite": voisin.visibilite,
                        "reseau": depot.reseau,
                    },
                )
            try:
                voisins_shas[nom_voisin] = resoudre_ref(voisin.chemin, "HEAD")
            except ErreurBranche as exc:
                raise ErreurVerification(
                    f"Impossible de résoudre HEAD du voisin {nom_voisin!r} ({voisin.chemin}) : {exc.message}",
                    code="VOISIN_HEAD_INTROUVABLE",
                    details={"depot": depot.nom, "voisin": nom_voisin, "chemin": str(voisin.chemin)},
                ) from exc

    client_enclume = _importer_client_enclume()
    cls_source = client_enclume[0] if client_enclume is not None else SourceEnclume
    lanceur = lanceur_enclume if lanceur_enclume is not None else (
        client_enclume[1] if client_enclume is not None else None
    )

    if lanceur is None:
        return {
            "nom": nom_test,
            "commande": commande_enclume,
            "image": depot.image,
            "reseau": depot.reseau,
            "limites": {
                "duree_s": duree_s_eff,
                "memoire_mo": depot.limites.memoire_mo,
                "cpus": depot.limites.cpus,
            },
            "voisins": dict(voisins_shas),
            "statut": "infrastructure_en_echec",
            "reussi": False,
            "code": None,
            "duree_s": 0.0,
            "sortie": "",
            "sortie_tronquee": False,
            "ident_enclume": None,
            "infrastructure_en_echec": True,
            "erreur": "Bibliothèque enclume introuvable (module 'enclume.client' non installé)",
        }

    if depot.voisins:
        sources = [cls_source(depot=depot.chemin, ref=ref_source, cible=depot.nom)]
        for nom_voisin, sha_voisin in voisins_shas.items():
            sources.append(
                cls_source(
                    depot=depot.voisins[nom_voisin].chemin,
                    ref=sha_voisin,
                    cible=nom_voisin,
                )
            )
    else:
        sources = [cls_source(depot=depot.chemin, ref=ref_source)]

    titre_base = f"atelier:{commande_id}:{nom_test}"
    titre_mission = (f"{titre_base}:{titre_suffixe}" if titre_suffixe else titre_base)[:120]
    debut = time.monotonic()
    try:
        res = lanceur(
            sources=sources,
            commande=commande_enclume,
            image=depot.image,
            reseau=depot.reseau,
            duree_s=duree_s_eff,
            memoire_mo=depot.limites.memoire_mo,
            cpus=depot.limites.cpus,
            titre=titre_mission,
        )
    except BailPerdu:
        raise
    except Exception as exc:  # noqa: BLE001 — panne d'infrastructure / demande refusée
        duree_s = round(time.monotonic() - debut, 3)
        return {
            "nom": nom_test,
            "commande": commande_enclume,
            "image": depot.image,
            "reseau": depot.reseau,
            "limites": {
                "duree_s": duree_s_eff,
                "memoire_mo": depot.limites.memoire_mo,
                "cpus": depot.limites.cpus,
            },
            "voisins": dict(voisins_shas),
            "statut": "infrastructure_en_echec",
            "reussi": False,
            "code": None,
            "duree_s": duree_s,
            "sortie": "",
            "sortie_tronquee": False,
            "ident_enclume": None,
            "infrastructure_en_echec": True,
            "erreur": f"Échec d'infrastructure Enclume : {exc}",
        }

    duree_s = round(time.monotonic() - debut, 3)
    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Bail perdu pendant la vérification Enclume pour {commande_id}",
            details={"commande_id": commande_id},
        )

    sortie_brute = str(getattr(res, "sortie", "") or "")
    sortie_tronq, est_tronquee = tronquer_sortie(sortie_brute, limite=limite_sortie)
    erreur = getattr(res, "erreur", None)
    code = getattr(res, "code", None)
    ident = getattr(res, "ident", None)
    infra_echec = bool(getattr(res, "infrastructure_en_echec", erreur is not None)) or code is None

    if infra_echec:
        statut = "infrastructure_en_echec"
        reussi = False
        erreur_txt = str(erreur) if erreur is not None else "code de retour Enclume absent"
    elif code == 0:
        statut = "reussi"
        reussi = True
        erreur_txt = None
    else:
        statut = "echec_tests"
        reussi = False
        erreur_txt = None

    return {
        "nom": nom_test,
        "commande": commande_enclume,
        "image": depot.image,
        "reseau": depot.reseau,
        "limites": {
            "duree_s": duree_s_eff,
            "memoire_mo": depot.limites.memoire_mo,
            "cpus": depot.limites.cpus,
        },
        "voisins": dict(voisins_shas),
        "statut": statut,
        "reussi": reussi,
        "code": code,
        "duree_s": duree_s,
        "sortie": sortie_tronq,
        "sortie_tronquee": est_tronquee,
        "ident_enclume": ident,
        "infrastructure_en_echec": infra_echec,
        "erreur": erreur_txt,
    }


def _tuer_groupe(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _nettoyer_verdict_banc(verdict: Any) -> str | None:
    if verdict is None:
        return None
    texte = str(verdict)
    texte = texte.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    texte = "".join(c for c in texte if not (ord(c) < 32 or 0x7F <= ord(c) <= 0x9F))
    texte = " ".join(texte.split())
    if not texte:
        return None
    return texte[:MAX_LONGUEUR_VERDICT_BANC]


def _appel_lanceur_banc_accepte_delai(lanceur_banc: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(lanceur_banc)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "delai_s":
            return True
    return False


def executer_banc(
    *,
    config: Config,
    commande_id: str,
    depot: DepotDeclare,
    ref_champion: str,
    ref_candidat: str,
    lanceur_banc: Callable[..., dict[str, Any]] | None = None,
    evenement_arret: threading.Event | None = None,
    limite_sortie: int = TAILLE_SORTIE_MAX,
    delai_s_max: int | None = None,
) -> dict[str, Any]:
    """Compare le champion actuel à `atelier/<id>` via le Banc si une cartouche est déclarée."""
    if depot.cartouche is None:
        return {
            "statut": "non_applicable",
            "cartouche": None,
            "verdict": None,
            "code": None,
            "duree_s": 0.0,
            "sortie": "",
            "sortie_tronquee": False,
            "erreur": None,
        }

    if evenement_arret is not None and evenement_arret.is_set():
        raise BailPerdu(
            f"Comparaison au Banc annulée : bail perdu pour {commande_id}",
            details={"commande_id": commande_id},
        )

    delai_s = (
        max(1, min(depot.limites.duree_s, int(delai_s_max)))
        if delai_s_max is not None
        else depot.limites.duree_s
    )

    debut = time.monotonic()
    if lanceur_banc is not None:
        kwargs_banc: dict[str, Any] = {
            "cartouche": depot.cartouche,
            "depot": depot,
            "ref_champion": ref_champion,
            "ref_candidat": ref_candidat,
        }
        if _appel_lanceur_banc_accepte_delai(lanceur_banc):
            kwargs_banc["delai_s"] = delai_s
        try:
            brut = lanceur_banc(**kwargs_banc)
        except BailPerdu:
            raise
        except Exception as exc:  # noqa: BLE001
            return {
                "statut": "erreur",
                "cartouche": depot.cartouche,
                "verdict": None,
                "code": None,
                "duree_s": round(time.monotonic() - debut, 3),
                "sortie": "",
                "sortie_tronquee": False,
                "erreur": str(exc),
            }
        duree_s = round(time.monotonic() - debut, 3)
        sortie_txt, tronq = tronquer_sortie(str(brut.get("sortie", "") or ""), limite=limite_sortie)
        return {
            "statut": str(brut.get("statut", "ok")),
            "cartouche": depot.cartouche,
            "verdict": _nettoyer_verdict_banc(brut.get("verdict")),
            "code": brut.get("code", 0),
            "duree_s": float(brut.get("duree_s", duree_s)),
            "sortie": sortie_txt,
            "sortie_tronquee": tronq,
            "erreur": brut.get("erreur"),
        }

    cmd = [
        config.binaire_banc,
        "comparer",
        "--cartouche",
        depot.cartouche,
        "--depot",
        str(depot.chemin),
        "--champion",
        ref_champion,
        "--candidat",
        ref_candidat,
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(depot.chemin),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        return {
            "statut": "erreur",
            "cartouche": depot.cartouche,
            "verdict": None,
            "code": None,
            "duree_s": round(time.monotonic() - debut, 3),
            "sortie": "",
            "sortie_tronquee": False,
            "erreur": f"Impossible de lancer le Banc ({config.binaire_banc}) : {exc}",
        }

    tampon_out: list[str] = []
    tampon_err: list[str] = []

    def _lire(flux: Any, cible: list[str]) -> None:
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

    t_out = threading.Thread(target=_lire, args=(proc.stdout, tampon_out), daemon=True)
    t_err = threading.Thread(target=_lire, args=(proc.stderr, tampon_err), daemon=True)
    t_out.start()
    t_err.start()

    echeance = time.monotonic() + delai_s
    try:
        while proc.poll() is None:
            if evenement_arret is not None and evenement_arret.is_set():
                _tuer_groupe(proc.pid)
                proc.wait()
                raise BailPerdu(
                    f"Comparaison au Banc interrompue : bail perdu pour {commande_id}",
                    details={"commande_id": commande_id},
                )
            reste = echeance - time.monotonic()
            if reste <= 0:
                _tuer_groupe(proc.pid)
                proc.wait()
                return {
                    "statut": "erreur",
                    "cartouche": depot.cartouche,
                    "verdict": None,
                    "code": None,
                    "duree_s": round(time.monotonic() - debut, 3),
                    "sortie": "",
                    "sortie_tronquee": False,
                    "erreur": f"Banc dépassé ({delai_s} s)",
                }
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

    duree_s = round(time.monotonic() - debut, 3)
    stdout = "".join(tampon_out).strip()
    stderr = "".join(tampon_err).strip()
    combine = stdout if stdout else stderr
    sortie_tronq, est_tronquee = tronquer_sortie(combine, limite=limite_sortie)

    verdict: str | None = None
    if stdout:
        try:
            obj = json.loads(stdout)
            if isinstance(obj, dict) and isinstance(obj.get("verdict"), str):
                verdict = obj["verdict"]
        except json.JSONDecodeError:
            pass
    if verdict is None:
        verdict = "conforme" if proc.returncode == 0 else "regression"

    statut = "ok" if proc.returncode == 0 else "regression"
    return {
        "statut": statut,
        "cartouche": depot.cartouche,
        "verdict": _nettoyer_verdict_banc(verdict),
        "code": proc.returncode,
        "duree_s": duree_s,
        "sortie": sortie_tronq,
        "sortie_tronquee": est_tronquee,
        "erreur": stderr[:500] if proc.returncode != 0 and stderr else None,
    }


def verifier_passe(
    *,
    config: Config,
    commande_id: str,
    depot: DepotDeclare,
    plan: dict[str, Any],
    numero_passe: int,
    base_sha: str,
    head_sha: str,
    lanceur_enclume: Callable[..., Any] | None = None,
    lanceur_banc: Callable[..., dict[str, Any]] | None = None,
    evenement_arret: threading.Event | None = None,
    limite_sortie: int = TAILLE_SORTIE_MAX,
) -> dict[str, Any]:
    """Exécute la vérification complète d'une passe (Enclume + Banc si cartouche déclarée)."""
    debut = time.monotonic()
    branche = nom_branche_commande(commande_id)

    tests = executer_enclume(
        commande_id=commande_id,
        depot=depot,
        plan=plan,
        head_sha_attendu=head_sha,
        lanceur_enclume=lanceur_enclume,
        evenement_arret=evenement_arret,
        limite_sortie=limite_sortie,
    )

    if tests["infrastructure_en_echec"]:
        banc: dict[str, Any] = {
            "statut": "non_execute",
            "cartouche": depot.cartouche,
            "verdict": None,
            "code": None,
            "duree_s": 0.0,
            "sortie": "",
            "sortie_tronquee": False,
            "erreur": "Non exécuté suite à une panne d'infrastructure de l'Enclume",
        }
    else:
        banc = executer_banc(
            config=config,
            commande_id=commande_id,
            depot=depot,
            ref_champion=base_sha,
            ref_candidat=branche,
            lanceur_banc=lanceur_banc,
            evenement_arret=evenement_arret,
            limite_sortie=limite_sortie,
        )

    duree_totale = round(time.monotonic() - debut, 3)
    return {
        "schema_version": SCHEMA_VERIFICATION_VERSION,
        "passe": numero_passe,
        "branche": branche,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "voisins": dict(tests.get("voisins", {})),
        "tests": tests,
        "banc": banc,
        "duree_totale_s": duree_totale,
    }
