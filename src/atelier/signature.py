"""Signature Touch ID de la décision d'acceptation et vérification SSH (section 5)."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atelier.config import Config
from atelier.erreurs import ErreurSignature

SCHEMA_DECISION_VERSION = 1
SCHEMA_SIGNATURE_VERSION = 1
ESPACE_NOMS_SIGNATURE = "forge-atelier"
DECISION_ACCEPTER = "accepter"
DELAI_SIGNATURE_DEFAUT_S = 60

_ENTETE_SIGNATURE_SSH = "-----BEGIN SSH SIGNATURE-----"
_PIED_SIGNATURE_SSH = "-----END SSH SIGNATURE-----"
_REGEX_EMPREINTE = re.compile(r"(SHA256:[A-Za-z0-9+/=]+)")
_CHAMPS_OBJET_DECISION = frozenset(
    {
        "schema_version",
        "commande_id",
        "passe",
        "depot",
        "base_sha",
        "head_sha",
        "decision",
        "ts_utc",
    }
)


def horodatage_utc_iso(moment: datetime | None = None) -> str:
    """Renvoie un horodatage UTC ISO-8601 au format `YYYY-MM-DDTHH:MM:SSZ`."""
    dt = moment.astimezone(timezone.utc) if moment is not None else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _verify_time_depuis_ts_utc(ts_utc: str) -> str:
    """Convertit un horodatage UTC ISO-8601 en `YYYYMMDDHHMMSSZ` pour `ssh-keygen -O verify-time=`."""
    if not isinstance(ts_utc, str) or not ts_utc.strip():
        raise ErreurSignature(
            "Horodatage ts_utc absent ou invalide pour la vérification de signature",
            code="SIGNATURE_INVALIDE",
            details={"ts_utc": ts_utc},
        )
    texte = ts_utc.strip()
    if texte.endswith("Z"):
        texte = texte[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(texte)
    except ValueError as exc:
        raise ErreurSignature(
            f"Horodatage ts_utc illisible : {ts_utc!r}",
            code="SIGNATURE_INVALIDE",
            details={"ts_utc": ts_utc},
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M%SZ")


def construire_objet_decision(
    *,
    commande_id: str,
    passe: int,
    depot: str,
    base_sha: str,
    head_sha: str,
    decision: str = DECISION_ACCEPTER,
    ts_utc: str | None = None,
) -> dict[str, Any]:
    """Construit l'objet de décision d'acceptation signé par Touch ID."""
    if decision != DECISION_ACCEPTER:
        raise ErreurSignature(
            f"Décision non supportée : {decision!r} (attendu : {DECISION_ACCEPTER!r})",
            code="SIGNATURE_INVALIDE",
            details={"decision": decision},
        )
    if isinstance(passe, bool) or not isinstance(passe, int) or passe < 1:
        raise ErreurSignature(
            f"Numéro de passe invalide pour signature : {passe!r}",
            code="SIGNATURE_INVALIDE",
            details={"passe": passe},
        )
    for nom, val in (
        ("commande_id", commande_id),
        ("depot", depot),
        ("base_sha", base_sha),
        ("head_sha", head_sha),
    ):
        if not isinstance(val, str) or not val.strip():
            raise ErreurSignature(
                f"Champ {nom!r} requis pour la signature de décision",
                code="SIGNATURE_INVALIDE",
                details={"champ": nom},
            )
    ts = ts_utc if ts_utc is not None else horodatage_utc_iso()
    # Valider le format ts_utc immédiatement
    _verify_time_depuis_ts_utc(ts)
    return {
        "schema_version": SCHEMA_DECISION_VERSION,
        "commande_id": commande_id,
        "passe": passe,
        "depot": depot,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "decision": decision,
        "ts_utc": ts,
    }


def serialiser_decision_canonique(objet: dict[str, Any]) -> bytes:
    """Sérialise l'objet de décision en JSON canonique UTF-8, sans saut de ligne final."""
    if not isinstance(objet, dict):
        raise ErreurSignature(
            "L'objet de décision doit être un dictionnaire",
            code="SIGNATURE_INVALIDE",
        )
    if set(objet.keys()) != _CHAMPS_OBJET_DECISION:
        raise ErreurSignature(
            "L'objet de décision ne correspond pas au schéma attendu",
            code="SIGNATURE_INVALIDE",
            details={
                "attendus": sorted(_CHAMPS_OBJET_DECISION),
                "recus": sorted(str(k) for k in objet.keys()),
            },
        )
    texte = json.dumps(objet, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return texte.encode("utf-8")


def _lire_cle_publique_ssh(chemin_cle: Path) -> str:
    """Lit une clé publique SSH et renvoie `<type> <base64>` (sans commentaire arbitraire)."""
    if not chemin_cle.is_file():
        raise ErreurSignature(
            f"Clé publique de signature introuvable : {chemin_cle}",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"cle_publique": str(chemin_cle)},
        )
    try:
        lignes = [
            ligne.strip()
            for ligne in chemin_cle.read_text(encoding="utf-8").splitlines()
            if ligne.strip() and not ligne.strip().startswith("#")
        ]
    except OSError as exc:
        raise ErreurSignature(
            f"Impossible de lire la clé publique ({chemin_cle}) : {exc}",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"cle_publique": str(chemin_cle)},
        ) from exc
    if len(lignes) != 1:
        raise ErreurSignature(
            f"La clé publique doit contenir exactement une clé SSH ({chemin_cle})",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"cle_publique": str(chemin_cle), "lignes": len(lignes)},
        )
    morceaux = lignes[0].split()
    if len(morceaux) < 2:
        raise ErreurSignature(
            f"Format de clé publique SSH invalide ({chemin_cle})",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"cle_publique": str(chemin_cle)},
        )
    type_cle, matiere = morceaux[0], morceaux[1]
    if any(c.isspace() for c in type_cle) or any(c.isspace() for c in matiere):
        raise ErreurSignature(
            f"Format de clé publique SSH invalide ({chemin_cle})",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"cle_publique": str(chemin_cle)},
        )
    return f"{type_cle} {matiere}"


