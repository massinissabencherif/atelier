# Atelier de commandes de la Forge

D'une commande à une branche livrée : spec par un architecte confiné, fabrication par les agents de la
Forge, vérification dans l'Enclume, acceptation par Massi (Touch ID). Conception :
`hub/conception/2026-12-18-atelier.md`.

## Architecture (livraisons 1, 2 et 3a — noyau, fabrication, acceptation et interface Trône)

- `atelier.erreurs` : erreurs structurées `{code, message, details}` (`TRANSITION_INTERDITE`, `REVISION_PERIMEE`, `BAIL_PERDU`, `PLAN_INVALIDE`, `ERREUR_QUOTAS`, `ERREUR_BRANCHE`, `ERREUR_DELEGATION`, `ERREUR_VERIFICATION`, `ERREUR_SIGNATURE`, `ERREUR_INTEGRATION`, `COMMANDE_INTROUVABLE`, etc.).
- `atelier.config` : chargement et validation stricte de `~/.labo-ia/atelier/config.toml` (`ATELIER_CONFIG` pour les tests ; binaires `binaire_claude`, `binaire_ia_delegue`, `binaire_banc`, `binaire_signataire`, `binaire_ssh_keygen`, clé publique et principal de signature) et `~/.labo-ia/atelier/depots.toml` (`[depots.<nom>]` et section facultative `[depots.<nom>.voisins]`).
- `atelier.etats` : machine à états exhaustive (`Etat`, `TRANSITIONS`, `valider_transition`), conforme à la conception et à son additif du 2026-12-18 (incluant `en_fabrication -> en_attente` sur quota dépassé / Vigie injoignable).
- `atelier.stockage` : écritures atomiques (`tmp` + `fsync` + `os.replace`), verrous `fcntl` par commande, par dépôt et verrou global de création (`.cles-creation.json`), `commande.json` avec révision/CAS, outbox durable (`.outbox/`) réconciliée de façon idempotente vers `journal.jsonl` et les Archives, baux avec statut `demarrage` (délai de grâce 30 s) puis `actif` (`pid` + heure de départ + jeton), `recuperer_interrompues()` et clés d'idempotence `<id>:<révision>:<action>`.
- `atelier.plan` : schéma JSON v1 et validateur strict de `plan.json` (dépôts, agents, tests nommés, cartouches connues, chemins relatifs sans `..`, sans lien symbolique, sans chemin absolu, 1 à 6 tâches, délais ≤ 90 min).
- `atelier.architecte` : appel confiné de Claude sans interface selon les options exactes de la section 3 (`rediger_spec`, `rediger_plan`, `rediger_livraison`), validation de la sortie avant toute écriture par l'Atelier.
- `atelier.quotas` : lecture de la Vigie (`/api/usage`) et règle des 70 % sur la fenêtre de 5 h (bascule vers l'autre agent si disponible, sinon `en_attente` avec motif ; Vigie injoignable → `en_attente` « quotas inconnus »).
- `atelier.branches` : gestion de `atelier/<id>` depuis `base_sha` (tête de `main`), vérification d'ascendance (`merge-base --is-ancestor`), contrôle strict des `fichiers_autorises` (sans renommage caché ni lien symbolique) et avance atomique par comparaison-échange (`git update-ref <ref> <nouveau> <attendu>`).
- `atelier.fabrication` : plan normal après spec validée (sous bail), délégations `ia-delegue` en sous-processus avec arrêt immédiat sur perte de bail, lecture de `resultat.json`, reprise exacte à la tâche en cours (`passes/<n>/etat_passe.json`), relecture croisée (`--lecture`, verdict exact `VERDICT: bloquants=<N>` ou `inconnu`) et au plus une passe de correction.
- `atelier.verification` : exécution dans l'Enclume (`enclume.client.lancer`) sur la tête de `atelier/<id>` (ou sur un commit exact de fusion lors du retest d'acceptation) avec commande de test nommée, image, réseau, limites et éventuels dépôts voisins (`cible=<nom>`, commits exacts résolus et tracés dans `voisins`), distinction explicite entre `infrastructure_en_echec` (`echec`) et échec des tests (`livree` signalée sur la carte), plus comparaison au Banc (`banc comparer`) si une cartouche est déclarée pour le dépôt.
- `atelier.livraison` & `atelier.mesures` : rédaction de la livraison (`passes/<n>/livraison.json` et `passes/<n>/livraison.md`), calcul des mesures par commande (`mesures.json`, incluant `accepte_premier_passage`) et agrégation médiane / p90 / taux d'échec (section 6).
- `atelier.signature` : signature Touch ID de la décision d'acceptation dans l'espace de noms `forge-atelier` via le signataire configuré (`~/.local/bin/forge-signer -Y sign -U -n forge-atelier -f <clé publique>`, délai 60 s, groupe de processus tué au délai) sur le JSON canonique sans saut de ligne final, et vérification par `ssh-keygen -Y verify -n forge-atelier -O verify-time=…` avec un `allowed_signers` construit depuis `config.toml`.
- `atelier.acceptation` : acceptation transactionnelle sous verrou par dépôt et bail : vérification `livree` et tête de `atelier/<id>` = `head_sha` livré avant signature, signature Touch ID, worktree temporaire (`git fetch origin main`, `git merge --no-ff --no-commit`, commit de fusion `<titre> (<id>)`), retest dans l'Enclume du commit exact, push explicite `<merge_sha>:refs/heads/main`, gestion des conflits (`conflit`), pannes réseau (`push_en_attente` + `reessayer`), mise à jour conditionnelle du `main` local (seulement s'il était sur `base`), et reprise exacte sur bail expiré via `passes/<n>/intention_integration.json` (avec vérification préalable du remote).
- `atelier.registre` : inscription de chaque transition au registre chaîné des Archives avec les empreintes SHA-256 des documents (`commande.json`, `demande.md`, `spec.md`, `plan.json`, `mesures.json`, `passes/**`), plus `merge_sha` et la signature d'acceptation sur `acceptee`.
- `atelier.analyse` : analyse croisée en lecture seule par plusieurs agents en parallèle (`ia-delegue --lecture`), filtrage par quotas (70 %), consolidation confinée sans `--add-dir` et rapport ordonné (`rapport.json` et `rapport.md`).
- `atelier.etude` : études expérimentales : plan proposé par l'architecte confiné (dépôt cible seul) et rendu en clair sans troncature depuis le JSON sur disque (`plan_etude.md`), validé par Massi et figé par son empreinte SHA-256 ; fabrication et relecture des variantes sur branches temporaires locales `etude/<id>/<variante>` (jamais fusionnées ni poussées, avance de branche avec intention persistée et réconciliée à la reprise, suppression vérifiée au classement et à l'annulation) depuis `base_sha` ; exécutions séquentielles dans l'Enclume (plafonds durs 20 exécutions et 60 minutes couvrant l'Enclume et le Banc — hors fabrication et relecture des variantes qui ont leurs propres délais — persistés à la reprise avec intention `en_cours` débitée sans relance si interrompue ; variables d'environnement transmises via `env K=<quote> … sh -c <quote(test)>` ; comparaison au Banc si cartouche déclarée), puis rapport structuré non forgeable et tableau brut (`rapport.json` et `rapport.md`).
- `atelier.noyau` et `atelier._travailleur` : façade métier complète (`commander`, `commander_analyse`, `commander_etude`, `etat`, `valider_spec`, `corriger_spec`, `valider_plan_etude`, `corriger_plan_etude`, `lancer_fabrication`, `verifier_commande`, `accepter`, `renvoyer`, `abandonner`, `reessayer`, `reprendre`, `classer`).
- `atelier.interface` : API Python pure et sérialisable en JSON (`version_api: 1`) destinée au Trône, sans aucune dépendance au Trône.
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
binaire_signataire = "~/.local/bin/forge-signer"
binaire_ssh_keygen = "ssh-keygen"
cle_publique_signature = "~/.ssh/id_ed25519_forge.pub"
principal_signature = "massi@forge"
delai_signature_s = 60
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
image = "python"         # "python", "node" ou "calcul" (images de l'Enclume)
reseau = "paquets"          # "aucun", ou "paquets" uniquement si public
cartouche = "tests-python"  # facultatif

