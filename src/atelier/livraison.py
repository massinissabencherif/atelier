"""Construction de la carte de livraison (passes/<n>/livraison.json) et du rapport livraison.md (section 5)."""

from __future__ import annotations

from typing import Any

from atelier.stockage import horodatage_iso

SCHEMA_CARTE_LIVRAISON_VERSION = 1


def construire_contexte_livraison(
    *,
    commande: dict[str, Any],
    etat_passe: dict[str, Any],
    verification: dict[str, Any],
) -> dict[str, Any]:
    """Assemble le contexte structuré fourni à l'architecte confiné (`rediger_livraison`)."""
    return {
        "commande_id": commande["id"],
        "titre": commande["titre"],
        "depot": commande["depot"],
        "voie": commande["voie"],
        "passe": etat_passe["passe"],
        "branche": etat_passe["branche"],
        "base_sha": etat_passe["base_sha"],
        "head_sha": etat_passe["head_sha"],
        "remarque_renvoi": etat_passe.get("remarque_renvoi"),
        "taches": etat_passe.get("taches", []),
        "relecture": etat_passe.get("relecture"),
        "correction": etat_passe.get("correction"),
        "tests": verification["tests"],
        "banc": verification["banc"],
        "jetons_par_agent": etat_passe.get("jetons_par_agent", {}),
    }


def construire_carte_livraison(
    *,
    commande: dict[str, Any],
    etat_passe: dict[str, Any],
    verification: dict[str, Any],
    livraison_architecte: dict[str, Any],
    duree_livraison_s: float = 0.0,
    livre_le: str | None = None,
) -> dict[str, Any]:
    """Construit le document complet `passes/<n>/livraison.json` pour la carte du Trône."""
    relecture = etat_passe.get("relecture") or {}
    tests = verification["tests"]
    banc = verification["banc"]

    durees = dict(etat_passe.get("durees_etapes_s", {}))
    durees["verification"] = float(verification.get("duree_totale_s", 0.0))
    durees["livraison"] = round(float(duree_livraison_s), 3)

    # Section 5 : l'aperçu n'est proposé qu'après tests réussis dans l'Enclume et relecture sans bloquant.
    relecture_sans_bloquant = relecture.get("bloquants") == 0
    apercu_autorise = bool(tests.get("reussi") is True and relecture_sans_bloquant)

    num_passe = int(etat_passe["passe"])
    nombre_passes = max(num_passe, int(commande.get("passes_count", 0)))

    tests_carte = dict(tests)
    if isinstance(tests_carte.get("voisins"), dict):
        tests_carte["voisins"] = dict(tests_carte["voisins"])

    return {
        "schema_version": SCHEMA_CARTE_LIVRAISON_VERSION,
        "commande_id": str(commande["id"]),
        "passe": num_passe,
        "nombre_passes": nombre_passes,
        "titre": str(commande["titre"]),
        "depot": str(commande["depot"]),
        "voie": str(commande["voie"]),
        "branche": str(etat_passe["branche"]),
        "base_sha": str(etat_passe["base_sha"]),
        "head_sha": str(etat_passe["head_sha"]),
        "architecte": dict(livraison_architecte),
        "taches": list(etat_passe.get("taches", [])),
        "relecture": dict(relecture) if relecture else None,
        "correction": dict(etat_passe["correction"]) if etat_passe.get("correction") else None,
        "tests": tests_carte,
        "banc": dict(banc),
        "durees_par_etape_s": durees,
        "jetons_par_agent": dict(etat_passe.get("jetons_par_agent", {})),
        "apercu_autorise": apercu_autorise,
        "livre_le": livre_le or horodatage_iso(),
    }


