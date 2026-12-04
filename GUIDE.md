# BLDEMAT-SCAN — Guide de déploiement et de fonctionnement

Dématérialisation des bordereaux de livraison (BL) **sans photo et sans saisie
au quai** : le réceptionniste scanne le bordereau sur le copieur professionnel,
qui l'envoie par mail ; un job Databricks relève la boîte, un second analyse le
scan et **crée le BL automatiquement** quand le rapprochement est sûr. Sinon, le
scan part en **validation contrôlée** dans l'app Administration.

Il n'y a **qu'une seule application** : Administration. L'app Création de BL
n'existe plus — c'est le pipeline qui crée les BL.

> **Le raccordement Microsoft 365 (abonnement, boîte de scan, Entra ID, Graph,
> copieur) fait l'objet d'un guide dédié : [GUIDE_MICROSOFT365.md](GUIDE_MICROSOFT365.md).**
> Faites-le **d'abord** : les jobs ci-dessous ont besoin du *tenant id*, du
> *client id*, du *client secret* et de l'adresse de la boîte.

---

# 1. Vue d'ensemble

```
   Copieur professionnel
   (scan → mail, 1 PDF = 1 BL)
        │
        │  scans-bl-reception@…  → ACHAT
        │  scans-bl-expedition@… → VENTE
        ▼
   Boîte Microsoft 365
        │
        │  Microsoft Graph (client_credentials, Mail.ReadWrite)
        ▼
┌──────────────────────────┐        ┌─────────────────────────────┐
│ JOB ingestion_scans      │───────▶│         LAKEBASE            │
│ toutes les 10 min        │        │   (PostgreSQL managé)       │
└──────────────────────────┘        │      schéma bl_scan         │
                                    │                             │
┌──────────────────────────┐        │  scans_recus  (file)        │
│ JOB traitement_scans     │◀──────▶│  suivi_bl     (BL créés)    │
│ toutes les 10 min (+5)   │        │  pieces_jointes_bl (pages)  │
└───────┬──────────────────┘        └──────────┬──────────────────┘
        │ IA vision                            │
        ▼                                      │
┌──────────────────────┐                       │
│ Endpoint model       │      ┌────────────────┴────────────┐
│ serving (Claude)     │◀─────┤   App ADMINISTRATION DES BL │
└──────────────────────┘      │  • Scans à valider          │
                              │  • Suivi des scans          │
                              │  • BL, avis, gestion…       │
                              └──────────┬──────────────────┘
                                         ▲ jobs quotidiens
                              ┌──────────┴──────────────────┐
                              │ sync_referentiels_erp       │
                              │ maintenance                 │
                              └─────────────────────────────┘
```

| Composant | Rôle |
|---|---|
| **Copieur** | Scanne le BL (1 à 25 pages) et l'envoie en PDF à l'alias correspondant au sens du flux. |
| **Job `ingestion_scans`** | Relève la boîte via Graph, contrôle (expéditeur, alias, `%PDF-`, taille, pages) et dépose dans `scans_recus`. **Aucune analyse.** |
| **Job `traitement_scans`** | Rasterise, appelle le modèle sur **toutes les pages ensemble**, applique la règle de décision : création automatique **ou** mise en validation. |
| **App Administration** | Validation contrôlée des scans douteux, découpage des lots, suivi et **lancement à la demande** du pipeline, vues BL / avis d'expédition / rapprochement, et une vue Gestion à onglets (référentiels, rôles, **paramètres**). |
| **Lakebase** | File de scans (PDF en BYTEA), BL, pages, audit, réglages — schéma `bl_scan`. |
| **Model serving** | Modèle vision : lecture des scans (par les jobs et par l'application). |

## Ce qui change par rapport à la solution d'origine (`bl_demat`)

| | Solution d'origine | Cette solution |
|---|---|---|
| Numérisation | photo smartphone, app Création | **scan copieur → mail** |
| Saisie | opérateur au quai, 4 étapes | **automatique**, ou validation d'un cas douteux |
| Applications | Création + Administration | **Administration seule** |
| Schéma Lakebase | `bl_demat` | **`bl_scan`** (les deux cohabitent sans conflit) |
| Secret | aucun | **1** : le client secret Entra ID, en *secret scope* |
| Vues BL | tous les BL, y compris saisis | **uniquement des BL déjà traités** (auto ou validés) |
| Traçabilité | `saisie_par` | `saisie_par` **+ `suivi_bl.origine`** (`SCAN_AUTO` / `SCAN_VALIDE` / `MANUEL`) |

Le schéma étant distinct, vous pouvez faire tourner **les deux solutions en
parallèle** sur le même projet Lakebase pendant la période d'essai.

---

# 2. Déploiement pas à pas

Prérequis : le [guide Microsoft 365](GUIDE_MICROSOFT365.md) est terminé et vous
avez sous la main les 4 valeurs de sa fiche de relevé (§7) — *tenant id*,
*client id*, *client secret*, *adresse de la boîte*.

## Étape 1 — Créer le projet Lakebase

Databricks ▸ **Compute / Database (Lakebase)** ▸ *Create project*, par exemple
`demat-bl`. Noter le **PGHOST** (onglet *Connection details*) : il servira aux
quatre jobs.

> Si vous exploitez déjà la solution d'origine, **réutilisez le même projet** :
> le schéma `bl_scan` s'ajoute à côté de `bl_demat`.

## Étape 2 — Créer le schéma et les tables

Ouvrir l'**éditeur SQL du projet Lakebase** (⚠️ pas l'éditeur SQL Spark) sur la
branche `production`, puis exécuter **dans l'ordre** :

```
sql/migrations/V001__baseline_scan.sql
sql/migrations/V002__scans_multi_bl.sql
sql/migrations/V003__parametres.sql
sql/migrations/V004__retrait_pla.sql
sql/migrations/V005__commandes.sql
sql/migrations/V006__connexions.sql
```

`V001` est la baseline consolidée du schéma. `V002` ajoute à la file de scans
ce qu'il faut pour les **lots de plusieurs bordereaux** (§3.6). `V003` crée la
table des **réglages** modifiables depuis l'application (§4.4) et lui donne
les mêmes droits que la file de scans. `V004` **supprime la table `pla`**
(protocole logistique, retiré de la solution) — c'est la seule migration
destructive. `V005` crée la table des **commandes** de l'ERP, ajoute la
colonne **`commande`** aux BL et aux avis d'expédition, et l'origine
`SCAN_RATTRAPE` (§3.7 et §3.8). `V006` crée le journal des **connexions** à
l'application (§5.2). Toutes sont **idempotentes** : ré-exécutables sans
risque.

> **Installation déjà en service :** exécuter seulement les migrations qui
> manquent, **avant** de déployer le nouveau code. Sans `V002`, le job
> `traitement_scans` s'arrête au démarrage avec un message qui la réclame.
> Sans `V003`, tout fonctionne sur les valeurs par défaut, mais l'onglet
> Paramètres ne peut rien enregistrer et le signale. Sans `V005`, tout
> fonctionne comme avant : le champ Commande et l'onglet Commandes sont
> inactifs (un bandeau le rappelle aux administrateurs), le job de
> synchronisation ne charge pas les commandes et le dit dans son journal.

Elle crée le schéma `bl_scan` et, en plus des tables métier habituelles :

| Objet | Rôle |
|---|---|
| `scans_recus` | File d'attente des scans : PDF source, métadonnées du mail, statut, extraction IA, motif de validation, verrou. |
| `suivi_bl.origine` | `SCAN_AUTO` (créé par le pipeline), `SCAN_RATTRAPE` (créé par le pipeline à l'arrivée de l'avis d'expédition), `SCAN_VALIDE` (validé par un gestionnaire), `MANUEL` (repli). |
| `commandes` | Commandes d'achat et de vente de l'ERP : identifiant court, forme longue imprimée (`PO-…`), compte du tiers. |
| `suivi_bl.commande`, `base_desadv.commande` | Commande du BL (facultative) ; commande annoncée par l'avis d'expédition. |

Pour un autre nom de schéma : rechercher/remplacer `bl_scan` dans le fichier et
aligner `BL_PG_SCHEMA` dans `app.yaml` **et** le paramètre `pg_schema` des
quatre jobs.

## Étape 3 — Créer le secret scope

Le client secret Entra ID est le **seul** secret de la solution. Il n'a rien à
faire dans un `app.yaml` (l'app ne lit jamais la boîte mail : seuls les jobs le
font).

```bash
databricks secrets create-scope bldemat_scan
databricks secrets put-secret bldemat_scan graph_client_secret
# … coller la valeur du secret Entra ID quand l'éditeur s'ouvre
```

Vérifier :

```bash
databricks secrets list-secrets bldemat_scan
```

> Notez dès maintenant la **date d'expiration** du secret (24 mois maximum côté
> Entra ID) dans votre agenda : à l'expiration, l'ingestion s'arrête
> silencieusement côté Graph. C'est le principal point de fragilité de la
> chaîne — la vue **Suivi des scans** affiche une alerte quand aucun scan n'est
> arrivé depuis plus de 8 heures.

