"""Tests TDD pour config.py et etats.py."""

from __future__ import annotations

from pathlib import Path

import pytest

from atelier.config import DepotDeclare, charger_config, charger_depots
from atelier.erreurs import ConfigurationInvalide, TransitionInterdite
from atelier.etats import (
    ETATS_ACTIFS,
    ETATS_FINAUX,
    ETATS_INITIAUX,
    TRANSITIONS,
    Etat,
    transition_autorisee,
    transitions_possibles,
    valider_transition,
)


def _ecrire_depots(chemin: Path, contenu: str) -> Path:
    chemin.write_text(contenu, encoding="utf-8")
    return chemin


class TestConfig:
    def test_charger_config_via_variable_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.trone]
chemin = "{tmp_path / 'trone'}"
visibilite = "public"
image = "enclume-python"
reseau = "paquets"
cartouche = "tests-python"

[depots.trone.tests]
unit = "pytest -q"

[depots.trone.limites]
duree_s = 300
memoire_mo = 1024
cpus = 1.5
""",
        )
        cfg_toml = tmp_path / "config.toml"
        cfg_toml.write_text(
            f"""
dossier_commandes = "{tmp_path / 'commandes'}"
chemin_archives = "{tmp_path / 'archives'}"
hub = "{tmp_path / 'hub'}"
binaire_claude = "/usr/local/bin/claude"
url_vigie = "http://127.0.0.1:8765/api/usage"
fichier_depots = "{depots_toml}"
fichier_idees = "{tmp_path / 'idees.jsonl'}"
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("ATELIER_CONFIG", str(cfg_toml))

        cfg = charger_config()
        assert cfg.dossier_commandes == (tmp_path / "commandes").resolve()
        assert cfg.chemin_archives == (tmp_path / "archives").resolve()
        assert cfg.hub == (tmp_path / "hub").resolve()
        assert cfg.binaire_claude == "/usr/local/bin/claude"
        assert cfg.url_vigie == "http://127.0.0.1:8765/api/usage"
        assert "trone" in cfg.depots
        depot = cfg.depots["trone"]
        assert isinstance(depot, DepotDeclare)
        assert depot.visibilite == "public"
        assert depot.reseau == "paquets"
        assert depot.tests == {"unit": "pytest -q"}
        assert depot.limites.duree_s == 300
        assert depot.limites.memoire_mo == 1024
        assert depot.limites.cpus == 1.5
        assert depot.cartouche == "tests-python"
        assert "tests-python" in cfg.cartouches_connues

    def test_depot_prive_avec_reseau_paquets_refuse(self, tmp_path: Path) -> None:
        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.secret]
chemin = "{tmp_path / 'secret'}"
visibilite = "prive"
image = "enclume-python"
reseau = "paquets"

[depots.secret.tests]
unit = "pytest -q"
""",
        )
        with pytest.raises(ConfigurationInvalide) as exc:
            charger_depots(depots_toml)
        assert exc.value.code == "CONFIGURATION_INVALIDE"

    def test_depot_visibilite_accentuee_acceptee_avec_reseau_aucun(self, tmp_path: Path) -> None:
        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.interne]
chemin = "{tmp_path / 'interne'}"
visibilite = "privé"
image = "enclume-python"
reseau = "aucun"

[depots.interne.tests]
unit = "pytest -q"
""",
        )
        depots = charger_depots(depots_toml)
        assert depots["interne"].visibilite == "prive"
        assert depots["interne"].reseau == "aucun"

    def test_depot_sans_tests_refuse(self, tmp_path: Path) -> None:
        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.vide]
chemin = "{tmp_path / 'vide'}"
visibilite = "public"
image = "enclume-python"
reseau = "aucun"
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_toml)

    def test_depot_cle_inconnue_refusee(self, tmp_path: Path) -> None:
        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.trone]
chemin = "{tmp_path / 'trone'}"
visibilite = "public"
image = "enclume-python"
reseau = "aucun"
champ_inconnu = true

[depots.trone.tests]
unit = "pytest -q"
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_toml)

    def test_depot_limites_invalides_refusees(self, tmp_path: Path) -> None:
        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.trone]
chemin = "{tmp_path / 'trone'}"
visibilite = "public"
image = "enclume-python"
reseau = "aucun"

[depots.trone.tests]
unit = "pytest -q"

