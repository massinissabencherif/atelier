"""Tests TDD pour config.py et etats.py."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from atelier.config import DepotDeclare, VoisinDepot, charger_config, charger_depots
from atelier.erreurs import ConfigurationInvalide, TransitionInterdite
from atelier.etats import (
    ETATS_ACTIFS,
    ETATS_FINAUX,
    ETATS_INITIAUX,
    ETATS_INITIAUX_PAR_NATURE,
    ETATS_PAR_NATURE,
    NATURE_DEFAUT,
    TRANSITIONS,
    Etat,
    Nature,
    transition_autorisee,
    transitions_possibles,
    valider_transition,
)


def _ecrire_depots(chemin: Path, contenu: str) -> Path:
    chemin.write_text(contenu, encoding="utf-8")
    return chemin


def _init_git_repo(chemin: Path) -> Path:
    chemin.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(chemin), "init", "-b", "main"], stdin=subprocess.DEVNULL, capture_output=True, check=True)
    subprocess.run(["git", "-C", str(chemin), "config", "user.email", "test@atelier.local"], stdin=subprocess.DEVNULL, capture_output=True, check=True)
    subprocess.run(["git", "-C", str(chemin), "config", "user.name", "Test"], stdin=subprocess.DEVNULL, capture_output=True, check=True)
    subprocess.run(["git", "-C", str(chemin), "config", "commit.gpgsign", "false"], stdin=subprocess.DEVNULL, capture_output=True, check=True)
    subprocess.run(["git", "-C", str(chemin), "config", "tag.gpgsign", "false"], stdin=subprocess.DEVNULL, capture_output=True, check=True)
    (chemin / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(chemin), "add", "."], stdin=subprocess.DEVNULL, capture_output=True, check=True)
    subprocess.run(["git", "-C", str(chemin), "commit", "-m", "init"], stdin=subprocess.DEVNULL, capture_output=True, check=True)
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

    def test_depot_voisins_forme_courte_et_tilde(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        banc = _init_git_repo(tmp_path / "Desktop" / "banc")
        calc = _init_git_repo(tmp_path / "Desktop" / "calculateur")
        encl = _init_git_repo(tmp_path / "Desktop" / "enclume")

        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "paquets"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
calculateur = "~/Desktop/calculateur"
enclume = "{encl}"
""",
        )
        depots = charger_depots(depots_toml)
        depot = depots["banc"]
        assert set(depot.voisins.keys()) == {"calculateur", "enclume"}
        assert depot.voisins["calculateur"] == VoisinDepot(
            nom="calculateur",
            chemin=calc.resolve(),
            visibilite="public",
        )
        assert depot.voisins["enclume"] == VoisinDepot(
            nom="enclume",
            chemin=encl.resolve(),
            visibilite="public",
        )

    def test_depot_voisins_forme_longue_et_visibilites(self, tmp_path: Path) -> None:
        banc = _init_git_repo(tmp_path / "banc")
        calc = _init_git_repo(tmp_path / "calculateur")
        interne = _init_git_repo(tmp_path / "interne")

        # Forme longue publique avec reseau = "paquets" acceptée
        depots_pub = _ecrire_depots(
            tmp_path / "depots_pub.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "paquets"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
calculateur = {{ chemin = "{calc}", visibilite = "public" }}
""",
        )
        d_pub = charger_depots(depots_pub)["banc"]
        assert d_pub.voisins["calculateur"] == VoisinDepot(
            nom="calculateur",
            chemin=calc.resolve(),
            visibilite="public",
        )

        # Forme longue privée (avec ou sans accent) acceptée si reseau = "aucun"
        depots_prive = _ecrire_depots(
            tmp_path / "depots_prive.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
calculateur = {{ chemin = "{calc}" }}
interne = {{ chemin = "{interne}", visibilite = "privé" }}
""",
        )
        d_priv = charger_depots(depots_prive)["banc"]
        assert d_priv.voisins["calculateur"].visibilite == "public"
        assert d_priv.voisins["interne"].visibilite == "prive"

    def test_depot_voisin_prive_avec_reseau_paquets_refuse(self, tmp_path: Path) -> None:
        banc = _init_git_repo(tmp_path / "banc")
        secret = _init_git_repo(tmp_path / "secret")

        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "paquets"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
