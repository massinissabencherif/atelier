"""Mesures d'utilité : temps de Massi et de la Forge, natures, semaines, commandes illisibles."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atelier import interface, noyau
from atelier.etats import ETATS_ATTENTE_MASSI, ETATS_FINAUX, ETATS_TRAVAIL_FORGE, Etat
from atelier.interface import _PROCHAINE_ACTION_MASSI
from atelier.mesures import agreger_utilite, calculer_utilite_commande
from atelier.stockage import verrou_commande
from tests.test_etude import _creer_env_etude

T0 = datetime(2026, 12, 20, 19, 0, tzinfo=UTC)
MAINTENANT = datetime(2026, 12, 24, 21, 0, tzinfo=UTC)


def _commande(ident="c1", nature="modification", etapes=(), etat=None, **extra):
    """`etapes` : (état, durée en secondes) ; le dernier état est l'état courant."""
    instant, historique = extra.pop("debut", T0), []
    for nom, duree in etapes:
        historique.append({"etat": nom, "ts": instant.isoformat()})
        instant += timedelta(seconds=duree)
    return {
        "id": ident,
        "titre": f"Titre {ident}",
        "depot": "banc",
        "nature": nature,
        "etat": etat or etapes[-1][0],
        "cree_le": historique[0]["ts"],
        "historique_etats": historique,
        **extra,
    }


def _utilite(tmp_path: Path, cmd, maintenant=MAINTENANT):
    return calculer_utilite_commande(cmd, tmp_path, maintenant=maintenant)


REUSSIE = (("spec_en_cours", 60), ("spec_proposee", 30), ("en_fabrication", 300), ("livree", 200), ("acceptee", 0))


def test_etats_tous_classes():
    """Un nouvel état doit être rangé explicitement, et du même côté que l'action attendue de Massi."""
    assert ETATS_ATTENTE_MASSI | ETATS_TRAVAIL_FORGE | ETATS_FINAUX == set(Etat)
    assert not ETATS_ATTENTE_MASSI & ETATS_TRAVAIL_FORGE
    assert not (ETATS_ATTENTE_MASSI | ETATS_TRAVAIL_FORGE) & ETATS_FINAUX
    attendus = {e for e in set(Etat) - ETATS_FINAUX if _PROCHAINE_ACTION_MASSI[e.value]}
    assert ETATS_ATTENTE_MASSI == attendus


def test_massi_et_forge_somment_la_duree(tmp_path):
    u = _utilite(tmp_path, _commande(etapes=REUSSIE))
    assert (u["massi_s"], u["forge_s"], u["duree_totale_s"]) == (230.0, 360.0, 590.0)


def test_etat_courant_court_jusqu_a_maintenant_sauf_final(tmp_path):
    cmd = _commande(etapes=(("spec_en_cours", 60), ("spec_proposee", 0)))
    u = _utilite(tmp_path, cmd, maintenant=T0 + timedelta(seconds=160))
    assert (u["forge_s"], u["massi_s"]) == (60.0, 100.0)


def test_commande_en_cours_hors_des_taux(tmp_path):
    lot = [
        _utilite(tmp_path, _commande("a", etapes=REUSSIE, passes_count=1)),
        _utilite(tmp_path, _commande("b", etapes=(("spec_en_cours", 5), ("echec", 0)))),
        _utilite(tmp_path, _commande("c", etapes=(("spec_en_cours", 0),))),
        _utilite(tmp_path, _commande("d", etapes=(("spec_en_cours", 9), ("abandonnee", 0)))),
    ]
    b = agreger_utilite(lot, maintenant=MAINTENANT)["par_nature"]["modification"]
    assert (b["total"], b["terminees"], b["echecs"], b["en_cours"], b["abandonnees"]) == (4, 1, 1, 1, 1)
    assert b["taux_echec"] == 0.5
    assert b["taux_premier_passage"] == 1.0
    assert (lot[1]["massi_s"], lot[1]["forge_s"]) == (0.0, 5.0), "un échec laissé de côté n'est pas une attente"
    assert (b["duree_mediane_s"], b["massi_mediane_s"], b["forge_mediane_s"]) == (590.0, 230.0, 360.0)


def test_valeurs_inconnues_nulles_jamais_zero(tmp_path):
    vide = agreger_utilite([], maintenant=MAINTENANT)["par_nature"]["etude"]
    assert vide["total"] == 0
    assert [vide[c] for c in ("taux_echec", "taux_premier_passage", "duree_mediane_s", "massi_mediane_s")] == [None] * 4
    sans_historique = {**_commande(etapes=REUSSIE), "historique_etats": []}
    u = _utilite(tmp_path, sans_historique)
    assert u["duree_totale_s"] is u["massi_s"] is u["jetons"] is None


