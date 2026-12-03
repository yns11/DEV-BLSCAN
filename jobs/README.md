# Jobs Lakeflow — BLDEMAT-SCAN

Cinq tâches, à créer dans l'interface Databricks (Lakeflow Jobs ▸ Create job,
tâche « Notebook » sur compute **serverless**). Les cinq scripts sont des
**notebooks Databricks au format source** : dans un dossier Git, ils
apparaissent sans extension (`jobs/traitement_scans`) et s'exécutent tels
quels, sans conversion. Il n'y a **ni bundle, ni notification** : la solution
n'envoie rien dans Teams.

Les deux premières forment le **pipeline de scan** ; les autres sont reprises
sans changement de la solution d'origine.

| Script | Rôle | Planification conseillée |
|---|---|---|
| `ingestion_scans.py` | Relève la boîte de scan via **Microsoft Graph**, contrôle chaque pièce jointe (expéditeur, alias → sens, octets `%PDF-`, taille, nombre de pages) et la dépose dans `scans_recus`. Aucune analyse. | `*/10 * * * *` |
| `traitement_scans.py` | **Découpe** le scan s'il contient plusieurs bordereaux (lecture page par page, puis règles de `segmentation.py`) ; pour chaque bordereau, appelle le modèle vision sur toutes ses pages ensemble et applique la règle de décision : création automatique du BL, ou mise en validation humaine avec le motif. Un découpage douteux part en confirmation humaine. | `5-59/10 * * * *` |
| `sync_referentiels_erp.py` | Historise le staging Delta, synchronise tiers et DESADV achat par lots , gère renommages/inactivations et recalcule le rapprochement BL ⇄ DESADV dans les deux sens. | quotidienne, 05h30 |
| `maintenance.py` | Brouillons interrompus, exécutions de job restées `STARTED`, **verrous de validation oubliés**, **analyses interrompues** (`EN_ANALYSE` → `RECU`) et **purge du PDF source** des scans terminés. | quotidienne, 04h00 |
| `simulation_donnees.py` | Génère ou supprime un jeu de données de simulation identifié par préfixe. **Ne pas planifier** : à lancer à la demande. | à la demande |

`ingestion_scans` et `traitement_scans` ne contiennent plus de logique : ils
préparent la connexion puis appellent `bl_core.pipeline` — le même code que les
boutons **« Relever la boîte de scan »** et **« Analyser les scans en
attente »** de l'application (Suivi des scans).

Le pipeline est volontairement **coupé en deux** : on peut relancer l'analyse
d'un scan sans retoucher à la boîte mail, et une panne de l'endpoint de modèle
n'empêche pas les scans d'arriver. Le décalage de 5 minutes évite que les deux
tâches se disputent la même transaction au démarrage.

Avec 10 à 30 scans par jour et une tolérance de 20 à 30 minutes entre le scan et
le traitement, ce rythme laisse une large marge : **15 minutes au pire** entre le
scan et le BL.

`common.py` est partagé par tous les scripts (connexion Lakebase, lecture des
job parameters, résolution de l'endpoint, journal d'exécution, métriques). Il
doit être déposé **dans le même dossier** que les scripts dans l'espace de
travail.

## Paramètres (job parameters)

**Priorité d'un réglage** : (1) la valeur réglée dans l'application, Gestion ▸
Paramètres ; (2) le paramètre du job ; (3) `parametres_locaux.json`, puis le
défaut du code.

**`parametres_locaux.json`** — pour ne plus jamais modifier le code d'un job
dans l'espace de travail. Copier `parametres_locaux.exemple.json` sous ce nom,
dans ce dossier, et y inscrire ce qui est propre à l'environnement (`pg_host`,
`graph_tenant_id`, `graph_client_id`, `boite_scan`…). Le fichier est dans
`.gitignore` : un « pull » ne le touche jamais. N'importe quel paramètre d'un
job peut y figurer, sous le même nom.

Les scripts lisent les **job parameters** de la tâche (onglet *Parameters*,
Key/Value), via `dbutils.widgets` — pas d'`argparse`.

Ces clés sont communes à tous les scripts :

