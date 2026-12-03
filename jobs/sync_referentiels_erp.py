# Databricks notebook source
# MAGIC %pip install --quiet psycopg[binary]==3.2.3 psycopg-pool==3.2.3 pymupdf==1.24.14 fpdf2==2.8.7 pillow pandas

# COMMAND ----------

"""Synchronisation historisée ERP -> Lakebase, sans collecte globale driver."""

from __future__ import annotations

import hashlib
import logging
import re
import types
import uuid
from datetime import datetime, timezone
from itertools import islice

from common import (
    configure_logging,
    job_dbutils,
    json_metrics,
    identite_connexion,
    lakebase_connection,
    lire_parametres,
    preparer_bl_core,
    resoudre_endpoint,
)
from databricks.sdk import WorkspaceClient
from pyspark.sql import SparkSession, Window
from pyspark.sql import functions as F

logger = logging.getLogger("bl.jobs.sync")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def batches(iterator, size: int = 1000):
    iterator = iter(iterator)
    while batch := list(islice(iterator, size)):
        yield batch


def row_hash(*values) -> str:
    raw = "|".join("" if value is None else str(value) for value in values)
    return hashlib.sha256(raw.encode()).hexdigest()


# Job parameters (Key/Value dans l'onglet Parameters de la tâche). Les clés
# correspondent exactement aux entrées de l'interface ; la valeur par défaut
# s'applique si le paramètre n'est pas renseigné.
PARAMETRES = [
    ("catalogue_erp", "emotors_data_platform"),
    ("schema_erp", "bronze_erp"),
    ("catalogue_staging", "emotors_data_champions"),
    ("schema_staging", "bl_scan_staging"),
    ("pg_host", ""),
    ("pg_database", "databricks_postgres"),
    ("pg_schema", "bl_scan"),
    ("lakebase_endpoint", ""),
    ("pg_user", ""),
    ("sales_desadv_enabled", "true"),
]


def parametres():
    """Lit les job parameters via dbutils.widgets (plus d'argparse)."""
    valeurs = lire_parametres(job_dbutils(), PARAMETRES)
    for nom in ("catalogue_erp", "schema_erp", "catalogue_staging",
                "schema_staging", "pg_schema"):
        if not IDENTIFIER.fullmatch(valeurs[nom]):
            raise ValueError(f"Le paramètre {nom} contient un identifiant invalide "
                             f"({valeurs[nom]!r}).")
    if not valeurs["pg_host"]:
        raise ValueError("Le paramètre pg_host est obligatoire.")
    # pg_user est facultatif : par défaut, l'identité qui exécute le job
    # (celle pour laquelle le jeton OAuth est frappé). Ne le renseigner que
    # pour forcer un autre rôle Postgres.
    # lakebase_endpoint est facultatif : retrouvé depuis pg_host si absent.
    if valeurs["sales_desadv_enabled"] not in ("true", "false"):
        raise ValueError("Le paramètre sales_desadv_enabled doit valoir true ou false.")
    # Noms d'attributs conservés pour le reste du script.
    return types.SimpleNamespace(
        catalog_erp=valeurs["catalogue_erp"],
        schema_erp=valeurs["schema_erp"],
        catalog_staging=valeurs["catalogue_staging"],
        schema_staging=valeurs["schema_staging"],
        pg_host=valeurs["pg_host"],
        pg_database=valeurs["pg_database"],
        pg_schema=valeurs["pg_schema"],
        lakebase_endpoint=valeurs["lakebase_endpoint"],
        pg_user=valeurs["pg_user"],
        sales_desadv_enabled=valeurs["sales_desadv_enabled"],
    )


def dates_debut_rapprochement(connection, schema: str) -> tuple:
    """Dates de début de rapprochement réglées dans l'application
    (Gestion ▸ Paramètres) : `(achat, vente)`, None si non réglée.

    Lues dans leur propre transaction : si la table `parametres` n'existe pas
    encore (migration V003 non jouée), la synchronisation continue sans
    filtre au lieu d'échouer."""
    import datetime

    try:
        with connection.transaction(), connection.cursor() as cursor:
            cursor.execute(
                f"SELECT cle, valeur FROM {schema}.parametres WHERE cle IN "
                "('rapprochement.debut_achat', 'rapprochement.debut_vente')")
            valeurs = {ligne[0]: ligne[1] for ligne in cursor.fetchall()}
    except Exception as exc:
        logger.warning("Dates de début de rapprochement indisponibles "
                       "(migration V003 exécutée ?) : %s", exc)
        return None, None

    def _date(cle):
        try:
            return datetime.date.fromisoformat((valeurs.get(cle) or "")[:10])
        except ValueError:
            return None
    return _date("rapprochement.debut_achat"), _date("rapprochement.debut_vente")


