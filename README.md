# Atelier de commandes de la Forge

D'une commande à une branche livrée : spec par un architecte confiné, fabrication par les agents de la
Forge, vérification dans l'Enclume, acceptation par Massi (Touch ID). Conception :
`hub/conception/2026-12-18-atelier.md`.

## Architecture (livraison 1 — noyau)

- `atelier.erreurs` : erreurs structurées `{code, message, details}` (`TRANSITION_INTERDITE`, `REVISION_PERIMEE`, `BAIL_PERDU`, `PLAN_INVALIDE`, `NON_IMPLEMENTE`, etc.).
- `atelier.config` : chargement et validation stricte de `~/.labo-ia/atelier/config.toml` (`ATELIER_CONFIG` pour les tests) et `~/.labo-ia/atelier/depots.toml` (`[depots.<nom>]`).
- `atelier.etats` : machine à états exhaustive (`Etat`, `TRANSITIONS`, `valider_transition`), conforme à la conception et à son additif du 2026-12-18.
- `atelier.stockage` : écritures atomiques (`tmp` + `fsync` + `os.replace`), verrous `fcntl` par commande, par dépôt et verrou global de création (`.cles-creation.json`), `commande.json` avec révision/CAS, outbox durable (`.outbox/`) écrite avant la publication de l'état avec réconciliation idempotente vers `journal.jsonl` et les Archives, baux avec statut `demarrage` (délai de grâce 30 s) puis `actif` (`pid` + heure de départ + jeton), `recuperer_interrompues()` et clés d'idempotence `<id>:<révision>:<action>`.
- `atelier.plan` : schéma JSON v1 et validateur strict de `plan.json` (dépôts, agents, tests nommés, cartouches connues, chemins relatifs sans `..`, sans lien symbolique, sans chemin absolu, 1 à 6 tâches, délais ≤ 90 min).
- `atelier.architecte` : appel confiné de Claude sans interface selon les options exactes de la section 3 (`rediger_spec`, `rediger_plan`, `rediger_livraison`), validation de la sortie avant toute écriture par l'Atelier.
- `atelier.registre` : inscription de chaque transition au registre chaîné des Archives avec les empreintes SHA-256 des documents.
- `atelier.noyau` et `atelier._travailleur` : façade métier (`commander`, `etat`, `valider_spec`, `corriger_spec`, `abandonner`, `reessayer`, `reprendre`) avec exécution des étapes longues en processus détaché sous bail, et points d'entrée `NonImplemente` pour les livraisons 2 et 3 (`lancer_fabrication`, `verifier_commande`, `accepter`, `renvoyer`).
- `atelier.__main__` : commande CLI `atelier` (sortie lisible en français et `--json` versionné pour le Trône).

## Configuration

`~/.labo-ia/atelier/config.toml` :

```toml
dossier_commandes = "~/.labo-ia/atelier/commandes"
chemin_archives = "~/Desktop/archives"
hub = "~/Desktop/hub"
binaire_claude = "claude"
url_vigie = "http://127.0.0.1:8765/api/usage"
fichier_depots = "~/.labo-ia/atelier/depots.toml"
fichier_idees = "~/.labo-ia/trone/idees.jsonl"
delai_architecte_s = 300
bail_duree_s = 120
bail_grace_demarrage_s = 30
```

`~/.labo-ia/atelier/depots.toml` :

```toml
[depots.trone]
chemin = "~/Desktop/trone"
visibilite = "public"       # "public" ou "prive"
image = "enclume-python"
reseau = "paquets"          # "aucun", ou "paquets" uniquement si public
cartouche = "tests-python"  # facultatif

[depots.trone.tests]
unit = "pytest -q"

[depots.trone.limites]
duree_s = 600
memoire_mo = 2048
cpus = 1.0
```

## Commande `atelier`

```bash
atelier commander --depot trone --titre "Zone Commandes" --texte "..." [--rapide] [--attendre] [--json]
atelier etat [id] [--json]
atelier valider-spec <id> [--revision N] [--cle-idempotence CLE] [--json]
atelier corriger-spec <id> --remarque "..." [--attendre] [--json]
atelier abandonner <id> [--motif "..."] [--json]
atelier reessayer <id> [--attendre] [--json]
atelier reprendre <id> [--attendre] [--json]
```

## Tests

```bash
pytest -q
```
