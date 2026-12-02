"""Utilitaires communs aux tâches Lakeflow BLDEMAT."""

from __future__ import annotations

import json
import logging
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from databricks.sdk import WorkspaceClient

logger = logging.getLogger("bl.jobs.common")


def _rendre_bl_core_importable() -> None:
    """Permet aux jobs de tourner DIRECTEMENT depuis le dépôt.

    Les notebooks sont dans `jobs/`, le cœur métier dans `shared/bl_core/`.
    Quand ce dossier existe (dépôt cloné en dossier Git), il est placé EN TÊTE
    du chemin de recherche : un « pull » suffit à mettre à jour les jobs, et
    une ancienne copie `jobs/bl_core/` restée sur place ne peut plus prendre
    le dessus et mélanger deux versions.

    Hors dépôt (déploiement « dossier à plat » d'origine), `../shared` n'existe
    pas : la copie de `bl_core/` posée à côté des scripts est utilisée."""
    ici = Path(__file__).resolve().parent
    partage = ici.parent / "shared"
    if not (partage / "bl_core").is_dir():
        return
    chemin = str(partage)
    if chemin in sys.path:
        sys.path.remove(chemin)
    sys.path.insert(0, chemin)


_rendre_bl_core_importable()


def configure_logging() -> None:
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format='{"ts":"%(asctime)s","level":"%(levelname)s",'
        '"logger":"%(name)s","message":"%(message)s"}',
    )


def job_dbutils():
    """Retourne l'objet ``dbutils`` du job Databricks.

    Fonctionne dans une tâche notebook (``dbutils`` injecté dans le namespace
    interactif) comme dans une tâche script Python (via ``pyspark.dbutils``).
    Sert à lire les *job parameters* passés en Key/Value dans l'interface.
    """
    try:                                   # tâche notebook : dbutils déjà injecté
        import IPython

        shell = IPython.get_ipython()
        if shell is not None and "dbutils" in shell.user_ns:
            return shell.user_ns["dbutils"]
    except Exception:
        pass
    from pyspark.dbutils import DBUtils   # tâche script : reconstruit depuis Spark
    from pyspark.sql import SparkSession

    return DBUtils(SparkSession.builder.getOrCreate())


FICHIER_LOCAL = Path(__file__).resolve().parent / "parametres_locaux.json"