## Étape 4 — Créer l'application

Compute ▸ **Apps** ▸ *Create app* (app personnalisée), une seule fois :
`bl-administration-scan`.

Onglet **Edit ▸ Resources ▸ + Add resource** :

| Ressource | Paramètres |
|---|---|
| **Database** | projet Lakebase, branche `production`, base `databricks_postgres`, permission **Can connect and create**, clé **`postgres`** |
| **Serving endpoint** | le modèle vision (ex. `databricks-claude-opus-4-8`), permission **Can query** |

> Les variables `PGHOST`, `PGDATABASE`, `PGUSER`… sont alors injectées
> automatiquement : **ne pas** les écrire dans `app.yaml`.

L'endpoint de model serving est nécessaire **à l'app aussi** : elle peut
relancer la lecture d'un bordereau ou d'un lot, et lancer l'analyse de la file
à la demande.

Pour que l'application puisse aussi **relever la boîte de scan** à la demande,
ajouter une troisième ressource : **Secret** — scope `bldemat_scan`, clé
`graph_client_secret`, permission **Can read**. Elle donne au service principal
de l'app le droit de lire ce secret ; sans elle, le bouton « Relever la boîte »
l'explique et le reste de l'application fonctionne.

## Étape 5 — Déployer le code

Déployer le dossier `src/app_administration` (il est autonome : il embarque sa
copie de `bl_core`).

> Après toute modification de `shared/bl_core`, resynchroniser la copie :
> `cp shared/bl_core/*.py src/app_administration/bl_core/`

## Étape 6 — Accorder les droits SQL

### 6.1 Service principal de l'app

Récupérer le **client ID du service principal** de l'app (page de l'app ▸ onglet
*Authorization*), puis dans l'éditeur SQL Lakebase :

```sql
GRANT USAGE ON SCHEMA bl_scan TO "<SP_APP_ADMINISTRATION>";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA bl_scan
  TO "<SP_APP_ADMINISTRATION>";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA bl_scan
  TO "<SP_APP_ADMINISTRATION>";
```

### 6.2 Identité qui exécute les jobs

Les jobs se connectent à Lakebase avec l'**identité qui exécute le job** — son
*Run as* (Job ▸ ⋯ ▸ *Edit permissions* / *Run as*). C'est **pour cette identité**
que le jeton OAuth est frappé ; c'est donc **elle**, et non un service principal
saisi à la main, qui doit posséder un rôle Postgres et des droits.

1. **Autoriser la connexion** : Compute ▸ **Database instances** ▸ votre
   instance ▸ *Permissions* ▸ ajouter l'identité *Run as* avec **Can connect**.
   Sans cela, aucun rôle Postgres n'est provisionné et la connexion échoue avec
   *`OAuth: User is not authorized`*.
2. **Retrouver le nom du rôle** — l'**e-mail** pour un utilisateur, l'**ID
   d'application** pour un service principal :

   ```sql
   SELECT rolname FROM pg_roles ORDER BY rolname;   -- après la 1re connexion
   ```

3. **Accorder les droits** au rôle `<RUN_AS>` :

   ```sql
   GRANT USAGE ON SCHEMA bl_scan TO "<RUN_AS>";

   -- Pipeline de scan : les deux jobs écrivent dans la file et créent des BL.
   GRANT SELECT, INSERT, UPDATE ON bl_scan.scans_recus, bl_scan.suivi_bl,
     bl_scan.pieces_jointes_bl, bl_scan.audit_bl,
     bl_scan.qualite_extraction TO "<RUN_AS>";

   -- Référentiels lus par la décision (avis d'expédition, tiers, portefeuilles).
   GRANT SELECT ON bl_scan.base_tiers, bl_scan.base_desadv,
     bl_scan.adresses, bl_scan.sites_logistiques,
     bl_scan.portefeuilles, bl_scan.gestionnaires TO "<RUN_AS>";

   -- Sync ERP, maintenance.
   GRANT SELECT, INSERT, UPDATE ON bl_scan.base_tiers, bl_scan.base_desadv,
     bl_scan.job_executions TO "<RUN_AS>";

   GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA bl_scan TO "<RUN_AS>";
   ```

4. **Autoriser la lecture du secret scope** par le *Run as* :

   ```bash
   databricks secrets put-acl bldemat_scan <RUN_AS> READ
   ```

> Le paramètre `pg_user` des jobs est **facultatif** : laissé vide, il prend
> automatiquement l'identité *Run as* (le job appelle `current_user.me()`), ce
> qui garantit que le nom d'utilisateur et le jeton désignent la même personne.

## Étape 7 — Le code des jobs

**Les jobs tournent directement depuis le dossier Git du dépôt.** Les six
scripts de `jobs/` sont des **notebooks Databricks au format source** (première
ligne `# Databricks notebook source`) : le dossier Git les affiche comme des
notebooks, sans extension — `…/DEV-BLSCAN/jobs/traitement_scans`. Il n'y a
**rien à convertir, rien à copier** :

* chaque notebook installe ses dépendances dans sa première cellule (`%pip`) ;
* `common.py` place de lui-même `../shared` en tête du chemin de recherche, et
  les jobs utilisent `shared/bl_core` tel qu'il est dans le dépôt.

Un « pull » du dossier met alors à jour l'application **et** les jobs.

> Ne convertissez pas ces fichiers à la main (« Convert to notebook ») et ne
> déposez pas de copie `jobs/bl_core/` dans le dossier Git : ce sont des
> modifications locales qui restent sur place et finissent par bloquer ou
> fausser la mise à jour suivante.

Variante d'origine, toujours acceptée hors dossier Git : un dossier à plat
contenant les scripts et une copie de `bl_core/` à côté d'eux. Elle oblige à recopier `bl_core` à
chaque mise à jour, d'où l'avertissement ci-dessous.

`cache.py` bascule automatiquement sur `functools.lru_cache` hors application.
Aucune logique métier n'est dupliquée entre l'app et les jobs — c'est **le
même** `decision.py` et le même `extraction.py`.

> 🔴 **Redéployez toujours `bl_core/` en ENTIER.** Ne remplacez jamais quelques
> fichiers isolés : les modules se supposent mutuellement à la même version, et
> un mélange produit des `AttributeError` déroutants, très loin de leur cause
> (un `extraction.py` d'une version antérieure fait échouer `traitement_scans`
> sur `Referentiel`, sans que rien ne désigne le déploiement).
>
> Les jobs contrôlent d'ailleurs cette cohérence au démarrage
> (`common.verifier_bl_core`) : une copie dépareillée échoue immédiatement avec
> un message qui nomme le fichier et le symbole manquants, avant tout
> traitement.

## Étape 8 — Créer les jobs

Lakeflow Jobs ▸ *Create job* ▸ tâche **Notebook** (source *Workspace*) sur
**serverless**. Le chemin est celui du notebook dans le dossier Git, **sans
`.py`** :

| Notebook | Planification | Rôle |
|---|---|---|
| `…/DEV-BLSCAN/jobs/ingestion_scans` | **`*/10 * * * *`** (toutes les 10 min) | Relève la boîte de scan → `scans_recus` |
| `…/DEV-BLSCAN/jobs/traitement_scans` | **`5-59/10 * * * *`** (décalé de 5 min) | Analyse IA + décision + création |
| `…/DEV-BLSCAN/jobs/sync_referentiels_erp` | quotidien 05h30 | Tiers et DESADV depuis l'ERP |
| `…/DEV-BLSCAN/jobs/maintenance` | quotidien 04h00 | Verrous, analyses interrompues, purge PDF |

Les paramètres ci-dessous se saisissent en **Key / Value** dans les
*Parameters* du job ; le notebook les lit par `dbutils.widgets`.

**D'où vient la valeur d'un réglage ?** Toujours dans cet ordre :

1. la valeur réglée dans l'application, **Gestion ▸ Paramètres** (table
   `parametres`) — elle s'applique aux jobs **et** à l'application ;
2. à défaut, le paramètre du job ;
3. à défaut, `jobs/parametres_locaux.json`, puis la valeur par défaut du code.

**Valeurs propres à votre espace de travail.** Plutôt que de modifier le code
d'un job pour y inscrire l'hôte Lakebase ou la boîte de scan — modification
que le « pull » suivant mettrait en conflit — créez **une fois**, à côté des
jobs, le fichier `jobs/parametres_locaux.json` (modèle :
`jobs/parametres_locaux.exemple.json`) :

```json
{
  "pg_host": "ep-xxxxxxxx.database.eu-west-1.cloud.databricks.com",
  "graph_tenant_id": "…",
  "graph_client_id": "…",
  "boite_scan": "scans-bl@…"
}
```