def construire_allowed_signers(
    *,
    principal: str,
    cle_publique: Path,
    espace_noms: str = ESPACE_NOMS_SIGNATURE,
) -> str:
    """Construit le contenu d'un fichier `allowed_signers` OpenSSH à partir de la configuration."""
    if not isinstance(principal, str) or not principal.strip() or any(c.isspace() for c in principal):
        raise ErreurSignature(
            f"Principal de signature invalide : {principal!r}",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"principal": principal},
        )
    cle_normalisee = _lire_cle_publique_ssh(cle_publique)
    return f'{principal} namespaces="{espace_noms}" {cle_normalisee}\n'


def _tuer_groupe(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _resoudre_params_signature(
    config: Config | None,
    *,
    binaire_signataire: str | None = None,
    binaire_ssh_keygen: str | None = None,
    cle_publique: Path | None = None,
    principal: str | None = None,
    delai_s: float | None = None,
) -> tuple[str, str, Path, str, float]:
    bin_sign = binaire_signataire or (
        config.binaire_signataire if config is not None else "~/.local/bin/forge-signer"
    )
    bin_sign = os.path.expanduser(bin_sign)
    bin_keygen = binaire_ssh_keygen or (
        config.binaire_ssh_keygen if config is not None else "ssh-keygen"
    )
    bin_keygen = os.path.expanduser(bin_keygen)
    cle_eff = cle_publique if cle_publique is not None else (
        config.cle_publique_signature if config is not None else None
    )
    princ_eff = principal if principal is not None else (
        config.principal_signature if config is not None else None
    )
    delai_eff = float(
        delai_s
        if delai_s is not None
        else (config.delai_signature_s if config is not None else DELAI_SIGNATURE_DEFAUT_S)
    )
    if cle_eff is None:
        raise ErreurSignature(
            "Clé publique de signature non configurée (cle_publique_signature dans config.toml)",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"champ": "cle_publique_signature"},
        )
    if not princ_eff:
        raise ErreurSignature(
            "Principal de signature non configuré (principal_signature dans config.toml)",
            code="SIGNATURE_NON_CONFIGUREE",
            details={"champ": "principal_signature"},
        )
    return bin_sign, bin_keygen, Path(cle_eff).expanduser().resolve(), princ_eff, delai_eff


