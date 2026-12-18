"""Point d'entrée du processus détaché exécutant une étape longue avec bail."""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path

from atelier.config import charger_config
from atelier.etats import Etat
from atelier.noyau import _finaliser_annulation_si_demandee, executer_etape
from atelier.stockage import dossier_de_commande, liberer_bail, renouveler_bail


def _gerer_sigterm(_signum: int, _frame: object) -> None:
    raise SystemExit(143)


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGTERM, _gerer_sigterm)
    parser = argparse.ArgumentParser(prog="atelier._travailleur")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--commande", required=True)
    parser.add_argument("--etape", required=True)
    parser.add_argument("--revision", type=int, required=True)
    parser.add_argument("--jeton", required=True)
    args = parser.parse_args(argv)

    config = charger_config(args.config)
    dossier = dossier_de_commande(config.dossier_commandes, args.commande)
    etape = Etat(args.etape)
    jeton = args.jeton

    # Attendre que le parent ait posé le bail sous verrou puis le renouveler
    renouveler_bail(dossier, jeton, duree_s=config.bail_duree_s, etape=etape)

    arret = threading.Event()
    intervalle = max(1.0, config.bail_duree_s / 3.0)

    def battement() -> None:
        while not arret.wait(intervalle):
            if not renouveler_bail(dossier, jeton, duree_s=config.bail_duree_s):
                break

    fil = threading.Thread(target=battement, daemon=True)
    fil.start()
    try:
        executer_etape(
            config,
            args.commande,
            etape,
            revision_attendue=args.revision,
            jeton_bail=jeton,
        )
        return 0
    except SystemExit:
        _finaliser_annulation_si_demandee(config, args.commande)
        return 143
    finally:
        arret.set()
        fil.join(timeout=2.0)
        liberer_bail(dossier, jeton)


if __name__ == "__main__":
    raise SystemExit(main())