Ce fichier figure dans `.gitignore` : il n'est jamais versionné, jamais écrasé,
jamais en conflit. Les notebooks lancés à la main y trouvent aussi leurs
valeurs. À sa première exécution, `ingestion_scans` transmet la boîte à
l'application (onglet Paramètres ▸ Connexion à la boîte de scan) : rien n'est
à ressaisir pour relever la boîte depuis l'application.

Avec 15 scans/jour en moyenne et une tolérance de 20 à 30 minutes, ce rythme
laisse une très large marge : un scan est traité en **15 minutes au pire**
(10 min d'attente d'ingestion + 5 min de décalage).

### Paramètres de `ingestion_scans`

| Key | Valeur |
|---|---|
| `pg_host` | *(PGHOST du projet Lakebase — **obligatoire**)* |
| `pg_database` | `databricks_postgres` |
| `pg_schema` | `bl_scan` |
| `lakebase_endpoint` | *(facultatif — déduit de `pg_host`)* |
| `pg_user` | *(facultatif — le Run as par défaut)* |
| `graph_tenant_id` | **obligatoire** — *Directory (tenant) ID* |
| `graph_client_id` | **obligatoire** — *Application (client) ID* |
| `secret_scope` | `bldemat_scan` |
| `secret_cle_client` | `graph_client_secret` |
| `boite_scan` | **obligatoire** — ex. `scans-bl@votredomaine.onmicrosoft.com` |
| `dossier_traites` | `Traites` (créé automatiquement s'il manque) |
| `dossier_rejetes` | `Rejetes` |
| `alias_achat` | `reception` |
| `alias_vente` | `expedition` |
| `expediteurs_autorises` | *(vide = pas de filtre)* ; CSV, ex. `copieur-hall@emotors.com` |
| `max_messages` | `50` par relève |
| `max_octets_pdf` | `41943040` (40 Mo) |
| `max_pages` | `60` — pages par **scan** (un scan peut contenir plusieurs BL) |

### Paramètres de `traitement_scans`

| Key | Valeur |
|---|---|
| `pg_host`, `pg_database`, `pg_schema`, `lakebase_endpoint`, `pg_user` | *(comme ci-dessus)* |
| `llm_endpoint` | `databricks-claude-opus-4-8` — **vide = tout part en validation** |
| `auto_sans_desadv` | `false` — voir §4 |
| `max_scans` | `40` scans par exécution |
| `dpi` | `150` (72–400) |
| `multi_bl` | `true` — découpe les scans de plusieurs bordereaux ; `false` = un scan est toujours un seul BL |
| `multi_bl_auto` | `true` — un lot sans aucun doute est découpé sans intervention ; `false` = tout lot est confirmé par un gestionnaire |
| `max_pages_bl` | `25` — au-delà, un groupe est jugé anormalement long dans un lot |
| `max_pages_lot` | `60` — même valeur que `max_pages` de l'ingestion |

### Paramètres de `maintenance`

| Key | Valeur |
|---|---|
| `draft_hours` | `24` |
| `stale_job_hours` | `6` |
| `scan_verrou_heures` | `4` — libère les prises en charge oubliées |
| `retention_pdf_jours` | `180` — purge du PDF source des scans terminés |

Détails dans [`jobs/README.md`](jobs/README.md).

### Dépendances

Rien à déclarer dans les tâches : la première cellule de chaque notebook
installe ce qu'il lui faut (`%pip`), aux mêmes versions que l'application.

Aucune dépendance Microsoft n'est nécessaire : `bl_core/graph_mail.py`
n'utilise que `urllib` de la bibliothèque standard (pas de `msal`, pas de
`requests`).

## Étape 9 — Renseigner l'`app.yaml`

| Variable | Valeur |
|---|---|
| `BL_ENVIRONMENT` | `local`, `dev`, `rec`, `pre-prod` ou `prod` |
| `BL_RBAC_MODE` | `strict` |
| `BL_BOOTSTRAP_ADMINS` | votre e-mail (secours au premier démarrage) |
| `BL_PIPELINE_OPERATEURS` | e-mails autorisés à lancer le pipeline depuis l'application, en plus des APPROS, ADV et ADMIN_METIER (utile pour une personne d'un autre rôle) |
| `BL_PG_SCHEMA` | `bl_scan` |
| `BL_LLM_ENDPOINT` | nom de l'endpoint, ou vide pour désactiver l'IA |
| `BL_SCAN_MAX_PAGES` | `25` |
| `BL_SCAN_PAGES_AVANCE` | `1` |
| `BL_SCAN_AUTO_SANS_DESADV` | `false` |
| `BL_SCAN_ALIAS_ACHAT` / `_VENTE` | `reception` / `expedition` — **doivent différer** |
| `BL_SCAN_VERROU_MINUTES` | `60` |
| `BL_SCAN_RETENTION_PDF_JOURS` | `180` |

Les valeurs `BL_SCAN_*` de l'app doivent rester **cohérentes** avec les
paramètres des jobs (`alias_achat`/`alias_vente`, `max_pages`,
`auto_sans_desadv`) : l'app les utilise pour l'affichage et la validation, les
jobs pour la décision. Puis **Deploy**.

## Étape 10 — Paramétrer les accès et les référentiels

1. Page de l'app ▸ **Permissions** ▸ ajouter les utilisateurs/groupes
   (**Can use**). C'est le 1ᵉʳ niveau : qui peut *ouvrir* l'app.
2. Ouvrir l'app (vous êtes admin via `BL_BOOTSTRAP_ADMINS`) ▸ **Gestion ▸
   Rôles** : attribuer les rôles (§5). **S'attribuer ADMIN_METIER en premier**,
   puis vider `BL_BOOTSTRAP_ADMINS` et redéployer.
3. **Gestion ▸ Gestionnaires** : code, nom affiché et e-mail.
4. **Gestion ▸ Portefeuilles** : associer chaque gestionnaire à ses
   fournisseurs.
5. Lancer une première fois `sync_referentiels_erp` : sans référentiel tiers ni
   DESADV, **aucun** scan ne pourra être créé automatiquement.

## Étape 11 — Premier essai de bout en bout

Dans cet ordre — chaque étape se vérifie avant de passer à la suivante :

1. **Accès Graph.** Lancer `ingestion_scans` **à la main** sur une boîte vide.
   Le log doit afficher `Relève terminée : {"messages": 0, …}`. Une erreur ici
   est un problème de secret, de permission Graph ou d'`ApplicationAccessPolicy`
   (voir GUIDE_MICROSOFT365 §3).
2. **Un mail de test.** S'envoyer à soi-même, depuis n'importe quelle boîte, un
   mail vers `…-reception@…` avec un PDF de BL en pièce jointe. Relancer
   `ingestion_scans`. Attendu : `{"messages": 1, "scans": 1}`, le mail passe en
   *lu* et arrive dans le dossier `Traites`.
3. **La file.** App ▸ **Gestion des scans ▸ Suivi des scans** : une ligne « En attente d'analyse ».
4. **L'analyse.** Lancer `traitement_scans` à la main. Le log indique soit
   `BL … créé automatiquement (confiance desadv)`, soit `en validation
   humaine : <motif>`.
5. **La décision.** Selon le cas : le BL apparaît dans **Recherche de BL ▸
   Bordereaux de livraison** (créé par « Automatique »), **ou** le scan
   apparaît dans **Gestion des scans ▸ Scans à valider**.
6. **La validation.** Prendre le scan en charge, vérifier que les champs sont
   pré-remplis, valider. Le BL est créé avec l'origine `SCAN_VALIDE`.

Ensuite seulement : activer les planifications, et faire scanner un vrai BL
depuis le copieur.

## Déployer une nouvelle version

Trois commandes, une fois la mise en place ci-dessous faite :

```bash
SRC=/Workspace/Users/<vous>/<dossier>/DEV-BLSCAN

databricks repos update "$SRC" --branch main                      # « git pull »
databricks apps deploy bl-administration-scan \
    --source-code-path "$SRC/src/app_administration"               # application
databricks jobs run-now <ID_DU_JOB_traitement_scans>               # essai
```