secret = {{ chemin = "{secret}", visibilite = "prive" }}
""",
        )
        with pytest.raises(ConfigurationInvalide) as exc:
            charger_depots(depots_toml)
        assert exc.value.code == "CONFIGURATION_INVALIDE"
        assert "secret" in exc.value.message
        assert "paquets" in exc.value.message

    def test_depot_voisin_nom_identique_au_depot_refuse(self, tmp_path: Path) -> None:
        banc = _init_git_repo(tmp_path / "banc")
        autre = _init_git_repo(tmp_path / "autre")

        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
banc = "{autre}"
""",
        )
        with pytest.raises(ConfigurationInvalide) as exc:
            charger_depots(depots_toml)
        assert "banc" in exc.value.message

    @pytest.mark.parametrize("nom_invalide", ["Calculateur", "../autre", ".cache", "-tiret", "a/b"])
    def test_depot_voisin_identifiant_invalide_refuse(
        self, tmp_path: Path, nom_invalide: str
    ) -> None:
        banc = _init_git_repo(tmp_path / "banc")
        calc = _init_git_repo(tmp_path / "calc")

        depots_toml = _ecrire_depots(
            tmp_path / "depots.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
"{nom_invalide}" = "{calc}"
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_toml)

    def test_depot_voisins_doublons_refuses(self, tmp_path: Path) -> None:
        banc = _init_git_repo(tmp_path / "banc")
        calc = _init_git_repo(tmp_path / "calculateur")
        lien_calc = tmp_path / "lien_calc"
        lien_calc.symlink_to(calc)

        # 1. Deux clés pointant vers le même dépôt git (y compris via lien symbolique)
        depots_meme_chemin = _ecrire_depots(
            tmp_path / "depots_doublon_chemin.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
calc1 = "{calc}"
calc2 = "{lien_calc}"
""",
        )
        with pytest.raises(ConfigurationInvalide) as exc1:
            charger_depots(depots_meme_chemin)
        assert "doublon" in exc1.value.message.lower()

        # 2. Un voisin pointant vers le chemin du dépôt lui-même
        depots_auto = _ecrire_depots(
            tmp_path / "depots_auto.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
copie = "{banc}"
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_auto)

        # 3. Clé dupliquée dans le TOML
        depots_cle_dup = _ecrire_depots(
            tmp_path / "depots_cle_dup.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
calculateur = "{calc}"
calculateur = "{calc}"
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_cle_dup)

    def test_depot_voisin_chemin_non_git_ou_inexistant_refuse(self, tmp_path: Path) -> None:
        banc = _init_git_repo(tmp_path / "banc")
        dossier_non_git = tmp_path / "pas_git"
        dossier_non_git.mkdir()
        sous_dossier = banc / "subdir"
        sous_dossier.mkdir()

        for etiquette, cible in (
            ("inexistant", tmp_path / "absent"),
            ("non_git", dossier_non_git),
            ("sous_dossier", sous_dossier),
        ):
            depots_toml = _ecrire_depots(
                tmp_path / f"depots_{etiquette}.toml",
                f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
voisin = "{cible}"
""",
            )
            with pytest.raises(ConfigurationInvalide):
                charger_depots(depots_toml)

    def test_depot_voisin_cle_inconnue_ou_type_invalide_refuse(self, tmp_path: Path) -> None:
        banc = _init_git_repo(tmp_path / "banc")
        calc = _init_git_repo(tmp_path / "calc")

        depots_cle_inc = _ecrire_depots(
            tmp_path / "depots_cle_inc.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"

[depots.banc.tests]
unit = "pytest -q"

[depots.banc.voisins]
calc = {{ chemin = "{calc}", visibilite = "public", inconnu = 1 }}
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_cle_inc)

        depots_type_ko = _ecrire_depots(
            tmp_path / "depots_type_ko.toml",
            f"""
[depots.banc]
chemin = "{banc}"
visibilite = "public"
image = "python"
reseau = "aucun"
voisins = ["{calc}"]

[depots.banc.tests]
unit = "pytest -q"
""",
        )
        with pytest.raises(ConfigurationInvalide):
            charger_depots(depots_type_ko)