[depots.trone.tests]
unit = "pytest -q"

[depots.trone.limites]
duree_s = 600
memoire_mo = 2048
cpus = 1.0

# Dépôts voisins optionnels envoyés dans l'Enclume à côté du dépôt
# (utile pour les dépendances locales `[tool.uv.sources]` par chemin relatif `../<voisin>`) :
# [depots.banc.voisins]
# calculateur = "~/Desktop/calculateur"                               # forme courte = visibilité "public"
# enclume = { chemin = "~/Desktop/enclume", visibilite = "public" }   # forme longue ("prive" interdit si reseau = "paquets")
```

## Interface pour le Trône (`atelier.interface`)

Le Trône importe `atelier.interface` directement (aucune dépendance inverse). Toutes les fonctions
renvoient un dictionnaire strictement sérialisable en JSON portant `version_api: 1` :

```json
{ "version_api": 1, "ok": true, "donnees": ... }
```

ou en cas d'erreur métier :

```json
{
  "version_api": 1,
  "ok": false,
  "erreur": {
    "code": "TRANSITION_INTERDITE",
    "message": "...",
    "details": {}
  }
}
```

Le premier paramètre `cfg` accepte un objet `atelier.Config`, un chemin (`Path` / `str`) vers
`config.toml`, ou `None` (utilise `ATELIER_CONFIG` ou `~/.labo-ia/atelier/config.toml`).

### Lecture

- `commandes(cfg)` : renvoie `donnees` = liste résumée de chaque commande :
  - `id`, `titre`, `depot`, `voie`, `etat`, `revision`
  - `depuis` (horodatage ISO d'entrée dans l'état courant), `cree_le`, `modifie_le`
  - `prochaine_action_massi` (`"valider_spec"`, `"lancer_fabrication"`, `"accepter"`, `"reessayer"`, `"reprendre"` ou `None`)
  - `actions_possibles` (liste des actions valides dans l'état courant)
  - `passes_count`, `branche`, `head_sha`, `merge_sha`, `merge_sha_en_attente`, `motif_attente`, `motif_echec`, `etape_interrompue`
- `commande(cfg, commande_id)` : renvoie le détail complet d'une commande :
  - tous les champs résumés + `commande` (`commande.json` complet)
  - `demande` (`demande.md`), `spec` (`spec.md` ou `None`), `plan` (`plan.json` ou `None`), `plan_etude` (`plan_etude.json` ou `None`), `plan_etude_markdown` (`plan_etude.md` ou `None`)
  - `passes` (liste ordonnée : `numero`, `plan`, `etat_passe`, `verification`, `livraison`, `livraison_markdown`, `signature`, `intention_integration`)
  - `livraison` (dernière carte `livraison.json` ou `None`), `rapport_json` (`rapport.json` ou `None`), `rapport_markdown` (`rapport.md` ou `None`)
  - `mesures` (`mesures.json` ou calcul à la volée), `journal` (`journal.jsonl`)
- `rapport(cfg, commande_id)` : renvoie `donnees` = `{"markdown": str, "json": dict}` pour une analyse ou une étude dont le rapport est produit.
- `mesures_globales(cfg)` : agrégation globale (`total`, `taux_echec`, `taux_accepte_premier_passage`, `duree_totale_mediane_s`, `duree_totale_p90_s`, `duree_par_etat_mediane_s`, `duree_par_etat_p90_s`, `jetons_par_agent_total`), complétée depuis la version 2 par `par_nature` (modification, analyse, étude), `semaines` (8 dernières, heure de Paris), `recentes` (20) et `illisibles`. Le temps « Massi » est celui des états qui attendent un geste de sa part (`ETATS_ATTENTE_MASSI`), pas un temps de travail ; une valeur inconnue vaut `null`.

### Actions

Toutes les actions acceptent `revision` (comparaison-échange) et `cle_idempotence` (`<id>:<révision>:<action>`) :

- `commander(cfg, depot, titre, *, texte=None, idee=None, rapide=False, conversation_id=None, cle_idempotence=None, lancer_travailleur=True)`
- `commander_analyse(cfg, question, cible, *, agents=None, conversation_id=None, cle_idempotence=None, lancer_travailleur=True)`
- `commander_etude(cfg, question, depot, *, conversation_id=None, cle_idempotence=None, lancer_travailleur=True)`
- `valider_spec(cfg, commande_id, *, revision=None, cle_idempotence=None)`
- `corriger_spec(cfg, commande_id, remarque, *, revision=None, cle_idempotence=None, lancer_travailleur=True)`
- `valider_plan_etude(cfg, commande_id, *, revision=None, cle_idempotence=None, lancer_travailleur=True)`
- `corriger_plan_etude(cfg, commande_id, remarque, *, revision=None, cle_idempotence=None, lancer_travailleur=True)`
- `lancer_fabrication(cfg, commande_id, *, revision=None, cle_idempotence=None, lancer_travailleur=True)`
- `accepter(cfg, commande_id, *, revision=None, cle_idempotence=None, lanceur_enclume=None, lancer_travailleur=False)`
- `renvoyer(cfg, commande_id, remarque, *, revision=None, cle_idempotence=None)`
- `abandonner(cfg, commande_id, *, motif=None, revision=None, cle_idempotence=None)`
- `reessayer(cfg, commande_id, *, revision=None, cle_idempotence=None, lancer_travailleur=True)`
- `reprendre(cfg, commande_id, *, revision=None, cle_idempotence=None, lancer_travailleur=True, lanceur_enclume=None)`
- `classer(cfg, commande_id, *, revision=None, cle_idempotence=None)`

## Commande `atelier`

```bash
atelier commander --depot trone --titre "Zone Commandes" --texte "..." [--rapide] [--attendre] [--json]
atelier analyser --question "..." (--depot D [--chemin C ...] | --document P) [--agent A ...] [--attendre] [--json]
atelier etudier --depot trone --question "..." [--conversation-id ID] [--cle-idempotence CLE] [--attendre] [--json]
atelier etat [id] [--json]
atelier mesures [--json]
atelier valider-spec <id> [--revision N] [--cle-idempotence CLE] [--json]
atelier corriger-spec <id> --remarque "..." [--attendre] [--json]
atelier valider-plan-etude <id> [--revision N] [--cle-idempotence CLE] [--attendre] [--json]
atelier corriger-plan-etude <id> --remarque "..." [--revision N] [--cle-idempotence CLE] [--attendre] [--json]
atelier fabriquer <id> [--revision N] [--cle-idempotence CLE] [--attendre] [--json]
atelier accepter <id> [--revision N] [--cle-idempotence CLE] [--json]
atelier renvoyer <id> --remarque "..." [--revision N] [--cle-idempotence CLE] [--json]
atelier abandonner <id> [--motif "..."] [--json]
atelier reessayer <id> [--revision N] [--cle-idempotence CLE] [--attendre] [--json]
atelier reprendre <id> [--revision N] [--cle-idempotence CLE] [--attendre] [--json]
atelier classer <id> [--revision N] [--cle-idempotence CLE] [--json]
```

## Tests

```bash
pytest -q
```
