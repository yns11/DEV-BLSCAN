# Databricks notebook source
# MAGIC %pip install --quiet psycopg[binary]==3.2.3 psycopg-pool==3.2.3 pymupdf==1.24.14 fpdf2==2.8.7 pillow pandas

# COMMAND ----------

"""Relève de la boîte de scan : mails du copieur → file d'attente Lakebase.

Le multifonction envoie un PDF par passage — un bordereau, ou une pile de
plusieurs bordereaux — à une adresse dédiée. Ce job relève la boîte via
Microsoft Graph, contrôle chaque pièce jointe et la dépose dans `scans_recus`.
Il ne fait AUCUNE analyse : c'est `traitement_scans` qui appelle le modèle, ce
qui permet de rejouer l'un sans l'autre.

Toute la logique est dans `bl_core.pipeline.relever_boite` : la même relève
peut être lancée à la demande depuis l'application (Pipeline ▸ Scans reçus).
Ce notebook ne fait que préparer la connexion et lire les paramètres.

Planification conseillée : **toutes les 10 minutes**.

Priorité des réglages
---------------------
1. la valeur réglée dans l'application (Gestion ▸ Paramètres) ;
2. à défaut, le paramètre du job ;
3. à défaut, `jobs/parametres_locaux.json` (non versionné), puis le défaut
   ci-dessous.

À sa première exécution, le job transmet à l'application la boîte qu'il
relève (tenant, application, adresse) : rien n'est à ressaisir.

Idempotence
-----------
`scans_recus.message_id` est UNIQUE et porte l'`Internet-Message-Id` du mail.
Un mail livré deux fois, une relève interrompue avant le rangement du message,
ou un job relancé ne produisent qu'une seule ligne. Le mail n'est marqué lu et
rangé qu'**après** l'insertion réussie.

Sécurité
--------
* liste blanche d'expéditeurs — vide = tout expéditeur accepté ;
* vérification des **octets d'en-tête** du fichier (`%PDF-`), pas de son
  extension ;
* plafonds de taille et de nombre de pages ;
* le secret de l'application Entra vient d'un **secret scope Databricks**.
"""

from __future__ import annotations

import logging
import os
import re

from common import (
    configure_logging,
    identite_connexion,
    job_dbutils,
    json_metrics,
    lire_parametres,
    resoudre_endpoint,
    verifier_bl_core,
)
from databricks.sdk import WorkspaceClient

logger = logging.getLogger("bl.jobs.ingestion")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

PARAMETRES = [
    ("pg_host", ""),
    ("pg_database", "databricks_postgres"),
    ("pg_schema", "bl_scan"),
    ("lakebase_endpoint", ""),
    ("pg_user", ""),
    # --- Microsoft Graph ---
    ("graph_tenant_id", ""),
    ("graph_client_id", ""),
    ("secret_scope", "bldemat_scan"),
    ("secret_cle_client", "graph_client_secret"),
    ("boite_scan", ""),                  # adresse SMTP de la boîte relevée
    ("dossier_traites", "Traites"),
    ("dossier_rejetes", "Rejetes"),
    # --- Règles ---
    ("alias_achat", "reception"),
    ("alias_vente", "expedition"),
    ("expediteurs_autorises", ""),       # CSV ; vide = pas de filtre
    ("max_messages", "50"),
    ("max_octets_pdf", "41943040"),      # 40 Mo
    # Plafond de pages d'un SCAN. Un scan peut contenir plusieurs bordereaux
    # passés ensemble au copieur : c'est le traitement qui le découpe.
    ("max_pages", "60"),
]

# Réglages de la boîte transmis à l'application à la première exécution.
CLES_BOITE = ["boite.tenant_id", "boite.client_id", "boite.adresse",
              "boite.alias_achat", "boite.alias_vente", "boite.dossier_traites",
              "boite.dossier_rejetes", "boite.secret_scope", "boite.secret_cle"]