def _colonnes(spark, table: str) -> set:
    """Colonnes d'une table (en minuscules) ; ensemble vide si elle n'existe
    pas ou n'est pas lisible."""
    try:
        return {c.lower() for c in spark.table(table).columns}
    except Exception as exc:
        logger.warning("Table %s illisible : %s", table, str(exc).splitlines()[0][:200])
        return set()


def _un_par(dataframe, cle: str, *ordre):
    """Une seule ligne par valeur de `cle`, choisie de façon déterministe."""
    fenetre = Window.partitionBy(cle).orderBy(*ordre)
    return (dataframe.withColumn("_rn", F.row_number().over(fenetre))
            .where(F.col("_rn") == 1).drop("_rn"))


def _messages_edi(spark, erp: str, type_message: str, colonne_numero: str):
    """Dernier message EDI de chaque numéro de BL, pour un type de message."""
    return spark.sql(
        f"""
        SELECT recid, issuedatetime, CAST(integrationdate AS DATE) AS integrationdate,
               {colonne_numero} AS numero_bl,
               CASE CAST(messagestate AS INT)
                 WHEN 2 THEN 'OK' WHEN 3 THEN 'EDI NOK' ELSE NULL
               END AS statut_edi
        FROM (
          SELECT *, ROW_NUMBER() OVER (
            PARTITION BY {colonne_numero}
            ORDER BY issuedatetime DESC, recid DESC
          ) AS rn
          FROM {erp}.siledimessage
          WHERE messagetype = '{type_message}'
            AND {colonne_numero} IS NOT NULL
            AND trim({colonne_numero}) <> ''
        ) x
        WHERE rn = 1
        """
    )