| Key | Exemple / défaut |
|---|---|
| `pg_host` | *(PGHOST du projet Lakebase — **obligatoire**)* |
| `pg_database` | `databricks_postgres` |
| `pg_schema` | `bl_scan` |
| `lakebase_endpoint` | *(facultatif — déduit de `pg_host` si vide)* |
| `pg_user` | *(facultatif — par défaut l'identité **Run as** du job)* |

**`ingestion_scans`**

| Key | Exemple / défaut |
|---|---|
| `graph_tenant_id` | **obligatoire** — *Directory (tenant) ID* Entra ID |
| `graph_client_id` | **obligatoire** — *Application (client) ID* |
| `secret_scope` | `bldemat_scan` |
| `secret_cle_client` | `graph_client_secret` |
| `boite_scan` | **obligatoire** — adresse SMTP de la boîte relevée |
| `dossier_traites` | `Traites` — créé automatiquement s'il n'existe pas |
| `dossier_rejetes` | `Rejetes` |
| `alias_achat` | `reception` — fragment d'adresse qui signe une **réception** |
| `alias_vente` | `expedition` — … une **expédition** |
| `expediteurs_autorises` | *(vide = pas de filtre)* ; CSV d'adresses |
| `max_messages` | `50` messages par relève |
| `max_octets_pdf` | `41943040` (40 Mo) |
| `max_pages` | `60` — pages par **scan**. Un scan peut contenir plusieurs bordereaux : c'est `traitement_scans` qui le découpe. |

Le secret du service principal Entra ID est lu dans un **secret scope
Databricks** : c'est le seul secret de la solution. Le *Run as* du job doit
avoir l'ACL `READ` sur le scope
(`databricks secrets put-acl bldemat_scan <RUN_AS> READ`). Si le scope ou la clé
manque, le message d'erreur porte la commande exacte à lancer.

**`traitement_scans`**

| Key | Exemple / défaut |
|---|---|
| `llm_endpoint` | `databricks-claude-opus-4-8` — **vide = tous les scans partent en validation, sans pré-remplissage** |
| `auto_sans_desadv` | `false` — création automatique sur code tiers reconnu **sans** avis d'expédition. Laisser `false` jusqu'à avoir mesuré la précision réelle sur votre parc. |
| `max_scans` | `40` (1–500) scans par exécution — les bordereaux issus d'un lot comptent chacun pour un |
| `dpi` | `150` (72–400) pour la rasterisation |
| `multi_bl` | `true` — découpe les scans de plusieurs bordereaux. `false` : un scan est toujours UN bordereau (comportement d'origine, aucune lecture page par page). |
| `multi_bl_auto` | `true` — un lot dont le découpage ne présente aucun doute est réparti sans intervention. `false` : tout lot de plusieurs BL est confirmé par un gestionnaire. |
| `max_pages_bl` | `25` (1–100) — au-delà, un groupe est jugé anormalement long dans un lot (coupe manquée ?) |
| `max_pages_lot` | `60` (1–200) — plafond de pages d'un scan ; même valeur que `max_pages` de l'ingestion |

Ce job exige la migration **`V002__scans_multi_bl.sql`** : il le vérifie au
démarrage et s'arrête avec un message explicite si elle manque.

Coût : la lecture page par page ajoute **un appel au modèle par page** (hors
pages blanches), en plus de l'extraction par bordereau. Les pages d'un scan
sont lues en parallèle, par quatre.

`auto_sans_desadv` doit rester **cohérent** avec `BL_SCAN_AUTO_SANS_DESADV` de
l'`app.yaml`, sinon l'écran de validation explique un garde-fou qui n'est plus
actif.

**`sync_referentiels_erp`**

| Key | Exemple / défaut |
|---|---|
| `catalogue_erp` | `emotors_data_platform` |
| `schema_erp` | `bronze_erp` |
| `catalogue_staging` | `emotors_data_champions` |
| `schema_staging` | `bl_scan_staging` |
| `sales_desadv_enabled` | `true` — les avis d'expédition **vente** sont synchronisés ; `false` pour les désactiver |

Ce que le job lit dans l'ERP (fonction `lire_erp`) :

| Donnée | Règle |
|---|---|
| **Fournisseurs** | Ceux des commandes ouvertes (`purchid` en `CO-…`), plus ceux des commandes ponctuelles portant au moins une ligne d'article de production (`purch_line.itemid` en `P-00…`). Un seul libellé par fournisseur, stable d'une exécution à l'autre. |
| **Clients** | Ceux de `sales_table`. |
| **Avis d'expédition achat** | Messages `DespatchAdvice-Purchase`, numéro de BL dans `documentreference1`, commande dans `siledi_item_line.purchordernum`. **Commandes ouvertes uniquement** : l'ERP n'en émet pas pour les autres. |
| **Avis d'expédition vente** | Messages `DespatchAdvice-Sales`. `documentreference1` est vide pour eux : le numéro de BL est **`documentid`**. La ligne EDI ne porte pas la commande de vente : elle est retrouvée par `inventtransid` → `sales_line.inventtransid` → `sales_table.salesid`. |
| **Commandes** | `purchid` et sa forme longue `npeorderref` (achat), `salesid` (vente), avec le compte du tiers. Chargées dans la table `commandes` (migration `V005`). |

Si une table ou une colonne attendue manque (`sales_line`, `purch_line`,
`documentid`…), le job le signale dans son journal et synchronise le reste. Les
tables d'historique du schéma de staging acquièrent seules la nouvelle colonne
`commande` (`mergeSchema`).

En fin d'exécution, le job **rattrape les scans à valider** dont l'avis
d'expédition vient d'arriver (GUIDE §3.8). Un échec du rattrapage est
journalisé et ne remet pas en cause la synchronisation.

Ce job est le **carburant de l'automatisation** : sans DESADV à jour, la voie de
confiance maximale ne se déclenche jamais et tous les scans partent en
validation.

**`maintenance`**

| Key | Exemple / défaut |
|---|---|
| `draft_hours` | `24` (1–168) |
| `stale_job_hours` | `6` (1–48) |
| `scan_verrou_heures` | `4` (1–72) — libère les prises en charge oubliées |
| `retention_pdf_jours` | `180` (7–3650) — purge du PDF source des scans terminés |

La purge ne touche **que** la colonne `contenu` des scans terminés : la ligne de
`scans_recus` et les images du BL sont conservées. La traçabilité reste
intacte, seul l'octet lourd disparaît.

**`simulation_donnees`**

| Key | Exemple / défaut |
|---|---|
| `action` | `generer` ou `supprimer` |
| `nb_bl` | `5000` (1–200 000) |
| `date_min` / `date_max` | *(vide = 18 mois → hier)*, format `AAAA-MM-JJ` |
| `graine` | `20260727` — même graine = jeu identique |
| `prefixe` | `SIM-` — marqueur des lignes factices (majuscules, terminé par `-`) |
| `pages_par_bl` | `1` (0–5) ; `0` = aucune image, génération bien plus rapide |
| `remplacer` | `false` ; `true` = supprimer le jeu existant avant de régénérer |

Le job refuse de générer si des lignes préfixées existent déjà (sans
`remplacer=true`). La suppression est aussi disponible en SQL pur :
`sql/simulation/supprimer_donnees_simulation.sql`.

Chaque clé a une valeur par défaut ; la valeur saisie dans l'interface la
remplace. Une valeur manquante ou invalide fait échouer la tâche avec un
message explicite.

**`lakebase_endpoint` est facultatif** : laissé vide, il est retrouvé
automatiquement à partir de `pg_host` (parcours des projets/branches/endpoints
du workspace, comparaison du nom d'hôte). Le renseigner explicitement évite ces
appels de découverte. Le job s'authentifie auprès de Lakebase avec
`generate_database_credential` : aucun mot de passe n'est stocké.

**`pg_user` est facultatif** : laissé vide, le job prend l'identité qui
l'exécute — son **Run as** (`current_user.me()`). C'est **cette même identité**
qui frappe le jeton OAuth ; les deux coïncident donc toujours. Si `user` et
jeton diffèrent, Lakebase refuse la connexion avec
`OAuth: User is not authorized`. Prérequis : le *Run as* doit avoir **Can
connect** sur l'instance Lakebase et les GRANT correspondants (voir
[GUIDE.md](../GUIDE.md) étape 6.2). Ne renseigner `pg_user` que pour forcer un
autre rôle, lui aussi frappable par ce *Run as*.

## Dépendances

Rien à déclarer : la première cellule de chaque notebook les installe.

```
%pip install --quiet psycopg[binary]==3.2.3 psycopg-pool==3.2.3 pymupdf==1.24.14 fpdf2==2.8.7 pillow pandas
```

Les versions sont les mêmes que celles de l'application
(`src/app_administration/requirements.txt`) ; un test le vérifie.
`databricks-sdk`, `pandas` et `pillow` sont fournis par l'environnement
serverless et ne sont pas réinstallés.

`bl_core` n'est pas à copier non plus : `common.py` place `../shared` en tête
du chemin de recherche. Aucune logique métier n'est dupliquée dans les jobs :
c'est le **même** `decision.py` et le même `extraction.py` que l'application.
`cache.py` bascule automatiquement sur `functools.lru_cache` hors application.

Hors dossier Git (scripts déposés à plat), poser `shared/bl_core/` — **en
entier**, les 17 fichiers — à côté des scripts.

⚠️ **Streamlit n'est PAS installé dans un environnement de tâche.** Les modules
métier de `bl_core` s'importent sans lui, mais deux modules en dépendent et sont
réservés à l'application : **`ui.py`** et **`identity.py`**. Un job qui en
importe un échoue au démarrage sur `ModuleNotFoundError: No module named
'streamlit'`. Les libellés dont un job a besoin vivent donc ailleurs — ainsi
`repository.libelle_statut`, que `ui` réexporte pour l'application.

**Aucune dépendance Microsoft n'est requise** : `bl_core/graph_mail.py`
n'utilise que `urllib` de la bibliothèque standard (pas de `msal`, pas de
`requests`). Le seul accès réseau sortant nécessaire est vers
`login.microsoftonline.com` et `graph.microsoft.com`.

Pour `simulation_donnees`, `pillow` est utilisé si disponible pour produire des
pages lisibles ; à défaut, un JPEG minimal est employé (aucune erreur).
