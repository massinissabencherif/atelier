"""Gestion de la branche de commande `atelier/<id>` : création, contrôle de périmètre et CAS git."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from atelier.erreurs import ErreurBranche

ZERO_SHA = "0" * 40
_MODE_SYMLINK = "120000"
_REF_VALIDE = re.compile(r"^[A-Za-z0-9_./@^~-]+$")


def _valider_ref_git(ref: str) -> str:
    if (
        not isinstance(ref, str)
        or not ref
        or len(ref) > 200
        or ref.startswith("-")
        or ".." in ref
        or not _REF_VALIDE.fullmatch(ref)
    ):
        raise ErreurBranche(
            f"Référence git invalide : {ref!r}",
            code="REF_INVALIDE",
            details={"ref": ref},
        )
    return ref


@dataclass(frozen=True)
class ResultatAvanceBranche:
    """Résultat d'une avance rapide CAS de `atelier/<id>`."""

    branche: str
    ancien_sha: str
    nouveau_sha: str
    fichiers_modifies: tuple[str, ...]


def nom_branche_commande(commande_id: str) -> str:
    return f"atelier/{commande_id}"


def ref_branche_commande(commande_id: str) -> str:
    return f"refs/heads/atelier/{commande_id}"


def nom_branche_etude(commande_id: str, variante: str) -> str:
    return f"etude/{commande_id}/{variante}"


def ref_branche_etude(commande_id: str, variante: str) -> str:
    return f"refs/heads/etude/{commande_id}/{variante}"


def lister_branches_etude(depot: Path, commande_id: str) -> list[str]:
    """Liste les branches locales `etude/<commande_id>/*` dans le dépôt."""
    _valider_ref_git(f"refs/heads/etude/{commande_id}")
    prefixe_ref = f"refs/heads/etude/{commande_id}/"
    res = _git(depot, ["for-each-ref", "--format=%(refname)", prefixe_ref])
    if res.returncode != 0:
        raise ErreurBranche(
            f"Impossible de lister les branches d'étude pour {commande_id} : {res.stderr.strip()}",
            code="ERREUR_GIT",
            details={"depot": str(depot), "commande_id": commande_id, "stderr": res.stderr.strip()},
        )
    branches: list[str] = []
    for ligne in res.stdout.splitlines():
        ref = ligne.strip()
        if ref.startswith(prefixe_ref):
            branches.append(ref.removeprefix("refs/heads/"))
    return sorted(branches)


def supprimer_branches_etude(depot: Path, commande_id: str) -> list[str]:
    """Supprime localement toutes les branches `etude/<commande_id>/*` (aucun push, aucun remote).

    Renvoie la liste triée des noms courts des branches supprimées.
    """
    _valider_ref_git(f"refs/heads/etude/{commande_id}")
    prefixe_ref = f"refs/heads/etude/{commande_id}/"
    res = _git(depot, ["for-each-ref", "--format=%(refname) %(objectname)", prefixe_ref])
    if res.returncode != 0:
        raise ErreurBranche(
            f"Impossible de lister les branches d'étude pour {commande_id} : {res.stderr.strip()}",
            code="ERREUR_GIT",
            details={"depot": str(depot), "commande_id": commande_id, "stderr": res.stderr.strip()},
        )

    cibles: list[tuple[str, str]] = []
    for ligne in res.stdout.splitlines():
        texte = ligne.strip()
        if not texte:
            continue
        parties = texte.split(" ", 1)
        if len(parties) != 2:
            continue
        ref, sha = parties[0].strip(), parties[1].strip()
        if ref.startswith(prefixe_ref) and sha:
            cibles.append((ref, sha))

    if not cibles:
        return []

    head_res = _git(depot, ["symbolic-ref", "-q", "HEAD"])
    head_ref = head_res.stdout.strip() if head_res.returncode == 0 else ""

    supprimees: list[str] = []
    for ref, sha in sorted(cibles):
        if head_ref and ref == head_ref:
            raise ErreurBranche(
                f"Impossible de supprimer la branche d'étude actuellement cochée : {ref}",
                code="BRANCHE_ACTIVE",
                details={"depot": str(depot), "commande_id": commande_id, "ref": ref},
            )
        del_res = _git(depot, ["update-ref", "-d", ref, sha])
        if del_res.returncode != 0:
            raise ErreurBranche(
                f"Impossible de supprimer la branche locale {ref} : {del_res.stderr.strip()}",
                code="ERREUR_GIT",
                details={
                    "depot": str(depot),
                    "commande_id": commande_id,
                    "ref": ref,
                    "stderr": del_res.stderr.strip(),
                },
            )
        supprimees.append(ref.removeprefix("refs/heads/"))

    restantes = lister_branches_etude(depot, commande_id)
    if restantes:
        raise ErreurBranche(
            f"Des branches locales d'étude subsistent après suppression pour {commande_id} : "
            f"{', '.join(restantes)}",
            code="NETTOYAGE_INCOMPLET",
            details={
                "depot": str(depot),
                "commande_id": commande_id,
                "branches_restantes": restantes,
            },
        )
    return supprimees


