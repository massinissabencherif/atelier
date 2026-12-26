"""Interface en ligne de commande `atelier` (sortie lisible en français et --json pour le Trône)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from atelier.config import charger_config
from atelier.erreurs import DemandeInvalide, ErreurAtelier
from atelier.interface import (
    VERSION_API,
    commande as interface_commande,
    commandes as interface_commandes,
    mesures_globales,
    prochaine_action_massi,
)
from atelier.noyau import (
    abandonner,
    accepter,
    attendre_etape,
    classer,
    commander,
    commander_analyse,
    commander_etude,
    corriger_plan_etude,
    corriger_spec,
    etat,
    lancer_fabrication,
    reessayer,
    renvoyer,
    reprendre,
    valider_plan_etude,
    valider_spec,
)

SCHEMA_API_VERSION = VERSION_API


def _construire_parseur() -> argparse.ArgumentParser:
    commun_sous = argparse.ArgumentParser(add_help=False)
    commun_sous.add_argument(
        "--json",
        dest="format_json_sous",
        action="store_true",
        default=False,
        help="Afficher la réponse en JSON structuré (contrat API du Trône)",
    )
    commun_sous.add_argument(
        "--config",
        dest="chemin_config_sous",
        type=Path,
        default=None,
        help="Chemin vers config.toml (prioritaire sur ATELIER_CONFIG)",
    )

    parseur = argparse.ArgumentParser(
        prog="atelier",
        description="L'Atelier de commandes de la Forge",
    )
    parseur.add_argument(
        "--json",
        dest="format_json_global",
        action="store_true",
        default=False,
        help="Afficher la réponse en JSON structuré (contrat API du Trône)",
    )
    parseur.add_argument(
        "--config",
        dest="chemin_config_global",
        type=Path,
        default=None,
        help="Chemin vers config.toml (prioritaire sur ATELIER_CONFIG)",
    )

    sous = parseur.add_subparsers(dest="sous_commande", required=True)

    p_cmd = sous.add_parser("commander", parents=[commun_sous], help="Passer une nouvelle commande")
    p_cmd.add_argument("--depot", required=True, help="Nom du dépôt déclaré")
    p_cmd.add_argument("--titre", required=True, help="Titre court de la commande")
    source = p_cmd.add_mutually_exclusive_group(required=True)
    source.add_argument("--texte", help="Texte de la demande")
    source.add_argument("--idee", help="Identifiant d'une idée dans la boîte à idées du Trône")
    p_cmd.add_argument("--rapide", action="store_true", help="Utiliser la voie rapide (1 tâche)")
    p_cmd.add_argument("--cle-idempotence", default=None, help="Clé d'idempotence facultative")
    p_cmd.add_argument(
        "--attendre",
        action="store_true",
        help="Attendre la fin de l'étape d'architecte avant de rendre la main",
    )

    p_etat = sous.add_parser("etat", parents=[commun_sous], help="Consulter l'état des commandes")
    p_etat.add_argument("id", nargs="?", default=None, help="Identifiant d'une commande")

    sous.add_parser("mesures", parents=[commun_sous], help="Mesurer l'utilité de l'Atelier")

    p_val = sous.add_parser("valider-spec", parents=[commun_sous], help="Valider une spécification proposée")
    p_val.add_argument("id", help="Identifiant de la commande")
    p_val.add_argument("--revision", type=int, default=None)
    p_val.add_argument("--cle-idempotence", default=None)

    p_corr = sous.add_parser("corriger-spec", parents=[commun_sous], help="Demander une correction de spec")
    p_corr.add_argument("id", help="Identifiant de la commande")
    p_corr.add_argument("--remarque", required=True, help="Remarque de Massi pour l'architecte")
    p_corr.add_argument("--revision", type=int, default=None)
    p_corr.add_argument("--cle-idempotence", default=None)
    p_corr.add_argument("--attendre", action="store_true")

    p_ab = sous.add_parser("abandonner", parents=[commun_sous], help="Abandonner une commande")
    p_ab.add_argument("id", help="Identifiant de la commande")
    p_ab.add_argument("--motif", default=None)
    p_ab.add_argument("--revision", type=int, default=None)
    p_ab.add_argument("--cle-idempotence", default=None)

    p_re = sous.add_parser(
        "reessayer",
        parents=[commun_sous],
        help="Réessayer après un échec, un conflit ou un push en attente",
    )
    p_re.add_argument("id", help="Identifiant de la commande")
    p_re.add_argument("--revision", type=int, default=None)
    p_re.add_argument("--cle-idempotence", default=None)
    p_re.add_argument("--attendre", action="store_true")

    p_rep = sous.add_parser("reprendre", parents=[commun_sous], help="Reprendre une commande interrompue")
    p_rep.add_argument("id", help="Identifiant de la commande")
    p_rep.add_argument("--revision", type=int, default=None)
    p_rep.add_argument("--cle-idempotence", default=None)
    p_rep.add_argument("--attendre", action="store_true")

    p_fab = sous.add_parser("fabriquer", parents=[commun_sous], help="Lancer la fabrication d'une commande en attente")
    p_fab.add_argument("id", help="Identifiant de la commande")
    p_fab.add_argument("--revision", type=int, default=None)
    p_fab.add_argument("--cle-idempotence", default=None)
    p_fab.add_argument("--attendre", action="store_true")

    p_acc = sous.add_parser(
        "accepter",
        parents=[commun_sous],
        help="Accepter une commande livrée (Touch ID, fusion, retest et push)",
    )
    p_acc.add_argument("id", help="Identifiant de la commande")
    p_acc.add_argument("--revision", type=int, default=None)
    p_acc.add_argument("--cle-idempotence", default=None)

    p_renv = sous.add_parser("renvoyer", parents=[commun_sous], help="Renvoyer une commande livrée (passe N+1)")
    p_renv.add_argument("id", help="Identifiant de la commande")
    p_renv.add_argument("--remarque", required=True)
    p_renv.add_argument("--revision", type=int, default=None)
    p_renv.add_argument("--cle-idempotence", default=None)

    p_cl = sous.add_parser("classer", parents=[commun_sous], help="Classer un rapport prêt")
    p_cl.add_argument("id", help="Identifiant de la commande")
    p_cl.add_argument("--revision", type=int, default=None)
    p_cl.add_argument("--cle-idempotence", default=None)

    p_ana = sous.add_parser(
        "analyser",
        parents=[commun_sous],
        help="Lancer une analyse croisée en lecture seule",
    )
    p_ana.add_argument("--question", required=True, help="Question à analyser")
    cible_grp = p_ana.add_mutually_exclusive_group(required=True)
    cible_grp.add_argument("--depot", default=None, help="Nom du dépôt déclaré à analyser")
    cible_grp.add_argument(
        "--document", default=None, help="Chemin relatif d'un document dans le hub"
    )
    p_ana.add_argument(
        "--chemin",
        dest="chemins",
        action="append",
        default=None,
        help="Chemin relatif dans le dépôt (répétable, réservé à --depot)",
    )
    p_ana.add_argument(
        "--agent",
        dest="agents",
        action="append",
        default=None,
        help="Agent d'analyse retenu (codex ou antigravity, répétable)",
    )
    p_ana.add_argument("--conversation-id", default=None, help="Identifiant de conversation")
    p_ana.add_argument("--cle-idempotence", default=None, help="Clé d'idempotence facultative")
    p_ana.add_argument(
        "--attendre",
        action="store_true",
        help="Attendre la fin de l'analyse avant de rendre la main",
    )

    p_etude = sous.add_parser(
        "etudier",
        parents=[commun_sous],
        help="Préparer une étude expérimentale (plan proposé puis validé)",
    )
    p_etude.add_argument("--depot", required=True, help="Nom du dépôt déclaré")
    p_etude.add_argument("--question", required=True, help="Question de l'étude")
    p_etude.add_argument("--conversation-id", default=None, help="Identifiant de conversation")
    p_etude.add_argument("--cle-idempotence", default=None, help="Clé d'idempotence facultative")
    p_etude.add_argument(
        "--attendre",
        action="store_true",
        help="Attendre la proposition du plan d'étude avant de rendre la main",
    )

    p_val_etude = sous.add_parser(
        "valider-plan-etude",
        parents=[commun_sous],
        help="Valider un plan d'étude proposé et lancer fabrication/exécution",
    )
    p_val_etude.add_argument("id", help="Identifiant de l'étude")
    p_val_etude.add_argument("--revision", type=int, default=None)
    p_val_etude.add_argument("--cle-idempotence", default=None)
    p_val_etude.add_argument(
        "--attendre",
        action="store_true",
        help="Attendre la fin de l'étude avant de rendre la main",
    )

    p_corr_etude = sous.add_parser(
        "corriger-plan-etude",
        parents=[commun_sous],
        help="Demander une correction du plan d'étude proposé",
    )
    p_corr_etude.add_argument("id", help="Identifiant de l'étude")
    p_corr_etude.add_argument("--remarque", required=True, help="Remarque de Massi")
    p_corr_etude.add_argument("--revision", type=int, default=None)
    p_corr_etude.add_argument("--cle-idempotence", default=None)
    p_corr_etude.add_argument("--attendre", action="store_true")

    return parseur


def _afficher_commande_lisible(cmd: dict[str, Any]) -> str:
    lignes = [
        f"Commande : {cmd['id']}",
        f"Titre    : {cmd['titre']}",
        f"Dépôt    : {cmd['depot']}",
        f"Nature   : {cmd.get('nature', 'modification')}",
        f"État     : {cmd['etat']} (révision {cmd['revision']})",
        f"Voie     : {cmd['voie']}",
    ]
    if cmd.get("conversation_id"):
        lignes.append(f"Conv.    : {cmd['conversation_id']}")
    if cmd.get("classee"):
        lignes.append("Classée  : oui")
    if cmd.get("branche"):
        lignes.append(f"Branche  : {cmd['branche']}")
    if cmd.get("head_sha"):
        lignes.append(f"Head SHA : {cmd['head_sha']}")
    if cmd.get("merge_sha"):
        lignes.append(f"Merge SHA: {cmd['merge_sha']}")
    if cmd.get("merge_sha_en_attente"):
        lignes.append(f"Push att.: {cmd['merge_sha_en_attente']}")
    if cmd.get("alerte_main_local"):
        lignes.append(f"Main loc.: {cmd['alerte_main_local']}")
    if cmd.get("passes_count"):
        lignes.append(f"Passes   : {cmd['passes_count']}")
    action_suiv = prochaine_action_massi(str(cmd["etat"]), classee=bool(cmd.get("classee", False)))
    if action_suiv:
        lignes.append(f"Action   : {action_suiv}")
    if cmd.get("bascule_voie_normale"):
        lignes.append(f"Alerte   : basculée en voie normale ({cmd.get('motif_bascule')})")
    if cmd.get("motif_attente"):
        lignes.append(f"Attente  : {cmd['motif_attente']}")
    if cmd.get("spec_resume"):
        lignes.append(f"Résumé   : {cmd['spec_resume']}")
    if cmd.get("motif_echec"):
        lignes.append(f"Échec    : {cmd['motif_echec']}")
    if cmd.get("etape_interrompue"):
        lignes.append(f"Interr.  : étape {cmd['etape_interrompue']}")
    if cmd.get("motif_abandon"):
        lignes.append(f"Abandon  : {cmd['motif_abandon']}")
    return "\n".join(lignes)


def _afficher_liste_lisible(commandes: list[dict[str, Any]]) -> str:
    if not commandes:
        return "Aucune commande enregistrée."
    lignes = [f"{len(commandes)} commande(s) :"]
    for c in commandes:
        lignes.append(
            f"- {c['id']} | {c['depot']} | {c['etat']} (r{c['revision']}) | {c['titre']}"
        )
    return "\n".join(lignes)


def _duree(secondes: float | None) -> str:
    if secondes is None:
        return "inconnu"
    minutes, s = divmod(round(secondes), 60)
    heures, m = divmod(minutes, 60)
    if heures:
        return f"{heures} h {m:02d}"
    return f"{m} min {s:02d} s" if m else f"{s} s"


def _afficher_mesures(mesures: dict[str, Any]) -> str:
    lignes: list[str] = []
    for nature, b in mesures["par_nature"].items():
        if not b["total"]:
            continue
        lignes.append(
            f"{nature} : {b['terminees']} terminée(s), {b['echecs']} en échec, {b['en_cours']} en cours"
            + (f", {b['abandonnees']} abandonnée(s)" if b["abandonnees"] else "")
            + " ; "
            f"durée médiane {_duree(b['duree_mediane_s'])}, dont {_duree(b['massi_mediane_s'])} à attendre Massi"
        )
    if mesures["illisibles"]:
        lignes.append(f"{mesures['illisibles']} commande(s) illisible(s), non comptée(s).")
    return "\n".join(lignes) or "Aucune commande à mesurer."


def _imprimer_json(charge: dict[str, Any]) -> None:
    print(json.dumps(charge, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parseur = _construire_parseur()
    args = parseur.parse_args(argv)
    format_json = bool(args.format_json_global or args.format_json_sous)
    chemin_config = args.chemin_config_sous or args.chemin_config_global

    try:
        cfg = charger_config(chemin_config)
        sc = args.sous_commande
        resultat: Any

        if sc == "commander":
            resultat = commander(
                args.depot,
                args.titre,
                texte=args.texte,
                idee=args.idee,
                rapide=args.rapide,
                config=cfg,
                cle_idempotence=args.cle_idempotence,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "etat":
            if format_json:
                rep = (
                    interface_commandes(cfg)
                    if args.id is None
                    else interface_commande(cfg, args.id)
                )
                if not rep["ok"]:
                    _imprimer_json(
                        {
                            "schema_version": SCHEMA_API_VERSION,
                            "version_api": VERSION_API,
                            "ok": False,
                            "erreur": rep["erreur"],
                        }
                    )
                    return 1
                _imprimer_json(
                    {
                        "schema_version": SCHEMA_API_VERSION,
                        "version_api": VERSION_API,
                        "ok": True,
                        "donnees": rep["donnees"],
                    }
                )
                return 0
            resultat = etat(args.id, config=cfg)
        elif sc == "mesures":
            rep = mesures_globales(cfg)
            if format_json:
                _imprimer_json({"schema_version": SCHEMA_API_VERSION, **rep})
                return 0 if rep["ok"] else 1
            if not rep["ok"]:
                print(f"Erreur [{rep['erreur']['code']}] : {rep['erreur']['message']}", file=sys.stderr)
                return 1
            print(_afficher_mesures(rep["donnees"]))
            return 0
        elif sc == "valider-spec":
            resultat = valider_spec(
                args.id,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
        elif sc == "corriger-spec":
            resultat = corriger_spec(
                args.id,
                args.remarque,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "abandonner":
            resultat = abandonner(
                args.id,
                motif=args.motif,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
        elif sc == "reessayer":
            resultat = reessayer(
                args.id,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "reprendre":
            resultat = reprendre(
                args.id,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "fabriquer":
            resultat = lancer_fabrication(
                args.id,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "accepter":
            resultat = accepter(
                args.id,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
        elif sc == "renvoyer":
            resultat = renvoyer(
                args.id,
                args.remarque,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
        elif sc == "classer":
            resultat = classer(
                args.id,
                config=cfg,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
            )
        elif sc == "analyser":
            if args.document is not None:
                if args.chemins:
                    raise DemandeInvalide(
                        "L'option --chemin est réservée à --depot (incompatible avec --document)"
                    )
                cible_ana: dict[str, Any] = {"document": args.document}
            else:
                cible_ana = {"depot": args.depot, "chemins": list(args.chemins or [])}
            resultat = commander_analyse(
                args.question,
                cible_ana,
                agents=args.agents,
                conversation_id=args.conversation_id,
                config=cfg,
                cle_idempotence=args.cle_idempotence,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "etudier":
            resultat = commander_etude(
                args.question,
                args.depot,
                conversation_id=args.conversation_id,
                config=cfg,
                cle_idempotence=args.cle_idempotence,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "valider-plan-etude":
            resultat = valider_plan_etude(
                args.id,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
                config=cfg,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        elif sc == "corriger-plan-etude":
            resultat = corriger_plan_etude(
                args.id,
                args.remarque,
                revision=args.revision,
                cle_idempotence=args.cle_idempotence,
                config=cfg,
            )
            if args.attendre:
                resultat = attendre_etape(resultat["id"], config=cfg)
        else:
            parseur.error(f"Sous-commande inconnue : {sc}")
            return 2

        if format_json:
            _imprimer_json(
                {
                    "schema_version": SCHEMA_API_VERSION,
                    "version_api": VERSION_API,
                    "ok": True,
                    "donnees": resultat,
                }
            )
        elif isinstance(resultat, list):
            print(_afficher_liste_lisible(resultat))
        else:
            print(_afficher_commande_lisible(resultat))
        return 0

    except ErreurAtelier as exc:
        if format_json:
            _imprimer_json(
                {
                    "schema_version": SCHEMA_API_VERSION,
                    "version_api": VERSION_API,
                    "ok": False,
                    "erreur": exc.en_dict(),
                }
            )
        else:
            print(f"Erreur [{exc.code}] : {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