def verifier_signature(
    objet: dict[str, Any],
    signature_armuree: str,
    *,
    config: Config | None = None,
    cle_publique: Path | None = None,
    principal: str | None = None,
    binaire_ssh_keygen: str | None = None,
    espace_noms: str = ESPACE_NOMS_SIGNATURE,
) -> dict[str, Any]:
    """Vérifie une signature SSH via `ssh-keygen -Y verify -n forge-atelier -O verify-time=…`."""
    _bin_sign, bin_keygen, cle_eff, princ_eff, _delai = _resoudre_params_signature(
        config,
        binaire_ssh_keygen=binaire_ssh_keygen,
        cle_publique=cle_publique,
        principal=principal,
    )

    if (
        not isinstance(signature_armuree, str)
        or _ENTETE_SIGNATURE_SSH not in signature_armuree
        or _PIED_SIGNATURE_SSH not in signature_armuree
    ):
        raise ErreurSignature(
            "Format de signature SSH invalide",
            code="SIGNATURE_INVALIDE",
        )

    message = serialiser_decision_canonique(objet)
    verify_time = _verify_time_depuis_ts_utc(str(objet["ts_utc"]))
    contenu_allowed = construire_allowed_signers(
        principal=princ_eff,
        cle_publique=cle_eff,
        espace_noms=espace_noms,
    )

    with tempfile.TemporaryDirectory(prefix="atelier-sig-verif-") as tmp_dir:
        tmp = Path(tmp_dir)
        allowed_path = tmp / "allowed_signers"
        sig_path = tmp / "decision.sig"
        allowed_path.write_text(contenu_allowed, encoding="utf-8")
        sig_path.write_text(signature_armuree.rstrip() + "\n", encoding="utf-8")

        cmd = [
            bin_keygen,
            "-Y",
            "verify",
            "-f",
            str(allowed_path),
            "-I",
            princ_eff,
            "-n",
            espace_noms,
            "-s",
            str(sig_path),
            "-O",
            f"verify-time={verify_time}",
        ]
        try:
            res = subprocess.run(
                cmd,
                input=message,
                capture_output=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ErreurSignature(
                f"Impossible d'exécuter ssh-keygen pour vérifier la signature : {exc}",
                code="SIGNATURE_INVALIDE",
                details={"binaire": bin_keygen},
            ) from exc

    stdout = res.stdout.decode("utf-8", errors="replace").strip()
    stderr = res.stderr.decode("utf-8", errors="replace").strip()
    if res.returncode != 0 or f'Good "{espace_noms}" signature' not in stdout:
        raise ErreurSignature(
            f"Vérification de la signature échouée : {stderr or stdout or f'code {res.returncode}'}",
            code="SIGNATURE_INVALIDE",
            details={
                "code_retour": res.returncode,
                "stdout": stdout[:400],
                "stderr": stderr[:400],
                "principal": princ_eff,
                "espace_noms": espace_noms,
            },
        )

    corresp = _REGEX_EMPREINTE.search(stdout)
    empreinte = corresp.group(1) if corresp else None
    return {
        "valide": True,
        "principal": princ_eff,
        "espace_noms": espace_noms,
        "empreinte_cle": empreinte,
        "verify_time": verify_time,
        "verifie_le_utc": horodatage_utc_iso(),
    }


def signer_decision(
    *,
    commande_id: str,
    passe: int,
    depot: str,
    base_sha: str,
    head_sha: str,
    config: Config | None = None,
    binaire_signataire: str | None = None,
    binaire_ssh_keygen: str | None = None,
    cle_publique: Path | None = None,
    principal: str | None = None,
    delai_s: float | None = None,
    ts_utc: str | None = None,
) -> dict[str, Any]:
    """Signe la décision d'acceptation via le signataire configuré (délai 60 s, killpg) et la vérifie."""
    bin_sign, bin_keygen, cle_eff, princ_eff, delai_eff = _resoudre_params_signature(
        config,
        binaire_signataire=binaire_signataire,
        binaire_ssh_keygen=binaire_ssh_keygen,
        cle_publique=cle_publique,
        principal=principal,
        delai_s=delai_s,
    )
    # Vérifier la clé publique avant même d'invoquer le signataire (Touch ID)
    _lire_cle_publique_ssh(cle_eff)

    objet = construire_objet_decision(
        commande_id=commande_id,
        passe=passe,
        depot=depot,
        base_sha=base_sha,
        head_sha=head_sha,
        decision=DECISION_ACCEPTER,
        ts_utc=ts_utc,
    )
    message = serialiser_decision_canonique(objet)

    cmd = [
        bin_sign,
        "-Y",
        "sign",
        "-U",
        "-n",
        ESPACE_NOMS_SIGNATURE,
        "-f",
        str(cle_eff),
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise ErreurSignature(
            f"Impossible de lancer le signataire ({bin_sign}) : {exc}",
            code="SIGNATURE_REFUSEE",
            details={"binaire": bin_sign},
        ) from exc

    try:
        stdout_b, stderr_b = proc.communicate(input=message, timeout=delai_eff)
    except subprocess.TimeoutExpired as exc:
        _tuer_groupe(proc.pid)
        try:
            proc.communicate(timeout=2)
        except (OSError, subprocess.SubprocessError):
            proc.wait()
        raise ErreurSignature(
            f"Signature expirée après {delai_eff:g} s (processus et groupe arrêtés)",
            code="SIGNATURE_DELAI_DEPASSE",
            details={"delai_s": delai_eff, "commande_id": commande_id},
        ) from exc
    except BaseException:
        if proc.poll() is None:
            _tuer_groupe(proc.pid)
            proc.wait()
        raise

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise ErreurSignature(
            f"Signature refusée ou annulée (code {proc.returncode}) : {stderr or 'aucun détail'}",
            code="SIGNATURE_REFUSEE",
            details={
                "code_retour": proc.returncode,
                "stderr": stderr[:500],
                "commande_id": commande_id,
            },
        )

    if _ENTETE_SIGNATURE_SSH not in stdout or _PIED_SIGNATURE_SSH not in stdout:
        raise ErreurSignature(
            "Le signataire n'a pas renvoyé une signature SSH valide",
            code="SIGNATURE_INVALIDE",
            details={"stdout": stdout[:300], "stderr": stderr[:300]},
        )

    signature_armuree = stdout + "\n"
    verif = verifier_signature(
        objet,
        signature_armuree,
        config=config,
        cle_publique=cle_eff,
        principal=princ_eff,
        binaire_ssh_keygen=bin_keygen,
        espace_noms=ESPACE_NOMS_SIGNATURE,
    )

    return {
        "schema_version": SCHEMA_SIGNATURE_VERSION,
        "espace_noms": ESPACE_NOMS_SIGNATURE,
        "principal": princ_eff,
        "empreinte_cle": verif["empreinte_cle"],
        "objet": objet,
        "message_canonique": message.decode("utf-8"),
        "signature": signature_armuree,
        "verifie_le_utc": verif["verifie_le_utc"],
    }


def verifier_enregistrement_signature(
    enregistrement: dict[str, Any],
    *,
    config: Config | None = None,
    commande_id_attendu: str | None = None,
    depot_attendu: str | None = None,
    head_sha_attendu: str | None = None,
    passe_attendue: int | None = None,
) -> dict[str, Any]:
    """Re-vérifie un enregistrement de signature persisté (reprise / `push_en_attente`)."""
    if not isinstance(enregistrement, dict):
        raise ErreurSignature(
            "Enregistrement de signature absent ou invalide",
            code="SIGNATURE_INVALIDE",
        )
    objet = enregistrement.get("objet")
    signature = enregistrement.get("signature")
    if not isinstance(objet, dict) or not isinstance(signature, str):
        raise ErreurSignature(
            "Enregistrement de signature incomplet",
            code="SIGNATURE_INVALIDE",
        )
    if objet.get("decision") != DECISION_ACCEPTER:
        raise ErreurSignature(
            "La signature ne porte pas sur une décision d'acceptation",
            code="SIGNATURE_INVALIDE",
            details={"decision": objet.get("decision")},
        )
    if commande_id_attendu is not None and objet.get("commande_id") != commande_id_attendu:
        raise ErreurSignature(
            "La signature ne correspond pas à la commande attendue",
            code="SIGNATURE_INVALIDE",
            details={"attendu": commande_id_attendu, "recu": objet.get("commande_id")},
        )
    if depot_attendu is not None and objet.get("depot") != depot_attendu:
        raise ErreurSignature(
            "La signature ne correspond pas au dépôt attendu",
            code="SIGNATURE_INVALIDE",
            details={"attendu": depot_attendu, "recu": objet.get("depot")},
        )
    if head_sha_attendu is not None and objet.get("head_sha") != head_sha_attendu:
        raise ErreurSignature(
            "La signature ne correspond pas au head_sha livré",
            code="SIGNATURE_INVALIDE",
            details={"attendu": head_sha_attendu, "recu": objet.get("head_sha")},
        )
    if passe_attendue is not None and objet.get("passe") != passe_attendue:
        raise ErreurSignature(
            "La signature ne correspond pas au numéro de passe",
            code="SIGNATURE_INVALIDE",
            details={"attendu": passe_attendue, "recu": objet.get("passe")},
        )
    return verifier_signature(objet, signature, config=config)
