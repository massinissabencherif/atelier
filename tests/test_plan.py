"""Tests TDD pour plan.py (schéma v1 et validateur strict de sécurité)."""

from __future__ import annotations

from pathlib import Path

import pytest

from atelier.config import Config, DepotDeclare, LimitesDepot
from atelier.erreurs import PlanInvalide
from atelier.plan import SCHEMA_PLAN_VERSION, schema_plan_json, valider_plan


def _config_test(tmp_path: Path) -> Config:
    depot_dir = tmp_path / "mon-depot"
    (depot_dir / "src").mkdir(parents=True)
    (depot_dir / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (depot_dir / "tests").mkdir()
    depot = DepotDeclare(
        nom="trone",
        chemin=depot_dir.resolve(),
        visibilite="public",
        tests={"unit": "pytest -q", "complet": "pytest -v"},
        image="enclume-python",
        reseau="paquets",
        limites=LimitesDepot(),
        cartouche="tests-python",
    )
    return Config(
        dossier_commandes=tmp_path / "commandes",
        chemin_archives=tmp_path / "archives",
        hub=tmp_path / "hub",
        binaire_claude="claude",
        url_vigie="http://127.0.0.1:8765/api/usage",
        fichier_depots=tmp_path / "depots.toml",
        fichier_idees=tmp_path / "idees.jsonl",
        delai_architecte_s=300,
        bail_duree_s=120,
        depots={"trone": depot},
        cartouches_connues=("tests-python",),
    )


def _plan_valide(**surcharges: object) -> dict:
    base: dict = {
        "schema_version": SCHEMA_PLAN_VERSION,
        "depot": "trone",
        "taille": "petite",
        "tests": "unit",
        "cartouche": "tests-python",
        "taches": [
            {
                "titre": "Ajouter un bouton",
                "agent": "antigravity",
                "consigne": "Implémenter le bouton dans src/app.py",
                "fichiers_autorises": ["src/app.py", "tests/**"],
                "delai": 30,
            }
        ],
    }
    base.update(surcharges)
    return base


class TestValiderPlan:
    def test_plan_valide_accepte(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        plan = _plan_valide()
        valide = valider_plan(plan, cfg, depot_attendu="trone")
        assert valide["depot"] == "trone"
        assert valide["taille"] == "petite"
        assert len(valide["taches"]) == 1

    def test_plan_sans_cartouche_accepte(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        valide = valider_plan(_plan_valide(cartouche=None), cfg)
        assert valide["cartouche"] is None

        plan_sans_cle = _plan_valide()
        del plan_sans_cle["cartouche"]
        valide_sans_cle = valider_plan(plan_sans_cle, cfg)
        assert valide_sans_cle["cartouche"] is None

    def test_plan_6_taches_accepte_7_taches_refuse(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        tache = {
            "titre": "Tâche",
            "agent": "codex",
            "consigne": "Faire la tâche",
            "fichiers_autorises": ["src/app.py"],
            "delai": 15,
        }
        assert len(valider_plan(_plan_valide(taches=[tache] * 6), cfg)["taches"]) == 6

        with pytest.raises(PlanInvalide) as exc:
            valider_plan(_plan_valide(taches=[tache] * 7), cfg)
        assert exc.value.code == "PLAN_INVALIDE"

        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(taches=[]), cfg)

    @pytest.mark.parametrize(
        "chemin_interdit",
        [
            "../hors-depot.py",
            "src/../../etc/passwd",
            "/etc/passwd",
            "~/.ssh/id_ed25519",
            "src\\windows.py",
            ".",
            "",
            ".env",
            "sous/.env.local",
            ".git/config",
        ],
    )
    def test_chemins_interdits_refuses(self, tmp_path: Path, chemin_interdit: str) -> None:
        cfg = _config_test(tmp_path)
        plan = _plan_valide()
        plan["taches"][0]["fichiers_autorises"] = [chemin_interdit]
        with pytest.raises(PlanInvalide) as exc:
            valider_plan(plan, cfg)
        assert exc.value.code == "PLAN_INVALIDE"

    def test_lien_symbolique_fichier_et_dossier_refuses(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        depot_dir = cfg.depots["trone"].chemin
        cible_externe = tmp_path / "secret.txt"
        cible_externe.write_text("confidentiel", encoding="utf-8")

        # Lien symbolique direct sur un fichier
        (depot_dir / "src" / "lien.py").symlink_to(cible_externe)
        plan1 = _plan_valide()
        plan1["taches"][0]["fichiers_autorises"] = ["src/lien.py"]
        with pytest.raises(PlanInvalide):
            valider_plan(plan1, cfg)

        # Lien symbolique sur un dossier intermédiaire
        dossier_ext = tmp_path / "ext"
        dossier_ext.mkdir()
        (depot_dir / "lien_dir").symlink_to(dossier_ext)
        plan2 = _plan_valide()
        plan2["taches"][0]["fichiers_autorises"] = ["lien_dir/nouveau.py"]
        with pytest.raises(PlanInvalide):
            valider_plan(plan2, cfg)

        # Glob qui passe par un dossier lien symbolique
        plan3 = _plan_valide()
        plan3["taches"][0]["fichiers_autorises"] = ["lien_dir/**"]
        with pytest.raises(PlanInvalide):
            valider_plan(plan3, cfg)

    def test_agent_inconnu_refuse(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        plan = _plan_valide()
        plan["taches"][0]["agent"] = "claude"
        with pytest.raises(PlanInvalide):
            valider_plan(plan, cfg)

    def test_test_non_declare_refuse(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(tests="pytest -q && echo pwn"), cfg)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(tests="inconnu"), cfg)

    def test_depot_inconnu_ou_different_refuse(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(depot="autre"), cfg)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(depot="trone"), cfg, depot_attendu="autre")

    def test_cartouche_inconnue_refusee(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(cartouche="cartouche-pirate"), cfg)

    @pytest.mark.parametrize("delai_invalide", [0, -5, 91, 120, True, "30", 15.5])
    def test_delai_invalide_refuse(self, tmp_path: Path, delai_invalide: object) -> None:
        cfg = _config_test(tmp_path)
        plan = _plan_valide()
        plan["taches"][0]["delai"] = delai_invalide
        with pytest.raises(PlanInvalide):
            valider_plan(plan, cfg)

    def test_taille_et_schema_version_invalides_refuses(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(taille="enorme"), cfg)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(schema_version=2), cfg)
        with pytest.raises(PlanInvalide):
            valider_plan(_plan_valide(champ_en_trop=1), cfg)

    def test_schema_plan_json_contient_contraintes(self, tmp_path: Path) -> None:
        cfg = _config_test(tmp_path)
        schema = schema_plan_json(cfg.depots["trone"], cfg.cartouches_connues)
        assert schema["properties"]["depot"]["const"] == "trone"
        assert set(schema["properties"]["tests"]["enum"]) == {"unit", "complet"}
        assert schema["properties"]["taches"]["maxItems"] == 6
        assert schema["properties"]["taches"]["items"]["properties"]["delai"]["maximum"] == 90
        assert "cartouche" in schema["properties"]
        assert "cartouche" not in schema["required"]
        assert set(schema["required"]) == {"schema_version", "depot", "taille", "tests", "taches"}