def _git(depot: Path, args: list[str], *, binaire: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(depot), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=not binaire,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ErreurBranche(
            f"Erreur git dans {depot} ({' '.join(args)}) : {exc}",
            code="ERREUR_GIT",
            details={"depot": str(depot), "args": args},
        ) from exc


def resoudre_ref(depot: Path, ref: str) -> str:
    """Résout une référence git en SHA de commit complet (40 hex)."""
    ref_ok = _valider_ref_git(ref)
    res = _git(depot, ["rev-parse", "--verify", f"{ref_ok}^{{commit}}"])
    if res.returncode != 0:
        raise ErreurBranche(
            f"Référence git introuvable ou invalide : {ref!r}",
            code="REF_INTROUVABLE",
            details={"depot": str(depot), "ref": ref, "stderr": res.stderr.strip()},
        )
    sha = res.stdout.strip()
    if not sha:
        raise ErreurBranche(
            f"SHA vide pour la référence {ref!r}",
            code="REF_INTROUVABLE",
            details={"depot": str(depot), "ref": ref},
        )
    return sha


def tete_main(depot: Path) -> str:
    """Renvoie le SHA de tête de `refs/heads/main` dans le dépôt."""
    return resoudre_ref(depot, "refs/heads/main")


def branche_existe(depot: Path, ref: str) -> bool:
    res = _git(depot, ["show-ref", "--verify", "--quiet", ref])
    return res.returncode == 0


def _creer_branche_cible(
    depot: Path,
    nom: str,
    ref: str,
    *,
    base_sha: str | None = None,
) -> tuple[str, str]:
    _valider_ref_git(ref)
    sha_cible = resoudre_ref(depot, base_sha) if base_sha else tete_main(depot)
    if branche_existe(depot, ref):
        sha_actuel = resoudre_ref(depot, ref)
        if sha_actuel != sha_cible:
            raise ErreurBranche(
                f"Course détectée sur {nom} au démarrage : "
                f"tête attendue {sha_cible[:12]}, actuelle {sha_actuel[:12]}",
                code="BRANCHE_COURSE",
                details={
                    "branche": nom,
                    "sha_attendu": sha_cible,
                    "sha_actuel": sha_actuel,
                },
            )
        return nom, sha_actuel

    res = _git(depot, ["update-ref", ref, sha_cible, ZERO_SHA])
    if res.returncode != 0:
        raise ErreurBranche(
            f"Impossible de créer la branche {nom} au commit {sha_cible} : {res.stderr.strip()}",
            code="BRANCHE_COURSE",
            details={"branche": nom, "base_sha": sha_cible, "stderr": res.stderr.strip()},
        )
    return nom, sha_cible


def creer_branche_commande(
    depot: Path,
    commande_id: str,
    *,
    base_sha: str | None = None,
) -> tuple[str, str]:
    """Crée `atelier/<id>` à la tête attendue, ou vérifie strictement la ref préexistante.

    Une branche déjà présente n'est idempotente que si elle pointe exactement sur `base_sha`
    (ou la tête de `main` par défaut). Elle n'est jamais adoptée silencieusement.
    """
    return _creer_branche_cible(
        depot,
        nom_branche_commande(commande_id),
        ref_branche_commande(commande_id),
        base_sha=base_sha,
    )


def creer_branche_etude(
    depot: Path,
    commande_id: str,
    variante: str,
    *,
    base_sha: str,
) -> tuple[str, str]:
    """Crée la branche temporaire locale `etude/<id>/<variante>` depuis `base_sha`."""
    return _creer_branche_cible(
        depot,
        nom_branche_etude(commande_id, variante),
        ref_branche_etude(commande_id, variante),
        base_sha=base_sha,
    )


def verifier_descendance(depot: Path, sha_ancetre: str, ref_descendant: str) -> None:
    """Vérifie que `ref_descendant` descend bien de `sha_ancetre` (avance rapide possible)."""
    ancetre_ok = _valider_ref_git(sha_ancetre)
    desc_ok = _valider_ref_git(ref_descendant)
    res = _git(depot, ["merge-base", "--is-ancestor", ancetre_ok, desc_ok])
    if res.returncode == 0:
        return
    if res.returncode == 1:
        raise ErreurBranche(
            f"La branche {ref_descendant!r} ne descend pas de la tête attendue ({sha_ancetre[:12]})",
            code="BRANCHE_DIVERGENTE",
            details={"ancetre": sha_ancetre, "cible": ref_descendant},
        )
    raise ErreurBranche(
        f"Erreur lors de la vérification d'ascendance ({sha_ancetre} -> {ref_descendant}) : {res.stderr.strip()}",
        code="ERREUR_GIT",
        details={"ancetre": sha_ancetre, "cible": ref_descendant, "stderr": res.stderr.strip()},
    )


def fichiers_modifies_et_modes(depot: Path, sha_base: str, ref_cible: str) -> tuple[list[str], list[str]]:
    """Renvoie `(chemins_modifies, chemins_liens_symboliques)` entre `sha_base` et `ref_cible`.

    Utilise `--no-renames` afin qu'un renommage expose à la fois l'ancien et le nouveau chemin.
    """
    res = _git(
        depot,
        ["diff", "--raw", "-z", "--no-renames", f"{sha_base}..{ref_cible}"],
        binaire=True,
    )
    if res.returncode != 0:
        stderr_txt = res.stderr.decode("utf-8", errors="replace").strip()
        raise ErreurBranche(
            f"Impossible de lister les fichiers modifiés entre {sha_base[:12]} et {ref_cible} : {stderr_txt}",
            code="ERREUR_GIT",
            details={"base": sha_base, "cible": ref_cible},
        )

    brut: bytes = res.stdout
    if not brut:
        return [], []

    jetons = brut.split(b"\x00")
    fichiers: list[str] = []
    symlinks: list[str] = []
    i = 0
    while i + 1 < len(jetons):
        meta_b = jetons[i]
        chemin_b = jetons[i + 1]
        i += 2
        if not meta_b:
            continue
        meta = meta_b.decode("utf-8", errors="replace").lstrip(":")
        parties = meta.split()
        chemin = chemin_b.decode("utf-8", errors="replace")
        fichiers.append(chemin)
        if len(parties) >= 2 and parties[1] == _MODE_SYMLINK:
            symlinks.append(chemin)

    return fichiers, symlinks


def _segment_glob_en_regex(segment: str) -> str:
    i, n = 0, len(segment)
    morceaux: list[str] = []
    while i < n:
        c = segment[i]
        i += 1
        if c == "*":
            morceaux.append("[^/]*")
        elif c == "?":
            morceaux.append("[^/]")
        elif c == "[":
            j = i
            if j < n and segment[j] in ("!", "^"):
                j += 1
            if j < n and segment[j] == "]":
                j += 1
            while j < n and segment[j] != "]":
                j += 1
            if j >= n:
                morceaux.append(r"\[")
            else:
                contenu = segment[i:j]
                if contenu and contenu[0] in ("!", "^"):
                    contenu = "^/" + contenu[1:]
                morceaux.append("[" + contenu + "]")
                i = j + 1
        else:
            morceaux.append(re.escape(c))
    return "".join(morceaux)


def _compiler_motif_posix(motif: str) -> re.Pattern[str]:
    norm = PurePosixPath(motif.strip()).as_posix()
    segments_bruts = norm.split("/")
    # Fusionner les ** consécutifs
    segments: list[str] = []
    for seg in segments_bruts:
        if seg == "**" and segments and segments[-1] == "**":
            continue
        segments.append(seg)

    if segments == ["**"]:
        return re.compile(r"^.+$")

    morceaux: list[str] = ["^"]
    nb = len(segments)
    for idx, seg in enumerate(segments):
        if seg == "**":
            if idx == 0:
                morceaux.append(r"(?:.+/)?")
            elif idx == nb - 1:
                morceaux.append(r"/.+")
            else:
                morceaux.append(r"/(?:.+/)?")
        else:
            if idx > 0 and segments[idx - 1] != "**":
                morceaux.append("/")
            morceaux.append(_segment_glob_en_regex(seg))
    morceaux.append("$")
    return re.compile("".join(morceaux))


def motif_autorise_correspond(chemin: str, motif: str) -> bool:
    """Indique si un chemin relatif POSIX correspond strictement à un motif autorisé."""
    if not chemin or not motif:
        return False
    if chemin.startswith("/") or "\\" in chemin or "\x00" in chemin:
        return False
    posix = PurePosixPath(chemin)
    if posix.is_absolute() or any(p in ("", ".", "..") for p in posix.parts):
        return False
    chemin_norm = posix.as_posix()

    motif_net = motif.strip()
    if motif_net.endswith("/") and not any(c in motif_net for c in ("*", "?", "[")):
        prefixe = PurePosixPath(motif_net).as_posix()
        return chemin_norm.startswith(prefixe + "/")

    patron = _compiler_motif_posix(motif_net)
    return patron.match(chemin_norm) is not None


def verifier_fichiers_autorises(
    fichiers: list[str],
    fichiers_autorises: list[str],
    *,
    liens_symboliques: list[str] = (),
) -> None:
    """Vérifie que tous les fichiers modifiés restent dans `fichiers_autorises` sans lien symbolique."""
    if liens_symboliques:
        raise ErreurBranche(
            f"Lien symbolique interdit créé/modifié par la délégation : {', '.join(liens_symboliques)}",
            code="LIEN_SYMBOLIQUE_INTERDIT",
            details={"liens_symboliques": list(liens_symboliques)},
        )

    hors_perimetre: list[str] = []
    for chemin in fichiers:
        posix = PurePosixPath(chemin)
        interdit_systeme = any(
            p in ("..", ".git", ".env") or p.startswith(".env.") for p in posix.parts
        )
        if interdit_systeme or not any(
            motif_autorise_correspond(chemin, motif) for motif in fichiers_autorises
        ):
            hors_perimetre.append(chemin)

    if hors_perimetre:
        raise ErreurBranche(
            f"Modification hors fichiers autorisés : {', '.join(hors_perimetre)}",
            code="FICHIERS_HORS_PERIMETRE",
            details={
                "hors_perimetre": hors_perimetre,
                "autorises": list(fichiers_autorises),
            },
        )


def _avancer_branche_cible(
    depot: Path,
    nom: str,
    ref_cmd: str,
    *,
    ancien_sha_attendu: str,
    nouvelle_ref: str | None,
    fichiers_autorises: list[str],
) -> ResultatAvanceBranche:
    _valider_ref_git(ref_cmd)
    if nouvelle_ref is None:
        res = _git(depot, ["update-ref", ref_cmd, ancien_sha_attendu, ancien_sha_attendu])
        if res.returncode != 0:
            raise ErreurBranche(
                f"Course détectée sur {nom} : la tête a bougé (attendue {ancien_sha_attendu[:12]})",
                code="BRANCHE_COURSE",
                details={"branche": nom, "ancien_sha_attendu": ancien_sha_attendu},
            )
        return ResultatAvanceBranche(
            branche=nom,
            ancien_sha=ancien_sha_attendu,
            nouveau_sha=ancien_sha_attendu,
            fichiers_modifies=(),
        )

    nouveau_sha = resoudre_ref(depot, nouvelle_ref)
    verifier_descendance(depot, ancien_sha_attendu, nouveau_sha)
    modifies, symlinks = fichiers_modifies_et_modes(depot, ancien_sha_attendu, nouveau_sha)
    verifier_fichiers_autorises(modifies, fichiers_autorises, liens_symboliques=symlinks)

    res = _git(depot, ["update-ref", ref_cmd, nouveau_sha, ancien_sha_attendu])
    if res.returncode != 0:
        raise ErreurBranche(
            f"Course détectée sur {nom} : la tête a bougé avant avance vers {nouveau_sha[:12]}",
            code="BRANCHE_COURSE",
            details={
                "branche": nom,
                "ancien_sha_attendu": ancien_sha_attendu,
                "nouveau_sha": nouveau_sha,
                "stderr": res.stderr.strip(),
            },
        )

    return ResultatAvanceBranche(
        branche=nom,
        ancien_sha=ancien_sha_attendu,
        nouveau_sha=nouveau_sha,
        fichiers_modifies=tuple(modifies),
    )


def avancer_branche_commande(
    depot: Path,
    commande_id: str,
    *,
    ancien_sha_attendu: str,
    nouvelle_ref: str | None,
    fichiers_autorises: list[str],
) -> ResultatAvanceBranche:
    """Vérifie descendance et périmètre puis avance `atelier/<id>` par `git update-ref` CAS."""
    return _avancer_branche_cible(
        depot,
        nom_branche_commande(commande_id),
        ref_branche_commande(commande_id),
        ancien_sha_attendu=ancien_sha_attendu,
        nouvelle_ref=nouvelle_ref,
        fichiers_autorises=fichiers_autorises,
    )


def avancer_branche_etude(
    depot: Path,
    commande_id: str,
    variante: str,
    *,
    ancien_sha_attendu: str,
    nouvelle_ref: str | None,
    fichiers_autorises: list[str],
) -> ResultatAvanceBranche:
    """Vérifie descendance et périmètre puis avance `etude/<id>/<variante>` par CAS."""
    return _avancer_branche_cible(
        depot,
        nom_branche_etude(commande_id, variante),
        ref_branche_etude(commande_id, variante),
        ancien_sha_attendu=ancien_sha_attendu,
        nouvelle_ref=nouvelle_ref,
        fichiers_autorises=fichiers_autorises,
    )