Les jobs n'ont pas à être redéployés : ils lisent le dépôt à chaque exécution.
Si une version apporte une migration SQL (`sql/migrations/V00x`), l'exécuter
dans l'éditeur SQL Lakebase **avant** ces commandes ; les notes de version le
signalent. Pour cette version : **`V003__parametres.sql`** (table des réglages ;
elle reprend d'elle-même les droits accordés sur `scans_recus`).

**Mise en place, une seule fois.** Elle garantit qu'aucun fichier du dépôt
n'est modifié sur place, donc qu'aucun « git pull » n'entre en conflit.

1. **Annuler toute modification locale d'`app.yaml`** dans le dossier Git
   (fenêtre Git du dossier ▸ `app.yaml` ▸ *Discard changes*). Le fichier du
   dépôt porte déjà la configuration de l'environnement, et ne contient aucun
   secret.
2. **Faire pointer les jobs sur le dépôt** (étapes 7 et 8) : dans chaque
   tâche, type **Notebook**, chemin = `$SRC/jobs/<nom>` (sans `.py`).
3. **Ne rien laisser de modifié dans le dossier Git** : pas de notebook
   converti à la main, pas de copie `jobs/bl_core/`, pas de valeur écrite dans
   le code d'un job. La fenêtre Git du dossier doit afficher « 0 changed
   files » ; sinon, *Discard changes*. Ce qui est propre à votre espace de
   travail va dans `jobs/parametres_locaux.json` (voir étape 8).

---

# 3. Le pipeline en détail

## 3.1 Ingestion (`ingestion_scans.py`)

```
Graph : messages non lus AVEC pièce jointe, du plus ancien au plus récent
   │
   ├─ expéditeur dans la liste blanche ?        sinon → Rejetes
   ├─ alias destinataire reconnu → sens ACHAT/VENTE ?  sinon → Rejetes
   ├─ pièce jointe .pdf de moins de 40 Mo ?     sinon → Rejetes
   ├─ octets d'en-tête = « %PDF- » ?            sinon → écarté
   ├─ nombre de pages ≤ 25 ?                    sinon → écarté
   │
   ├─▶ INSERT dans scans_recus (statut RECU)
   └─▶ ensuite seulement : marquer lu + déplacer le mail
```

**Idempotence.** `scans_recus.message_id` est UNIQUE et porte
l'`Internet-Message-Id` du mail. Un mail livré deux fois, une relève interrompue
avant le rangement, ou un job relancé ne produisent qu'**une seule** ligne. Le
mail n'est rangé qu'**après** l'insertion : en cas de plantage entre les deux, la
relève suivante le retrouve et l'idempotence absorbe le doublon.

Un mail portant **plusieurs** PDF donne plusieurs scans, avec des clés dérivées
(`<message-id>#0`, `#1`…).

**Un scan écarté ne fait jamais échouer la tâche** : les motifs sont journalisés
en `WARNING`. Une relève par ailleurs réussie ne doit pas être masquée par un
PDF mal formé.

## 3.2 Analyse et décision (`traitement_scans.py`)

```
prendre_scans_a_analyser()   ← FOR UPDATE SKIP LOCKED, statut RECU → EN_ANALYSE
   │
   ├─ 0. un bordereau ou plusieurs ? lecture page par page + découpage (§3.6)
   │       ├─ plusieurs, sans doute → scans fils, analysés dans la foulée
   │       └─ plusieurs, avec doute → statut A_DECOUPER (confirmation humaine)
   ├─ 1. rasterisation du PDF, 150 dpi
   ├─ 2. extraction IA sur TOUTES les pages du bordereau ensemble
   ├─ 3. decision.decider(…)
   │       ├─ automatique → BL créé en UNE transaction
   │       └─ à valider   → statut A_VALIDER + motif + extraction conservée
   └─ 4. cloturer_scan(…)
```

Une fois isolé, un bordereau est lu d'un bloc : toutes ses pages — annexes
exclues — sont envoyées au modèle dans le même appel, exactement comme un BL
photographié en plusieurs prises dans la solution d'origine. C'est `extraction.extraire_infos_bl`, **la même fonction**,
avec ses passes de raffinement (réinterrogation avec la liste des tiers si le
tiers n'est pas reconnu, puis avec les BL du tiers reconnu).

**Isolement des erreurs.** Chaque scan est traité indépendamment : une
exception le fait passer en `ERREUR` (visible et rejouable) sans toucher aux
autres. La tâche n'échoue que si **tous** les scans de l'exécution ont échoué — signe
d'un problème systémique (endpoint indisponible, droits) plutôt que d'un scan
mal formé isolé.

`FOR UPDATE SKIP LOCKED` garantit que deux exécutions simultanées ne traitent
jamais le même scan.

## 3.3 La règle de décision

**Principe directeur : un BL créé à tort coûte plus cher qu'un BL à valider.**
Une création erronée pollue le rapprochement DESADV, fausse les indicateurs et
se corrige à la main ; une validation de trop coûte trente secondes. La règle
est donc volontairement **conservatrice** : en cas de doute, on demande.

Contrôles bloquants d'abord — dans ces trois cas, **jamais** de création :

| Situation | Pourquoi |
|---|---|
| Numéro de BL illisible | rien à rapprocher |
| Numéro déjà présent en base | doublon probable, ou erreur de lecture |
| Contrôle d'unicité impossible (base injoignable) | on ne crée rien à l'aveugle |

Puis, par ordre de confiance décroissante :

| Confiance | Condition | Création automatique |
|---|---|---|
| **`desadv`** | le numéro lu correspond à un **avis d'expédition actif** de l'ERP pour ce sens | ✅ **oui** |
| **`code`** | pas de DESADV, mais un **code tiers** (`S-000000` / `C-000000`) reconnu au référentiel | ⚠️ seulement si `BL_SCAN_AUTO_SANS_DESADV=true` **et** date lisible sur le scan |
| **`commande`** | pas de DESADV, mais un **numéro de commande** connu de l'ERP, qui désigne son tiers (§3.7) | ⚠️ mêmes conditions que `code` ; ❌ si le tiers lu et celui de la commande se contredisent |
| **`nom`** | rapprochement sur la **raison sociale** seule | ❌ non |
| **`aucun`** | tiers non identifié au référentiel | ❌ non |

Le niveau `desadv` est le seul signal réellement fort : c'est un recoupement
avec un **système tiers**. Dans ce cas le tiers est pris **dans le DESADV**, pas
dans la lecture du modèle — l'ERP se trompe moins que l'OCR. Si les deux
divergent, l'ERP gagne mais l'écart est **enregistré et affiché** au
gestionnaire (`Le scan indique « X », l'avis d'expédition « Y »`).

Un code tiers est bien plus robuste qu'une raison sociale — peu de caractères,
format contraint — mais ne prouve rien sur le numéro. D'où le garde-fou
`BL_SCAN_AUTO_SANS_DESADV`, **désactivé par défaut** : activez-le seulement
après avoir mesuré, sur vos propres scans, le taux de créations correctes de la
voie `code` (la vue Suivi des scans et la table `qualite_extraction` donnent la
matière).

Toute la règle est dans `shared/bl_core/decision.py`. Ce module ne fait **aucun
accès base ni appel réseau** : les dépendances (recherche DESADV, disponibilité
du numéro) sont **injectées**, ce qui le rend testable de bout en bout
— et testé.

## 3.4 Champs déduits automatiquement

Un BL créé par le pipeline a **tous** ses champs, sans intervention :

| Champ | Source |
|---|---|
| `numero_bl` | lu par le modèle |
| `nom_fournisseur` / client | **DESADV** si trouvé, sinon rapprochement au référentiel |
| `type_operation` | l'**alias destinataire** du mail (`reception` → RECEPTION, `expedition` → EXPEDITION) |
| `date_reception` | date lue sur le BL ; à défaut, **date d'arrivée du mail** |
| `origine` | `SCAN_AUTO` |
| `saisie_par` | `pipeline:scan` |
| pages | images rasterisées du PDF, une par page |

L'acteur `pipeline:scan` distingue sans ambiguïté, dans l'historique, ce qui
vient du pipeline de ce qui vient d'un humain.

## 3.5 Cycle de vie d'un scan

```
RECU ──▶ EN_ANALYSE ──┬──▶ TRAITE_AUTO  (BL créé, id_bl renseigné)
  ▲                   │
  │                   ├──▶ A_VALIDER ──┬──▶ VALIDE  (BL créé après contrôle)
  │                   │                └──▶ REJETE  (motif obligatoire)
  │                   │
  │                   ├──▶ DECOUPE      (lot : réparti en scans fils, qui
  │                   │                  repartent chacun de RECU)
  │                   ├──▶ A_DECOUPER ──▶ DECOUPE (après confirmation) ou REJETE
  │                   │
  └───────────────────┴──▶ ERREUR  (rejouable)
     (maintenance relance
      les analyses interrompues)
```

Le PDF source est conservé `BL_SCAN_RETENTION_PDF_JOURS` jours (180 par défaut)
puis purgé par la maintenance. La **ligne** de `scans_recus` reste, ainsi que
les images du BL : la traçabilité est intacte, seul l'octet lourd disparaît.

## 3.6 Scans de plusieurs bordereaux (lots)

Le réceptionniste peut passer une **pile entière** au copieur : 3 pages pour un
BL, 2 pages et une lettre de voiture pour le suivant, 5 pages pour un
troisième. Le scan est alors un **lot**, découpé en groupes de pages — un par
bordereau. Chaque groupe devient un scan fils qui suit le circuit ci-dessus,
sans aucune différence.

**Lecture page par page.** Chaque page est envoyée **seule** au modèle, qui en
dresse la fiche : type de document, numéro de BL imprimé, pagination (« 2/3 »),
première page ou page de suite. Le modèle ne voit jamais deux bordereaux à la
fois. Les versos vides sont repérés sans appel au modèle.

**Découpage par règles** (`bl_core/segmentation.py`, sans IA, sans base, sans
réseau — testable cas par cas, comme la règle de décision) :

| Ce que la page montre | Ce qui est décidé |
|---|---|
| Un numéro de BL différent du précédent | Nouveau bordereau |
| Le même numéro, ou une pagination qui continue | Suite du même bordereau |
| Lettre de voiture, liste de colisage, certificat… | **Annexe du BL qui la précède** ; ne crée jamais de bordereau, et n'est pas lue avec les pages du BL (son numéro n'est pas un numéro de BL) |
| Page blanche | Écartée, sans créer de coupe |
| Aucun numéro, page de suite | Rattachée au bordereau en cours |

**Ce qui déclenche une confirmation humaine** (statut `A_DECOUPER`) :

| Doute | Pourquoi |
|---|---|
| Début de document sans numéro lisible | Nouveau BL, ou suite du précédent ? Un BL illisible avalé par son voisin serait perdu sans trace. |
| Numéros presque identiques, sans pagination | Deux BL consécutifs (…398, …399) ou une erreur de lecture ? |
| Le même numéro dans deux groupes | Pile mélangée, ou exemplaire en double |
| Page que le modèle n'a pas pu analyser | Rien ne permet de la ranger |
| Groupe sans numéro, ou anormalement long | Une coupe a probablement été manquée |

Le principe est le même que pour la création automatique, transposé au
découpage : **une page rangée dans le mauvais BL ne se voit pas**. Une erreur de
lecture se remarque — le numéro ne correspond à rien ; une erreur de découpage
produit deux bordereaux plausibles et faux. Tout doute passe donc devant un
gestionnaire.

**Sans doute**, le lot est découpé sans intervention et ses bordereaux sont
analysés **dans la même exécution** du job : ceux que l'ERP confirme sont créés
aussitôt, les autres partent en validation, chacun pour son compte. Le
paramètre `multi_bl_auto=false` impose une confirmation humaine pour tout lot,
utile le temps de mesurer la fiabilité du découpage sur vos bordereaux.

**Traçabilité.** Le lot garde la fiche de chaque page et les coupes retenues
(colonne `decoupage`) ; chaque scan fils connaît son lot et ses pages
(`id_parent`, `page_debut`, `page_fin`). La clé d'un fils dérive de celle du
lot et de ses pages : un job relancé ne recrée rien.

**Un scan d'un seul bordereau** donne un seul groupe et se comporte comme
avant. Seule différence : ses annexes éventuelles ne sont plus lues comme des
pages du BL.

## 3.7 La commande : une aide à la lecture, à l'identification et au rapprochement

Le job de synchronisation charge les **commandes d'achat et de vente** de l'ERP
(table `commandes`). Le modèle lit sur le bordereau le numéro de commande
auquel il se rapporte, et la solution s'en sert de quatre façons.

| Usage | Ce qui se passe |
|---|---|
| **Reconnaître la commande** | Le numéro lu est comparé aux commandes de l'ERP sans tenir compte de la casse ni des séparateurs, sous sa forme courte (`CO-000012`, `035228`, `NPEM-000062`) **ou longue** (`PO-1026035228`, avec ou sans « PO »). Reconnu, il est ramené à l'identifiant de l'ERP. Le **suffixe de livraison** que les fournisseurs ajoutent sur leurs bordereaux (`PO-1026035228-1`, `-2`, `-3`…) n'existe pas dans l'ERP : il est ignoré à la recherche, et jamais enregistré. |
| **Identifier le tiers** | Une commande reconnue désigne son tiers aussi sûrement qu'un code tiers : utile quand l'en-tête du bordereau est illisible. La liste complète des tiers n'est alors plus soumise au modèle. Si le tiers lu et celui de la commande **se contredisent**, le scan part en validation avec l'explication. |
| **Retrouver le numéro de BL** | Les avis d'expédition de la commande forment la liste la plus courte où chercher un numéro lu à un caractère près. À l'écran de validation, ils sont proposés sous le champ Commande. |
| **Qualifier le rapprochement** | Côté **achat**, l'ERP n'émet d'avis d'expédition que pour les **commandes ouvertes** (`CO-…`). Un BL rattaché à une commande ponctuelle n'attend aucun avis : il n'apparaît pas dans « BL sans avis d'expédition », et sa colonne « Avis d'expédition » indique « non attendu ». Un BL sans commande reste dans le rapprochement. |

Le champ **Commande** est **facultatif**. Il se saisit à la validation d'un
scan et dans la fiche d'un BL ; une commande inconnue de l'ERP est enregistrée
telle quelle. Sur un BL créé **sans intervention**, seule une commande attestée
par l'ERP (celle de l'avis d'expédition, sinon la commande reconnue) est portée.

La commande **ne remplace jamais l'avis d'expédition** : elle n'ouvre pas de
nouvelle voie de création automatique tant que
`BL_SCAN_AUTO_SANS_DESADV` est désactivé.

## 3.8 Rattrapage des scans à valider

Un scan part en validation à l'instant *t1* parce qu'aucun avis d'expédition
ne porte son numéro ; à *t2*, l'avis est arrivé dans l'ERP. Le **rattrapage**
rejoue alors la règle de décision sur la lecture **déjà enregistrée** — aucun
appel au modèle — et crée le BL.

* **Quand :** à la fin de chaque synchronisation ERP (c'est elle qui apporte
  l'avis) et à la fin de chaque passage du job de traitement, y compris
  « Analyser maintenant » depuis l'application.
* **Quels scans :** ceux à l'état « À valider » dont le numéro lu correspond
  désormais à un avis d'expédition actif du même sens (date de début de
  rapprochement respectée), et dont le numéro n'est pas déjà pris par un BL.
* **Jamais :** un scan qu'un gestionnaire a **ouvert** (verrou non expiré), un
  lot à découper, un scan dont le PDF a été purgé.
* **Garantie :** le BL n'est créé que sur la voie `desadv`. Le rattrapage
  n'applique aucune autre voie, même si un réglage a changé depuis l'analyse.

Le BL porte l'origine **`SCAN_RATTRAPE`** (« Automatique, à l'arrivée de
l'avis » dans la grille), le scan passe à « BL créé automatiquement » avec le
motif correspondant. La lecture de *t1* est réutilisée telle quelle : un numéro
mal lu ne correspond à aucun avis, et le scan reste à valider.

Tout BL créé depuis un scan est par ailleurs marqué **rapproché dès sa
création** si un avis porte son numéro, sans attendre la synchronisation
suivante.

---

# 4. Les écrans de l'application

Le menu suit le travail, en trois parties :

| Partie | Vues |
|---|---|
| **Gestion des scans** | Suivi des scans · Scans à valider |
| **Recherche de BL** | Bordereaux de livraison · Avis d'expédition · Rapprochement BL / avis |
| **Administration** | Gestion et paramètres |

**Achat et vente partagent les mêmes vues.** Le sens est une **colonne** et un
**filtre** ; les grilles et les filtres parlent de **« Tiers »** (fournisseur
ou client selon le sens). Les deux boîtes de scan restent distinctes, de même
que les onglets Fournisseurs et Clients de la gestion. Les **droits restent
attachés au sens** : chacun ne voit, dans une vue, que les sens que son rôle
lui ouvre, et ne modifie que ceux où il en a le droit (§5).

**Visionneuse de pages.** Partout où des pages s'affichent : zoom, ajustement à
la **largeur** ou à la **hauteur** de la fenêtre, rotation d'une page ou de
toutes. La rotation est **enregistrée avec le BL** : à la validation d'un scan,
le BL est créé avec les pages dans le sens choisi ; sur un BL existant
(« Voir les pages »), un bouton « Enregistrer l'orientation des pages »
apparaît dès qu'une page est pivotée (`ROTATION_PAGES` dans l'historique).
Sur un scan consulté depuis le suivi, ou sur l'écran de découpage d'un lot, la
rotation n'est qu'un confort d'affichage.

