"""Configuration centralisée et validée de BLDEMAT.

Toute la configuration vient des variables d'environnement déclarées dans le
fichier `app.yaml` de chaque application : ni bundle, ni secret scope, ni
valeur en dur dans le code. Une configuration incohérente échoue au
démarrage, avant toute action métier.

Les variables PG* (PGHOST, PGDATABASE, PGUSER…) sont injectées
automatiquement par la ressource « Database » de l'app : elles ne figurent
donc pas dans app.yaml.
"""

from __future__ import annotations

import datetime
import os
import re
from dataclasses import dataclass
from functools import lru_cache

_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
# « pre-prod » : iso-production (RBAC strict imposé), mais les traces
# techniques restent affichées pour la recette — voir `is_production`.
_ENVIRONMENTS = {"local", "dev", "rec", "pre-prod", "prod"}
_ENVIRONNEMENTS_SENSIBLES = {"pre-prod", "prod"}
_RBAC_MODES = {"strict", "disabled"}



def _int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise RuntimeError(f"{name} doit être un entier.") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} doit être compris entre {minimum} et {maximum}.")
    return value


def _bool(name: str, default: bool) -> bool:
    valeur = os.environ.get(name, str(default)).strip().lower()
    if valeur in ("true", "1", "oui", "yes"):
        return True
    if valeur in ("false", "0", "non", "no"):
        return False
    raise RuntimeError(f"{name} doit valoir true ou false (reçu : {valeur!r}).")


def _date(name: str):
    """Date ISO (AAAA-MM-JJ) ou None si la variable est vide."""
    valeur = os.environ.get(name, "").strip()
    if not valeur:
        return None
    try:
        return datetime.date.fromisoformat(valeur[:10])
    except ValueError as exc:
        raise RuntimeError(f"{name} doit être une date AAAA-MM-JJ.") from exc


def _csv(name: str) -> tuple[str, ...]:
    return tuple(
        value.strip().lower()
        for value in os.environ.get(name, "").split(",")
        if value.strip()
    )


