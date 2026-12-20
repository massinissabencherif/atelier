"""Tests TDD pour signature.py : vraie clé ed25519 temporaire, signature/vérification réelles, refus et délai."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from atelier.config import Config, charger_config
from atelier.erreurs import ErreurSignature
from atelier.signature import (
    ESPACE_NOMS_SIGNATURE,
    construire_objet_decision,
    serialiser_decision_canonique,
    signer_decision,
    verifier_enregistrement_signature,
    verifier_signature,
)


def generer_cle_ed25519(dossier: Path, nom: str = "id_ed25519") -> tuple[Path, Path]:
    """Génère une vraie paire de clés SSH ed25519 temporaire."""
    privee = dossier / nom
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(privee)],
        stdin=subprocess.DEVNULL,
        check=True,
    )
    publique = dossier / f"{nom}.pub"
    return privee, publique


def creer_faux_signataire(
    dossier: Path,
    *,
    cle_privee: Path,
    cle_publique_attendue: Path,
    mode: str = "ok",
    sommeil_s: float = 0.0,
    trace_path: Path | None = None,
    pid_enfant_path: Path | None = None,
) -> Path:
    """Crée un faux `forge-signer` qui vérifie les options exactes et signe réellement avec ssh-keygen."""
    script = f"""#!{sys.executable}
import json
import os
import subprocess
import sys
import time
from pathlib import Path

argv = sys.argv[1:]
msg = sys.stdin.buffer.read()

attendu = [
    "-Y",
    "sign",
    "-U",
    "-n",
    {ESPACE_NOMS_SIGNATURE!r},
    "-f",
    str(Path({str(cle_publique_attendue)!r}).resolve()),
]
if argv != attendu:
    print(f"ARGS_INVALIDES: recu={{argv!r}} attendu={{attendu!r}}", file=sys.stderr)
    sys.exit(99)

trace = {str(trace_path)!r} if {trace_path is not None!r} else None
if trace:
    with open(trace, "a", encoding="utf-8") as f:
        f.write(json.dumps({{"argv": argv, "message": msg.decode("utf-8"), "len": len(msg)}}) + "\\n")

mode = {mode!r}
if mode == "refus":
    print("Touch ID annulé par l'utilisateur", file=sys.stderr)
    sys.exit(1)

if mode == "delai":
    # Lance un processus enfant dans le même groupe pour vérifier que tout le groupe est tué
    enfant = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pid_path = {str(pid_enfant_path)!r} if {pid_enfant_path is not None!r} else None
    if pid_path:
        Path(pid_path).write_text(str(enfant.pid), encoding="utf-8")
    time.sleep({float(sommeil_s) or 30.0})
    sys.exit(0)

if mode == "mauvaise_signature":
    sys.stdout.write("-----BEGIN SSH SIGNATURE-----\\nAAAA\\n-----END SSH SIGNATURE-----\\n")
    sys.exit(0)

res = subprocess.run(
    ["ssh-keygen", "-Y", "sign", "-n", {ESPACE_NOMS_SIGNATURE!r}, "-f", {str(cle_privee)!r}],
    input=msg,
    capture_output=True,
    check=False,
)
sys.stdout.buffer.write(res.stdout)
sys.stderr.buffer.write(res.stderr)
sys.exit(res.returncode)
"""
    binaire = dossier / f"faux-forge-signer-{mode}"
    binaire.write_text(script, encoding="utf-8")
    binaire.chmod(0o755)
    return binaire


def _processus_vivant_simple(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    res = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    etat = res.stdout.strip()
    return bool(etat) and not etat.startswith("Z")


class TestSignatureDecision:
    def test_signature_et_verification_reelles_ed25519(self, tmp_path: Path) -> None:
        privee, publique = generer_cle_ed25519(tmp_path)
        trace = tmp_path / "trace_signer.jsonl"
        signataire = creer_faux_signataire(
            tmp_path,
            cle_privee=privee,
            cle_publique_attendue=publique,
            trace_path=trace,
        )

        cfg_toml = tmp_path / "config.toml"
        cfg_toml.write_text(
            f"""