## 4.1 Scans à valider

Le cœur de la validation contrôlée. **Une seule vue** pour l'achat et la
vente : le sens est une colonne et un filtre. Chacun n'y voit que les scans de
son sens — APPROS l'achat, ADV la vente, ADMIN_METIER les deux.

Le formulaire tient en trois champs : **numéro du BL, date, tiers**. Les BL ne
portent plus de plage horaire, de quai ni de commentaire.

Sur cette vue, le fil d'Ariane cède la place à un titre compact : la hauteur
d'écran gagnée va à l'image, qui occupe **70 %** de la largeur utile.

**File d'attente.** Une grille de ce qui attend un gestionnaire : les
bordereaux `A_VALIDER` et les lots `A_DECOUPER`. La colonne « À faire »
distingue « BL à valider », « BL d'un lot (p. 4-6) » et « Lot à découper ». Le
bouton **« Prendre en charge »** (ou **« Découper le lot »**) pose un
**verrou** (`BL_SCAN_VERROU_MINUTES`, 60 min) : deux
gestionnaires ne travaillent jamais sur le même scan. Quitter la vue libère le
verrou ; un verrou oublié est libéré par la maintenance après
`scan_verrou_heures`.

**Écran de validation.** À droite, les pages du scan dans une visionneuse
offrant **zoom, ajustement et rotation**, tous **côté navigateur** — zoomer ne
relance pas le script et ne fait donc rien perdre de la saisie en cours. À
gauche, les champs **déjà pré-remplis** avec l'extraction faite par le job : le
modèle n'est pas rappelé à l'ouverture, l'écran s'affiche instantanément. Le
motif de la mise en validation est rappelé en haut.

