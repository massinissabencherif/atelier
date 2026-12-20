"""Configuration de l'Atelier et validation stricte des dépôts déclarés."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atelier.erreurs import ConfigurationInvalide

DOSSIER_ATELIER_DEFAUT = Path.home() / ".labo-ia" / "atelier"
URL_VIGIE_DEFAUT = "http://127.0.0.1:8765/api/usage"
CARTOUCHES_DEFAUT: tuple[str, ...] = ("tests-python",)

_IDENTIFIANT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_NOM_DEPOT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")

_CLES_CONFIG = frozenset(
    {
        "dossier_commandes",
        "chemin_archives",
        "hub",
        "binaire_claude",
        "binaire_ia_delegue",
        "binaire_banc",
        "binaire_signataire",
        "binaire_ssh_keygen",
        "cle_publique_signature",
        "principal_signature",
        "delai_signature_s",
        "url_vigie",
        "fichier_depots",
        "fichier_idees",
        "delai_architecte_s",
        "bail_duree_s",
        "bail_grace_demarrage_s",
        "cartouches",
    }
)
_CLES_DEPOT = frozenset(
    {
        "chemin",
        "visibilite",
        "tests",
        "image",
        "reseau",
        "limites",
        "cartouche",
        "voisins",
    }
)
_CLES_LIMITES = frozenset({"duree_s", "memoire_mo", "cpus"})
_CLES_VOISIN = frozenset({"chemin", "visibilite"})


@dataclass(frozen=True)
class LimitesDepot:
    """Limites d'exécution dans l'Enclume pour un dépôt."""

    duree_s: int = 600
    memoire_mo: int = 2048
    cpus: float = 1.0


@dataclass(frozen=True)
class VoisinDepot:
    """Déclaration validée d'un dépôt voisin envoyé dans l'Enclume à côté du dépôt."""

    nom: str
    chemin: Path
    visibilite: str = "public"  # "public" | "prive"


@dataclass(frozen=True)
class DepotDeclare:
    """Déclaration validée d'un dépôt connu de l'Atelier."""

    nom: str
    chemin: Path
    visibilite: str  # "public" | "prive"
    tests: dict[str, str]
    image: str
    reseau: str  # "aucun" | "paquets"
    limites: LimitesDepot
    cartouche: str | None = None
    voisins: dict[str, VoisinDepot] = field(default_factory=dict)


@dataclass(frozen=True)
class Config:
    """Configuration globale de l'Atelier."""

    dossier_commandes: Path
    chemin_archives: Path
    hub: Path
    binaire_claude: str
    url_vigie: str
    fichier_depots: Path
    fichier_idees: Path
    delai_architecte_s: int
    bail_duree_s: int
    depots: dict[str, DepotDeclare]
    cartouches_connues: tuple[str, ...]
    chemin_config: Path | None = None
    bail_grace_demarrage_s: int = 30
    binaire_ia_delegue: str = "ia-delegue"
    binaire_banc: str = "banc"
    binaire_signataire: str = "~/.local/bin/forge-signer"
    binaire_ssh_keygen: str = "ssh-keygen"
    cle_publique_signature: Path | None = None
    principal_signature: str | None = None
    delai_signature_s: int = 60

    @property
    def chemin_registre_archives(self) -> Path:
        if self.chemin_archives.suffix == ".jsonl":
            return self.chemin_archives
        return self.chemin_archives / "registre" / "registre.jsonl"


def _verifier_entier_borne(
    valeur: Any, nom: str, *, minimum: int, maximum: int, contexte: str
) -> int:
    if isinstance(valeur, bool) or not isinstance(valeur, int):
        raise ConfigurationInvalide(
            f"{contexte} : {nom!r} doit être un entier",
            details={"champ": nom, "valeur": valeur},
        )
    if valeur < minimum or valeur > maximum:
        raise ConfigurationInvalide(
            f"{contexte} : {nom!r} doit être compris entre {minimum} et {maximum}",
            details={"champ": nom, "valeur": valeur, "min": minimum, "max": maximum},
        )
    return valeur


def _verifier_chaine_non_vide(valeur: Any, nom: str, contexte: str) -> str:
    if not isinstance(valeur, str) or not valeur.strip():
        raise ConfigurationInvalide(
            f"{contexte} : {nom!r} doit être une chaîne non vide",
            details={"champ": nom},
        )
    return valeur.strip()