@dataclass(frozen=True)
class Settings:
    environment: str
    pg_schema: str
    timezone: str
    page_size_default: int
    max_image_bytes: int
    max_total_bytes: int
    max_dimension_px: int
    max_pages: int
    scan_max_pages: int
    scan_max_pages_lot: int
    scan_multi_bl: bool
    scan_multi_bl_auto: bool
    scan_pages_avance: int
    scan_auto_sans_desadv: bool
    scan_alias_achat: str
    scan_alias_vente: str
    scan_expediteurs_autorises: tuple[str, ...]
    scan_retention_pdf_jours: int
    scan_dpi: int
    scan_max_scans: int
    scan_max_messages: int
    scan_max_octets_pdf: int
    # Boîte de scan (Microsoft Graph) : utilisée par le job d'ingestion et par
    # la relève lancée depuis l'application.
    graph_tenant_id: str
    graph_client_id: str
    scan_boite: str
    scan_dossier_traites: str
    scan_dossier_rejetes: str
    secret_scope: str
    secret_cle_client: str
    # Rapprochement BL / avis d'expédition : seuls les avis intégrés à partir
    # de ces dates sont pris en compte (None = tous).
    rapprochement_debut_achat: object
    rapprochement_debut_vente: object
    # Personnes autorisées à lancer le pipeline depuis l'application, en plus
    # des administrateurs métier.
    pipeline_operateurs: tuple[str, ...]
    # Job Lakeflow qui synchronise tiers et avis d'expédition depuis l'ERP :
    # son nom, ou son identifiant numérique. Lancé à la demande depuis l'app.
    sync_job: str
    scan_verrou_minutes: int
    rbac_mode: str
    bootstrap_admins: tuple[str, ...]
    database_pool_min: int
    database_pool_max: int
    database_pool_lifetime_s: int
    database_connect_timeout_s: int
    llm_endpoint: str
    llm_prompt_version: str

    @property
    def is_production(self) -> bool:
        """Masque les traces techniques à l'utilisateur. Volontairement FAUX en
        pre-prod : la recette a besoin du détail des erreurs."""
        return self.environment == "prod"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    environment = os.environ.get("BL_ENVIRONMENT", "local").strip().lower()
    if environment not in _ENVIRONMENTS:
        raise RuntimeError(
            f"BL_ENVIRONMENT invalide : {environment!r}. "
            f"Valeurs admises : {sorted(_ENVIRONMENTS)}."
        )

    schema = os.environ.get("BL_PG_SCHEMA", "bl_scan").strip()
    if not _SCHEMA_RE.fullmatch(schema):
        raise RuntimeError("BL_PG_SCHEMA doit être un identifiant PostgreSQL simple.")

    rbac_mode = os.environ.get("BL_RBAC_MODE", "strict").strip().lower()
    if rbac_mode not in _RBAC_MODES:
        raise RuntimeError(f"BL_RBAC_MODE doit être dans {sorted(_RBAC_MODES)}.")
    if environment in _ENVIRONNEMENTS_SENSIBLES and rbac_mode != "strict":
        raise RuntimeError(
            f"Le RBAC ne peut pas être désactivé en « {environment} » "
            "(environnement iso-production).")

    max_image_bytes = _int("BL_MAX_IMAGE_BYTES", 4 * 1024 * 1024, 256_000, 20 * 1024 * 1024)
    max_pages = _int("BL_MAX_PAGES", 20, 1, 100)
    max_total_bytes = _int(
        "BL_MAX_TOTAL_BYTES",
        min(50 * 1024 * 1024, max_image_bytes * max_pages),
        max_image_bytes,
        250 * 1024 * 1024,
    )

    # --- Pipeline de scan -------------------------------------------------
    # Un BORDEREAU fait 1 à 25 pages (5 en moyenne) : ses pages sont analysées
    # ENSEMBLE, c'est un seul document. Au-delà, dans un lot de plusieurs BL,
    # un groupe est signalé comme anormalement long (coupe manquée ?).
    scan_max_pages = _int("BL_SCAN_MAX_PAGES", 25, 1, 100)
    # Un SCAN peut contenir plusieurs bordereaux passés ensemble au copieur :
    # c'est le plafond de pages du PDF reçu.
    scan_max_pages_lot = _int("BL_SCAN_MAX_PAGES_LOT", 60, 1, 200)
    if scan_max_pages_lot < scan_max_pages:
        raise RuntimeError(
            "BL_SCAN_MAX_PAGES_LOT (pages par scan) ne peut pas être inférieur "
            "à BL_SCAN_MAX_PAGES (pages par bordereau).")
    # Scans pré-analysés en arrière-plan dans l'écran de validation, pendant
    # que le gestionnaire traite le scan courant.
    scan_pages_avance = _int("BL_SCAN_PAGES_AVANCE", 1, 0, 4)
    # Création automatique quand le code tiers est reconnu mais qu'AUCUN avis
    # d'expédition ne confirme le numéro. Faux par défaut : le recoupement avec
    # l'ERP est le seul signal vraiment fort (voir bl_core/decision.py).
    scan_auto_sans_desadv = _bool("BL_SCAN_AUTO_SANS_DESADV", False)
    # Fragments d'adresse qui déterminent le sens du scan à partir du
    # destinataire du mail (un alias par flux).
    scan_alias_achat = os.environ.get("BL_SCAN_ALIAS_ACHAT", "reception").strip().lower()
    scan_alias_vente = os.environ.get("BL_SCAN_ALIAS_VENTE", "expedition").strip().lower()
    if not scan_alias_achat or not scan_alias_vente:
        raise RuntimeError("BL_SCAN_ALIAS_ACHAT et BL_SCAN_ALIAS_VENTE sont requis.")
    if scan_alias_achat == scan_alias_vente:
        raise RuntimeError(
            "BL_SCAN_ALIAS_ACHAT et BL_SCAN_ALIAS_VENTE doivent différer, "
            "sinon le sens du scan est indéterminable.")
    # Jours de conservation du PDF source après traitement (la ligne de trace
    # et les images du BL sont conservées indéfiniment).
    scan_retention = _int("BL_SCAN_RETENTION_PDF_JOURS", 180, 7, 3650)
    # Durée du verrou de prise en charge d'un scan à valider.
    scan_verrou = _int("BL_SCAN_VERROU_MINUTES", 60, 5, 480)

    return Settings(
        environment=environment,
        pg_schema=schema,
        timezone=os.environ.get("BL_TIMEZONE", "Europe/Paris"),
        page_size_default=_int("BL_PAGE_SIZE", 50, 10, 500),
        max_image_bytes=max_image_bytes,
        max_total_bytes=max_total_bytes,
        max_dimension_px=_int("BL_MAX_DIMENSION_PX", 3508, 1024, 10000),
        max_pages=max_pages,
        scan_max_pages=scan_max_pages,
        scan_max_pages_lot=scan_max_pages_lot,
        scan_multi_bl=_bool("BL_SCAN_MULTI_BL", True),
        scan_multi_bl_auto=_bool("BL_SCAN_MULTI_BL_AUTO", True),
        scan_pages_avance=scan_pages_avance,
        scan_auto_sans_desadv=scan_auto_sans_desadv,
        scan_alias_achat=scan_alias_achat,
        scan_alias_vente=scan_alias_vente,
        scan_expediteurs_autorises=_csv("BL_SCAN_EXPEDITEURS"),
        scan_retention_pdf_jours=scan_retention,
        scan_dpi=_int("BL_SCAN_DPI", 150, 72, 400),
        scan_max_scans=_int("BL_SCAN_MAX_SCANS", 40, 1, 500),
        scan_max_messages=_int("BL_SCAN_MAX_MESSAGES", 50, 1, 500),
        scan_max_octets_pdf=_int("BL_SCAN_MAX_OCTETS_PDF", 41_943_040,
                                 100_000, 209_715_200),
        graph_tenant_id=os.environ.get("BL_GRAPH_TENANT_ID", "").strip(),
        graph_client_id=os.environ.get("BL_GRAPH_CLIENT_ID", "").strip(),
        scan_boite=os.environ.get("BL_SCAN_BOITE", "").strip(),
        scan_dossier_traites=os.environ.get("BL_SCAN_DOSSIER_TRAITES", "Traites").strip() or "Traites",
        scan_dossier_rejetes=os.environ.get("BL_SCAN_DOSSIER_REJETES", "Rejetes").strip() or "Rejetes",
        secret_scope=os.environ.get("BL_SECRET_SCOPE", "bldemat_scan").strip(),
        secret_cle_client=os.environ.get("BL_SECRET_CLE_CLIENT", "graph_client_secret").strip(),
        rapprochement_debut_achat=_date("BL_RAPPROCHEMENT_DEBUT_ACHAT"),
        rapprochement_debut_vente=_date("BL_RAPPROCHEMENT_DEBUT_VENTE"),
        pipeline_operateurs=_csv("BL_PIPELINE_OPERATEURS"),
        sync_job=os.environ.get("BL_SYNC_JOB", "sync_referentiels_erp").strip(),
        scan_verrou_minutes=scan_verrou,
        rbac_mode=rbac_mode,
        bootstrap_admins=_csv("BL_BOOTSTRAP_ADMINS"),
        database_pool_min=_int("BL_DB_POOL_MIN", 1, 1, 10),
        database_pool_max=_int("BL_DB_POOL_MAX", 8, 1, 50),
        database_pool_lifetime_s=_int("BL_DB_POOL_LIFETIME_S", 2400, 300, 3300),
        database_connect_timeout_s=_int("BL_DB_CONNECT_TIMEOUT_S", 8, 2, 30),
        llm_endpoint=os.environ.get("BL_LLM_ENDPOINT", "").strip(),
        llm_prompt_version=os.environ.get("BL_LLM_PROMPT_VERSION", "2026-07-01").strip(),
    )


def reset_settings_cache() -> None:
    """Réservé aux tests et aux outils de validation."""
    get_settings.cache_clear()