Quatre actions :

| Action | Effet |
|---|---|
| **✅ Créer le BL** | BL créé avec l'origine `SCAN_VALIDE` |
| **🔄 Relancer l'analyse IA** | rappelle le modèle (utile après une mise à jour du référentiel) |
| **🗑️ Écarter** | statut `REJETE`, **motif obligatoire** |
| **↩️ Rendre à la file** | libère le scan sans décision |
| **✂️ Revoir le découpage du lot** | pour un bordereau issu d'un lot : rouvre le lot entier (voir ci-dessous) |

Le numéro saisi est contrôlé **en direct** contre la base : un doublon est
signalé avant l'enregistrement, pas après.

**Écran de découpage d'un lot.** Il s'ouvre sur la proposition du pipeline —
aucun appel au modèle. Chaque page est une vignette, avec ce qui y a été lu
(« BL 8402002398 · 2/3 », « Lettre de voiture ») et une pastille de couleur
par bordereau. Sur chaque page :

- **« Nouveau BL ici »** : la page ouvre un bordereau. La décocher la réunit
  au bordereau précédent ;
- **◀ ▶** : déplacent la page d'un cran. À l'intérieur de son bordereau, elle
  échange sa place avec sa voisine ; en bordure, elle passe dans le bordereau
  voisin ;
- **« Ranger dans… »** : envoie la page directement à la fin d'un autre
  bordereau, ou dans un nouveau ;
- **« Écarter la page »** : elle n'entrera dans aucun BL (page blanche,
  document étranger).

**Un bordereau dont les pages sont séparées dans la pile** (pages 1-2, un
autre BL, puis la page 3 du premier) : le même numéro apparaît alors dans deux
groupes. Le bouton **« Réunir les pages de même numéro »** les rassemble en un
clic ; on peut aussi déplacer les pages à la main. Les vignettes se présentent
dans leur nouvel ordre, et chaque BL est enregistré avec ses pages **dans cet
ordre**. Le bordereau obtenu garde la trace de ses pages d'origine
(« p. 1-2, 4 »). S'il s'agit de deux exemplaires du même bordereau, on écarte
plutôt les pages en double.

Le tableau « bordereaux obtenus » se recalcule à chaque geste. Les incohérences
sont signalées — un numéro présent dans deux groupes, deux numéros dans le même
groupe, un groupe réduit à des annexes — et doivent être **assumées par une
case à cocher** avant de confirmer : le modèle a pu mal lire, le gestionnaire
reste juge. « Revenir à la proposition » annule les modifications, y compris
les déplacements ; un
panneau repliable affiche les pages en grand, avec zoom et rotation.

À la confirmation, chaque groupe devient un scan à part, analysé au passage
suivant du pipeline (10 minutes environ) : création automatique si l'ERP le
confirme, validation sinon.

**Revoir un découpage.** « Revoir le découpage du lot » — depuis un bordereau
issu du lot, ou depuis la ligne du lot dans Suivi des scans — supprime les
groupes et rouvre le lot.

*Si des BL ont déjà été créés à partir du lot*, une confirmation les liste :
ils seront **supprimés définitivement**, puis recréés à partir du nouveau
découpage (une suppression « logique » laisserait leur numéro réservé). Les
pages ne sont pas perdues : elles restent dans le scan d'origine. Deux
garde-fous : un BL **modifié à la main** depuis sa création n'est jamais
supprimé d'office (le supprimer d'abord depuis la vue BL si c'est voulu), ni un
BL auquel des pages d'un autre scan ont été ajoutées. La suppression est tracée
dans l'historique (`SUPPRESSION_DEFINITIVE`).

**Relancer la lecture automatique.** Sur l'écran de découpage, « 🔄 Relancer la
lecture automatique du lot » fait relire chaque page par le modèle et propose
un nouveau découpage — utile quand la première proposition est manifestement
fausse. Sur un bordereau seul, « 🔄 Relancer la lecture automatique » relit ses
champs.