def lire_erp(spark, erp: str, avec_ventes: bool = True) -> dict:
    """Lit l'ERP et renvoie les jeux de données à synchroniser.

    Clés : `suppliers`, `clients` (source_key, name), `desadv_purchase`,
    `desadv_sales` (ou None), `commandes` (sens, commande, commande_longue,
    tiers_source_key). Un avis d'expédition porte : numero_bl,
    tiers_source_key, nom_fournisseur, commande, issuedatetime,
    integrationdate, statut_edi.

    Règles de l'ERP (normes de nommage eMotors) :

    * **Fournisseurs** — ceux des commandes ouvertes (`purchid` en `CO-…`),
      plus ceux des commandes ponctuelles qui portent au moins une ligne
      d'article de production (`itemid` en `P-00…`).
    * **Avis d'expédition ACHAT** — ils n'existent que pour les commandes
      ouvertes : numéro de BL dans `documentreference1`, commande dans
      `siledi_item_line.purchordernum` (= `purch_table.purchid`).
    * **Avis d'expédition VENTE** — `documentreference1` est vide pour ces
      messages : le numéro de BL est `documentid`. La ligne EDI ne porte pas la
      commande de vente : on la retrouve par `inventtransid` →
      `sales_line.inventtransid` → `sales_table.salesid`.
    * **Commandes** — `purchid` / `salesid`, et pour les achats la forme
      longue imprimée sur les documents (`npeorderref`, « PO-… »).
    """
    lines = spark.table(f"{erp}.siledi_item_line")

    # --- Commandes d'achat et fournisseurs --------------------------------
    achats = _colonnes(spark, f"{erp}.purch_table")
    longue = "pt.npeorderref" if "npeorderref" in achats else "CAST(NULL AS STRING)"
    if {"purchid", "itemid"} <= _colonnes(spark, f"{erp}.purch_line"):
        ponctuelles = f"""
            OR EXISTS (SELECT 1 FROM {erp}.purch_line pl
                       WHERE pl.purchid = pt.purchid AND pl.itemid LIKE 'P-00%')"""
    else:
        ponctuelles = ""
        logger.warning("%s.purch_line indisponible : seuls les fournisseurs des "
                       "commandes ouvertes (CO-…) sont synchronisés.", erp)
    purchase_orders = spark.sql(
        f"""
        SELECT pt.purchid, {longue} AS npeorderref, pt.orderaccount AS source_key,
               concat(pt.orderaccount, ' : ', pt.purchname) AS name,
               pt.purchid LIKE 'CO%' AS ouverte
        FROM {erp}.purch_table pt
        WHERE pt.purchid IS NOT NULL
          AND pt.orderaccount IS NOT NULL AND pt.purchname IS NOT NULL
          AND (pt.purchid LIKE 'CO%'{ponctuelles})
        """
    )
    # Un seul libellé par fournisseur, toujours le même d'une exécution à
    # l'autre : celui de sa commande ouverte la plus récente, à défaut de sa
    # commande la plus récente. Les avis et les commandes s'y rattachent par
    # le compte, jamais par le libellé d'une commande particulière.
    suppliers = _un_par(purchase_orders, "source_key",
                        F.col("ouverte").desc(), F.col("purchid").desc()
                        ).select("source_key", "name")

    # --- Commandes de vente et clients -------------------------------------
    sales_orders = spark.sql(
        f"""
        SELECT salesid, custaccount AS source_key,
               concat(custaccount, ' : ', salesname) AS name
        FROM {erp}.sales_table
        WHERE salesid IS NOT NULL
          AND custaccount IS NOT NULL AND salesname IS NOT NULL
        """
    )
    clients = _un_par(sales_orders, "source_key", F.col("salesid").desc()
                      ).select("source_key", "name")

    # --- Avis d'expédition ACHAT : commandes ouvertes uniquement ----------
    edi = _messages_edi(spark, erp, "DespatchAdvice-Purchase", "documentreference1")
    ouvertes = purchase_orders.where(F.col("ouverte")).select(
        F.col("purchid").alias("commande"), F.col("source_key").alias("tiers_source_key"))
    noms_fournisseurs = suppliers.select(
        F.col("source_key").alias("_cle"), F.col("name").alias("nom_fournisseur"))
    desadv_purchase = _un_par(
        lines.select(F.col("documentref").alias("_doc"),
                     F.col("purchordernum").alias("_commande"))
        .join(edi, F.col("_doc") == edi.recid)
        .join(ouvertes, F.col("_commande") == ouvertes.commande)
        .join(noms_fournisseurs, F.col("tiers_source_key") == F.col("_cle")),
        "numero_bl", F.col("commande"),
    ).select("numero_bl", "tiers_source_key", "nom_fournisseur", "commande",
             "issuedatetime", "integrationdate", "statut_edi")

    # --- Avis d'expédition VENTE ------------------------------------------
    desadv_sales = None
    if avec_ventes:
        manquantes = []
        if "documentid" not in _colonnes(spark, f"{erp}.siledimessage"):
            manquantes.append("siledimessage.documentid")
        if "inventtransid" not in {c.lower() for c in lines.columns}:
            manquantes.append("siledi_item_line.inventtransid")
        if not {"inventtransid", "salesid"} <= _colonnes(spark, f"{erp}.sales_line"):
            manquantes.append("sales_line (inventtransid, salesid)")
        if manquantes:
            logger.warning("Avis d'expédition VENTE ignorés : introuvable dans %s — %s.",
                           erp, ", ".join(manquantes))
        else:
            edi_sales = _messages_edi(spark, erp, "DespatchAdvice-Sales", "documentid")
            lignes_vente = spark.table(f"{erp}.sales_line").select(
                F.col("inventtransid").alias("_lot"),
                F.col("salesid").alias("commande"),
            ).where(F.col("_lot").isNotNull()).dropDuplicates(["_lot"])
            commandes_vente = sales_orders.select(
                F.col("salesid").alias("_salesid"),
                F.col("source_key").alias("tiers_source_key"))
            noms_clients = clients.select(
                F.col("source_key").alias("_cle"), F.col("name").alias("nom_fournisseur"))
            desadv_sales = _un_par(
                lines.select(F.col("documentref").alias("_doc"),
                             F.col("inventtransid").alias("_transid"))
                .join(edi_sales, F.col("_doc") == edi_sales.recid)
                .join(lignes_vente, F.col("_transid") == F.col("_lot"))
                .join(commandes_vente, F.col("commande") == F.col("_salesid"))
                .join(noms_clients, F.col("tiers_source_key") == F.col("_cle")),
                "numero_bl", F.col("commande"),
            ).select("numero_bl", "tiers_source_key", "nom_fournisseur", "commande",
                     "issuedatetime", "integrationdate", "statut_edi")

    # --- Commandes ----------------------------------------------------------
    commandes = purchase_orders.select(
        F.lit("ACHAT").alias("sens"),
        F.col("purchid").alias("commande"),
        F.when(F.trim(F.col("npeorderref")) != "", F.trim(F.col("npeorderref")))
        .alias("commande_longue"),
        F.col("source_key").alias("tiers_source_key"),
    ).unionByName(sales_orders.select(
        F.lit("VENTE").alias("sens"),
        F.col("salesid").alias("commande"),
        F.lit(None).cast("string").alias("commande_longue"),
        F.col("source_key").alias("tiers_source_key"),
    )).dropDuplicates(["sens", "commande"])

    return {"suppliers": suppliers, "clients": clients,
            "desadv_purchase": desadv_purchase, "desadv_sales": desadv_sales,
            "commandes": commandes}


