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


def test_la_colonne_de_commande_de_vente_est_cherchee_pas_supposee():
    """Incident réel : le job supposait `salesordernum`, absente de la table
    de l'ERP — « CANNOT_RESOLVE_DATAFRAME_COLUMN ». La colonne est désormais
    cherchée, et son absence ne fait plus échouer la synchronisation."""
    trouver = _common().colonne_commande_vente
    base = ["recid", "documentref", "purchordernum", "itemid", "qty"]
    assert trouver(base + ["salesordernum"]) == "salesordernum"
    assert trouver(base + ["SalesId"]) == "SalesId"              # casse de la table
    assert trouver(base + ["custsalesordernumber"]) == "custsalesordernumber"
    # Rien d'évident, ou deux candidates : on ne devine pas.
    assert trouver(base) == ""
    assert trouver(base + ["salesqty_num", "salesprice_id"]) == ""
    # Le paramètre du job tranche, s'il désigne une colonne qui existe.
    assert trouver(base + ["ordernum"], "OrderNum") == "ordernum"
    assert trouver(base + ["salesordernum"], "colonne_absente") == ""


def test_le_job_n_echoue_plus_si_la_colonne_manque():
    source = (ROOT / "jobs" / "sync_referentiels_erp.py").read_text()
    assert "lines.salesordernum" not in source
    assert "lines[colonne_vente]" in source
    assert '("sales_order_column", "")' in source