[depots.trone.limites]
duree_s = -10
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_toml)

    def test_config_cle_inconnue_refusee(self, tmp_path: Path) -> None:
        cfg_toml = tmp_path / "config.toml"
        cfg_toml.write_text('inconnue = "oui"\n', encoding="utf-8")
        with pytest.raises(ConfigurationInvalide):
            charger_config(cfg_toml)

    def test_config_url_vigie_invalide_refusee(self, tmp_path: Path) -> None:
        cfg_toml = tmp_path / "config.toml"
        cfg_toml.write_text('url_vigie = "ftp://127.0.0.1:8765"\n', encoding="utf-8")
        with pytest.raises(ConfigurationInvalide):
            charger_config(cfg_toml)

    def test_config_bail_grace_demarrage_s(self, tmp_path: Path) -> None:
        cfg_defaut = tmp_path / "defaut.toml"
        cfg_defaut.write_text("", encoding="utf-8")
        assert charger_config(cfg_defaut).bail_grace_demarrage_s == 30

        cfg_custom = tmp_path / "custom.toml"
        cfg_custom.write_text("bail_grace_demarrage_s = 45\n", encoding="utf-8")
        assert charger_config(cfg_custom).bail_grace_demarrage_s == 45

        cfg_invalide = tmp_path / "invalide.toml"
        cfg_invalide.write_text("bail_grace_demarrage_s = 0\n", encoding="utf-8")
        with pytest.raises(ConfigurationInvalide):
            charger_config(cfg_invalide)

    def test_config_parametres_signature(self, tmp_path: Path) -> None:
        cfg_ok = tmp_path / "sig_ok.toml"
        cle = tmp_path / "id_ed25519.pub"
        cfg_ok.write_text(
            f"""
binaire_signataire = "~/.local/bin/forge-signer"
cle_publique_signature = "{cle}"
principal_signature = "massi@forge"
delai_signature_s = 45
""",
            encoding="utf-8",
        )
        cfg = charger_config(cfg_ok)
        assert not cfg.binaire_signataire.startswith("~")
        assert cfg.binaire_signataire.endswith("/.local/bin/forge-signer")
        assert cfg.cle_publique_signature == cle.resolve()
        assert cfg.principal_signature == "massi@forge"
        assert cfg.delai_signature_s == 45

        cfg_princ_ko = tmp_path / "sig_ko.toml"
        cfg_princ_ko.write_text('principal_signature = "massi forge"\n', encoding="utf-8")
        with pytest.raises(ConfigurationInvalide):
            charger_config(cfg_princ_ko)

        cfg_delai_ko = tmp_path / "delai_ko.toml"
        cfg_delai_ko.write_text("delai_signature_s = 0\n", encoding="utf-8")
        with pytest.raises(ConfigurationInvalide):
            charger_config(cfg_delai_ko)


