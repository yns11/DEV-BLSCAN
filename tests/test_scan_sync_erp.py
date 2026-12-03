"""« Actualiser les avis d'expédition » : l'application déclenche le job de
synchronisation ERP et suit son exécution.

La synchronisation lit l'ERP avec Spark ; elle ne peut pas tourner dans
l'application. Le client Jobs de Databricks est remplacé par une doublure."""
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared"))


class Jobs:
    def __init__(self, existants=(), etats=()):
        self.existants = list(existants)
        self.etats = list(etats)
        self.lances = []

    def list(self, name=None):
        return [types.SimpleNamespace(job_id=i, settings=types.SimpleNamespace(name=n))
                for i, n in self.existants if n == name]

    def run_now(self, job_id):
        self.lances.append(job_id)
        return types.SimpleNamespace(run_id=9001)

    def get_run(self, run_id):
        cycle, resultat = self.etats.pop(0)
        return types.SimpleNamespace(
            run_page_url="https://exemple.invalid/run/9001",
            state=types.SimpleNamespace(
                life_cycle_state=types.SimpleNamespace(value=cycle),
                result_state=types.SimpleNamespace(value=resultat) if resultat else None,
                state_message="détail" if resultat == "FAILED" else ""))


@pytest.fixture()
def pipeline(monkeypatch):
    monkeypatch.setenv("BL_ENVIRONMENT", "local")
    monkeypatch.setenv("BL_SYNC_JOB", "sync_referentiels_erp")
    from bl_core import pipeline as module
    from bl_core.config import get_settings
    get_settings.cache_clear()
    yield module
    get_settings.cache_clear()


def test_le_job_est_retrouve_par_son_nom_puis_lance(pipeline):
    jobs = Jobs(existants=[(41, "autre_job"), (42, "sync_referentiels_erp")])
    assert pipeline.lancer_sync_erp(jobs) == 9001
    assert jobs.lances == [42]


def test_un_identifiant_numerique_est_utilise_tel_quel(pipeline, monkeypatch):
    from bl_core.config import get_settings
    monkeypatch.setenv("BL_SYNC_JOB", "777")
    get_settings.cache_clear()
    jobs = Jobs()
    pipeline.lancer_sync_erp(jobs)
    assert jobs.lances == [777]


def test_job_introuvable_le_message_dit_quel_droit_accorder(pipeline):
    with pytest.raises(RuntimeError, match="Can manage run"):
        pipeline.lancer_sync_erp(Jobs(existants=[(41, "autre_job")]))


def test_deux_jobs_du_meme_nom_il_faut_trancher(pipeline):
    jobs = Jobs(existants=[(1, "sync_referentiels_erp"), (2, "sync_referentiels_erp")])
    with pytest.raises(RuntimeError, match="identifiant numérique"):
        pipeline.lancer_sync_erp(jobs)
    assert jobs.lances == []


def test_un_refus_de_databricks_est_explique(pipeline):
    class Refus(Jobs):
        def run_now(self, job_id):
            raise PermissionError("403 PERMISSION_DENIED")
    with pytest.raises(RuntimeError, match="n'a pas pu être lancé"):
        pipeline.lancer_sync_erp(Refus(existants=[(42, "sync_referentiels_erp")]))


def test_suivi_de_l_execution(pipeline):
    jobs = Jobs(etats=[("PENDING", None), ("RUNNING", None),
                       ("TERMINATED", "SUCCESS"), ("TERMINATED", "FAILED"),
                       ("SKIPPED", None)])
    attente = pipeline.etat_sync_erp(9001, jobs)
    assert attente["termine"] is False and "attente" in attente["etat"]
    assert pipeline.etat_sync_erp(9001, jobs)["etat"] == "en cours"
    fini = pipeline.etat_sync_erp(9001, jobs)
    assert fini["termine"] and fini["succes"] and fini["url"].endswith("/9001")
    echec = pipeline.etat_sync_erp(9001, jobs)
    assert echec["termine"] and not echec["succes"] and echec["message"] == "détail"
    ignore = pipeline.etat_sync_erp(9001, jobs)
    assert ignore["termine"] and not ignore["succes"] and "déjà en cours" in ignore["etat"]


def test_les_avis_de_vente_sont_synchronises_par_defaut():
    """Les avis d'expédition VENTE sont activés : le job les lit sauf
    indication contraire."""
    source = (ROOT / "jobs" / "sync_referentiels_erp.py").read_text()
    assert '("sales_desadv_enabled", "true")' in source


def _common():
    """jobs/common.py, avec le SDK Databricks bouchonné."""
    for nom, attrs in (("databricks", {}), ("databricks.sdk", {"WorkspaceClient": object})):
        if nom not in sys.modules:
            module = types.ModuleType(nom)
            for cle, valeur in attrs.items():
                setattr(module, cle, valeur)
            sys.modules[nom] = module
    sys.path.insert(0, str(ROOT / "jobs"))
    import common
    return common