class TestEtats:
    def test_table_transitions_identique_conception_et_additif(self) -> None:
        """La table du code doit être strictement identique à la conception, additif et plan L1."""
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
            Etat.ANALYSE_EN_COURS: frozenset(
                {Etat.RAPPORT_EN_COURS, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.ETUDE_PLAN_EN_COURS: frozenset(
                {Etat.ETUDE_PLAN_PROPOSE, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.ETUDE_PLAN_PROPOSE: frozenset(
                {
                    Etat.ETUDE_FABRICATION,
                    Etat.ETUDE_EXECUTION,
                    Etat.ETUDE_PLAN_EN_COURS,
                    Etat.ABANDONNEE,
                }
            ),
            Etat.ETUDE_FABRICATION: frozenset(
                {Etat.ETUDE_EXECUTION, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.ETUDE_EXECUTION: frozenset(
                {Etat.RAPPORT_EN_COURS, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.RAPPORT_EN_COURS: frozenset({Etat.RAPPORT_PRET, Etat.ECHEC, Etat.INTERROMPUE}),
            Etat.INTERROMPUE: frozenset(
                {
                    Etat.SPEC_EN_COURS,
                    Etat.PLAN_EN_COURS,
                    Etat.EN_FABRICATION,
                    Etat.VERIFICATION,
                    Etat.INTEGRATION,
                    Etat.ANALYSE_EN_COURS,
                    Etat.ETUDE_PLAN_EN_COURS,
                    Etat.ETUDE_FABRICATION,
                    Etat.ETUDE_EXECUTION,
                    Etat.RAPPORT_EN_COURS,
                    Etat.ABANDONNEE,
                }
            ),
            Etat.ECHEC: frozenset(
                {
                    Etat.EN_ATTENTE,
                    Etat.SPEC_EN_COURS,
                    Etat.PLAN_EN_COURS,
                    Etat.ANALYSE_EN_COURS,
                    Etat.ETUDE_PLAN_EN_COURS,
                    Etat.ETUDE_FABRICATION,
                    Etat.ETUDE_EXECUTION,
                    Etat.RAPPORT_EN_COURS,
                    Etat.ABANDONNEE,
                }
            ),
            Etat.ACCEPTEE: frozenset(),
            Etat.ABANDONNEE: frozenset(),
            Etat.RAPPORT_PRET: frozenset(),
        }
        assert TRANSITIONS == attendue

    def test_tous_les_etats_presents_dans_la_table(self) -> None:
        assert set(TRANSITIONS.keys()) == set(Etat)
        assert NATURE_DEFAUT == Nature.MODIFICATION
        assert ETATS_INITIAUX == {
            Etat.SPEC_EN_COURS,
            Etat.PLAN_EN_COURS,
            Etat.ANALYSE_EN_COURS,
            Etat.ETUDE_PLAN_EN_COURS,
        }
        assert ETATS_INITIAUX_PAR_NATURE == {
            Nature.MODIFICATION: frozenset({Etat.SPEC_EN_COURS, Etat.PLAN_EN_COURS}),
            Nature.ANALYSE: frozenset({Etat.ANALYSE_EN_COURS}),
            Nature.ETUDE: frozenset({Etat.ETUDE_PLAN_EN_COURS}),
        }
        assert ETATS_FINAUX == {Etat.ACCEPTEE, Etat.ABANDONNEE, Etat.RAPPORT_PRET}
        for etat_final in ETATS_FINAUX:
            assert TRANSITIONS[etat_final] == frozenset()
        assert ETATS_ACTIFS.issubset(set(Etat))
        assert Etat.ANALYSE_EN_COURS in ETATS_ACTIFS
        assert Etat.ETUDE_PLAN_EN_COURS in ETATS_ACTIFS
        assert Etat.ETUDE_FABRICATION in ETATS_ACTIFS
        assert Etat.ETUDE_EXECUTION in ETATS_ACTIFS
        assert Etat.RAPPORT_EN_COURS in ETATS_ACTIFS
        assert Etat.ETUDE_PLAN_PROPOSE not in ETATS_ACTIFS
        assert Etat.RAPPORT_PRET not in ETATS_ACTIFS

    def test_chaque_transition_exhaustive(self) -> None:
        """Teste toutes les paires (source, cible) : permises acceptées, absentes refusées."""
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

    def test_transitions_orchestrations_exhaustives(self) -> None:
        """Chaque couple (état, état) des orchestrations autorisé ou refusé selon la table."""
        table_orchestrations: dict[Etat, frozenset[Etat]] = {
            Etat.ANALYSE_EN_COURS: frozenset(
                {Etat.RAPPORT_EN_COURS, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.ETUDE_PLAN_EN_COURS: frozenset(
                {Etat.ETUDE_PLAN_PROPOSE, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.ETUDE_PLAN_PROPOSE: frozenset(
                {
                    Etat.ETUDE_FABRICATION,
                    Etat.ETUDE_EXECUTION,
                    Etat.ETUDE_PLAN_EN_COURS,
                    Etat.ABANDONNEE,
                }
            ),
            Etat.ETUDE_FABRICATION: frozenset(
                {Etat.ETUDE_EXECUTION, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.ETUDE_EXECUTION: frozenset(
                {Etat.RAPPORT_EN_COURS, Etat.ECHEC, Etat.INTERROMPUE, Etat.ANNULATION_DEMANDEE}
            ),
            Etat.RAPPORT_EN_COURS: frozenset({Etat.RAPPORT_PRET, Etat.ECHEC, Etat.INTERROMPUE}),
            Etat.RAPPORT_PRET: frozenset(),
        }
        for source, cibles_ok in table_orchestrations.items():
            for cible in Etat:
                if cible in cibles_ok:
                    assert transition_autorisee(source, cible) is True
                    assert valider_transition(source, cible) == (source, cible)
                else:
                    assert transition_autorisee(source, cible) is False
                    with pytest.raises(TransitionInterdite) as exc:
                        valider_transition(source, cible)
                    assert exc.value.code == "TRANSITION_INTERDITE"

        # Vérification exhaustive par nature sur l'ensemble des paires (source, cible)
        for nature in Nature:
            etats_nat = ETATS_PAR_NATURE[nature]
            for source in Etat:
                attendues = (
                    TRANSITIONS[source] & etats_nat if source in etats_nat else frozenset()
                )
                assert transitions_possibles(source, nature=nature) == attendues
                for cible in Etat:
                    if cible in attendues:
                        assert transition_autorisee(source, cible, nature=nature) is True
                        assert valider_transition(source, cible, nature=nature) == (source, cible)
                    else:
                        assert transition_autorisee(source, cible, nature=nature) is False
                        with pytest.raises(TransitionInterdite) as exc:
                            valider_transition(source, cible, nature=nature)
                        assert exc.value.code == "TRANSITION_INTERDITE"

    def test_transition_entre_natures_refusee(self) -> None:
        """Une transition d'une nature vers un état d'une autre nature lève TransitionInterdite."""
        cas_interdits: list[tuple[Nature, Etat, Etat]] = [
            # Depuis un état commun (INTERROMPUE / ECHEC) vers une autre nature
            (Nature.MODIFICATION, Etat.INTERROMPUE, Etat.ANALYSE_EN_COURS),
            (Nature.MODIFICATION, Etat.INTERROMPUE, Etat.ETUDE_PLAN_EN_COURS),
            (Nature.MODIFICATION, Etat.INTERROMPUE, Etat.RAPPORT_EN_COURS),
            (Nature.MODIFICATION, Etat.ECHEC, Etat.ANALYSE_EN_COURS),
            (Nature.MODIFICATION, Etat.ECHEC, Etat.ETUDE_EXECUTION),
            (Nature.ANALYSE, Etat.INTERROMPUE, Etat.SPEC_EN_COURS),
            (Nature.ANALYSE, Etat.INTERROMPUE, Etat.ETUDE_FABRICATION),
            (Nature.ANALYSE, Etat.ECHEC, Etat.EN_ATTENTE),
            (Nature.ANALYSE, Etat.ECHEC, Etat.ETUDE_PLAN_EN_COURS),
            (Nature.ETUDE, Etat.INTERROMPUE, Etat.ANALYSE_EN_COURS),
            (Nature.ETUDE, Etat.INTERROMPUE, Etat.EN_FABRICATION),
            (Nature.ETUDE, Etat.ECHEC, Etat.SPEC_EN_COURS),
            (Nature.ETUDE, Etat.ECHEC, Etat.ANALYSE_EN_COURS),
            # État source incompatible avec la nature
            (Nature.MODIFICATION, Etat.RAPPORT_EN_COURS, Etat.RAPPORT_PRET),
            (Nature.ETUDE, Etat.ANALYSE_EN_COURS, Etat.RAPPORT_EN_COURS),
            (Nature.ANALYSE, Etat.ETUDE_PLAN_PROPOSE, Etat.ETUDE_EXECUTION),
            # Nature inconnue
        ]
        for nature, source, cible in cas_interdits:
            assert transition_autorisee(source, cible, nature=nature) is False
            with pytest.raises(TransitionInterdite) as exc:
                valider_transition(source, cible, nature=nature)
            assert exc.value.code == "TRANSITION_INTERDITE"

        assert transition_autorisee(Etat.SPEC_EN_COURS, Etat.SPEC_PROPOSEE, nature="inconnue") is False
        with pytest.raises(TransitionInterdite):
            valider_transition(Etat.SPEC_EN_COURS, Etat.SPEC_PROPOSEE, nature="inconnue")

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