def _charger_toml(chemin: Path, contexte: str) -> dict[str, Any]:
    try:
        brut = chemin.read_bytes()
    except OSError as exc:
        raise ConfigurationInvalide(
            f"Impossible de lire {contexte} ({chemin}) : {exc}",
            details={"chemin": str(chemin)},
        ) from exc
    try:
        donnees = tomllib.loads(brut.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationInvalide(
            f"Fichier TOML invalide pour {contexte} ({chemin}) : {exc}",
            details={"chemin": str(chemin)},
        ) from exc
    if not isinstance(donnees, dict):
        raise ConfigurationInvalide(f"{contexte} doit contenir une table TOML")
    return donnees


def _valider_limites(brut: Any, nom_depot: str) -> LimitesDepot:
    contexte = f"dépôt {nom_depot!r} (limites)"
    if brut is None:
        return LimitesDepot()
    if not isinstance(brut, dict):
        raise ConfigurationInvalide(f"{contexte} doit être une table")
    inconnues = set(brut.keys()) - _CLES_LIMITES
    if inconnues:
        raise ConfigurationInvalide(
            f"{contexte} : clés inconnues {sorted(inconnues)}",
            details={"cles_inconnues": sorted(inconnues)},
        )
    duree_s = (
        _verifier_entier_borne(brut["duree_s"], "duree_s", minimum=1, maximum=3600, contexte=contexte)
        if "duree_s" in brut
        else 600
    )
    memoire_mo = (
        _verifier_entier_borne(
            brut["memoire_mo"], "memoire_mo", minimum=64, maximum=65536, contexte=contexte
        )
        if "memoire_mo" in brut
        else 2048
    )
    if "cpus" in brut:
        cpus = brut["cpus"]
        if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or cpus <= 0 or cpus > 16:
            raise ConfigurationInvalide(
                f"{contexte} : 'cpus' doit être un nombre dans ]0, 16]",
                details={"champ": "cpus", "valeur": cpus},
            )
        cpus_val = float(cpus)
    else:
        cpus_val = 1.0
    return LimitesDepot(duree_s=duree_s, memoire_mo=memoire_mo, cpus=cpus_val)


def _memes_chemins(a: Path, b: Path) -> bool:
    if a == b:
        return True
    if a.exists() and b.exists():
        try:
            return os.path.samefile(a, b)
        except OSError:
            return False
    return False


def _normaliser_visibilite(valeur: Any, contexte: str, *, champ: str = "visibilite") -> str:
    vis_brute = _verifier_chaine_non_vide(valeur, champ, contexte)
    if vis_brute == "public":
        return "public"
    if vis_brute in ("prive", "privé"):
        return "prive"
    raise ConfigurationInvalide(
        f"{contexte} : visibilité invalide {vis_brute!r} (attendu : public ou prive)",
        details={"champ": champ, "visibilite": vis_brute},
    )


def _verifier_depot_git_existant(chemin: Path, contexte: str) -> None:
    if not chemin.is_dir():
        raise ConfigurationInvalide(
            f"{contexte} : le chemin {chemin} n'existe pas ou n'est pas un dossier",
            details={"chemin": str(chemin)},
        )
    try:
        res = subprocess.run(
            ["git", "-C", str(chemin), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigurationInvalide(
            f"{contexte} : impossible de vérifier le dépôt git {chemin} : {exc}",
            details={"chemin": str(chemin)},
        ) from exc
    if res.returncode != 0 or not res.stdout.strip():
        raise ConfigurationInvalide(
            f"{contexte} : {chemin} n'est pas un dépôt git existant",
            details={"chemin": str(chemin), "stderr": res.stderr.strip()},
        )
    racine = Path(res.stdout.strip()).resolve()
    if not _memes_chemins(racine, chemin):
        raise ConfigurationInvalide(
            f"{contexte} : {chemin} n'est pas la racine d'un dépôt git (racine trouvée : {racine})",
            details={"chemin": str(chemin), "racine": str(racine)},
        )


def verifier_depot_pour_execution(depot: "DepotDeclare") -> None:
    """Rejoue la validation de la configuration juste avant l'Enclume (objets chargés ou instanciés directement).

    Défense en profondeur : nom sûr, aucune source privée avec le réseau « paquets », voisins à la racine exacte
    d'un dépôt git, sans doublon et sous leur propre nom.
    """
    contexte = f"dépôt {depot.nom!r}"
    if not isinstance(depot.nom, str) or not _NOM_DEPOT.fullmatch(depot.nom):
        raise ConfigurationInvalide(f"nom de dépôt invalide {depot.nom!r}", details={"depot": str(depot.nom)})
    if depot.reseau == "paquets" and depot.visibilite != "public":
        raise ConfigurationInvalide(
            f"{contexte} : un dépôt privé ne peut pas utiliser le réseau 'paquets'",
            details={"depot": depot.nom, "visibilite": depot.visibilite, "reseau": depot.reseau},
        )
    chemins_vus: list[tuple[str, Path]] = [(depot.nom, Path(depot.chemin))]
    for cle, voisin in (depot.voisins or {}).items():
        ctx = f"{contexte} (voisin {cle!r})"
        if not isinstance(cle, str) or not _NOM_DEPOT.fullmatch(cle) or voisin.nom != cle or cle == depot.nom:
            raise ConfigurationInvalide(
                f"{ctx} : nom de voisin invalide ou discordant ({voisin.nom!r})",
                details={"depot": depot.nom, "voisin": str(cle)},
            )
        if voisin.visibilite not in ("public", "prive"):
            raise ConfigurationInvalide(f"{ctx} : visibilité invalide {voisin.visibilite!r}",
                                        details={"depot": depot.nom, "voisin": cle})
        if depot.reseau == "paquets" and voisin.visibilite != "public":
            raise ConfigurationInvalide(
                f"{ctx} : voisin privé interdit avec le réseau 'paquets'",
                details={"depot": depot.nom, "voisin": cle, "reseau": depot.reseau},
            )
        chemin = Path(voisin.chemin)
        _verifier_depot_git_existant(chemin, ctx)
        for autre, autre_chemin in chemins_vus:
            if _memes_chemins(chemin, autre_chemin):
                raise ConfigurationInvalide(
                    f"{ctx} : doublon, même dépôt git que {autre!r}",
                    details={"depot": depot.nom, "voisin": cle, "autre": autre},
                )
        chemins_vus.append((cle, chemin))


def _valider_voisins(
    brut: Any,
    *,
    nom_depot: str,
    chemin_depot: Path,
    reseau: str,
) -> dict[str, VoisinDepot]:
    if brut is None:
        return {}
    if not isinstance(brut, dict):
        raise ConfigurationInvalide(
            f"dépôt {nom_depot!r} : 'voisins' doit être une table",
            details={"depot": nom_depot},
        )
    voisins: dict[str, VoisinDepot] = {}
    for nom_voisin, valeur in brut.items():
        if not isinstance(nom_voisin, str) or not _NOM_DEPOT.fullmatch(nom_voisin):
            raise ConfigurationInvalide(
                f"dépôt {nom_depot!r} : nom de voisin invalide {nom_voisin!r}",
                details={"depot": nom_depot, "voisin": nom_voisin},
            )
        if nom_voisin == nom_depot:
            raise ConfigurationInvalide(
                f"dépôt {nom_depot!r} : un voisin ne peut pas porter le nom du dépôt lui-même ({nom_voisin!r})",
                details={"depot": nom_depot, "voisin": nom_voisin},
            )
        contexte = f"dépôt {nom_depot!r} (voisin {nom_voisin!r})"
        if isinstance(valeur, str):
            chemin_str = _verifier_chaine_non_vide(valeur, f"voisins.{nom_voisin}", contexte)
            visibilite = "public"
        elif isinstance(valeur, dict):
            inconnues = set(valeur.keys()) - _CLES_VOISIN
            if inconnues:
                raise ConfigurationInvalide(
                    f"{contexte} : clés inconnues {sorted(inconnues)}",
                    details={"depot": nom_depot, "voisin": nom_voisin, "cles_inconnues": sorted(inconnues)},
                )
            chemin_str = _verifier_chaine_non_vide(
                valeur.get("chemin"), f"voisins.{nom_voisin}.chemin", contexte
            )
            visibilite = (
                _normaliser_visibilite(
                    valeur["visibilite"], contexte, champ=f"voisins.{nom_voisin}.visibilite"
                )
                if "visibilite" in valeur
                else "public"
            )
        else:
            raise ConfigurationInvalide(
                f"{contexte} : chemin ou table {{ chemin, visibilite }} attendu",
                details={"depot": nom_depot, "voisin": nom_voisin},
            )

        chemin_voisin = Path(chemin_str).expanduser().resolve()
        _verifier_depot_git_existant(chemin_voisin, contexte)

        if _memes_chemins(chemin_voisin, chemin_depot):
            raise ConfigurationInvalide(
                f"{contexte} : doublon détecté, le voisin {nom_voisin!r} pointe vers le dépôt lui-même ({chemin_voisin})",
                details={"depot": nom_depot, "voisin": nom_voisin, "chemin": str(chemin_voisin)},
            )
        for autre_nom, autre_voisin in voisins.items():
            if _memes_chemins(chemin_voisin, autre_voisin.chemin):
                raise ConfigurationInvalide(
                    f"{contexte} : doublon détecté, le voisin {nom_voisin!r} pointe vers le même dépôt git que {autre_nom!r} ({chemin_voisin})",
                    details={
                        "depot": nom_depot,
                        "voisin": nom_voisin,
                        "doublon_de": autre_nom,
                        "chemin": str(chemin_voisin),
                    },
                )

        if reseau == "paquets" and visibilite != "public":
            raise ConfigurationInvalide(
                f"{contexte} : le voisin privé {nom_voisin!r} est interdit avec le réseau 'paquets' (tous les voisins doivent être publics)",
                details={
                    "depot": nom_depot,
                    "voisin": nom_voisin,
                    "visibilite": visibilite,
                    "reseau": reseau,
                },
            )

        voisins[nom_voisin] = VoisinDepot(
            nom=nom_voisin,
            chemin=chemin_voisin,
            visibilite=visibilite,
        )
    return voisins


def _valider_depot(nom: str, brut: Any) -> DepotDeclare:
    contexte = f"dépôt {nom!r}"
    if not isinstance(nom, str) or not _NOM_DEPOT.fullmatch(nom):
        raise ConfigurationInvalide(
            f"Nom de dépôt invalide : {nom!r}",
            details={"depot": nom},
        )
    if not isinstance(brut, dict):
        raise ConfigurationInvalide(f"{contexte} : définition attendue sous forme de table")
    inconnues = set(brut.keys()) - _CLES_DEPOT
    if inconnues:
        raise ConfigurationInvalide(
            f"{contexte} : clés inconnues {sorted(inconnues)}",
            details={"depot": nom, "cles_inconnues": sorted(inconnues)},
        )

    chemin_str = _verifier_chaine_non_vide(brut.get("chemin"), "chemin", contexte)
    chemin = Path(chemin_str).expanduser().resolve()

    visibilite = _normaliser_visibilite(brut.get("visibilite"), contexte)

    image = _verifier_chaine_non_vide(brut.get("image"), "image", contexte)
    if not _IMAGE.fullmatch(image):
        raise ConfigurationInvalide(
            f"{contexte} : nom d'image invalide {image!r}",
            details={"depot": nom, "image": image},
        )

    reseau = _verifier_chaine_non_vide(brut.get("reseau", "aucun"), "reseau", contexte)
    if reseau not in ("aucun", "paquets"):
        raise ConfigurationInvalide(
            f"{contexte} : réseau invalide {reseau!r} (attendu : aucun ou paquets)",
            details={"depot": nom, "reseau": reseau},
        )
    if reseau == "paquets" and visibilite != "public":
        raise ConfigurationInvalide(
            f"{contexte} : le réseau 'paquets' est interdit pour un dépôt privé",
            details={"depot": nom, "visibilite": visibilite, "reseau": reseau},
        )

    tests_bruts = brut.get("tests")
    if not isinstance(tests_bruts, dict) or not tests_bruts:
        raise ConfigurationInvalide(
            f"{contexte} : au moins une commande de test nommée est requise dans 'tests'",
            details={"depot": nom},
        )
    tests: dict[str, str] = {}
    for nom_test, cmd_test in tests_bruts.items():
        if not isinstance(nom_test, str) or not _IDENTIFIANT.fullmatch(nom_test):
            raise ConfigurationInvalide(
                f"{contexte} : nom de test invalide {nom_test!r}",
                details={"depot": nom, "test": nom_test},
            )
        tests[nom_test] = _verifier_chaine_non_vide(cmd_test, f"tests.{nom_test}", contexte)

    cartouche_brute = brut.get("cartouche")
    cartouche: str | None = None
    if cartouche_brute is not None:
        cartouche = _verifier_chaine_non_vide(cartouche_brute, "cartouche", contexte)
        if not _IDENTIFIANT.fullmatch(cartouche):
            raise ConfigurationInvalide(
                f"{contexte} : nom de cartouche invalide {cartouche!r}",
                details={"depot": nom, "cartouche": cartouche},
            )

    limites = _valider_limites(brut.get("limites"), nom)
    voisins = _valider_voisins(
        brut.get("voisins"),
        nom_depot=nom,
        chemin_depot=chemin,
        reseau=reseau,
    )

    return DepotDeclare(
        nom=nom,
        chemin=chemin,
        visibilite=visibilite,
        tests=tests,
        image=image,
        reseau=reseau,
        limites=limites,
        cartouche=cartouche,
        voisins=voisins,
    )


def charger_depots(chemin: Path) -> dict[str, DepotDeclare]:
    """Charge et valide strictement le fichier depots.toml."""
    donnees = _charger_toml(chemin, "depots.toml")
    inconnues = set(donnees.keys()) - {"depots"}
    if inconnues:
        raise ConfigurationInvalide(
            f"depots.toml : clés racines inconnues {sorted(inconnues)} (attendu : [depots.<nom>])",
            details={"cles_inconnues": sorted(inconnues)},
        )
    table = donnees.get("depots", {})
    if not isinstance(table, dict):
        raise ConfigurationInvalide("depots.toml : 'depots' doit être une table")
    return {nom: _valider_depot(nom, valeur) for nom, valeur in table.items()}


def charger_config(chemin: Path | None = None) -> Config:
    """Charge la configuration de l'Atelier (via argument, ATELIER_CONFIG ou chemin par défaut)."""
    if chemin is not None:
        chemin_cfg = Path(chemin).expanduser().resolve()
        exige_fichier = True
    elif os.environ.get("ATELIER_CONFIG"):
        chemin_cfg = Path(os.environ["ATELIER_CONFIG"]).expanduser().resolve()
        exige_fichier = True
    else:
        chemin_cfg = (DOSSIER_ATELIER_DEFAUT / "config.toml").resolve()
        exige_fichier = False

    donnees: dict[str, Any] = {}
    if chemin_cfg.exists():
        donnees = _charger_toml(chemin_cfg, "config.toml")
    elif exige_fichier:
        raise ConfigurationInvalide(
            f"Fichier de configuration introuvable : {chemin_cfg}",
            details={"chemin": str(chemin_cfg)},
        )

    inconnues = set(donnees.keys()) - _CLES_CONFIG
    if inconnues:
        raise ConfigurationInvalide(
            f"config.toml : clés inconnues {sorted(inconnues)}",
            details={"cles_inconnues": sorted(inconnues)},
        )

    base = chemin_cfg.parent if chemin_cfg.exists() else DOSSIER_ATELIER_DEFAUT

    def _chemin_option(cle: str, defaut: Path) -> Path:
        if cle not in donnees:
            return defaut.expanduser().resolve()
        val = _verifier_chaine_non_vide(donnees[cle], cle, "config.toml")
        return Path(val).expanduser().resolve()

    dossier_commandes = _chemin_option("dossier_commandes", base / "commandes")
    chemin_archives = _chemin_option("chemin_archives", Path.home() / "Desktop" / "archives")
    hub = _chemin_option("hub", Path.home() / "Desktop" / "hub")
    fichier_depots = _chemin_option("fichier_depots", base / "depots.toml")
    fichier_idees = _chemin_option(
        "fichier_idees", Path.home() / ".labo-ia" / "trone" / "idees.jsonl"
    )

    binaire_claude = (
        _verifier_chaine_non_vide(donnees["binaire_claude"], "binaire_claude", "config.toml")
        if "binaire_claude" in donnees
        else "claude"
    )
    binaire_ia_delegue = (
        _verifier_chaine_non_vide(
            donnees["binaire_ia_delegue"], "binaire_ia_delegue", "config.toml"
        )
        if "binaire_ia_delegue" in donnees
        else "ia-delegue"
    )
    binaire_banc = (
        _verifier_chaine_non_vide(donnees["binaire_banc"], "binaire_banc", "config.toml")
        if "binaire_banc" in donnees
        else "banc"
    )
    binaire_signataire_brut = (
        _verifier_chaine_non_vide(
            donnees["binaire_signataire"], "binaire_signataire", "config.toml"
        )
        if "binaire_signataire" in donnees
        else "~/.local/bin/forge-signer"
    )
    binaire_signataire = os.path.expanduser(binaire_signataire_brut)

    binaire_ssh_keygen = (
        os.path.expanduser(
            _verifier_chaine_non_vide(
                donnees["binaire_ssh_keygen"], "binaire_ssh_keygen", "config.toml"
            )
        )
        if "binaire_ssh_keygen" in donnees
        else "ssh-keygen"
    )

    cle_publique_signature: Path | None = None
    if "cle_publique_signature" in donnees:
        cle_str = _verifier_chaine_non_vide(
            donnees["cle_publique_signature"], "cle_publique_signature", "config.toml"
        )
        cle_publique_signature = Path(cle_str).expanduser().resolve()

    principal_signature: str | None = None
    if "principal_signature" in donnees:
        principal_signature = _verifier_chaine_non_vide(
            donnees["principal_signature"], "principal_signature", "config.toml"
        )
        if any(c.isspace() for c in principal_signature):
            raise ConfigurationInvalide(
                "config.toml : 'principal_signature' ne doit contenir aucun espace",
                details={"champ": "principal_signature", "valeur": principal_signature},
            )

    delai_signature_s = (
        _verifier_entier_borne(
            donnees["delai_signature_s"],
            "delai_signature_s",
            minimum=1,
            maximum=300,
            contexte="config.toml",
        )
        if "delai_signature_s" in donnees
        else 60
    )

    url_vigie = (
        _verifier_chaine_non_vide(donnees["url_vigie"], "url_vigie", "config.toml")
        if "url_vigie" in donnees
        else URL_VIGIE_DEFAUT
    )
    if not (url_vigie.startswith("http://") or url_vigie.startswith("https://")):
        raise ConfigurationInvalide(
            f"config.toml : url_vigie invalide {url_vigie!r} (doit commencer par http:// ou https://)",
            details={"champ": "url_vigie", "valeur": url_vigie},
        )

    delai_architecte_s = (
        _verifier_entier_borne(
            donnees["delai_architecte_s"],
            "delai_architecte_s",
            minimum=1,
            maximum=3600,
            contexte="config.toml",
        )
        if "delai_architecte_s" in donnees
        else 300
    )

    bail_duree_s = (
        _verifier_entier_borne(
            donnees["bail_duree_s"],
            "bail_duree_s",
            minimum=1,
            maximum=3600,
            contexte="config.toml",
        )
        if "bail_duree_s" in donnees
        else 120
    )

    bail_grace_demarrage_s = (
        _verifier_entier_borne(
            donnees["bail_grace_demarrage_s"],
            "bail_grace_demarrage_s",
            minimum=1,
            maximum=300,
            contexte="config.toml",
        )
        if "bail_grace_demarrage_s" in donnees
        else 30
    )

    depots: dict[str, DepotDeclare] = {}
    if fichier_depots.exists():
        depots = charger_depots(fichier_depots)
    elif "fichier_depots" in donnees:
        raise ConfigurationInvalide(
            f"Fichier de dépôts introuvable : {fichier_depots}",
            details={"chemin": str(fichier_depots)},
        )

    cartouches: set[str] = set(CARTOUCHES_DEFAUT)
    if "cartouches" in donnees:
        brut_c = donnees["cartouches"]
        if not isinstance(brut_c, list):
            raise ConfigurationInvalide("config.toml : 'cartouches' doit être une liste")
        cartouches = set()
        for item in brut_c:
            val = _verifier_chaine_non_vide(item, "cartouches", "config.toml")
            if not _IDENTIFIANT.fullmatch(val):
                raise ConfigurationInvalide(f"config.toml : cartouche invalide {val!r}")
            cartouches.add(val)
    for depot in depots.values():
        if depot.cartouche:
            cartouches.add(depot.cartouche)

    return Config(
        dossier_commandes=dossier_commandes,
        chemin_archives=chemin_archives,
        hub=hub,
        binaire_claude=binaire_claude,
        url_vigie=url_vigie,
        fichier_depots=fichier_depots,
        fichier_idees=fichier_idees,
        delai_architecte_s=delai_architecte_s,
        bail_duree_s=bail_duree_s,
        depots=depots,
        cartouches_connues=tuple(sorted(cartouches)),
        chemin_config=chemin_cfg if chemin_cfg.exists() else None,
        bail_grace_demarrage_s=bail_grace_demarrage_s,
        binaire_ia_delegue=binaire_ia_delegue,
        binaire_banc=binaire_banc,
        binaire_signataire=binaire_signataire,
        binaire_ssh_keygen=binaire_ssh_keygen,
        cle_publique_signature=cle_publique_signature,
        principal_signature=principal_signature,
        delai_signature_s=delai_signature_s,
    )