def test_le_job_ne_suppose_plus_de_colonne_de_commande_de_vente():
    """Incident réel : le job supposait une colonne `salesordernum` dans
    `siledi_item_line` — « CANNOT_RESOLVE_DATAFRAME_COLUMN ». La ligne EDI ne
    porte pas la commande de vente : on passe par `sales_line`, et le numéro
    de BL des avis de vente est `documentid`."""
    source = (ROOT / "jobs" / "sync_referentiels_erp.py").read_text()
    assert "salesordernum" not in source
    assert "sales_order_column" not in source
    assert '"DespatchAdvice-Sales", "documentid"' in source
    assert '"DespatchAdvice-Purchase", "documentreference1"' in source
    assert "sales_line" in source and "inventtransid" in source
    # Les tables d'historique acquièrent la colonne `commande` sans intervention.
    assert '.option("mergeSchema", "true")' in source


def test_la_synchro_rattrape_les_scans_a_valider():
    """Fin de synchronisation : les scans dont l'avis vient d'arriver donnent
    leur BL. Un échec du rattrapage ne fait pas échouer la synchronisation."""
    source = (ROOT / "jobs" / "sync_referentiels_erp.py").read_text()
    assert "pipeline.rattraper_validations()" in source
    assert source.index("rattraper(args, workspace)") > source.index("SUCCEEDED")
    corps = source[source.index("def rattraper(args, workspace)"):]
    assert "except Exception:" in corps and "raise" not in corps.split('if __name__')[0]


# ---------------------------------------------------------------------------
# Lecture de l'ERP sur un vrai moteur Spark, avec un faux ERP
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def spark(tmp_path_factory):
    pytest.importorskip("pyspark")
    from pyspark.sql import SparkSession
    entrepot = tmp_path_factory.mktemp("entrepot")
    session = (SparkSession.builder.master("local[1]").appName("test-sync")
               .config("spark.ui.enabled", "false")
               .config("spark.sql.shuffle.partitions", "1")
               .config("spark.sql.warehouse.dir", str(entrepot))
               .config("spark.driver.extraJavaOptions",
                       f"-Dderby.system.home={entrepot}")
               .getOrCreate())
    yield session
    session.stop()


def _job():
    _common()
    import sync_referentiels_erp
    return sync_referentiels_erp


def _table(spark, nom, schema, lignes):
    spark.createDataFrame(lignes, schema).write.mode("overwrite").saveAsTable(nom)


@pytest.fixture(scope="module")
def faux_erp(spark):
    """Un ERP minimal, aux normes de nommage eMotors."""
    spark.sql("CREATE DATABASE IF NOT EXISTS erp")
    _table(spark, "erp.purch_table",
           "purchid string, npeorderref string, orderaccount string, purchname string", [
               ("CO-000001", None, "S-001", "ACME"),
               ("CO-000002", None, "S-001", "ACME SARL"),       # même fournisseur, autre libellé
               ("035228", "PO-1026035228", "S-002", "BETA"),     # ponctuelle, article de production
               ("035229", "PO-1026035229", "S-003", "GAMMA"),    # ponctuelle, hors production
               ("R01362", "30190540", "S-002", "BETA"),          # retour fournisseur
               ("035230", "PO-1026035230", None, "SANS COMPTE")])
    _table(spark, "erp.purch_line", "purchid string, itemid string", [
        ("035228", "P-00001046"), ("035228", "X-1"),
        ("035229", "X-2"), ("R01362", "P-00362443"), ("CO-000001", "P-00001046")])
    _table(spark, "erp.sales_table",
           "salesid string, custaccount string, salesname string", [
               ("NPEM-000062", "C-001", "CLIENT UN"),
               ("PCO-000002", "C-002", "CLIENT DEUX")])
    _table(spark, "erp.sales_line", "inventtransid string, salesid string", [
        ("NPE-000000001", "NPEM-000062"), ("NPE-000000002", "PCO-000002"),
        (None, "NPEM-000062")])
    _table(spark, "erp.siledimessage",
           "recid long, issuedatetime timestamp, integrationdate timestamp, "
           "documentreference1 string, documentid string, messagestate long, "
           "messagetype string", [
               (1, _ts("2026-11-02"), _ts("2026-11-03"), "BL-A-1", "DOC-1", 2,
                "DespatchAdvice-Purchase"),
               (5, _ts("2026-10-01"), _ts("2026-10-02"), "BL-A-1", "DOC-0", 3,
                "DespatchAdvice-Purchase"),                        # ancien message du même BL
               (2, _ts("2026-11-04"), _ts("2026-11-05"), "BL-A-2", "DOC-2", 2,
                "DespatchAdvice-Purchase"),                        # commande ponctuelle
               (3, _ts("2026-11-06"), _ts("2026-11-07"), None, "BL-V-1", 2,
                "DespatchAdvice-Sales"),
               (4, _ts("2026-11-08"), _ts("2026-11-09"), None, "BL-V-2", 2,
                "DespatchAdvice-Sales"),                           # ligne sans commande connue
               (6, _ts("2026-11-08"), _ts("2026-11-09"), None, "  ", 2,
                "DespatchAdvice-Sales")])
    _table(spark, "erp.siledi_item_line",
           "documentref long, purchordernum string, inventtransid string, "
           "custordernum string, orderid string", [
               (1, "CO-000001", None, None, None), (1, "CO-000001", None, None, None),
               (1, "CO-000002", None, None, None),
               (5, "CO-000002", None, None, None),
               (2, "PO-1026035228", None, None, None),
               (3, None, "NPE-000000001", "87328106", None),
               (3, None, "NPE-000000001", "87328106", None),
               (4, None, "NPE-INCONNU", "87328107", None),
               (6, None, "NPE-000000002", None, None)])
    return "erp"