def test_semaines_vides_presentes_et_heure_de_paris(tmp_path):
    # Dimanche 23:30 UTC = lundi 00:30 à Paris : la commande appartient à la semaine suivante.
    fin = datetime(2026, 12, 20, 23, 30, tzinfo=UTC)
    cmd = _commande(etapes=(("spec_proposee", 60), ("acceptee", 0)), debut=fin - timedelta(seconds=60))
    semaines = agreger_utilite([_utilite(tmp_path, cmd)], maintenant=MAINTENANT)["semaines"]
    assert len(semaines) == 8
    assert semaines[-1] == {"semaine": "2026-W52", "terminees": 1, "echecs": 0, "massi_s": 60.0}
    assert all(s["terminees"] == 0 for s in semaines[:-1])


@pytest.mark.parametrize(
    ("nature", "fichier"), [("analyse", "analyse/collecte.json"), ("etude", "etude/fabrication.json")]
)
def test_jetons_analyse_et_etude_comptes(tmp_path, nature, fichier):
    chemin = tmp_path / fichier
    chemin.parent.mkdir(parents=True)
    chemin.write_text(json.dumps({"jetons_par_agent": {"codex": 100, "antigravity": 50}}), encoding="utf-8")
    u = _utilite(tmp_path, _commande(nature=nature, etapes=(("rapport_en_cours", 5), ("rapport_pret", 0))))
    assert u["jetons"] == 150
    bloc = agreger_utilite([u], maintenant=MAINTENANT)["par_nature"][nature]
    assert (bloc["terminees"], bloc["jetons_par_agent"]) == (1, {"codex": 100, "antigravity": 50})


def test_recentes_limitees_et_sans_champ_interne(tmp_path):
    lot = [
        _utilite(tmp_path, _commande(f"c{i:02d}", etapes=REUSSIE, debut=T0 + timedelta(minutes=i)))
        for i in range(25)
    ]
    recentes = agreger_utilite(lot, maintenant=MAINTENANT)["recentes"]
    assert [r["id"] for r in recentes[:2]] == ["c24", "c23"]
    assert len(recentes) == 20
    assert not {"jetons_par_agent", "dernier_changement"} & set(recentes[0])
    json.dumps(recentes)


def test_commande_corrompue_comptee_illisible_et_cles_historiques(tmp_path):
    cfg = _creer_env_etude(tmp_path)["config"]
    bonne = noyau.commander_etude("Étude.", "trone", config=cfg, lancer_travailleur=False)
    cassee = noyau.commander_etude("Autre étude.", "trone", config=cfg, lancer_travailleur=False)
    (cfg.dossier_commandes / cassee["id"] / "commande.json").write_text("{", encoding="utf-8")

    rep = interface.mesures_globales(cfg)
    assert rep["ok"] is True, rep
    d = rep["donnees"]
    assert (d["schema_version"], d["total"], d["illisibles"]) == (2, 1, 1)
    assert [r["id"] for r in d["recentes"]] == [bonne["id"]]
    assert {"taux_echec", "duree_totale_mediane_s", "duree_par_etat_p90_s", "jetons_par_agent_total"} <= set(d)
    json.dumps(d)


def test_echec_puis_nouvel_essai_a_attendu_massi(tmp_path):
    etapes = (("en_fabrication", 10), ("echec", 40), ("en_fabrication", 20), ("livree", 5), ("acceptee", 0))
    u = _utilite(tmp_path, _commande(etapes=etapes))
    assert (u["massi_s"], u["forge_s"]) == (45.0, 30.0)


def test_horodatage_manquant_ou_etat_inconnu_attribue_a_personne(tmp_path):
    cmd = _commande(etapes=(("spec_en_cours", 60), ("spec_proposee", 3600), ("en_fabrication", 30), ("acceptee", 0)))
    cmd["historique_etats"][1]["ts"] = None
    u = _utilite(tmp_path, cmd)
    assert (u["massi_s"], u["forge_s"]) == (0.0, 30.0)
    u = _utilite(tmp_path, _commande(etapes=(("etat_du_futur", 60), ("en_fabrication", 30), ("acceptee", 0))))
    assert (u["massi_s"], u["forge_s"]) == (0.0, 30.0)