binaire_signataire = "{signataire}"
cle_publique_signature = "{publique}"
principal_signature = "massi@forge"
delai_signature_s = 15
""",
            encoding="utf-8",
        )
        cfg = charger_config(cfg_toml)

        rec = signer_decision(
            commande_id="20261220-test-abc123",
            passe=1,
            depot="trone",
            base_sha="a" * 40,
            head_sha="b" * 40,
            config=cfg,
            ts_utc="2026-12-20T02:30:00Z",
        )

        assert rec["espace_noms"] == "forge-atelier"
        assert rec["principal"] == "massi@forge"
        assert rec["empreinte_cle"] and rec["empreinte_cle"].startswith("SHA256:")
        assert rec["objet"] == {
            "schema_version": 1,
            "commande_id": "20261220-test-abc123",
            "passe": 1,
            "depot": "trone",
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "decision": "accepter",
            "ts_utc": "2026-12-20T02:30:00Z",
        }
        # JSON canonique sans saut de ligne final
        assert not rec["message_canonique"].endswith("\n")
        assert rec["message_canonique"] == serialiser_decision_canonique(rec["objet"]).decode("utf-8")

        # Vérifier la trace reçue par forge-signer
        lignes = [json.loads(l) for l in trace.read_text(encoding="utf-8").splitlines()]
        assert len(lignes) == 1
        assert lignes[0]["message"] == rec["message_canonique"]
        assert not lignes[0]["message"].endswith("\n")

        # Re-vérification indépendante réussie
        verif = verifier_enregistrement_signature(
            rec,
            config=cfg,
            commande_id_attendu="20261220-test-abc123",
            depot_attendu="trone",
            head_sha_attendu="b" * 40,
            passe_attendue=1,
        )
        assert verif["valide"] is True
        assert verif["verify_time"] == "20261220023000Z"

    def test_verification_refuse_objet_altere_ou_mauvaise_cle(self, tmp_path: Path) -> None:
        privee, publique = generer_cle_ed25519(tmp_path, "cle1")
        _privee2, publique2 = generer_cle_ed25519(tmp_path, "cle2")
        signataire = creer_faux_signataire(
            tmp_path,
            cle_privee=privee,
            cle_publique_attendue=publique,
        )
        rec = signer_decision(
            commande_id="cmd-1",
            passe=2,
            depot="trone",
            base_sha="1" * 40,
            head_sha="2" * 40,
            binaire_signataire=str(signataire),
            cle_publique=publique,
            principal="massi@forge",
        )

        # Altération de head_sha -> refusée
        objet_altere = dict(rec["objet"], head_sha="3" * 40)
        with pytest.raises(ErreurSignature) as exc1:
            verifier_signature(
                objet_altere,
                rec["signature"],
                cle_publique=publique,
                principal="massi@forge",
            )
        assert exc1.value.code == "SIGNATURE_INVALIDE"

        # Autre clé publique -> refusée
        with pytest.raises(ErreurSignature) as exc2:
            verifier_signature(
                rec["objet"],
                rec["signature"],
                cle_publique=publique2,
                principal="massi@forge",
            )
        assert exc2.value.code == "SIGNATURE_INVALIDE"

        # Autre espace de noms -> refusé
        with pytest.raises(ErreurSignature) as exc3:
            verifier_signature(
                rec["objet"],
                rec["signature"],
                cle_publique=publique,
                principal="massi@forge",
                espace_noms="autre-espace",
            )
        assert exc3.value.code == "SIGNATURE_INVALIDE"

    def test_signature_refusee_leve_erreur(self, tmp_path: Path) -> None:
        privee, publique = generer_cle_ed25519(tmp_path)
        signataire = creer_faux_signataire(
            tmp_path,
            cle_privee=privee,
            cle_publique_attendue=publique,
            mode="refus",
        )
        with pytest.raises(ErreurSignature) as exc:
            signer_decision(
                commande_id="cmd-refus",
                passe=1,
                depot="trone",
                base_sha="a" * 40,
                head_sha="b" * 40,
                binaire_signataire=str(signataire),
                cle_publique=publique,
                principal="massi@forge",
            )
        assert exc.value.code == "SIGNATURE_REFUSEE"
        assert "Touch ID annulé" in exc.value.message

    def test_signature_delai_depasse_tue_tout_le_groupe(self, tmp_path: Path) -> None:
        privee, publique = generer_cle_ed25519(tmp_path)
        pid_enfant_path = tmp_path / "enfant.pid"
        signataire = creer_faux_signataire(
            tmp_path,
            cle_privee=privee,
            cle_publique_attendue=publique,
            mode="delai",
            sommeil_s=30.0,
            pid_enfant_path=pid_enfant_path,
        )
        with pytest.raises(ErreurSignature) as exc:
            signer_decision(
                commande_id="cmd-timeout",
                passe=1,
                depot="trone",
                base_sha="a" * 40,
                head_sha="b" * 40,
                binaire_signataire=str(signataire),
                cle_publique=publique,
                principal="massi@forge",
                delai_s=1.0,
            )
        assert exc.value.code == "SIGNATURE_DELAI_DEPASSE"
        # Vérifier que le sous-processus enfant du groupe a bien été tué
        assert pid_enfant_path.is_file()
        pid_enfant = int(pid_enfant_path.read_text(encoding="utf-8").strip())
        echeance = time.monotonic() + 2.0
        while time.monotonic() < echeance and _processus_vivant_simple(pid_enfant):
            time.sleep(0.05)
        assert not _processus_vivant_simple(pid_enfant)

    def test_signature_non_configuree_leve_erreur(self, tmp_path: Path) -> None:
        cfg_toml = tmp_path / "config.toml"
        cfg_toml.write_text("", encoding="utf-8")
        cfg = charger_config(cfg_toml)
        with pytest.raises(ErreurSignature) as exc:
            signer_decision(
                commande_id="cmd-nocfg",
                passe=1,
                depot="trone",
                base_sha="a" * 40,
                head_sha="b" * 40,
                config=cfg,
            )
        assert exc.value.code == "SIGNATURE_NON_CONFIGUREE"