def _ts(jour):
    import datetime
    return datetime.datetime.fromisoformat(jour + "T08:00:00")


def _lignes(dataframe, *colonnes):
    return sorted(tuple(ligne[c] for c in colonnes) for ligne in dataframe.collect())


def test_spark_fournisseurs_et_clients(spark, faux_erp):
    sources = _job().lire_erp(spark, faux_erp)
    # Commandes ouvertes, plus les ponctuelles portant un article P-00… ;
    # un seul libellé par fournisseur, celui de sa commande ouverte la plus
    # récente. S-003 (ponctuelle hors production) n'entre pas au référentiel.
    assert _lignes(sources["suppliers"], "source_key", "name") == [
        ("S-001", "S-001 : ACME SARL"), ("S-002", "S-002 : BETA")]
    assert _lignes(sources["clients"], "source_key", "name") == [
        ("C-001", "C-001 : CLIENT UN"), ("C-002", "C-002 : CLIENT DEUX")]


def test_spark_avis_d_achat_des_seules_commandes_ouvertes(spark, faux_erp):
    avis = _job().lire_erp(spark, faux_erp)["desadv_purchase"]
    # BL-A-2 se rapporte à une commande ponctuelle : pas d'avis d'achat.
    # BL-A-1 : dernier message, libellé canonique du fournisseur (et non celui
    # de la commande), une seule commande retenue, toujours la même.
    assert _lignes(avis, "numero_bl", "tiers_source_key", "nom_fournisseur",
                   "commande", "statut_edi") == [
        ("BL-A-1", "S-001", "S-001 : ACME SARL", "CO-000001", "OK")]
    assert str(avis.collect()[0]["integrationdate"]) == "2026-11-03"


def test_spark_avis_de_vente_par_documentid_et_sales_line(spark, faux_erp):
    avis = _job().lire_erp(spark, faux_erp)["desadv_sales"]
    # documentreference1 est vide pour les ventes : le numéro vient de
    # documentid, et le client de inventtransid -> sales_line -> sales_table.
    assert _lignes(avis, "numero_bl", "tiers_source_key", "nom_fournisseur",
                   "commande") == [
        ("BL-V-1", "C-001", "C-001 : CLIENT UN", "NPEM-000062")]
    assert _job().lire_erp(spark, faux_erp, avec_ventes=False)["desadv_sales"] is None


def test_spark_commandes_achat_et_vente(spark, faux_erp):
    commandes = _job().lire_erp(spark, faux_erp)["commandes"]
    assert _lignes(commandes.fillna(""), "sens", "commande", "commande_longue",
                   "tiers_source_key") == [
        ("ACHAT", "035228", "PO-1026035228", "S-002"),
        ("ACHAT", "CO-000001", "", "S-001"),
        ("ACHAT", "CO-000002", "", "S-001"),
        ("ACHAT", "R01362", "30190540", "S-002"),
        ("VENTE", "NPEM-000062", "", "C-001"),
        ("VENTE", "PCO-000002", "", "C-002")]


def test_spark_un_erp_incomplet_ne_fait_pas_echouer_le_job(spark, faux_erp):
    """Sans `sales_line` ni `purch_line`, le job synchronise ce qu'il peut."""
    spark.sql("CREATE DATABASE IF NOT EXISTS erp_partiel")
    for table in ("purch_table", "sales_table", "siledimessage", "siledi_item_line"):
        spark.table(f"erp.{table}").write.mode("overwrite").saveAsTable(
            f"erp_partiel.{table}")
    sources = _job().lire_erp(spark, "erp_partiel")
    assert sources["desadv_sales"] is None
    assert _lignes(sources["suppliers"], "source_key") == [("S-001",)]
    assert _lignes(sources["desadv_purchase"], "numero_bl") == [("BL-A-1",)]
