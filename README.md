# Atelier de commandes de la Forge

D'une commande à une branche livrée : spec par un architecte confiné, fabrication par les agents de la
Forge, vérification dans l'Enclume, acceptation par Massi (Touch ID). Conception :
`hub/conception/2026-12-18-atelier.md`.

## Architecture (livraisons 1 et 2 — noyau et fabrication)

- `atelier.erreurs` : erreurs structurées `{code, message, details}` (`TRANSITION_INTERDITE`, `REVISION_PERIMEE`, `BAIL_PERDU`, `PLAN_INVALIDE`, `ERREUR_QUOTAS`, `ERREUR_BRANCHE`, `ERREUR_DELEGATION`, `ERREUR_VERIFICATION`, `NON_IMPLEMENTE`, etc.).
- `atelier.config` : chargement et validation stricte de `~/.labo-ia/atelier/config.toml` (`ATELIER_CONFIG` pour les tests ; binaires `binaire_claude`, `binaire_ia_delegue`, `binaire_banc`) et `~/.labo-ia/atelier/depots.toml` (`[depots.<nom>]`).
- `atelier.etats` : machine à états exhaustive (`Etat`, `TRANSITIONS`, `valider_transition`), conforme à la conception et à son additif du 2026-12-18 (incluant `en_fabrication -> en_attente` sur quota dépassé / Vigie injoignable).
- `atelier.stockage` : écritures atomiques (`tmp` + `fsync` + `os.replace`), verrous `fcntl` par commande, par dépôt et verrou global de création (`.cles-creation.json`), `commande.json` avec révision/CAS, outbox durable (`.outbox/`) réconciliée de façon idempotente vers `journal.jsonl` et les Archives, baux avec statut `demarrage` (délai de grâce 30 s) puis `actif` (`pid` + heure de départ + jeton), `recuperer_interrompues()` et clés d'idempotence `<id>:<révision>:<action>`.
- `atelier.plan` : schéma JSON v1 et validateur strict de `plan.json` (dépôts, agents, tests nommés, cartouches connues, chemins relatifs sans `..`, sans lien symbolique, sans chemin absolu, 1 à 6 tâches, délais ≤ 90 min).
- `atelier.architecte` : appel confiné de Claude sans interface selon les options exactes de la section 3 (`rediger_spec`, `rediger_plan`, `rediger_livraison`), validation de la sortie avant toute écriture par l'Atelier.
- `atelier.quotas` : lecture de la Vigie (`/api/usage`) et règle des 70 % sur la fenêtre de 5 h (bascule vers l'autre agent si disponible, sinon `en_attente` avec motif ; Vigie injoignable → `en_attente` « quotas inconnus »).
- `atelier.branches` : gestion de `atelier/<id>` depuis `base_sha` (tête de `main`), vérification d'ascendance (`merge-base --is-ancestor`), contrôle strict des `fichiers_autorises` (sans renommage caché ni lien symbolique) et avance atomique par comparaison-échange (`git update-ref <ref> <nouveau> <attendu>`).
- `atelier.fabrication` : plan normal après spec validée (sous bail), délégations `ia-delegue` en sous-processus avec arrêt immédiat sur perte de bail, lecture de `resultat.json`, reprise exacte à la tâche en cours (`passes/<n>/etat_passe.json`), relecture croisée (`--lecture`, verdict exact `VERDICT: bloquants=<N>` ou `inconnu`) et au plus une passe de correction.
- `atelier.verification` : exécution dans l'Enclume (`enclume.client.lancer`) sur la tête de `atelier/<id>` avec commande de test nommée, image, réseau et limites déclarés, distinction explicite entre `infrastructure_en_echec` (`echec`) et échec des tests (`livree` signalée sur la carte), plus comparaison au Banc (`banc comparer`) si une cartouche est déclarée pour le dépôt.
- `atelier.livraison` & `atelier.mesures` : rédaction de la livraison (`passes/<n>/livraison.json` et `passes/<n>/livraison.md`), calcul des mesures par commande (`mesures.json`) et agrégation médiane / p90 / taux d'échec (section 6).
- `atelier.registre` : inscription de chaque transition au registre chaîné des Archives avec les empreintes SHA-256 des documents (`commande.json`, `demande.md`, `spec.md`, `plan.json`, `mesures.json`, `passes/**`).
- `atelier.noyau` et `atelier._travailleur` : façade métier (`commander`, `etat`, `valider_spec`, `corriger_spec`, `lancer_fabrication`, `verifier_commande`, `renvoyer`, `abandonner`, `reessayer`, `reprendre`) avec processus détaché sous bail ; `accepter` reste réservé à la livraison 3.
- `atelier.__main__` : commande CLI `atelier` (sortie lisible en français et `--json` versionné pour le Trône).

## Configuration

`~/.labo-ia/atelier/config.toml` :

```toml
dossier_commandes = "~/.labo-ia/atelier/commandes"
chemin_archives = "~/Desktop/archives"
hub = "~/Desktop/hub"
binaire_claude = "claude"
binaire_ia_delegue = "ia-delegue"
binaire_banc = "banc"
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
atelier fabriquer <id> [--revision N] [--cle-idempotence CLE] [--attendre] [--json]
atelier renvoyer <id> --remarque "..." [--revision N] [--cle-idempotence CLE] [--json]
atelier abandonner <id> [--motif "..."] [--json]
atelier reessayer <id> [--attendre] [--json]
atelier reprendre <id> [--attendre] [--json]
```

## Tests

```bash
pytest -q
```