def parametres(dbutils) -> dict:
    valeurs = lire_parametres(dbutils, PARAMETRES)
    if not IDENTIFIER.fullmatch(valeurs["pg_schema"]):
        raise ValueError(f"pg_schema invalide ({valeurs['pg_schema']!r}).")
    if not valeurs["pg_host"]:
        raise ValueError(
            "Le paramètre pg_host est obligatoire : renseignez-le dans les "
            "Parameters du job, ou dans jobs/parametres_locaux.json.")
    return valeurs


def preparer_environnement(args: dict, workspace: WorkspaceClient) -> None:
    """Variables lues par bl_core (connexion Lakebase et règles du pipeline)."""
    endpoint = resoudre_endpoint(workspace, args["pg_host"], args["lakebase_endpoint"])
    os.environ.update({
        "LAKEBASE_ENDPOINT": endpoint,
        "PGHOST": args["pg_host"],
        "PGPORT": "5432",
        "PGDATABASE": args["pg_database"],
        "PGUSER": args["pg_user"] or identite_connexion(workspace),
        "PGSSLMODE": "require",
        "PGAPPNAME": "bldemat-ingestion",
        "BL_PG_SCHEMA": args["pg_schema"],
        "BL_ENVIRONMENT": "prod",
        "BL_RBAC_MODE": "strict",
        # Ce job n'appelle jamais le modèle.
        "BL_LLM_ENDPOINT": "",
        "BL_GRAPH_TENANT_ID": args["graph_tenant_id"],
        "BL_GRAPH_CLIENT_ID": args["graph_client_id"],
        "BL_SCAN_BOITE": args["boite_scan"],
        "BL_SCAN_DOSSIER_TRAITES": args["dossier_traites"],
        "BL_SCAN_DOSSIER_REJETES": args["dossier_rejetes"],
        "BL_SECRET_SCOPE": args["secret_scope"],
        "BL_SECRET_CLE_CLIENT": args["secret_cle_client"],
        "BL_SCAN_ALIAS_ACHAT": args["alias_achat"],
        "BL_SCAN_ALIAS_VENTE": args["alias_vente"],
        "BL_SCAN_EXPEDITEURS": args["expediteurs_autorises"],
        "BL_SCAN_MAX_MESSAGES": args["max_messages"],
        "BL_SCAN_MAX_OCTETS_PDF": args["max_octets_pdf"],
        "BL_SCAN_MAX_PAGES_LOT": args["max_pages"],
    })


def _secret(dbutils, scope: str, cle: str) -> str:
    """Secret de l'application Entra ID. Message explicite si le scope ou la
    clé manque : c'est l'erreur de déploiement la plus fréquente."""
    try:
        return dbutils.secrets.get(scope=scope, key=cle)
    except Exception as exc:
        raise RuntimeError(
            f"Secret « {cle} » introuvable dans le scope « {scope} ». "
            "Créez-le avec : databricks secrets create-scope "
            f"{scope} && databricks secrets put-secret {scope} {cle}"
        ) from exc


def main() -> None:
    configure_logging()
    dbutils = job_dbutils()
    args = parametres(dbutils)
    workspace = WorkspaceClient()
    preparer_environnement(args, workspace)

    # Import APRÈS la préparation des variables : bl_core lit et met en cache
    # sa configuration au premier accès.
    from bl_core import parametres as reglages
    from bl_core import pipeline
    from bl_core.config import get_settings
    verifier_bl_core("decision", "graph_mail", "repository", "scan_pdf",
                     "parametres", "pipeline")

    # Les réglages faits dans l'application priment sur ceux du job ; la boîte
    # relevée est transmise à l'application si elle ne la connaît pas encore.
    reglages.appliquer()
    transmis = reglages.amorcer_depuis_environnement(CLES_BOITE, "job:ingestion_scans")
    if transmis:
        logger.info("Connexion à la boîte transmise à l'application "
                    "(%d réglage(s)).", transmis)

    s = get_settings()
    secret = _secret(dbutils, s.secret_scope, s.secret_cle_client)
    resultat = pipeline.relever_boite(secret)
    motifs = resultat.pop("motifs_rejet", [])
    logger.info("Relève terminée : %s", json_metrics(**resultat))
    if motifs:
        logger.warning("Scans écartés (%d) : %s", len(motifs), " | ".join(motifs[:20]))


if __name__ == "__main__":
    main()