def parametres_locaux() -> dict:
    """Valeurs propres à CET espace de travail, lues dans
    `jobs/parametres_locaux.json`.

    Ce fichier n'est pas versionné (il figure dans `.gitignore`) : il n'est
    donc jamais écrasé ni mis en conflit par un « pull ». C'est l'endroit où
    poser, une fois, ce qui ne dépend que de l'environnement — hôte Lakebase,
    identifiants de la boîte de scan — au lieu de modifier le code des jobs.
    Absent ou illisible : dictionnaire vide."""
    try:
        contenu = json.loads(FICHIER_LOCAL.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("%s illisible, ignoré : %s", FICHIER_LOCAL.name, exc)
        return {}
    if not isinstance(contenu, dict):
        logger.warning("%s doit contenir un objet JSON ; ignoré.", FICHIER_LOCAL.name)
        return {}
    return {str(cle): str(valeur).strip() for cle, valeur in contenu.items()
            if valeur is not None and not str(cle).startswith("_")}


def lire_parametres(dbutils, specs) -> dict:
    """Déclare et lit des *job parameters* Databricks (widgets).

    ``specs`` : liste de tuples ``(nom, valeur_par_defaut)``. Le défaut d'un
    paramètre est d'abord cherché dans `parametres_locaux.json`, puis dans le
    code. La valeur saisie dans les Parameters du job remplace ce défaut ; si
    elle est vide alors que le fichier local en fournit une, c'est celle du
    fichier qui s'applique. Renvoie ``{nom: valeur}`` (chaînes nettoyées).
    """
    locaux = parametres_locaux()
    valeurs = {}
    for nom, defaut in specs:
        defaut = locaux.get(nom, defaut)
        try:
            dbutils.widgets.text(nom, defaut)
        except Exception:                  # widget déjà déclaré : sans effet
            pass
        valeurs[nom] = (dbutils.widgets.get(nom) or "").strip() or locaux.get(nom, "")
    return valeurs


# Colonnes de `siledi_item_line` qui peuvent porter le numéro de la commande de
# VENTE, de la plus probable à la moins probable. Côté achat la colonne
# s'appelle `purchordernum` ; il n'existe pas de pendant du même nom, et la
# bonne colonne dépend du paramétrage EDI de l'ERP. On ne la devine donc pas
# sur son nom : on retient celle dont les valeurs retrouvent réellement des
# commandes de vente (voir `choisir_commande_vente`).
_COLONNES_COMMANDE_VENTE = ("salesordernum", "salesordernumber", "salesorderid",
                            "salesid", "salesorder", "salesnum", "salesordernr",
                            "orderid", "custordernum")


def colonnes_commande_vente(colonnes, demandee: str = "") -> list[str]:
    """Colonnes de `siledi_item_line` à essayer pour la commande de vente.

    `demandee` (paramètre `sales_order_column` du job) est seule retenue si
    elle est renseignée — liste vide si elle n'existe pas. Sinon : les noms
    connus présents dans la table, dans l'ordre de préférence, puis toute
    colonne dont le nom évoque une commande de vente. La comparaison ignore la
    casse ; les noms renvoyés sont ceux de la table."""
    reelles = {str(c).lower(): str(c) for c in colonnes}
    if demandee:
        nom = reelles.get(demandee.strip().lower())
        return [nom] if nom else []
    candidates = [reelles[c] for c in _COLONNES_COMMANDE_VENTE if c in reelles]
    candidates += [nom for bas, nom in reelles.items()
                   if nom not in candidates and "sales" in bas
                   and any(m in bas for m in ("order", "num", "id"))]
    return candidates


def meilleure_colonne(correspondances: dict) -> str:
    """Colonne qui retrouve le plus de commandes ; "" si aucune n'en retrouve.

    À égalité, la première l'emporte : `correspondances` suit l'ordre de
    préférence de `colonnes_commande_vente`."""
    meilleure, maximum = "", 0
    for colonne, nombre in correspondances.items():
        if nombre > maximum:
            meilleure, maximum = colonne, nombre
    return meilleure


def choisir_commande_vente(lignes_vente, commandes, candidates) -> tuple[str, dict]:
    """Colonne des lignes EDI de vente qui se rattache à `sales_table.salesid`.

    `lignes_vente` : lignes des avis d'expédition de vente (DataFrame Spark) ;
    `commandes` : DataFrame portant une colonne `salesid`. Pour chaque
    candidate, compte les lignes dont la valeur est un numéro de commande de
    vente existant, et retient la meilleure. Renvoie (colonne, décomptes) ;
    colonne "" si aucune candidate ne retrouve de commande."""
    from pyspark.sql import functions as F

    connues = commandes.select(F.col("salesid").alias("_commande")).distinct()
    correspondances = {}
    for colonne in candidates:
        cles = lignes_vente.select(F.col(colonne).cast("string").alias("_cle"))
        correspondances[colonne] = cles.join(
            connues, F.col("_cle") == F.col("_commande"), "left_semi").count()
    return meilleure_colonne(correspondances), correspondances


def echantillon(dataframe, colonne: str, taille: int = 3) -> list[str]:
    """Quelques valeurs non vides d'une colonne, pour un message de diagnostic."""
    from pyspark.sql import functions as F

    valeur = F.trim(F.col(colonne).cast("string"))
    lignes = (dataframe.select(valeur.alias("v")).where(F.col("v").isNotNull() & (F.col("v") != ""))
              .distinct().limit(taille).collect())
    return [ligne["v"] for ligne in lignes]


def entier_parametre(valeur: str, nom: str, minimum: int, maximum: int) -> int:
    try:
        entier = int(valeur)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Le paramètre {nom} doit être un entier.") from exc
    if not minimum <= entier <= maximum:
        raise ValueError(f"Le paramètre {nom} doit être compris entre {minimum} et {maximum}.")
    return entier


def endpoint_token(workspace: WorkspaceClient, endpoint: str) -> str:
    return workspace.postgres.generate_database_credential(endpoint=endpoint).token


def identite_connexion(workspace: WorkspaceClient) -> str:
    """Nom de rôle Postgres = identité pour laquelle le jeton OAuth est frappé.

    Lakebase refuse la connexion (« OAuth: User is not authorized ») si le
    ``user`` passé à psycopg n'est pas l'identité qui a généré le jeton. Cette
    identité est celle qui exécute le job (le *run-as*) : pour un utilisateur
    c'est son e-mail, pour un *service principal* son ID d'application. La lire
    ici garantit que ``user`` et ``password`` (le jeton) désignent la même
    personne, sans dépendre d'un paramètre saisi à la main.
    """
    identite = workspace.current_user.me().user_name
    logger.info("Identité de connexion Lakebase : %s", identite)
    return identite


def resoudre_endpoint(workspace: WorkspaceClient, host: str, endpoint: str = "") -> str:
    """Chemin de ressource de l'endpoint Lakebase
    (``projects/<id>/branches/<b>/endpoints/<ep>``).

    Si le paramètre ``lakebase_endpoint`` est renseigné, il est utilisé tel
    quel. Sinon, l'endpoint est retrouvé automatiquement en parcourant les
    projets/branches/endpoints du workspace et en comparant leur nom d'hôte
    au ``pg_host`` : plus besoin d'aller chercher ce chemin dans l'interface.
    """
    if endpoint:
        return endpoint
    if not host:
        raise ValueError("pg_host est requis pour retrouver l'endpoint Lakebase.")
    for projet in workspace.postgres.list_projects():
        for branche in workspace.postgres.list_branches(parent=projet.name):
            for ep in workspace.postgres.list_endpoints(parent=branche.name):
                hosts = getattr(ep.status, "hosts", None) if ep.status else None
                if hosts and hosts.host == host:
                    logger.info("Endpoint Lakebase résolu depuis pg_host : %s", ep.name)
                    return ep.name
    raise ValueError(
        f"Aucun endpoint Lakebase trouvé pour l'hôte « {host} ». "
        "Renseignez le paramètre lakebase_endpoint "
        "(projects/<id>/branches/<b>/endpoints/<ep>)."
    )


@contextmanager
def lakebase_connection(
    workspace: WorkspaceClient,
    *,
    endpoint: str,
    host: str,
    database: str,
    user: str,
) -> Iterator[psycopg.Connection]:
    connection = psycopg.connect(
        host=host,
        port=5432,
        dbname=database,
        user=user,
        password=endpoint_token(workspace, endpoint),
        sslmode="require",
        application_name="bldemat-jobs",
        connect_timeout=20,
    )
    try:
        yield connection
    finally:
        connection.close()


def json_metrics(**values) -> str:
    return json.dumps(values, default=str, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Cohérence de la copie de bl_core déposée à côté des scripts
# ---------------------------------------------------------------------------
# Les jobs lisent un `bl_core/` copié à la main dans l'espace de travail. Une
# mise à jour partielle — quelques fichiers remplacés, les autres restés d'une
# version antérieure — produit des `AttributeError` isolés, découverts un par
# un, très loin de leur cause. Ce contrôle transforme ce cas en UNE erreur
# explicite au démarrage, avant tout traitement.
SYMBOLES_REQUIS = {
    "decision": ("decider", "sens_du_destinataire"),
    "extraction": ("Referentiel", "extraire_infos_bl", "CHAMPS_ATTENDUS",
                   "rapprocher_tiers", "endpoint_configure",
                   "ficher_page"),
    "graph_mail": ("BoiteMail", "ErreurGraph"),
    "parametres": ("appliquer", "amorcer_depuis_environnement"),
    "pipeline": ("relever_boite", "analyser_la_file", "traiter_un_scan"),
    "scan_pdf": ("rasteriser", "compter_pages", "extraire_pages", "est_blanche",
                 "appliquer_rotations"),
    "repository": ("enregistrer_scan", "prendre_scans_a_analyser",
                   "cloturer_scan", "creer_bl_depuis_scan",
                   "creer_segments", "enregistrer_decoupage",
                   "verifier_schema_multi_bl"),
    "segmentation": ("ficher_lot", "decouper", "charges_segments",
                     "pages_a_analyser"),
}


def verifier_bl_core(*modules: str) -> None:
    """Échoue vite si la copie de bl_core est incomplète ou dépareillée.

    Appelé par chaque job juste après l'import de ses modules. Le message
    nomme le fichier fautif et le symbole manquant : c'est ce qui manquait
    quand `extraction.py` d'une version antérieure a fait échouer le
    traitement sur `Referentiel`."""
    import importlib

    try:
        import bl_core
        logger.info("bl_core chargé depuis %s (version %s)",
                    Path(bl_core.__file__).parent,
                    getattr(bl_core, "__version__", "?"))
    except Exception:
        pass                       # l'absence est signalée module par module
    manquants = []
    for nom in modules:
        attendus = SYMBOLES_REQUIS.get(nom)
        if not attendus:
            continue
        try:
            module = importlib.import_module(f"bl_core.{nom}")
        except Exception as exc:
            manquants.append(f"bl_core/{nom}.py : import impossible ({exc})")
            continue
        absents = [s for s in attendus if not hasattr(module, s)]
        if absents:
            manquants.append(f"bl_core/{nom}.py : {', '.join(absents)}")
    if manquants:
        raise RuntimeError(
            "La copie de bl_core de ce dossier est incomplète ou obsolète — "
            "des symboles attendus sont absents :\n  - "
            + "\n  - ".join(manquants)
            + "\nRedéployez le dossier bl_core/ ENTIER (tous les fichiers de "
              "shared/bl_core/), et non quelques fichiers isolés : mélanger "
              "deux versions produit des erreurs très éloignées de leur cause."
        )
