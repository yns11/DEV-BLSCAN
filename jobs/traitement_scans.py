# Databricks notebook source
# MAGIC %pip install --quiet psycopg[binary]==3.2.3 psycopg-pool==3.2.3 pymupdf==1.24.14 fpdf2==2.8.7 pillow pandas

# COMMAND ----------

"""Analyse des scans reçus : découpage, lecture IA, rapprochement, création.

Pour chaque scan en attente :

0. **découpage** — un scan peut être une pile de plusieurs bordereaux. Chaque
   page est lue seule (type de document, numéro de BL, pagination), puis
   `segmentation.decouper` pose les coupes. Un lot de plusieurs BL est réparti
   en scans fils, qui repassent ici un par un ; un découpage douteux part en
   confirmation humaine. Un scan d'un seul BL continue directement ;
1. rasterisation du PDF ;
2. `extraction.extraire_infos_bl` sur **toutes les pages du bordereau
   ensemble**, annexes exclues (une lettre de voiture porte son propre
   numéro) ;
3. `decision.decider` tranche : création automatique, ou renvoi en validation
   humaine avec le motif ;
4. si automatique : BL créé **en une transaction** (métadonnées + pages).

Toute la logique est dans `bl_core.pipeline` : la même analyse peut être
lancée à la demande depuis l'application (Pipeline ▸ Scans reçus). Ce notebook
ne fait que préparer la connexion et lire les paramètres.

Priorité des réglages : application (Gestion ▸ Paramètres), puis paramètre du
job, puis `jobs/parametres_locaux.json`, puis le défaut ci-dessous.

Planification conseillée : **toutes les 10 minutes**, décalée de 5 minutes par
rapport à l'ingestion.
"""

from __future__ import annotations

import logging
import os
import re

from common import (
    configure_logging,
    entier_parametre,
    identite_connexion,
    job_dbutils,
    json_metrics,
    lire_parametres,
    resoudre_endpoint,
    verifier_bl_core,
)
from databricks.sdk import WorkspaceClient

logger = logging.getLogger("bl.jobs.traitement")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

PARAMETRES = [
    ("pg_host", ""),
    ("pg_database", "databricks_postgres"),
    ("pg_schema", "bl_scan"),
    ("lakebase_endpoint", ""),
    ("pg_user", ""),
    ("llm_endpoint", "databricks-claude-opus-4-8"),
    ("auto_sans_desadv", "false"),
    ("max_scans", "40"),
    ("dpi", "150"),
    # --- Scans contenant plusieurs bordereaux ---
    ("multi_bl", "true"),          # false = un scan est toujours UN bordereau
    ("multi_bl_auto", "true"),     # false = tout lot est confirmé par un humain
    ("max_pages_bl", "25"),        # au-delà : groupe jugé anormalement long
    ("max_pages_lot", "60"),       # plafond de pages d'un scan
]


def parametres(dbutils) -> dict:
    valeurs = lire_parametres(dbutils, PARAMETRES)
    if not IDENTIFIER.fullmatch(valeurs["pg_schema"]):
        raise ValueError(f"pg_schema invalide ({valeurs['pg_schema']!r}).")
    if not valeurs["pg_host"]:
        raise ValueError(
            "Le paramètre pg_host est obligatoire : renseignez-le dans les "
            "Parameters du job, ou dans jobs/parametres_locaux.json.")
    for booleen in ("auto_sans_desadv", "multi_bl", "multi_bl_auto"):
        if valeurs[booleen].strip().lower() not in ("true", "false"):
            raise ValueError(f"{booleen} doit valoir true ou false.")
    pages_bl = entier_parametre(valeurs["max_pages_bl"], "max_pages_bl", 1, 100)
    pages_lot = entier_parametre(valeurs["max_pages_lot"], "max_pages_lot", 1, 200)
    if pages_lot < pages_bl:
        raise ValueError("max_pages_lot ne peut pas être inférieur à max_pages_bl.")
    entier_parametre(valeurs["max_scans"], "max_scans", 1, 500)
    entier_parametre(valeurs["dpi"], "dpi", 72, 400)
    return valeurs


def preparer_environnement(args: dict, workspace: WorkspaceClient) -> None:
    endpoint = resoudre_endpoint(workspace, args["pg_host"], args["lakebase_endpoint"])
    os.environ.update({
        "LAKEBASE_ENDPOINT": endpoint,
        "PGHOST": args["pg_host"],
        "PGPORT": "5432",
        "PGDATABASE": args["pg_database"],
        "PGUSER": args["pg_user"] or identite_connexion(workspace),
        "PGSSLMODE": "require",
        "PGAPPNAME": "bldemat-traitement",
        "BL_PG_SCHEMA": args["pg_schema"],
        "BL_ENVIRONMENT": "prod",
        "BL_RBAC_MODE": "strict",
        "BL_LLM_ENDPOINT": args["llm_endpoint"].strip(),
        "BL_SCAN_AUTO_SANS_DESADV": args["auto_sans_desadv"].strip().lower(),
        "BL_SCAN_MULTI_BL": args["multi_bl"].strip().lower(),
        "BL_SCAN_MULTI_BL_AUTO": args["multi_bl_auto"].strip().lower(),
        "BL_SCAN_MAX_PAGES": args["max_pages_bl"].strip(),
        "BL_SCAN_MAX_PAGES_LOT": args["max_pages_lot"].strip(),
        "BL_SCAN_MAX_SCANS": args["max_scans"].strip(),
        "BL_SCAN_DPI": args["dpi"].strip(),
    })


def main() -> None:
    configure_logging()
    dbutils = job_dbutils()
    args = parametres(dbutils)
    workspace = WorkspaceClient()
    preparer_environnement(args, workspace)

    # `ui` n'est volontairement PAS importé : il dépend de Streamlit, absent
    # de l'environnement d'une tâche Lakeflow.
    from bl_core import parametres as reglages
    from bl_core import pipeline

    verifier_bl_core("decision", "extraction", "repository", "scan_pdf",
                     "segmentation", "parametres", "pipeline")
    # Les réglages faits dans l'application priment sur ceux du job.
    reglages.appliquer()

    metriques = pipeline.analyser_la_file()
    if not metriques["scans"]:
        logger.info("Aucun scan en attente.")
        return

    logger.info("Traitement terminé : %s", json_metrics(**metriques))
    # La tâche échoue si TOUS les scans ont échoué : signe d'un problème
    # systémique (endpoint, droits) et non d'un scan mal formé isolé.
    if metriques["erreurs"] and metriques["erreurs"] == metriques["scans"]:
        raise RuntimeError(
            f"Les {metriques['erreurs']} scans de cette exécution ont échoué — "
            "vérifiez l'endpoint de modèle et les droits Lakebase.")


if __name__ == "__main__":
    main()