def rendre_livraison_markdown(carte: dict[str, Any]) -> str:
    """Rend `passes/<n>/livraison.md` en français lisible pour Massi."""
    arch = carte["architecte"]
    tests = carte["tests"]
    banc = carte["banc"]
    relecture = carte.get("relecture") or {}
    correction = carte.get("correction")

    lignes = [
        f"# Livraison — {carte['titre']} (passe {carte['passe']})",
        "",
        "| Champ | Valeur |",
        "| --- | --- |",
        f"| Commande | `{carte['commande_id']}` |",
        f"| Dépôt | `{carte['depot']}` |",
        f"| Voie | {carte['voie']} |",
        f"| Branche | `{carte['branche']}` |",
        f"| Base SHA | `{carte['base_sha']}` |",
        f"| Head SHA | `{carte['head_sha']}` |",
        f"| Nombre de passes | {carte['nombre_passes']} |",
        f"| Verdict architecte | **{arch['verdict_architecte']}** |",
        f"| Tests Enclume | **{tests['statut']}** (code `{tests['code']}`, {tests['duree_s']} s) |",
        f"| Banc d'essai | {banc['statut']}" + (f" — {banc['verdict']}" if banc.get("verdict") else "") + " |",
        f"| Aperçu autorisé | {'oui' if carte['apercu_autorise'] else 'non'} |",
        "",
        "## Résumé de l'architecte",
        "",
        arch["resume"],
        "",
        f"**Recommandation :** {arch['recommandation']}",
        "",
    ]

    points = arch.get("points_attention") or []
    if points:
        lignes += ["## Points d'attention", ""]
        lignes += [f"- {pt}" for pt in points]
        lignes.append("")

    lignes += ["## Tâches réalisées", ""]
    for tache in carte.get("taches", []):
        bascule = " *(bascule quota)*" if tache.get("bascule_quota") else ""
        fichiers = ", ".join(f"`{f}`" for f in tache.get("fichiers_modifies", [])) or "(aucun changement)"
        lignes.append(
            f"- **Tâche {tache['index']}** — {tache['titre']} "
            f"({tache['agent_effectif']}{bascule}, {tache['duree_s']} s, {tache['jetons']} jetons) : {fichiers}"
        )
    lignes.append("")

    lignes += ["## Relecture croisée et correction", ""]
    if relecture:
        bloquants = relecture.get("bloquants")
        if bloquants == "inconnu":
            lignes.append(
                f"- Agent : {relecture.get('agent_effectif')} — **verdict absent (`bloquants=inconnu`)** : "
                "aucune passe de correction automatique lancée."
            )
        else:
            lignes.append(
                f"- Agent : {relecture.get('agent_effectif')} — `VERDICT: bloquants={bloquants}` "
                f"({relecture.get('duree_s')} s, {relecture.get('jetons')} jetons)."
            )
        if correction:
            fichiers_c = ", ".join(f"`{f}`" for f in correction.get("fichiers_modifies", [])) or "(aucun changement)"
            lignes.append(
                f"- **Passe de correction unique** ({correction.get('agent_effectif')}, "
                f"{correction.get('duree_s')} s, {correction.get('jetons')} jetons) : {fichiers_c}. "
                "Aucune seconde relecture automatique n'a été exécutée."
            )
    else:
        lignes.append("- Aucune relecture enregistrée.")
    lignes.append("")

    lignes += [
        "## Vérification dans l'Enclume",
        "",
        f"- Commande nommée : `{tests['nom']}` (`{tests['commande']}`)",
        f"- Image : `{tests['image']}` · Réseau : `{tests['reseau']}`",
        f"- Statut : `{tests['statut']}` · Code : `{tests['code']}` · Durée : {tests['duree_s']} s",
    ]
    voisins = tests.get("voisins") or {}
    if voisins:
        details_voisins = ", ".join(
            f"`{nom}` @ `{sha}`" for nom, sha in sorted(voisins.items())
        )
        lignes.append(f"- Dépôts voisins : {details_voisins}")
    lignes.append("")
    if tests.get("sortie"):
        lignes += ["```", tests["sortie"].rstrip(), "```", ""]

    lignes += ["## Durées et jetons", ""]
    for etape, duree in sorted(carte.get("durees_par_etape_s", {}).items()):
        lignes.append(f"- Durée `{etape}` : {duree} s")
    for agent, jetons in sorted(carte.get("jetons_par_agent", {}).items()):
        lignes.append(f"- Jetons `{agent}` : {jetons}")
    lignes.append("")

    return "\n".join(lignes)
