"""Tests TDD pour atelier.branches (atelier/<id>, périmètre, descendance, CAS git update-ref)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from atelier.branches import (
    avancer_branche_commande,
    creer_branche_commande,
    motif_autorise_correspond,
    resoudre_ref,
    tete_main,
)
from atelier.erreurs import ErreurBranche


def _git(depot: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(depot), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _creer_depot_git(tmp_path: Path) -> Path:
    depot = tmp_path / "depot"
    depot.mkdir()
    _git(depot, "init", "-b", "main")
    _git(depot, "config", "user.email", "test@atelier.local")
    _git(depot, "config", "user.name", "Test Atelier")
    _git(depot, "config", "commit.gpgsign", "false")
    _git(depot, "config", "tag.gpgsign", "false")
    (depot / "src").mkdir()
    (depot / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (depot / "tests").mkdir()
    (depot / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (depot / "README.md").write_text("# Depot\n", encoding="utf-8")
    (depot / "secrets.txt").write_text("ne pas toucher\n", encoding="utf-8")
    _git(depot, "add", ".")
    _git(depot, "commit", "-m", "init")
    return depot


def _creer_branche_agent(
    depot: Path,
    depuis_ref: str,
    nom_branche: str,
    modifications: dict[str, str],
    *,
    supprimer: list[str] = (),
    renommer: tuple[str, str] | None = None,
    symlink: tuple[str, str] | None = None,
    sous_module: str | None = None,
) -> str:
    """Crée un commit sur `nom_branche` depuis `depuis_ref` dans un worktree temporaire (sans toucher main)."""
    wt = depot.parent / f"wt-{nom_branche.replace('/', '-')}"
    _git(depot, "worktree", "add", "-b", nom_branche, str(wt), depuis_ref)
    try:
        for rel, contenu in modifications.items():
            cible = wt / rel
            cible.parent.mkdir(parents=True, exist_ok=True)
            cible.write_text(contenu, encoding="utf-8")
        for rel in supprimer:
            (wt / rel).unlink()
        if renommer is not None:
            ancien, nouveau = renommer
            cible = wt / nouveau
            cible.parent.mkdir(parents=True, exist_ok=True)
            (wt / ancien).rename(cible)
        if symlink is not None:
            lien_rel, cible_lien = symlink
            lien = wt / lien_rel
            lien.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(cible_lien, lien)
        _git(wt, "add", "-A")
        if sous_module is not None:
            # Un gitlink (mode 160000) suffit à simuler un sous-module sans réseau ni dépôt externe.
            sha_gitlink = _git(wt, "rev-parse", "HEAD")
            _git(wt, "update-index", "--add", "--cacheinfo", f"160000,{sha_gitlink},{sous_module}")
        _git(wt, "commit", "-m", f"travail {nom_branche}")
        return _git(wt, "rev-parse", "HEAD")
    finally:
        _git(depot, "worktree", "remove", "--force", str(wt))


class TestMotifsAutorises:
    def test_correspondance_strictement_ancree(self) -> None:
        assert motif_autorise_correspond("README.md", "README.md") is True
        assert motif_autorise_correspond("docs/README.md", "README.md") is False
        assert motif_autorise_correspond("src/app.py", "src/**") is True
        assert motif_autorise_correspond("src/sub/mod.py", "src/**") is True
        assert motif_autorise_correspond("autre/src/app.py", "src/**") is False
        assert motif_autorise_correspond("tests/test_a.py", "tests/**") is True
        assert motif_autorise_correspond("tests/sub/test_b.py", "tests/**") is True
        assert motif_autorise_correspond("other/tests/test_a.py", "tests/**") is False
        assert motif_autorise_correspond("src/a.py", "src/*.py") is True
        assert motif_autorise_correspond("src/sub/a.py", "src/*.py") is False
        assert motif_autorise_correspond("src/test_a.py", "src/**/test_*.py") is True
        assert motif_autorise_correspond("src/x/y/test_a.py", "src/**/test_*.py") is True
        assert motif_autorise_correspond("../hors.py", "**") is False
        assert motif_autorise_correspond("/abs.py", "**") is False


class TestBranchesCommande:
    def test_creer_et_avancer_branche_autorisee(self, tmp_path: Path) -> None:
        depot = _creer_depot_git(tmp_path)
        sha_main = tete_main(depot)

        nom, sha0 = creer_branche_commande(depot, "cmd-1")
        assert nom == "atelier/cmd-1"
        assert sha0 == sha_main

        # Second appel idempotent ne bouge rien
        assert creer_branche_commande(depot, "cmd-1") == ("atelier/cmd-1", sha_main)

        sha_agent = _creer_branche_agent(
            depot,
            "atelier/cmd-1",
            "ia/antigravity/tache-1",
            {"src/app.py": "x = 2\n", "tests/test_new.py": "def test_2(): assert 1\n"},
        )
        res = avancer_branche_commande(
            depot,
            "cmd-1",
            ancien_sha_attendu=sha0,
            nouvelle_ref="ia/antigravity/tache-1",
            fichiers_autorises=["src/app.py", "tests/**"],
        )
        assert res.ancien_sha == sha0
        assert res.nouveau_sha == sha_agent
        assert set(res.fichiers_modifies) == {"src/app.py", "tests/test_new.py"}
        assert resoudre_ref(depot, "refs/heads/atelier/cmd-1") == sha_agent
        # main reste totalement intact
        assert tete_main(depot) == sha_main

    def test_branche_preexistante_doit_pointer_exactement_sur_base_attendue(self, tmp_path: Path) -> None:
        depot = _creer_depot_git(tmp_path)
        sha_main = tete_main(depot)
        sha_intrus = _creer_branche_agent(
            depot,
            sha_main,
            "ia/antigravity/intrus",
            {"src/app.py": "x = 999\n"},
        )
        _git(depot, "update-ref", "refs/heads/atelier/cmd-preexistante", sha_intrus)

        with pytest.raises(ErreurBranche) as exc:
            creer_branche_commande(depot, "cmd-preexistante", base_sha=sha_main)

        assert exc.value.code == "BRANCHE_COURSE"
        assert resoudre_ref(depot, "refs/heads/atelier/cmd-preexistante") == sha_intrus
        assert tete_main(depot) == sha_main

    def test_delegation_hors_fichiers_autorises_echoue_sans_avancer(self, tmp_path: Path) -> None:
        depot = _creer_depot_git(tmp_path)
        _, sha0 = creer_branche_commande(depot, "cmd-2")

        _creer_branche_agent(
            depot,
            "atelier/cmd-2",
            "ia/antigravity/hors-scope",
            {"src/app.py": "x = 2\n", "secrets.txt": "modifie!\n"},
        )
        with pytest.raises(ErreurBranche) as exc:
            avancer_branche_commande(
                depot,
                "cmd-2",
                ancien_sha_attendu=sha0,
                nouvelle_ref="ia/antigravity/hors-scope",
                fichiers_autorises=["src/app.py", "tests/**"],
            )
        assert exc.value.code == "FICHIERS_HORS_PERIMETRE"
        assert "secrets.txt" in exc.value.details["hors_perimetre"]
        # La branche n'a pas avancé d'un millimètre
        assert resoudre_ref(depot, "refs/heads/atelier/cmd-2") == sha0

    def test_lien_symbolique_refuse_sans_avancer(self, tmp_path: Path) -> None:
        depot = _creer_depot_git(tmp_path)
        _, sha0 = creer_branche_commande(depot, "cmd-sym")

        _creer_branche_agent(
            depot,
            "atelier/cmd-sym",
            "ia/antigravity/symlink",
            {},
            symlink=("src/lien.py", "/etc/passwd"),
        )
        with pytest.raises(ErreurBranche) as exc:
            avancer_branche_commande(
                depot,
                "cmd-sym",
                ancien_sha_attendu=sha0,
                nouvelle_ref="ia/antigravity/symlink",
                fichiers_autorises=["src/**"],
            )
        assert exc.value.code == "LIEN_SYMBOLIQUE_INTERDIT"
        assert resoudre_ref(depot, "refs/heads/atelier/cmd-sym") == sha0

    @pytest.mark.parametrize(
        ("commande_id", "kwargs", "chemin_interdit", "code_attendu"),
        [
            ("cmd-rename", {"renommer": ("secrets.txt", "src/secret.py")}, "secrets.txt", "FICHIERS_HORS_PERIMETRE"),
            ("cmd-delete", {"supprimer": ["secrets.txt"]}, "secrets.txt", "FICHIERS_HORS_PERIMETRE"),
            ("cmd-symlink-hors", {"symlink": ("hors/lien", "/etc/passwd")}, "hors/lien", "LIEN_SYMBOLIQUE_INTERDIT"),
            ("cmd-submodule", {"sous_module": "vendor/externe"}, "vendor/externe", "FICHIERS_HORS_PERIMETRE"),
        ],
    )
    def test_operation_git_hors_fichiers_autorises_refusee_sans_avancer(
        self,
        tmp_path: Path,
        commande_id: str,
        kwargs: dict[str, object],
        chemin_interdit: str,
        code_attendu: str,
    ) -> None:
        depot = _creer_depot_git(tmp_path)
        _, sha0 = creer_branche_commande(depot, commande_id)
        branche_agent = f"ia/antigravity/{commande_id}"
        _creer_branche_agent(depot, sha0, branche_agent, {}, **kwargs)

        with pytest.raises(ErreurBranche) as exc:
            avancer_branche_commande(
                depot,
                commande_id,
                ancien_sha_attendu=sha0,
                nouvelle_ref=branche_agent,
                fichiers_autorises=["src/**"],
            )

        assert exc.value.code == code_attendu
        assert chemin_interdit in str(exc.value.details)
        assert resoudre_ref(depot, f"refs/heads/atelier/{commande_id}") == sha0

    def test_branche_divergente_refusee_sans_avancer(self, tmp_path: Path) -> None:
        depot = _creer_depot_git(tmp_path)
        _, sha0 = creer_branche_commande(depot, "cmd-div")

        # Avancer atelier/cmd-div à un commit 1
        sha1 = _creer_branche_agent(
            depot, "atelier/cmd-div", "ia/antigravity/t1", {"src/app.py": "x = 2\n"}
        )
        avancer_branche_commande(
            depot, "cmd-div", ancien_sha_attendu=sha0, nouvelle_ref=sha1, fichiers_autorises=["src/**"]
        )

        # Une autre branche part de sha0 (et non de sha1) → divergente !
        _creer_branche_agent(
            depot, sha0, "ia/codex/divergente", {"src/autre.py": "y = 1\n"}
        )
        with pytest.raises(ErreurBranche) as exc:
            avancer_branche_commande(
                depot,
                "cmd-div",
                ancien_sha_attendu=sha1,
                nouvelle_ref="ia/codex/divergente",
                fichiers_autorises=["src/**"],
            )
        assert exc.value.code == "BRANCHE_DIVERGENTE"
        assert resoudre_ref(depot, "refs/heads/atelier/cmd-div") == sha1

    def test_course_sur_atelier_id_refusee_par_cas(self, tmp_path: Path) -> None:
        """Critère d'acceptation : la tête de atelier/<id> a bougé entre-temps → refus CAS."""
        depot = _creer_depot_git(tmp_path)
        _, sha0 = creer_branche_commande(depot, "cmd-race")

        # Deux agents partent tous deux de sha0
        sha_a = _creer_branche_agent(
            depot, sha0, "ia/antigravity/a", {"src/app.py": "x = 10\n"}
        )
        sha_b = _creer_branche_agent(
            depot, sha0, "ia/antigravity/b", {"src/app.py": "x = 20\n"}
        )

        # Agent A avance atelier/cmd-race en premier (sha0 -> sha_a)
        avancer_branche_commande(
            depot, "cmd-race", ancien_sha_attendu=sha0, nouvelle_ref=sha_a, fichiers_autorises=["src/**"]
        )
        assert resoudre_ref(depot, "refs/heads/atelier/cmd-race") == sha_a

        # Agent B tente d'avancer avec ancien_sha_attendu=sha0 → refusé par git update-ref CAS !
        with pytest.raises(ErreurBranche) as exc:
            avancer_branche_commande(
                depot,
                "cmd-race",
                ancien_sha_attendu=sha0,
                nouvelle_ref=sha_b,
                fichiers_autorises=["src/**"],
            )
        assert exc.value.code == "BRANCHE_COURSE"
        assert resoudre_ref(depot, "refs/heads/atelier/cmd-race") == sha_a

    def test_ref_git_commencant_par_tiret_refusee(self, tmp_path: Path) -> None:
        depot = _creer_depot_git(tmp_path)
        with pytest.raises(ErreurBranche) as exc:
            resoudre_ref(depot, "--all")
        assert exc.value.code == "REF_INVALIDE"
