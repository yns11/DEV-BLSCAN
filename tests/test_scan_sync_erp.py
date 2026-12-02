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


# Colonnes réelles de `siledi_item_line` chez eMotors qui touchent à une commande.
COLONNES_REELLES = ["recid", "documentref", "itemid", "purchordernum", "orderid",
                    "custordernum", "salesqty", "salesqty_uom", "salesprice",
                    "netsalesprice", "packingslipid", "inventtransid"]


def test_la_colonne_de_commande_de_vente_est_cherchee_pas_supposee():
    """Incident réel : le job supposait `salesordernum`, absente de la table
    de l'ERP — « CANNOT_RESOLVE_DATAFRAME_COLUMN ». Les colonnes à essayer
    sont désormais prises parmi celles qui existent."""
    candidates = _common().colonnes_commande_vente
    # La table réelle : pas de `salesordernum`, mais deux candidates — et
    # aucune des colonnes de quantité ou de prix « sales… ».
    assert candidates(COLONNES_REELLES) == ["orderid", "custordernum"]
    # Un nom explicite, s'il existe, passe devant ; la casse de la table est gardée.
    assert candidates(COLONNES_REELLES + ["SalesId"])[0] == "SalesId"
    assert candidates(["recid", "custsalesordernumber"]) == ["custsalesordernumber"]
    assert candidates(["recid", "documentref", "purchordernum"]) == []
    # Le paramètre du job tranche, s'il désigne une colonne qui existe.
    assert candidates(COLONNES_REELLES, "CustOrderNum") == ["custordernum"]
    assert candidates(COLONNES_REELLES, "colonne_absente") == []


def test_la_colonne_retenue_est_celle_qui_retrouve_des_commandes():
    meilleure = _common().meilleure_colonne
    assert meilleure({"orderid": 0, "custordernum": 42}) == "custordernum"
    assert meilleure({"orderid": 7, "custordernum": 7}) == "orderid"   # ordre de préférence
    assert meilleure({"orderid": 0, "custordernum": 0}) == ""          # on ne devine pas
    assert meilleure({}) == ""


def test_le_job_n_echoue_plus_si_la_colonne_manque():
    source = (ROOT / "jobs" / "sync_referentiels_erp.py").read_text()
    assert "lines.salesordernum" not in source
    assert "lines[colonne_vente]" in source
    assert '("sales_order_column", "")' in source
    assert "choisir_commande_vente(" in source


@pytest.fixture(scope="module")
def spark():
    pyspark = pytest.importorskip("pyspark")
    from pyspark.sql import SparkSession
    session = (SparkSession.builder.master("local[1]").appName("test-sync")
               .config("spark.ui.enabled", "false")
               .config("spark.sql.shuffle.partitions", "1").getOrCreate())
    yield session
    session.stop()


def _lignes_et_commandes(spark, lignes):
    colonnes = "documentref long, orderid string, custordernum string, purchordernum string"
    return (spark.createDataFrame(lignes, colonnes),
            spark.createDataFrame([("CV0001", "C1", "C1 : Client un"),
                                   ("CV0002", "C2", "C2 : Client deux")],
                                  "salesid string, source_key string, name string"))


def test_spark_choisit_la_colonne_d_apres_les_donnees(spark):
    """Sur un vrai moteur Spark : la colonne retenue est celle dont les valeurs
    sont des numéros de commande de vente, quel que soit son nom."""
    common = _common()
    candidates = ["orderid", "custordernum"]
    # Cas 1 : le numéro de commande de vente est dans `orderid`.
    lignes, commandes = _lignes_et_commandes(spark, [
        (1, "CV0001", "REF-CLIENT-9", None), (1, "CV0001", "REF-CLIENT-9", None),
        (2, "CV0002", None, None)])
    assert common.choisir_commande_vente(lignes, commandes, candidates) == (
        "orderid", {"orderid": 3, "custordernum": 0})
    # Cas 2 : il est dans `custordernum`, `orderid` porte autre chose.
    lignes, commandes = _lignes_et_commandes(spark, [
        (1, "000123", "CV0001", None), (2, None, "CV0002", None)])
    assert common.choisir_commande_vente(lignes, commandes, candidates) == (
        "custordernum", {"orderid": 0, "custordernum": 2})
    # Cas 3 : rien ne se rattache — pas de colonne, et de quoi diagnostiquer.
    lignes, commandes = _lignes_et_commandes(spark, [(1, "000123", "REF-9", None)])
    assert common.choisir_commande_vente(lignes, commandes, candidates) == (
        "", {"orderid": 0, "custordernum": 0})
    assert common.echantillon(lignes, "orderid") == ["000123"]
    assert sorted(common.echantillon(commandes, "salesid")) == ["CV0001", "CV0002"]
    assert common.choisir_commande_vente(lignes, commandes, []) == ("", {})


def test_spark_la_jointure_du_job_rattache_l_avis_au_client(spark):
    """La jointure du job, telle qu'écrite, avec la colonne choisie."""
    common = _common()
    lines, sales_orders = _lignes_et_commandes(spark, [
        (10, "CV0001", "X", None), (10, "CV0001", "X", None), (11, "CV0002", "Y", None),
        (12, "INCONNUE", "Z", None), (99, None, None, "CO0001")])
    edi_sales = spark.createDataFrame(
        [(10, "BL-V-1"), (11, "BL-V-2"), (12, "BL-V-3")], "recid long, numero_bl string")
    lignes_vente = lines.join(edi_sales, lines.documentref == edi_sales.recid, "left_semi")
    assert lignes_vente.count() == 4                     # la ligne d'achat est écartée
    colonne_vente, _ = common.choisir_commande_vente(
        lignes_vente, sales_orders, ["orderid", "custordernum"])
    resultat = (
        lines.join(edi_sales, lines.documentref == edi_sales.recid)
        .join(sales_orders, lines[colonne_vente] == sales_orders.salesid)
        .select(edi_sales.numero_bl, sales_orders.source_key.alias("tiers_source_key"))
        .dropDuplicates(["numero_bl"])
    )
    assert sorted(tuple(r) for r in resultat.collect()) == [("BL-V-1", "C1"), ("BL-V-2", "C2")]