def test_horodatage_sans_fuseau_lu_a_paris(tmp_path):
    cmd = _commande(etapes=(("spec_en_cours", 0), ("spec_proposee", 0), ("acceptee", 0)))
    # 20:00 à Paris = 19:00 UTC, soit T0.
    cmd["historique_etats"][0]["ts"] = "2026-12-20T20:00:00"
    cmd["historique_etats"][1]["ts"] = (T0 + timedelta(seconds=90)).isoformat()
    assert _utilite(tmp_path, cmd)["forge_s"] == 90.0


def test_semaines_au_passage_d_annee_et_echecs(tmp_path):
    maintenant = datetime(2027, 1, 6, 12, 0, tzinfo=UTC)
    cmd = _commande(etapes=(("spec_en_cours", 5), ("echec", 0)), debut=datetime(2026, 12, 30, 12, 0, tzinfo=UTC))
    semaines = agreger_utilite([_utilite(tmp_path, cmd, maintenant)], maintenant=maintenant)["semaines"]
    assert [s["semaine"] for s in semaines[-3:]] == ["2026-W52", "2026-W53", "2027-W01"]
    assert semaines[-2] == {"semaine": "2026-W53", "terminees": 0, "echecs": 1, "massi_s": 0.0}


def test_recentes_triees_par_instant_malgre_le_changement_d_heure(tmp_path):
    lot = []
    for ident, cree in (("avant", "2026-10-25T02:30:00+02:00"), ("apres", "2026-10-25T02:15:00+01:00")):
        lot.append(_utilite(tmp_path, {**_commande(ident, etapes=REUSSIE), "cree_le": cree}))
    recentes = agreger_utilite(lot, maintenant=MAINTENANT)["recentes"]
    assert [r["id"] for r in recentes] == ["apres", "avant"]


def test_lecture_seule_sans_verrou_ni_attente(tmp_path):
    """Un travailleur tient le verrou d'une commande : les mesures répondent quand même, sans rien écrire."""
    cfg = _creer_env_etude(tmp_path)["config"]
    cmd = noyau.commander_etude("Étude.", "trone", config=cfg, lancer_travailleur=False)
    dossier = cfg.dossier_commandes / cmd["id"]
    (dossier / ".verrou").unlink(missing_ok=True)
    dossier.chmod(0o500)
    try:
        d = interface.mesures_globales(cfg)["donnees"]
        assert (d["total"], d["illisibles"]) == (1, 0)
        assert not (dossier / ".verrou").exists()
    finally:
        dossier.chmod(0o700)
    with verrou_commande(dossier), ThreadPoolExecutor(1) as pool:
        # Le verrou est pris ici : une lecture qui l'attendrait ne rendrait jamais la main.
        assert pool.submit(interface.mesures_globales, cfg).result(timeout=10)["donnees"]["total"] == 1


def test_dossiers_abimes_comptes_sans_tout_faire_echouer(tmp_path):
    cfg = _creer_env_etude(tmp_path)["config"]
    ids = [
        noyau.commander_etude(f"Étude {i}.", "trone", config=cfg, lancer_travailleur=False)["id"] for i in range(4)
    ]
    dossiers = [cfg.dossier_commandes / i for i in ids]
    (dossiers[0] / "mesures.json").write_text('{"duree_totale_s": "abc", "duree_par_etat_s": "x"}', encoding="utf-8")
    donnees = json.loads((dossiers[1] / "commande.json").read_text(encoding="utf-8"))
    donnees["historique_etats"] = ["corrompu"]
    (dossiers[1] / "commande.json").write_text(json.dumps(donnees), encoding="utf-8")
    (dossiers[2] / "commande.json").unlink()
    dossiers[3].chmod(0o000)
    try:
        rep = interface.mesures_globales(cfg)
    finally:
        dossiers[3].chmod(0o700)
    assert rep["ok"] is True, rep
    d = rep["donnees"]
    assert (d["total"], d["illisibles"]) == (1, 3), "mesures.json abîmé : recalculé, pas perdu"
    assert d["recentes"][0]["id"] == ids[0]


def test_erreur_en_texte_sur_stderr(monkeypatch, tmp_path, capsys):
    from atelier import __main__ as cli

    monkeypatch.setattr(cli, "charger_config", lambda _c: None)
    monkeypatch.setattr(cli, "mesures_globales", lambda _c: {"ok": False, "erreur": {"code": "X", "message": "raté"}})
    assert cli.main(["mesures"]) == 1
    sortie = capsys.readouterr()
    assert sortie.out == "" and "Erreur [X] : raté" in sortie.err