def table_presente(connection, schema: str, table: str, colonne: str) -> bool:
    """La colonne existe-t-elle dans Lakebase (migration jouée) ?"""
    with connection.transaction(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = %s "
            "AND table_name = %s AND column_name = %s", (schema, table, colonne))
        return cursor.fetchone() is not None


def main() -> None:
    configure_logging()
    args = parametres()
    spark = SparkSession.builder.getOrCreate()
    workspace = WorkspaceClient()
    run_id = str(uuid.uuid4())
    started_at = datetime.now(timezone.utc)
    erp = f"{args.catalog_erp}.{args.schema_erp}"
    staging = f"{args.catalog_staging}.{args.schema_staging}"

    sources = lire_erp(spark, erp, avec_ventes=args.sales_desadv_enabled == "true")
    suppliers, clients = sources["suppliers"], sources["clients"]
    desadv_purchase, desadv_sales = sources["desadv_purchase"], sources["desadv_sales"]
    commandes = sources["commandes"]

    spark.sql(f"CREATE SCHEMA IF NOT EXISTS {staging}")
    for name, dataframe in (
        ("fournisseurs_erp", suppliers),
        ("clients_erp", clients),
        ("desadv_achat_erp", desadv_purchase),
        ("desadv_vente_erp", desadv_sales),
        ("commandes_erp", commandes),
    ):
        if dataframe is None:
            continue
        # mergeSchema : les tables d'historique créées avant l'ajout de la
        # colonne `commande` l'acquièrent sans intervention.
        (
            dataframe.withColumn("_run_id", F.lit(run_id))
            .withColumn("_ingested_at", F.current_timestamp())
            .write.mode("append").option("mergeSchema", "true")
            .saveAsTable(f"{staging}.{name}")
        )

    metrics = {
        "suppliers": suppliers.count(),
        "clients": clients.count(),
        "desadv_purchase": desadv_purchase.count(),
        "desadv_sales": desadv_sales.count() if desadv_sales is not None else 0,
        "commandes": commandes.count(),
        "rattrapes": 0,
        "reconciled_changed": 0,
    }
    endpoint = resoudre_endpoint(workspace, args.pg_host, args.lakebase_endpoint)
    with lakebase_connection(
        workspace,
        endpoint=endpoint,
        host=args.pg_host,
        database=args.pg_database,
        user=args.pg_user or identite_connexion(workspace),
    ) as connection:
        debut_achat, debut_vente = dates_debut_rapprochement(connection, args.pg_schema)
        # Migration V005 (commandes) : tant qu'elle n'est pas jouée, le reste
        # de la synchronisation fonctionne comme avant.
        avec_commandes = (
            table_presente(connection, args.pg_schema, "commandes", "commande")
            and table_presente(connection, args.pg_schema, "base_desadv", "commande"))
        if not avec_commandes:
            logger.warning(
                "Commandes non synchronisées : exécutez sql/migrations/"
                "V005__commandes.sql dans l'éditeur SQL Lakebase.")
            metrics["commandes"] = 0
        try:
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO {args.pg_schema}.job_executions "
                    "(job_name, run_id, statut, started_at) "
                    "VALUES ('sync_referentiels_erp', %s, 'STARTED', %s) RETURNING id",
                    (run_id, started_at),
                )
                execution_id = cursor.fetchone()[0]
                if metrics["suppliers"] == 0 or metrics["clients"] == 0:
                    raise RuntimeError(
                        "Garde-fou activé : le snapshot ERP fournisseurs ou clients "
                        "est vide. Aucune désactivation Lakebase n'a été exécutée."
                    )

                tier_sql = (
                    f"INSERT INTO {args.pg_schema}.base_tiers "
                    "(name, type_tiers, source_donnee, source_key, actif, last_seen_at) "
                    "VALUES (%s, %s, 'ERP', %s, true, %s) "
                    "ON CONFLICT (type_tiers, source_key) WHERE source_key IS NOT NULL "
                    "DO UPDATE SET name = EXCLUDED.name, actif = true, "
                    "last_seen_at = EXCLUDED.last_seen_at, modifie_le = now(), "
                    "version = base_tiers.version + 1"
                )
                for dataframe, tier_type in (
                    (suppliers, "FOURNISSEUR"),
                    (clients, "CLIENT"),
                ):
                    rows = (
                        (row.name, tier_type, row.source_key, started_at)
                        for row in dataframe.toLocalIterator()
                    )
                    # Reprise d'une base V4 : rattache d'abord les tiers portant
                    # déjà le même nom, avant l'upsert sur la clé ERP stable.
                    attach_sql = (
                        f"UPDATE {args.pg_schema}.base_tiers "
                        "SET source_donnee = 'ERP', source_key = %s, actif = true, "
                        "last_seen_at = %s, modifie_le = now() "
                        "WHERE name = %s AND type_tiers = %s AND source_key IS NULL"
                    )
                    for batch in batches(rows):
                        attach_batch = [
                            (source_key, seen_at, name, current_type)
                            for name, current_type, source_key, seen_at in batch
                        ]
                        cursor.executemany(attach_sql, attach_batch)
                        cursor.executemany(tier_sql, batch)

                desadv_sql = (
                    f"INSERT INTO {args.pg_schema}.base_desadv "
                    "(numero_bl, nom_fournisseur, sens, issuedatetime, integrationdate, "
                    "statut_edi, source_donnee, source_key, actif, last_seen_at, payload_hash"
                    + (", commande) " if avec_commandes else ") ")
                    + "VALUES (%s, %s, %s, %s, %s, %s, 'ERP', %s, true, %s, %s"
                    + (", %s) " if avec_commandes else ") ")
                    + "ON CONFLICT (numero_bl, sens) DO UPDATE SET "
                    + ("commande = EXCLUDED.commande, " if avec_commandes else "")
                    + "nom_fournisseur = EXCLUDED.nom_fournisseur, "
                    "issuedatetime = EXCLUDED.issuedatetime, "
                    "integrationdate = EXCLUDED.integrationdate, "
                    "statut_edi = EXCLUDED.statut_edi, source_donnee = 'ERP', "
                    "source_key = EXCLUDED.source_key, actif = true, "
                    "last_seen_at = EXCLUDED.last_seen_at, "
                    "payload_hash = EXCLUDED.payload_hash, "
                    "version = base_desadv.version + 1"
                )
                desadv_sources = [(desadv_purchase, "ACHAT")]
                if desadv_sales is not None:
                    desadv_sources.append((desadv_sales, "VENTE"))
                for dataframe, sens in desadv_sources:
                    rows = (
                        (
                            row.numero_bl,
                            row.nom_fournisseur,
                            sens,
                            row.issuedatetime,
                            row.integrationdate,
                            row.statut_edi,
                            row.numero_bl,
                            started_at,
                            row_hash(
                                sens,
                                row.numero_bl,
                                row.nom_fournisseur,
                                row.issuedatetime,
                                row.integrationdate,
                                row.statut_edi,
                                row.commande,
                            ),
                        ) + ((row.commande,) if avec_commandes else ())
                        for row in dataframe.toLocalIterator()
                    )
                    for batch in batches(rows):
                        cursor.executemany(desadv_sql, batch)

                # --- Commandes d'achat et de vente -----------------------------
                if avec_commandes:
                    commande_sql = (
                        f"INSERT INTO {args.pg_schema}.commandes "
                        "(sens, commande, commande_longue, tiers_source_key, actif, "
                        "last_seen_at) VALUES (%s, %s, %s, %s, true, %s) "
                        "ON CONFLICT (sens, commande) DO UPDATE SET "
                        "commande_longue = EXCLUDED.commande_longue, "
                        "tiers_source_key = EXCLUDED.tiers_source_key, actif = true, "
                        "last_seen_at = EXCLUDED.last_seen_at"
                    )
                    rows = (
                        (row.sens, row.commande, row.commande_longue,
                         row.tiers_source_key, started_at)
                        for row in commandes.toLocalIterator()
                    )
                    for batch in batches(rows):
                        cursor.executemany(commande_sql, batch)
                    if metrics["commandes"] > 0:
                        cursor.execute(
                            f"UPDATE {args.pg_schema}.commandes SET actif = false "
                            "WHERE actif = true AND last_seen_at < %s", (started_at,))

                cursor.execute(
                    f"UPDATE {args.pg_schema}.base_tiers SET actif = false, modifie_le = now() "
                    "WHERE source_donnee = 'ERP' AND last_seen_at < %s",
                    (started_at,),
                )
                if metrics["desadv_purchase"] > 0:
                    cursor.execute(
                        f"UPDATE {args.pg_schema}.base_desadv SET actif = false "
                        "WHERE source_donnee = 'ERP' AND sens = 'ACHAT' "
                        "AND last_seen_at < %s",
                        (started_at,),
                    )
                else:
                    logger.warning(
                        "Snapshot DESADV achat vide : les lignes actives sont conservées."
                    )
                if desadv_sales is not None:
                    if metrics["desadv_sales"] > 0:
                        cursor.execute(
                            f"UPDATE {args.pg_schema}.base_desadv SET actif = false "
                            "WHERE source_donnee = 'ERP' AND sens = 'VENTE' "
                            "AND last_seen_at < %s",
                            (started_at,),
                        )
                    else:
                        logger.warning(
                            "Snapshot DESADV vente vide : les lignes actives sont conservées."
                        )
                cursor.execute(
                    f"""
                    UPDATE {args.pg_schema}.suivi_bl b
                    SET desadv_rapproche = x.rapproche,
                        desadv_rapproche_le = CASE WHEN x.rapproche THEN now() ELSE NULL END,
                        version = b.version + 1
                    FROM (
                      SELECT b2.id_bl,
                        (
                          b2.document_statut = 'COMPLET'
                          AND b2.est_supprime = false
                          AND EXISTS (
                            SELECT 1 FROM {args.pg_schema}.base_desadv d
                            WHERE upper(d.numero_bl) = upper(b2.numero_bl)
                              AND d.sens = b2.sens AND d.actif = true
                              -- Début de rapprochement (Gestion ▸ Paramètres) :
                              -- les avis intégrés avant cette date sont ignorés.
                              AND (
                                (d.integrationdate IS NULL AND d.issuedatetime IS NULL)
                                OR COALESCE(d.integrationdate, d.issuedatetime::date)
                                   >= COALESCE(
                                        CASE d.sens WHEN 'ACHAT' THEN %(debut_achat)s::date
                                                    ELSE %(debut_vente)s::date END,
                                        '-infinity'::date)
                              )
                          )
                        ) AS rapproche
                      FROM {args.pg_schema}.suivi_bl b2
                    ) x
                    WHERE b.id_bl = x.id_bl
                      AND b.desadv_rapproche IS DISTINCT FROM x.rapproche
                    """,
                    {"debut_achat": debut_achat, "debut_vente": debut_vente},
                )
                metrics["reconciled_changed"] = cursor.rowcount
                cursor.execute(
                    f"UPDATE {args.pg_schema}.job_executions "
                    "SET statut = 'SUCCEEDED', finished_at = now(), metrics = %s::jsonb "
                    "WHERE id = %s",
                    (json_metrics(**metrics), execution_id),
                )
            logger.info("Synchronisation terminée : %s", json_metrics(**metrics))
        except Exception as exc:
            logger.exception("Synchronisation en échec")
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO {args.pg_schema}.job_executions "
                    "(job_name, run_id, statut, started_at, finished_at, erreur) "
                    "VALUES ('sync_referentiels_erp', %s, 'FAILED', %s, now(), %s)",
                    (run_id, started_at, str(exc)[:4000]),
                )
            raise

    rattraper(args, workspace)


def rattraper(args, workspace) -> None:
    """Crée les BL des scans « à valider » dont l'avis d'expédition vient
    d'arriver. C'est ici, juste après la synchronisation, que le rattrapage a
    le plus de chances d'aboutir ; le job de traitement le refait à chaque
    passage. Un échec ne remet pas en cause la synchronisation, déjà validée."""
    try:
        preparer_bl_core(workspace, pg_host=args.pg_host,
                         pg_database=args.pg_database, pg_schema=args.pg_schema,
                         lakebase_endpoint=args.lakebase_endpoint,
                         pg_user=args.pg_user, application="bldemat-sync")
        from bl_core import parametres as reglages
        from bl_core import pipeline

        reglages.appliquer()
        bilan = pipeline.rattraper_validations()
        logger.info("Rattrapage des scans à valider : %s", json_metrics(**bilan))
    except Exception:
        logger.exception("Rattrapage des scans à valider impossible "
                         "(la synchronisation, elle, est terminée)")


if __name__ == "__main__":
    main()