**Un morceau appartient à un BL déjà créé.** Quand le numéro saisi existe
déjà — cas d'un bordereau coupé en deux dont la première moitié a donné un
BL — l'écran propose **« ➕ Ajouter ces pages au BL »** : les pages rejoignent
le BL existant, à la suite, et le scan est clos (`AJOUT_PAGES` dans
l'historique).

## 4.2 Suivi des scans

Tout ce qui est arrivé du copieur et ce que chaque scan est devenu, accessible
en lecture à tous les rôles métier :

- **indicateurs** : scans reçus, BL créés automatiquement, à valider, en
  erreur, et **taux d'automatisation** — la mesure qui décide si la création
  sans avis d'expédition mérite d'être activée ;
- **« Dernier scan »**, en heures. **Au-delà de 8 h, une alerte s'affiche** ;
- chaque ligne dit **où en est le scan**, en clair (« En attente d'analyse »,
  « À valider », « BL créé automatiquement »…) ;
- sur une ligne sélectionnée : **« 👁️ Voir le scan »** (pages telles qu'elles
  sont arrivées, PDF d'origine), **« ➡️ Aller le traiter »** s'il attend une
  validation, **« ✂️ Revoir le découpage »** pour un lot découpé,
  **« 🔁 Remettre dans la file »** pour un scan en erreur ou écarté.

**Actualiser les avis d'expédition.** Un troisième bouton, **« 🔄 Actualiser
les avis d'expédition »** (repris dans la vue Avis d'expédition sous le nom
« Actualiser depuis l'ERP »), relance la synchronisation des tiers et des avis,
achat et vente. La synchronisation lit l'ERP avec Spark : l'application ne
l'exécute pas, elle **déclenche le job** `sync_referentiels_erp` et suit son
exécution (quelques minutes). Deux conditions :

- le service principal de l'application a le droit **Can manage run** sur ce
  job (page du job ▸ *Permissions*) ;
- le job porte le nom indiqué dans Paramètres ▸ Synchronisation ERP
  (`sync_referentiels_erp` par défaut ; un identifiant numérique est accepté).

Sans ce droit, le bouton l'explique et rien d'autre n'est affecté.

**Lancer le pipeline maintenant.** Les approvisionneurs, l'ADV et les
administrateurs métier — ainsi que les personnes citées dans
`BL_PIPELINE_OPERATEURS` — disposent de trois boutons :
**« 📬 Relever la boîte de scan »**, **« 🤖 Analyser les scans en
attente »** et **« 🔄 Actualiser les avis d'expédition »** (ce dernier aussi
dans la vue Avis d'expédition). Les deux premiers exécutent exactement ce que font les jobs planifiés
(`bl_core.pipeline`), avec les mêmes réglages, sans attendre leur prochain
passage. Un bilan s'affiche à la fin. Le bouton « Analyser maintenant » est
aussi proposé en tête de « Scans à valider » dès que des scans attendent.

> « Dernier scan » mérite l'attention : le mode de défaillance le plus
> dangereux de cette architecture est le **pipeline muet**. Un secret expiré,
> une règle de boîte mal placée, un copieur reconfiguré — et plus rien
> n'arrive, sans aucune erreur nulle part. Personne ne s'en aperçoit tant qu'un
> BL n'est pas réclamé. Regardez cette valeur chaque matin.

## 4.3 Dépôt manuel d'un PDF

Bouton **« 📄 Déposer un PDF à la main »** dans la vue Suivi des scans. Le repli quand la
chaîne mail est indisponible — copieur en panne, boîte saturée, secret expiré —
ou pour un BL arrivé par un autre canal (mail direct d'un fournisseur, PDF
retrouvé).

Le PDF déposé entre dans **exactement la même file** que les scans du copieur :
même analyse, même règle de décision, même traçabilité. La clé d'idempotence
est le **`sha256` du contenu** : déposer deux fois le même fichier ne crée
qu'un scan.

## 4.4 Gestion et paramètres

Une seule vue, à onglets : Fournisseurs, Clients, **Commandes**,
Gestionnaires, Portefeuilles, Adresses, Sites logistiques, Rôles,
**Connexions** (§5.2), Qualité IA et **Paramètres**. Réservée aux
administrateurs métier.

L'onglet **Commandes** liste, en lecture seule, les commandes d'achat et de
vente lues dans l'ERP (forme courte, forme longue, tiers, et si des avis
d'expédition sont attendus pour elles).

L'onglet **Paramètres** règle, pour l'application **et** pour les jobs :

| Réglage | Effet |
|---|---|
| **Début du rapprochement — achat / vente** | Seuls les avis d'expédition intégrés à partir de cette date sont pris en compte : vues Avis d'expédition et Rapprochement, indicateur « DESADV » des BL, **et création automatique des BL**. Vide : tous les avis. Un avis sans aucune date (saisi à la main) est toujours conservé. |
| Découper les scans de plusieurs bordereaux | Désactivé : un scan est toujours un seul BL. |
| Découpage automatique quand il n'y a aucun doute | Désactivé : tout découpage est confirmé par un gestionnaire. |
| Pages maximum d'un bordereau / d'un scan | 25 / 60 par défaut. |
| Créer le BL sans avis d'expédition si le code tiers est reconnu | À n'activer qu'après avoir mesuré la précision (onglet Qualité IA). |
| Adresses autorisées à envoyer des scans | Liste blanche des copieurs ; vide = tout expéditeur. |
| Scans analysés / messages relevés par passage, finesse de lecture (dpi) | Réglages de débit et de qualité. |
| Connexion à la boîte de scan *(technique, repliée)* | Renseignée par le job d'ingestion à sa première exécution. |

Une valeur réglée ici **prime sur le paramètre du job** ; la remettre à sa
valeur par défaut retire le réglage. Nécessite la migration `V003`.

## 4.5 Ce qui a été retiré

Le **tableau de bord**, les **rapports d'activité** (et leur job), les
**notifications Teams** et l'**état EDI OK / NOK** des BL et des avis
d'expédition ne font plus partie de la solution. Il en va de même de la
**plage horaire**, du **quai** et du **commentaire** des BL, et du
**protocole logistique (PLA)**, qui ne servait qu'à proposer un quai.

Les colonnes correspondantes restent en base, inutilisées (les BL existants
gardent leurs valeurs). Seule exception : la table `pla` est **supprimée** par
la migration `V004__retrait_pla.sql`.

**Les filtres sont persistants** : chaque vue retrouve ses derniers filtres en
changeant de vue, en rechargeant la page ou en se reconnectant (ils sont
mémorisés par utilisateur).

**Une différence importante** : les vues BL ne contiennent **que des BL déjà
traités** — créés automatiquement ou validés. Il n'y a plus de saisie manuelle
de BL, donc plus de brouillon en cours de saisie.

---

# 5. Rôles et droits (RBAC)

| Rôle | Droits |
|---|---|
| **APPROS** | Sur l'**achat** : Scans à valider et Bordereaux de livraison en modification ; Avis d'expédition, Rapprochement et Suivi des scans en lecture ; **lancement du pipeline** (relève, analyse, actualisation des avis) ; bascule **« Mon portefeuille »** (§5.3) |
| **ADV** | Sur la **vente** : mêmes droits |
| **FINANCE** | Bordereaux de livraison, Rapprochement et Suivi des scans, achat et vente, en lecture |
| **ADMIN_METIER** | Toutes les vues, y compris Gestion et paramètres, le dépôt manuel et le **lancement du pipeline** |

- Les vues sans droit sont **masquées** ; en lecture seule, les actions
  d'écriture disparaissent.
- La matrice est dans `shared/bl_core/rbac.py` (versionnée avec le code) ; les
  **affectations** sont en base (Gestion ▸ Rôles).
- `BL_RBAC_MODE=strict` : aucun rôle = aucun accès. Le mode `disabled` est
  refusé en `prod`.
- Le rôle **LOG** (opérateurs de quai) n'a plus d'objet : il n'y a plus d'app
  Création. Il reste dans le référentiel pour ne pas casser les affectations
  existantes, mais n'ouvre aucune vue.
- Les décisions d'autorisation ne sont **jamais mises en cache** : un rôle
  modifié dans Gestion ▸ Rôles s'applique dès la requête suivante.

## 5.1 Aperçu des droits (« Voir l'application en tant que »)

Réservé aux **administrateurs métier**. En bas du menu latéral, un sélecteur
permet de regarder l'application avec les droits :

- d'un **rôle** (APPROS, ADV, FINANCE…) ;
- d'une **personne** : toute personne qui a un rôle, et tout gestionnaire dont
  l'adresse e-mail est renseignée (c'est l'e-mail qui identifie quelqu'un à
  la connexion). Ses rôles sont lus comme à sa propre connexion.

Les vues du menu, les sens visibles (achat / vente) et les actions proposées
sont alors exactement ceux de ces droits. Une personne sans rôle n'a aucune
vue : l'aperçu le dit. Un bandeau rappelle en permanence l'aperçu en cours et
porte le bouton **« Quitter l'aperçu »** ; l'aperçu se conserve d'une vue à
l'autre.

À savoir :

- L'administrateur **reste connecté sous sa propre identité**. Une action
  faite pendant l'aperçu — créer un BL, modifier une fiche — est **réellement
  exécutée et tracée à son nom**, jamais au nom de la personne simulée.
- L'aperçu ne peut que **restreindre** : un administrateur a déjà tous les
  droits. Un non-administrateur n'y a pas accès.
- Chaque ouverture d'aperçu est inscrite au journal `audit_evenements`
  (catégorie `RBAC`, action `APERCU`).
- Ce qui est propre à une personne et ne relève pas des droits — ses filtres
  enregistrés, ses écrans — n'est pas simulé ; l'aperçu ne modifie pas ceux
  de l'administrateur.

## 5.2 Connexions

**Gestion ▸ Connexions** (administrateurs métier, migration `V006`) :

| Bloc | Contenu |
|---|---|
| **En ce moment** | Les personnes dont l'application est ouverte : rôles, vue en cours, depuis quand, active ou inactive depuis combien de temps. |
| **Statistiques** | Sur la période choisie : personnes différentes, sessions, temps passé, durée moyenne ; graphique par jour ; tableau par personne (sessions, jours, temps, actions, première et dernière connexion) ; tableau par vue. |
| **Historique** | Toutes les sessions de la période, exportables en CSV. |

Une **session** est une ouverture de l'application dans un navigateur
(recharger la page en ouvre une nouvelle). Elle est tenue à jour à chaque
action, et par un signal envoyé toutes les deux minutes tant que
l'application reste ouverte. Ce signal **s'arrête après 30 minutes sans
action** : un écran oublié n'est plus compté comme connecté, et ne tient pas
la base éveillée. La durée d'une session va de son ouverture à son dernier
signe de vie.

Pendant un aperçu des droits, c'est toujours l'administrateur qui est
enregistré. Les connexions ne sont suivies qu'à partir de l'exécution de
`V006` ; sans elle, l'application fonctionne normalement.

## 5.3 « Mon portefeuille »

Les **approvisionneurs** et l'**ADV** ont, en haut à droite, à gauche de leur
identité, une bascule **« 💼 Mon portefeuille »**. Elle est **activée par
défaut** à chaque ouverture de l'application.

- **Activée :** les vues Bordereaux de livraison, Avis d'expédition et
  Rapprochement ne montrent que les tiers du portefeuille de la personne. Une
  pastille « Mon portefeuille ✕ » le rappelle parmi les filtres ; la retirer
  désactive la bascule.
- **Désactivée :** tout est visible (dans la limite des droits), et le filtre
  « Gestionnaire » redevient libre.

Le portefeuille d'une personne est celui du ou des **gestionnaires qui portent
son adresse e-mail de connexion** (Gestion ▸ Gestionnaires), avec les tiers
qui leur sont attribués (Gestion ▸ Portefeuilles — fournisseurs pour les
approvisionneurs, clients pour l'ADV). Si aucun gestionnaire ne porte cette
adresse, la bascule est grisée et l'explique ; rien n'est filtré. Un
portefeuille vide donne des listes vides.

Les vues de scans (Suivi, Scans à valider) ne sont pas filtrées : un scan à
valider n'a pas encore de tiers confirmé. L'état de la bascule se conserve
d'une vue à l'autre ; dans un aperçu des droits (§5.1), c'est le portefeuille
de la personne simulée qui s'applique.

> **Données personnelles.** Ce journal (§5.2) enregistre l'activité nominative des
> utilisateurs (qui, quand, combien de temps, quelles vues). Avant de
> l'activer, vérifiez avec votre DPO ce qu'impose votre organisation :
> information des salariés, durée de conservation. Aucune purge automatique
> n'est en place.

---

# 6. Exploitation courante

| Situation | Où regarder / que faire |
|---|---|
| **Plus aucun scan n'arrive** | Vue **Suivi des scans** ▸ « Dernier scan ». Dans l'ordre : (1) le client secret Entra ID a-t-il expiré ? (2) une règle de boîte détourne-t-elle les mails ? (3) le copieur envoie-t-il toujours au bon alias ? (4) le job `ingestion_scans` est-il en échec (log = message explicite) ? |
| Un scan reste en `RECU` | Le job `traitement_scans` ne tourne pas, ou son *Run as* n'a pas les droits. Voir son log. |
| Un scan est en `ERREUR` | Le log de `traitement_scans` porte l'exception. Causes fréquentes : endpoint de modèle indisponible, PDF corrompu, GRANT manquant. Corriger puis remettre le statut à `RECU` (`UPDATE bl_scan.scans_recus SET statut='RECU' WHERE id=…`). |
| Un scan reste en `EN_ANALYSE` | Job tué en cours de route. La **maintenance** le repasse en `RECU` automatiquement. |
| Job : « exécutez sql/migrations/V002__scans_multi_bl.sql » | La migration des lots n'a pas été jouée sur cette base. L'exécuter dans l'éditeur SQL Lakebase (idempotente), puis relancer. |
| Un lot est mal découpé | S'il est encore `A_DECOUPER` : déplacer les coupes dans l'écran de découpage. S'il a été découpé automatiquement : « Revoir le découpage » depuis la ligne du lot dans Suivi des scans, ou depuis un de ses bordereaux à valider ; si des BL en sont déjà sortis, leur suppression est demandée en confirmation. |
| Trop de lots partent en confirmation | Lire le motif. « Début de document sans numéro lisible » revient souvent : tampon ou agrafe sur le numéro. « Page non analysée » : endpoint de modèle saturé. |
| Un BL contient une page d'un autre | Découpage automatique fautif. Passer `multi_bl_auto` à `false` le temps de comprendre, et conserver le scan en exemple : c'est le cas à ajouter aux tests de `segmentation.py`. |
| Une page écrite a disparu d'un BL | Elle a été prise pour une page blanche. Ne devrait pas arriver (une ligne manuscrite suffit à la garder) ; le PDF du lot la contient toujours pendant la durée de conservation. |
| Trop de scans partent en validation | Regarder la colonne « Motif » de la file. Le plus souvent : **DESADV absent** (le job `sync_referentiels_erp` tourne-t-il ?), ou tiers absent du référentiel. Le taux d'automatisation de la vue Scans reçus mesure le progrès. |
| Un BL a été créé avec le mauvais tiers | La ligne `scans_recus` conserve l'extraction complète (`extraction` JSONB) et l'écart éventuel avec le DESADV : de quoi comprendre. Corriger le BL dans sa fiche ; l'audit garde la trace. |
| Le mauvais sens (achat/vente) | Le sens vient de l'alias visé, cherché dans le destinataire, le sujet **et** les en-têtes de routage (Exchange masquant l'alias dans le destinataire, cf. GUIDE_MICROSOFT365 §2). Vérifier le bouton du copieur puis `alias_achat`/`alias_vente`. Un mail sans alias reconnu est **rejeté**, jamais rangé au hasard. |
| `sens indéterminé` alors que le mail visait le bon alias | Exchange a réécrit le destinataire **et** l'alias n'apparaît pas non plus dans les en-têtes de ce tenant. Le log liste ce qui a été vu (destinataires, sujet, en-têtes). Solution robuste : régler le copieur pour écrire `RECEPTION` / `EXPEDITION` dans le **sujet** — le job le reconnaît aussi. |
| Un scan est bloqué « pris en charge » | La maintenance libère les verrous après `scan_verrou_heures` (4 h). Pour forcer : `UPDATE bl_scan.scans_recus SET verrouille_par=NULL, verrouille_le=NULL WHERE id=…`. |
| « … pages pour un seul BL (limite 25) » | Le copieur a scanné plusieurs bordereaux d'un coup. Rescanner séparément, ou relever `max_pages` **et** `BL_SCAN_MAX_PAGES`. |
| Des chiffres semblent faux sur le scan | ⚠️ **Compression JBIG2.** Voir GUIDE_MICROSOFT365 §5 : ce mode remplace des motifs visuellement proches, ce qui peut **substituer silencieusement des chiffres**. Configurer le copieur en JPEG/haute qualité. |
| L'IA ne pré-remplit plus | `BL_LLM_ENDPOINT` / `llm_endpoint` vide, ou ressource *Serving endpoint* absente / sans « Can query ». Sans modèle, le pipeline continue : tout part en validation, sans pré-remplissage. |
| « Ressource Lakebase absente » | La ressource Database n'est pas attachée à l'app (clé `postgres`). |
| Job : `OAuth: User is not authorized` | Le `user` de la connexion n'est pas l'identité qui frappe le jeton. Laisser `pg_user` **vide**, autoriser le *Run as* en **Can connect** sur l'instance Lakebase, et lui accorder les GRANT de l'étape 6.2. |
| Job : « Secret … introuvable dans le scope … » | Le message porte la commande exacte à lancer. Vérifier aussi l'ACL `READ` du *Run as* sur le scope. |
| Job : `AADSTS7000215: Invalid client secret` | Le secret scope contient l'**ID** du secret Entra ID au lieu de sa **Valeur** (le portail affiche les deux côte à côte), ou une espace/un saut de ligne s'est glissé au collage. Voir GUIDE_MICROSOFT365 §3.2 — l'erreur du job rappelle la distinction. |
| Job : `AADSTS7000222` | Le secret client a **expiré**. En créer un nouveau dans Entra ID, puis mettre à jour le secret scope. |
| Job : `InefficientFilter` | Exchange refuse la forme de la requête de listage. Le code **dégrade automatiquement** (filtre allégé, puis aucun filtre, avec filtrage côté client) : le log indique quelle stratégie a servi. Si les trois formes sont refusées, le message le dit — c'est alors à remonter, la boîte ayant un comportement inhabituel. |
| Job : `AADSTS700016` / `AADSTS900023` | `graph_client_id` et `graph_tenant_id` ne désignent pas le même annuaire, ou `graph_tenant_id` porte un ID d'application au lieu de l'ID d'annuaire. |
| Un utilisateur ne voit rien | Aucun rôle attribué (Gestion ▸ Rôles). |
| Un BL récent est introuvable | Les filtres de période portent par défaut sur la **date d'opération**. Basculer « La période porte sur » ▸ **Date de saisie**. |

**Sauvegarde** : tout est dans Lakebase (métadonnées, PDF, images). S'appuyer
sur les sauvegardes/branches du projet Lakebase.

**Volumétrie.** 15 scans/jour × 5 pages, PDF conservé 180 jours : de l'ordre de
quelques gigaoctets. La purge du PDF source par la maintenance suffit à
stabiliser la croissance ; les images du BL, plus légères, sont conservées.

---

# 7. Jeu de données de simulation

`jobs/simulation_donnees.py` génère un volume réaliste (5 000 BL par défaut) et
toutes les lignes liées, pour une démonstration ou une recette.

**Identification.** Aucune colonne technique n'a été ajoutée : toutes les lignes
générées portent le préfixe **`SIM-`** sur leur clé naturelle. La suppression
est donc un simple `LIKE` — voir `sql/simulation/supprimer_donnees_simulation.sql`
ou le job avec `action=supprimer`.

**Reproductibilité.** À graine, bornes de dates et volume identiques, le jeu
produit est exactement le même.

Paramètres détaillés : [`jobs/README.md`](jobs/README.md).

> Les BL de simulation portent l'origine `MANUEL` : ils n'altèrent donc pas le
> **taux d'automatisation** du pipeline.

---

# 8. Structure du dépôt

```
shared/bl_core/          code partagé (source de vérité)
  config.py              configuration validée (app.yaml + variables des jobs)
  database.py            pool PostgreSQL + transactions
  repository.py          accès aux données métier ET à la file de scans
  graph_mail.py          client Microsoft Graph (urllib seul, aucune dépendance)
  decision.py            règle de décision : création automatique ou validation
  segmentation.py        découpage d'un scan de plusieurs BL (règles, sans IA)
  scan_pdf.py            PDF -> images, extraction de pages, page blanche
  extraction.py          extraction IA d'un BL (toutes ses pages ensemble)
  llm.py                 appel mutualisé à l'endpoint de model serving
  rbac.py                matrice des droits
  pipeline.py            relève de la boîte + analyse de la file (jobs ET app)
  parametres.py          réglages enregistrés en base, appliqués à la configuration
  cache.py               mémoïsation (Streamlit dans l'app, lru_cache en job)
  pdf_bl.py, ui.py, validation.py, identity.py
  composants/visionneuse/  visionneuse de pages (composant Streamlit, HTML seul)
src/app_administration/  app + copie de bl_core + app.yaml + requirements.txt
sql/migrations/          V001 (baseline), V002 (lots multi-BL), V003 (réglages),
                         V004 (retrait du PLA), V005 (commandes, rattrapage),
                         V006 (connexions)
sql/simulation/          suppression du jeu de données de simulation
jobs/                    ingestion, traitement, sync ERP, maintenance,
                         simulation + README + parametres_locaux.exemple.json
GUIDE_MICROSOFT365.md    abonnement, boîte, Entra ID, Graph, copieur
```

Python 3.11 — Streamlit 1.49.1 — Lakebase (PostgreSQL managé).