class TestEtats:
    def test_table_transitions_identique_conception_et_additif(self) -> None:
        """La table du code doit être strictement identique à la conception + additif 2026-12-18."""
        attendue: dict[Etat, frozenset[Etat]] = {
            Etat.SPEC_EN_COURS: frozenset(
                {Etat.SPEC_PROPOSEE, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.PLAN_EN_COURS: frozenset(
                {
                    Etat.EN_ATTENTE,
                    Etat.SPEC_EN_COURS,
                    Etat.ECHEC,
                    Etat.INTERROMPUE,
                    Etat.ANNULATION_DEMANDEE,
                }
            ),
            Etat.SPEC_PROPOSEE: frozenset({Etat.SPEC_EN_COURS, Etat.EN_ATTENTE, Etat.ABANDONNEE}),
            Etat.EN_ATTENTE: frozenset({Etat.EN_FABRICATION, Etat.ABANDONNEE}),
            Etat.EN_FABRICATION: frozenset(
                {
                    Etat.VERIFICATION,
                    Etat.EN_ATTENTE,
                    Etat.ECHEC,
                    Etat.INTERROMPUE,
                    Etat.ANNULATION_DEMANDEE,
                }
            ),
            Etat.ANNULATION_DEMANDEE: frozenset({Etat.ABANDONNEE}),
            Etat.VERIFICATION: frozenset(
                {Etat.LIVREE, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.LIVREE: frozenset({Etat.INTEGRATION, Etat.EN_ATTENTE, Etat.ABANDONNEE}),
            Etat.INTEGRATION: frozenset(
                {Etat.ACCEPTEE, Etat.CONFLIT, Etat.PUSH_EN_ATTENTE, Etat.INTERROMPUE, Etat.ECHEC}
            ),
            Etat.PUSH_EN_ATTENTE: frozenset(
                {Etat.ACCEPTEE, Etat.CONFLIT, Etat.ECHEC, Etat.ABANDONNEE}
            ),
            Etat.CONFLIT: frozenset({Etat.EN_ATTENTE, Etat.ABANDONNEE}),
            Etat.INTERROMPUE: frozenset(
                {
                    Etat.SPEC_EN_COURS,
                    Etat.PLAN_EN_COURS,
                    Etat.EN_FABRICATION,
                    Etat.VERIFICATION,
                    Etat.INTEGRATION,
                    Etat.ABANDONNEE,
                }
            ),
            Etat.ECHEC: frozenset(
                {Etat.EN_ATTENTE, Etat.SPEC_EN_COURS, Etat.PLAN_EN_COURS, Etat.ABANDONNEE}
            ),
            Etat.ACCEPTEE: frozenset(),
            Etat.ABANDONNEE: frozenset(),
        }
        assert TRANSITIONS == attendue

    def test_tous_les_etats_presents_dans_la_table(self) -> None:
        assert set(TRANSITIONS.keys()) == set(Etat)
        assert ETATS_INITIAUX == {Etat.SPEC_EN_COURS, Etat.PLAN_EN_COURS}
        assert ETATS_FINAUX == {Etat.ACCEPTEE, Etat.ABANDONNEE}
        for etat_final in ETATS_FINAUX:
            assert TRANSITIONS[etat_final] == frozenset()
        assert ETATS_ACTIFS.issubset(set(Etat))

    def test_chaque_transition_exhaustive(self) -> None:
        """Teste les 15 x 15 paires (source, cible) : permises acceptées, absentes refusées."""
        for source in Etat:
            autorisees = transitions_possibles(source)
            assert autorisees == TRANSITIONS[source]
            for cible in Etat:
                if cible in autorisees:
                    assert transition_autorisee(source, cible) is True
                    assert valider_transition(source, cible) == (source, cible)
                    assert valider_transition(source.value, cible.value) == (source, cible)
                else:
                    assert transition_autorisee(source, cible) is False
                    with pytest.raises(TransitionInterdite) as exc:
                        valider_transition(source, cible)
                    assert exc.value.code == "TRANSITION_INTERDITE"
                    assert exc.value.details["source"] == source.value
                    assert exc.value.details["cible"] == cible.value

    def test_etat_inconnu_refuse(self) -> None:
        with pytest.raises(TransitionInterdite) as exc:
            valider_transition("etat_fantome", Etat.EN_ATTENTE)
        assert exc.value.code == "TRANSITION_INTERDITE"

        with pytest.raises(TransitionInterdite) as exc2:
            valider_transition(Etat.EN_ATTENTE, "etat_fantome")
        assert exc2.value.code == "TRANSITION_INTERDITE"

    def test_transitions_critiques_metier(self) -> None:
        # Voie normale
        valider_transition(Etat.SPEC_EN_COURS, Etat.SPEC_PROPOSEE)
        valider_transition(Etat.SPEC_PROPOSEE, Etat.SPEC_EN_COURS)
        valider_transition(Etat.SPEC_PROPOSEE, Etat.EN_ATTENTE)
        valider_transition(Etat.EN_ATTENTE, Etat.EN_FABRICATION)
        valider_transition(Etat.EN_FABRICATION, Etat.VERIFICATION)
        valider_transition(Etat.VERIFICATION, Etat.LIVREE)
        valider_transition(Etat.LIVREE, Etat.INTEGRATION)
        valider_transition(Etat.INTEGRATION, Etat.ACCEPTEE)

        # Voie rapide et bascule en voie normale
        valider_transition(Etat.PLAN_EN_COURS, Etat.EN_ATTENTE)
        valider_transition(Etat.PLAN_EN_COURS, Etat.SPEC_EN_COURS)

        # Interdictions clés
        with pytest.raises(TransitionInterdite):
            valider_transition(Etat.SPEC_PROPOSEE, Etat.EN_FABRICATION)
        with pytest.raises(TransitionInterdite):
            valider_transition(Etat.LIVREE, Etat.ACCEPTEE)
        with pytest.raises(TransitionInterdite):
            valider_transition(Etat.EN_FABRICATION, Etat.LIVREE)
        with pytest.raises(TransitionInterdite):
            valider_transition(Etat.ACCEPTEE, Etat.ABANDONNEE)
