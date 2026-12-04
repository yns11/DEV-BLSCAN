"""Couche d'accès aux données de BLDEMAT V5 Professional.

Métadonnées ET binaires documentaires (pages scannées, PDF des scans) sont
stockés dans Lakebase PostgreSQL. Toutes les mutations critiques sont
atomiques et auditées.
"""

import datetime
import hashlib
import json
import logging
import os
import re
import time
import uuid
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg

from . import database
from .cache import cache_lecture
from .config import get_settings
from .validation import (  # noqa: F401
    avis_attendu, commande_sans_suffixe, norme_commande, normalize_bl_number)

logger = logging.getLogger("bl.repository")

# --- Types d'opération -----------------------------------------------------
TYPE_RECEPTION = "RECEPTION"
TYPE_EXPEDITION = "EXPEDITION"
TYPE_ARCHIVAGE_RECEPTION = "ARCHIVAGE_RECEPTION"
TYPE_ARCHIVAGE_EXPEDITION = "ARCHIVAGE_EXPEDITION"
LIBELLES_OPERATION = {
    TYPE_RECEPTION: "Nouvelle réception",
    TYPE_EXPEDITION: "Nouvelle expédition",
    TYPE_ARCHIVAGE_RECEPTION: "Archivage d'un ancien BL réception",
    TYPE_ARCHIVAGE_EXPEDITION: "Archivage d'un ancien BL expédition",
}
TYPES_ACHAT = [TYPE_RECEPTION, TYPE_ARCHIVAGE_RECEPTION]      # tiers = fournisseur
TYPES_VENTE = [TYPE_EXPEDITION, TYPE_ARCHIVAGE_EXPEDITION]    # tiers = client

# Colonne sur laquelle porte le filtre de période des vues BL.
CHAMP_DATE_OPERATION = "date_reception"   # date métier (réception/expédition)
CHAMP_DATE_SAISIE = "saisie_le"           # date d'enregistrement dans l'outil
CHAMPS_DATE = (CHAMP_DATE_OPERATION, CHAMP_DATE_SAISIE)

# Origine d'un BL créé par le pipeline APRÈS coup : le scan attendait une
# validation faute d'avis d'expédition, et l'avis est arrivé depuis.
ORIGINE_RATTRAPE = "SCAN_RATTRAPE"

SENS_ACHAT = "ACHAT"
SENS_VENTE = "VENTE"
TIERS_FOURNISSEUR = "FOURNISSEUR"
TIERS_CLIENT = "CLIENT"


def sens_operation(type_operation: str) -> str:
    return SENS_VENTE if type_operation in TYPES_VENTE else SENS_ACHAT


def libelle_tiers(type_operation: str) -> str:
    """« Client » côté vente (expéditions), « Fournisseur » côté achat."""
    return "Client" if type_operation in TYPES_VENTE else "Fournisseur"


def maintenant_local() -> datetime.datetime:
    """Heure locale du site (le conteneur d'app tourne en UTC)."""
    try:
        fuseau = ZoneInfo(os.environ.get("BL_FUSEAU", "Europe/Paris"))
    except Exception:
        fuseau = None
    return datetime.datetime.now(fuseau)





def _run(query: str, params: Optional[dict] = None, fetch: bool = False):
    """Compatibilité avec l'API historique ; délègue au moteur transactionnel."""
    return database.run(query, params, fetch=fetch)


# ---------------------------------------------------------------------------
# Référentiels — lectures en cache court (utilisées par l'app Création)
# ---------------------------------------------------------------------------
@cache_lecture(ttl=300)
def lister_tiers(type_tiers: str) -> list[str]:
    """Fournisseurs (TIERS_FOURNISSEUR) ou clients (TIERS_CLIENT)."""
    s = get_settings()
    df = _run(
        f"SELECT name FROM {s.pg_schema}.base_tiers "
        "WHERE type_tiers = %(t)s AND actif = true ORDER BY name",
        params={"t": type_tiers},
        fetch=True,
    )
    return df["name"].tolist() if df is not None else []


@cache_lecture(ttl=300)
def lister_tous_tiers() -> list[str]:
    """Fournisseurs ET clients (référentiel des entités des sites logistiques)."""
    s = get_settings()
    df = _run(
        f"SELECT name FROM {s.pg_schema}.base_tiers WHERE actif = true ORDER BY name",
        fetch=True,
    )
    return df["name"].tolist() if df is not None else []


@cache_lecture(ttl=300)
def lister_adresses() -> list[str]:
    s = get_settings()
    df = _run(
        f"SELECT adresse FROM {s.pg_schema}.adresses WHERE actif = true ORDER BY adresse",
        fetch=True,
    )
    return df["adresse"].tolist() if df is not None else []


@cache_lecture(ttl=300)
def adresses_par_tiers() -> dict[str, str]:
    """{ tiers -> adresse de site } depuis sites_logistiques (première adresse
    par tiers). Contexte optionnel du rapprochement IA de l'app Création."""
    s = get_settings()
    df = _run(
        f"SELECT entite, min(adresse) AS adresse FROM {s.pg_schema}.sites_logistiques "
        "WHERE entite IN (SELECT name FROM "
        f"{s.pg_schema}.base_tiers WHERE actif = true) GROUP BY entite",
        fetch=True,
    )
    if df is None or df.empty:
        return {}
    return dict(zip(df["entite"], df["adresse"], strict=False))


@cache_lecture(ttl=300)
def lister_gestionnaires() -> list[str]:
    s = get_settings()
    df = _run(
        f"SELECT code_gestionnaire FROM {s.pg_schema}.gestionnaires "
        "WHERE actif = true ORDER BY code_gestionnaire",
        fetch=True,
    )
    return df["code_gestionnaire"].tolist() if df is not None else []


def codes_gestionnaire(email: str) -> list[str]:
    """Codes gestionnaire rattachés à une adresse e-mail (celle de la
    connexion) : c'est ce qui relie une personne à son portefeuille. Liste
    vide si l'adresse ne correspond à aucun gestionnaire actif."""
    email = (email or "").strip().lower()
    if not email:
        return []
    s = get_settings()
    df = _run(
        f"SELECT code_gestionnaire FROM {s.pg_schema}.gestionnaires "
        "WHERE actif = true AND lower(btrim(email)) = %(e)s ORDER BY code_gestionnaire",
        params={"e": email}, fetch=True)
    return df["code_gestionnaire"].tolist() if df is not None else []


def _codes(gestionnaire) -> list[str]:
    """Filtre « gestionnaire » : un code, ou plusieurs (le portefeuille d'une
    personne peut porter sur plusieurs codes)."""
    if isinstance(gestionnaire, str):
        return [gestionnaire]
    return [str(code) for code in gestionnaire]


def _desadv_depuis(sens: str, alias: str = "") -> tuple[str, dict]:
    """Fragment SQL limitant les avis d'expédition à ceux intégrés à partir de
    la date de début de rapprochement du sens (Gestion ▸ Paramètres).

    Renvoie `(fragment, paramètres)` ; fragment vide si aucune date n'est
    réglée. Un avis sans aucune date (saisi à la main) est toujours conservé :
    on ne peut pas dire qu'il est antérieur."""
    s = get_settings()
    debut = (s.rapprochement_debut_achat if sens == SENS_ACHAT
             else s.rapprochement_debut_vente)
    if debut is None:
        return "", {}
    a = alias
    return (f" AND (COALESCE({a}integrationdate, {a}issuedatetime::date) "
            f">= %(debut_rappro)s OR ({a}integrationdate IS NULL "
            f"AND {a}issuedatetime IS NULL))", {"debut_rappro": debut})


@cache_lecture(ttl=300)
def fournisseur_pour_bl(numero_bl: str, sens: str) -> Optional[str]:
    """Tiers annoncé par l'avis d'expédition (DESADV) du sens donné pour ce
    numéro de BL — None si absent (l'utilisateur choisira manuellement)."""
    s = get_settings()
    depuis, p_depuis = _desadv_depuis(sens)
    df = _run(
        f"SELECT nom_fournisseur FROM {s.pg_schema}.base_desadv "
        "WHERE upper(numero_bl) = upper(%(num)s) AND sens = %(sens)s "
        f"AND actif = true{depuis} LIMIT 1",
        params={"num": numero_bl, "sens": sens, **p_depuis},
        fetch=True,
    )
    if df is None or df.empty:
        return None
    return df["nom_fournisseur"].iloc[0]


def roles_utilisateur(utilisateur: str) -> list[str]:
    """Rôles RBAC de l'utilisateur (email, insensible à la casse). Liste vide
    si aucun rôle. Les erreurs sont propagées afin que la couche RBAC ferme
    l'accès par sécurité.

    **Volontairement NON mise en cache.** Chaque application tourne dans son
    propre processus, avec son propre cache : un cache ici rendait un retrait
    de droit invisible de l'app Création tant que l'entrée n'expirait pas,
    alors que l'app Administration, qui vide le sien après modification, le
    voyait immédiatement. Une décision d'autorisation ne doit jamais être
    servie depuis un état périmé. Le coût est d'une lecture indexée sur une
    table minuscule, une fois par rendu."""
    s = get_settings()
    df = _run(
        f"SELECT role FROM {s.pg_schema}.roles_utilisateurs "
        "WHERE lower(utilisateur) = lower(%(u)s) "
        "AND (expire_le IS NULL OR expire_le > now())",
        params={"u": utilisateur or ""}, fetch=True)
    return df["role"].tolist() if df is not None else []


@cache_lecture(ttl=300)
def bls_desadv_pour_tiers(tiers: str, sens: str, limite: int = 200) -> list[str]:
    """Numéros de BL annoncés (DESADV) pour un tiers donné dans un sens
    (ACHAT/VENTE). Sert de contexte au rapprochement IA du numéro de BL
    (préfixe/suffixe). Correspondance exacte sur le nom du tiers."""
    if not tiers:
        return []
    s = get_settings()
    depuis, p_depuis = _desadv_depuis(sens)
    df = _run(
        f"SELECT numero_bl FROM {s.pg_schema}.base_desadv "
        f"WHERE nom_fournisseur = %(t)s AND sens = %(sens)s AND actif = true{depuis} "
        "ORDER BY integrationdate DESC NULLS LAST, numero_bl LIMIT %(lim)s",
        params={"t": tiers, "sens": sens, "lim": limite, **p_depuis},
        fetch=True,
    )
    return df["numero_bl"].tolist() if df is not None and not df.empty else []


# ---------------------------------------------------------------------------
# Personnes connues de l'application (aperçu « Voir en tant que »)
# ---------------------------------------------------------------------------
def lister_personnes() -> pd.DataFrame:
    """Personnes dont on peut prévisualiser les droits : celles qui ont un rôle
    et les gestionnaires qui ont une adresse e-mail (c'est l'e-mail qui
    identifie quelqu'un à la connexion).

    Colonnes : `email`, `nom` (nom affiché du gestionnaire, sinon vide),
    `code_gestionnaire` (sinon vide), `roles` (liste, éventuellement vide)."""
    s = get_settings()
    df = _run(
        f"""
        SELECT COALESCE(r.utilisateur, g.email) AS email,
               COALESCE(g.nom_affichage, '') AS nom,
               COALESCE(g.code_gestionnaire, '') AS code_gestionnaire,
               COALESCE(r.roles, '') AS roles
        FROM (SELECT utilisateur, string_agg(role, ',' ORDER BY role) AS roles
              FROM {s.pg_schema}.roles_utilisateurs
              WHERE expire_le IS NULL OR expire_le > now()
              GROUP BY utilisateur) r
        FULL JOIN (SELECT DISTINCT ON (lower(btrim(email)))
                          lower(btrim(email)) AS email, nom_affichage, code_gestionnaire
                   FROM {s.pg_schema}.gestionnaires
                   WHERE actif = true AND btrim(COALESCE(email, '')) <> ''
                   ORDER BY lower(btrim(email)), code_gestionnaire) g
          ON g.email = r.utilisateur
        ORDER BY 1
        """, fetch=True)
    if df is None or df.empty:
        return pd.DataFrame(columns=["email", "nom", "code_gestionnaire", "roles"])
    df["roles"] = df["roles"].map(lambda texte: [r for r in str(texte).split(",") if r])
    return df


# ---------------------------------------------------------------------------
# Connexions à l'application (table `connexions`, migration V006)
# ---------------------------------------------------------------------------
_SCHEMA_CONNEXIONS = {"ok": False, "verifie": 0.0}


def connexions_disponibles() -> bool:
    """True si la migration V006 a été jouée. Sans elle, les connexions ne sont
    pas suivies et rien d'autre ne change. Un résultat négatif est revérifié
    au plus une fois par minute."""
    if _SCHEMA_CONNEXIONS["ok"]:
        return True
    if _SCHEMA_CONNEXIONS["verifie"] and \
            time.monotonic() - _SCHEMA_CONNEXIONS["verifie"] < 60:
        return False
    s = get_settings()
    try:
        _run(f"SELECT session_id FROM {s.pg_schema}.connexions LIMIT 0", fetch=True)
    except Exception:
        _SCHEMA_CONNEXIONS["verifie"] = time.monotonic()
        return False
    _SCHEMA_CONNEXIONS["ok"] = True
    return True


def _fuseau() -> str:
    return os.environ.get("BL_FUSEAU", "Europe/Paris")


def signaler_connexion(session_id: str, utilisateur: str, roles: list[str],
                       vue: str = "", action: bool = True) -> None:
    """Enregistre un signe de vie d'une session de l'application.

    `action=True` : la personne vient d'agir (clic, saisie, changement de
    vue) — la session est créée au besoin, son compteur d'actions et celui de
    la vue avancent. `action=False` : simple battement d'un onglet resté
    ouvert, qui ne fait que repousser `dernier_signe`."""
    s = get_settings()
    if not action:
        _run(f"UPDATE {s.pg_schema}.connexions SET dernier_signe = now() "
             "WHERE session_id = %(sid)s", params={"sid": session_id})
        return
    vue = (vue or "—")[:80]
    _run(
        f"""
        INSERT INTO {s.pg_schema}.connexions
          (session_id, utilisateur, roles, derniere_vue, vues)
        VALUES (%(sid)s, %(u)s, %(r)s, %(vue)s, jsonb_build_object(%(vue)s::text, 1))
        ON CONFLICT (session_id) DO UPDATE SET
          dernier_signe = now(), derniere_action = now(),
          nb_actions = connexions.nb_actions + 1,
          roles = EXCLUDED.roles, derniere_vue = EXCLUDED.derniere_vue,
          vues = jsonb_set(
            connexions.vues, ARRAY[%(vue)s::text],
            to_jsonb(COALESCE((connexions.vues ->> %(vue)s::text)::int, 0) + 1))
        """,
        params={"sid": session_id, "u": (utilisateur or "").strip().lower(),
                "r": ", ".join(roles or []), "vue": vue})


def connexions_en_cours(minutes: int = 5) -> pd.DataFrame:
    """Sessions qui ont donné signe de vie depuis moins de `minutes` minutes :
    les personnes connectées en ce moment. Une ligne par session — quelqu'un
    qui a deux onglets ouverts apparaît deux fois."""
    s = get_settings()
    df = _run(
        f"""
        SELECT utilisateur, roles, derniere_vue, nb_actions,
               debut AT TIME ZONE %(tz)s AS debut,
               EXTRACT(EPOCH FROM now() - debut)::int AS duree_s,
               EXTRACT(EPOCH FROM now() - derniere_action)::int AS inactif_s
        FROM {s.pg_schema}.connexions
        WHERE dernier_signe >= now() - make_interval(mins => %(m)s)
        ORDER BY derniere_action DESC
        """, params={"m": minutes, "tz": _fuseau()}, fetch=True)
    return df if df is not None else pd.DataFrame()


def _periode_connexions(date_min, date_max, utilisateur: str = "") -> tuple[str, dict]:
    """Filtre commun : sessions COMMENCÉES dans la période (jours locaux)."""
    conditions, params = ["true"], {"tz": _fuseau()}
    if date_min:
        conditions.append("(debut AT TIME ZONE %(tz)s)::date >= %(dmin)s")
        params["dmin"] = date_min
    if date_max:
        conditions.append("(debut AT TIME ZONE %(tz)s)::date <= %(dmax)s")
        params["dmax"] = date_max
    if utilisateur:
        conditions.append("utilisateur LIKE %(u)s")
        params["u"] = f"%{utilisateur.strip().lower()}%"
    return " AND ".join(conditions), params


def stats_connexions(date_min: Optional[datetime.date] = None,
                     date_max: Optional[datetime.date] = None,
                     utilisateur: str = "") -> pd.DataFrame:
    """Activité par personne sur la période : nombre de sessions, de jours
    différents, première et dernière connexion, temps passé, actions."""
    s = get_settings()
    where, params = _periode_connexions(date_min, date_max, utilisateur)
    df = _run(
        f"""
        SELECT utilisateur,
               count(*) AS sessions,
               count(DISTINCT (debut AT TIME ZONE %(tz)s)::date) AS jours,
               min(debut) AT TIME ZONE %(tz)s AS premiere,
               max(dernier_signe) AT TIME ZONE %(tz)s AS derniere,
               sum(EXTRACT(EPOCH FROM dernier_signe - debut))::bigint AS duree_s,
               sum(nb_actions) AS actions
        FROM {s.pg_schema}.connexions WHERE {where}
        GROUP BY utilisateur ORDER BY max(dernier_signe) DESC
        """, params=params, fetch=True)
    return df if df is not None else pd.DataFrame()


def connexions_par_jour(date_min: Optional[datetime.date] = None,
                        date_max: Optional[datetime.date] = None,
                        utilisateur: str = "") -> pd.DataFrame:
    """Par jour : personnes différentes connectées, sessions, actions."""
    s = get_settings()
    where, params = _periode_connexions(date_min, date_max, utilisateur)
    df = _run(
        f"""
        SELECT (debut AT TIME ZONE %(tz)s)::date AS jour,
               count(DISTINCT utilisateur) AS personnes,
               count(*) AS sessions, sum(nb_actions) AS actions
        FROM {s.pg_schema}.connexions WHERE {where}
        GROUP BY 1 ORDER BY 1
        """, params=params, fetch=True)
    return df if df is not None else pd.DataFrame()


def vues_consultees(date_min: Optional[datetime.date] = None,
                    date_max: Optional[datetime.date] = None,
                    utilisateur: str = "") -> pd.DataFrame:
    """Actions par vue sur la période, et nombre de personnes qui l'ont
    utilisée."""
    s = get_settings()
    where, params = _periode_connexions(date_min, date_max, utilisateur)
    df = _run(
        f"""
        SELECT v.key AS vue, sum(v.value::int) AS actions,
               count(DISTINCT c.utilisateur) AS personnes
        FROM {s.pg_schema}.connexions c, jsonb_each_text(c.vues) v
        WHERE {where}
        GROUP BY v.key ORDER BY sum(v.value::int) DESC
        """, params=params, fetch=True)
    return df if df is not None else pd.DataFrame()


def historique_connexions(date_min: Optional[datetime.date] = None,
                          date_max: Optional[datetime.date] = None,
                          utilisateur: str = "", limite: int = 1000) -> pd.DataFrame:
    """Les sessions, de la plus récente à la plus ancienne."""
    s = get_settings()
    where, params = _periode_connexions(date_min, date_max, utilisateur)
    df = _run(
        f"""
        SELECT utilisateur, roles,
               debut AT TIME ZONE %(tz)s AS debut,
               dernier_signe AT TIME ZONE %(tz)s AS fin,
               EXTRACT(EPOCH FROM dernier_signe - debut)::int AS duree_s,
               nb_actions, derniere_vue, vues
        FROM {s.pg_schema}.connexions WHERE {where}
        ORDER BY debut DESC LIMIT %(lim)s
        """, params={**params, "lim": limite}, fetch=True)
    return df if df is not None else pd.DataFrame()


def tracer_evenement(categorie: str, action: str, cible: str, acteur: str,
                     details: Optional[dict] = None) -> None:
    """Journal des événements d'administration (`audit_evenements`)."""
    s = get_settings()
    _run(f"INSERT INTO {s.pg_schema}.audit_evenements "
         "(categorie, action, cible, acteur, details) "
         "VALUES (%(c)s, %(a)s, %(cible)s, %(acteur)s, %(d)s::jsonb)",
         params={"c": categorie, "a": action, "cible": cible, "acteur": acteur,
                 "d": json.dumps(details or {}, ensure_ascii=False, default=str)})


# ---------------------------------------------------------------------------
# Commandes de l'ERP (table `commandes`, migration V005)
# ---------------------------------------------------------------------------
_SCHEMA_COMMANDES = {"ok": False, "verifie": 0.0}


def commandes_disponibles() -> bool:
    """True si la migration V005 a été jouée (table `commandes`, colonne
    `commande` des BL et des avis d'expédition).

    Tant qu'elle ne l'est pas, tout ce qui touche à la commande est neutralisé
    — l'application et les jobs continuent de fonctionner comme avant. Un
    résultat positif est définitif ; un résultat négatif est revérifié au plus
    une fois par minute."""
    if _SCHEMA_COMMANDES["ok"]:
        return True
    if time.monotonic() - _SCHEMA_COMMANDES["verifie"] < 60 and _SCHEMA_COMMANDES["verifie"]:
        return False
    s = get_settings()
    try:
        for table in ("suivi_bl", "base_desadv", "commandes"):
            _run(f"SELECT commande FROM {s.pg_schema}.{table} LIMIT 0", fetch=True)
    except Exception:
        _SCHEMA_COMMANDES["verifie"] = time.monotonic()
        return False
    _SCHEMA_COMMANDES["ok"] = True
    return True


def _col_commande(alias: str = "") -> str:
    """Colonne `commande` dans un SELECT, ou NULL tant que V005 manque."""
    return f"{alias}commande" if commandes_disponibles() else "NULL::text"


_NORME_SQL = "regexp_replace(upper({col}), '[^A-Z0-9]', '', 'g')"


@cache_lecture(ttl=300)
def chercher_commande(texte: str, sens: str) -> Optional[dict]:
    """Commande de l'ERP correspondant à un numéro lu ou saisi, ou None.

    La comparaison ignore la casse et les séparateurs, et accepte la forme
    courte (« 035228 », « CO-000012 », « NPEM-000062 ») comme la forme longue
    imprimée sur les documents (« PO-1026035228 », avec ou sans « PO »).

    Le **suffixe de livraison** que les fournisseurs ajoutent sur leurs
    bordereaux (« PO-1026035228-1 », -2, -3…) n'existe pas dans l'ERP : si le
    numéro complet n'y est pas, il est recherché sans ce suffixe.

    Renvoie `{commande, commande_longue, tiers}` : `commande` est
    l'identifiant court de l'ERP, `tiers` le libellé du référentiel (None si
    le tiers de la commande n'y figure pas)."""
    if not commandes_disponibles():
        return None
    essais = [str(texte or "").strip()]
    sans_suffixe = commande_sans_suffixe(texte, tout_numero=True)
    if sans_suffixe != essais[0]:
        essais.append(sans_suffixe)
    for essai in essais:
        trouvee = _chercher_commande_exacte(essai, sens)
        if trouvee:
            return trouvee
    return None


def _chercher_commande_exacte(texte: str, sens: str) -> Optional[dict]:
    cle = norme_commande(texte)
    if len(cle) < 4:
        return None
    s = get_settings()
    type_tiers = TIERS_CLIENT if sens == SENS_VENTE else TIERS_FOURNISSEUR
    courte = _NORME_SQL.format(col="c.commande")
    longue = _NORME_SQL.format(col="c.commande_longue")
    df = _run(
        f"SELECT c.commande, c.commande_longue, t.name AS tiers "
        f"FROM {s.pg_schema}.commandes c "
        f"LEFT JOIN {s.pg_schema}.base_tiers t "
        "  ON t.source_key = c.tiers_source_key AND t.type_tiers = %(tt)s "
        " AND t.actif = true "
        "WHERE c.sens = %(sens)s AND c.actif = true "
        f"  AND ({courte} = %(cle)s OR {longue} = %(cle)s "
        f"       OR regexp_replace({longue}, '^PO', '') = %(sans_po)s) "
        f"ORDER BY ({courte} = %(cle)s) DESC, ({longue} = %(cle)s) DESC, c.commande "
        "LIMIT 1",
        params={"sens": sens, "tt": type_tiers, "cle": cle,
                "sans_po": re.sub(r"^PO", "", cle)}, fetch=True)
    if df is None or df.empty:
        return None
    ligne = df.iloc[0]
    return {"commande": str(ligne["commande"]),
            "commande_longue": (str(ligne["commande_longue"])
                                if pd.notna(ligne["commande_longue"]) else ""),
            "tiers": str(ligne["tiers"]) if pd.notna(ligne["tiers"]) else None}


@cache_lecture(ttl=300)
def commande_du_desadv(numero_bl: str, sens: str) -> str:
    """Commande annoncée par l'avis d'expédition de ce numéro, ou ""."""
    if not numero_bl or not commandes_disponibles():
        return ""
    s = get_settings()
    depuis, p_depuis = _desadv_depuis(sens)
    df = _run(
        f"SELECT commande FROM {s.pg_schema}.base_desadv "
        "WHERE upper(numero_bl) = upper(%(num)s) AND sens = %(sens)s "
        f"AND actif = true{depuis} LIMIT 1",
        params={"num": numero_bl, "sens": sens, **p_depuis}, fetch=True)
    if df is None or df.empty or pd.isna(df["commande"].iloc[0]):
        return ""
    return str(df["commande"].iloc[0])


@cache_lecture(ttl=300)
def bls_desadv_pour_commande(commande: str, sens: str, limite: int = 200) -> list[str]:
    """Numéros de BL annoncés (avis d'expédition) pour une commande de l'ERP,
    les plus récents d'abord. Bien plus précis que la liste par tiers pour
    retrouver un numéro de BL mal lu."""
    if not commande or not commandes_disponibles():
        return []
    s = get_settings()
    depuis, p_depuis = _desadv_depuis(sens)
    df = _run(
        f"SELECT numero_bl FROM {s.pg_schema}.base_desadv "
        f"WHERE upper(commande) = upper(%(c)s) AND sens = %(sens)s "
        f"AND actif = true{depuis} "
        "ORDER BY integrationdate DESC NULLS LAST, numero_bl LIMIT %(lim)s",
        params={"c": commande, "sens": sens, "lim": limite, **p_depuis}, fetch=True)
    return df["numero_bl"].tolist() if df is not None and not df.empty else []


def lire_commandes(sens: str = "", texte: str = "", tiers: str = "",
                   limite: int = 2000) -> pd.DataFrame:
    """Commandes connues de l'ERP (consultation). `texte` cherche dans la
    forme courte et la forme longue ; `tiers` dans le libellé du tiers."""
    colonnes = ["sens", "commande", "commande_longue", "tiers", "last_seen_at"]
    if not commandes_disponibles():
        return pd.DataFrame(columns=colonnes)
    s = get_settings()
    conditions, params = ["c.actif = true"], {"lim": limite}
    if sens:
        conditions.append("c.sens = %(sens)s")
        params["sens"] = sens
    if texte:
        conditions.append("(lower(c.commande) LIKE %(txt)s "
                          "OR lower(c.commande_longue) LIKE %(txt)s)")
        params["txt"] = f"%{texte.lower()}%"
    if tiers:
        conditions.append("lower(COALESCE(t.name, c.tiers_source_key)) LIKE %(tiers)s")
        params["tiers"] = f"%{tiers.lower()}%"
    df = _run(
        f"SELECT c.sens, c.commande, c.commande_longue, "
        f"       COALESCE(t.name, c.tiers_source_key) AS tiers, c.last_seen_at "
        f"FROM {s.pg_schema}.commandes c "
        f"LEFT JOIN {s.pg_schema}.base_tiers t "
        "  ON t.source_key = c.tiers_source_key AND t.actif = true "
        " AND t.type_tiers = CASE c.sens WHEN 'VENTE' THEN 'CLIENT' "
        "                                ELSE 'FOURNISSEUR' END "
        f"WHERE {' AND '.join(conditions)} "
        "ORDER BY c.sens, c.commande DESC LIMIT %(lim)s", params=params, fetch=True)
    return df if df is not None else pd.DataFrame(columns=colonnes)


# ---------------------------------------------------------------------------
# Réglages modifiables depuis l'application (table `parametres`, V003)
# ---------------------------------------------------------------------------
@cache_lecture(ttl=30)
def lire_parametres() -> dict:
    """Réglages enregistrés : `{clé: valeur}`. Dictionnaire vide si la table
    n'existe pas encore (migration V003 non jouée) — l'application et les jobs
    fonctionnent alors sur leurs valeurs par défaut."""
    s = get_settings()
    try:
        df = _run(f"SELECT cle, valeur FROM {s.pg_schema}.parametres", fetch=True)
    except Exception as exc:
        logger.warning("Réglages indisponibles (migration V003 exécutée ?) : %s", exc)
        return {}
    if df is None or df.empty:
        return {}
    return {str(ligne["cle"]): str(ligne["valeur"]) for _, ligne in df.iterrows()}


def parametres_disponibles() -> bool:
    """La table des réglages existe-t-elle (migration V003 jouée) ?"""
    s = get_settings()
    try:
        _run(f"SELECT 1 FROM {s.pg_schema}.parametres LIMIT 1", fetch=True)
        return True
    except Exception:
        return False


def ecrire_parametre(cle: str, valeur: str, utilisateur: str) -> None:
    s = get_settings()
    _run(f"INSERT INTO {s.pg_schema}.parametres (cle, valeur, modifie_par) "
         "VALUES (%(c)s, %(v)s, %(u)s) ON CONFLICT (cle) DO UPDATE SET "
         "valeur = EXCLUDED.valeur, modifie_par = EXCLUDED.modifie_par, "
         "modifie_le = now()",
         params={"c": cle, "v": valeur, "u": utilisateur})
    lire_parametres.clear()


def supprimer_parametre(cle: str) -> None:
    """Retire un réglage : la valeur par défaut s'applique de nouveau."""
    s = get_settings()
    _run(f"DELETE FROM {s.pg_schema}.parametres WHERE cle = %(c)s",
         params={"c": cle})
    lire_parametres.clear()


def amorcer_parametres(valeurs: dict, utilisateur: str) -> int:
    """Enregistre des réglages UNIQUEMENT s'ils sont absents : sert au job
    d'ingestion à faire connaître à l'application la boîte qu'il relève, sans
    jamais écraser ce qui a été réglé dans l'application. Renvoie le nombre de
    clés ajoutées ; 0 (sans erreur) si la table n'existe pas."""
    s = get_settings()
    ajoutees = 0
    try:
        with database.transaction() as tx:
            for cle, valeur in valeurs.items():
                if valeur is None or str(valeur).strip() == "":
                    continue
                ligne = tx.fetch_one(
                    f"INSERT INTO {s.pg_schema}.parametres (cle, valeur, modifie_par) "
                    "VALUES (%(c)s, %(v)s, %(u)s) ON CONFLICT (cle) DO NOTHING "
                    "RETURNING cle",
                    {"c": cle, "v": str(valeur).strip(), "u": utilisateur})
                ajoutees += 1 if ligne else 0
    except Exception as exc:
        logger.warning("Amorçage des réglages impossible : %s", exc)
        return 0
    lire_parametres.clear()
    return ajoutees


def vider_caches_referentiels() -> None:
    """À appeler après un CRUD sur un référentiel (app Administration)."""
    lister_tiers.clear()
    lister_tous_tiers.clear()
    lister_adresses.clear()
    adresses_par_tiers.clear()
    lister_gestionnaires.clear()
    fournisseur_pour_bl.clear()
    bls_desadv_pour_tiers.clear()
    chercher_commande.clear()
    commande_du_desadv.clear()
    bls_desadv_pour_commande.clear()
    # roles_utilisateur n'est pas mis en cache (autorisation toujours fraîche).


# ---------------------------------------------------------------------------
# Référentiels — CRUD générique (app Administration)
# Les tables sont sur liste blanche ; le diff avant/après est calculé sur les
# lignes complètes (tous nos référentiels sont entièrement clés).
# ---------------------------------------------------------------------------
# « colonnes » = colonnes ÉCRITES par le CRUD ; « cles » = clé primaire
# (une ligne est valide si ses colonnes-clés sont renseignées ; les autres
# colonnes écrites peuvent être vides -> NULL). Les colonnes d'affichage seul
# (ex. horodatages DESADV venus de l'ERP) sont gérées par les lectures dédiées.
REFERENTIELS = {
    "tiers": {"table": "base_tiers", "colonnes": ["name", "type_tiers"], "cles": ["name"]},
    "desadv": {"table": "base_desadv", "colonnes": ["numero_bl", "nom_fournisseur", "sens"],
               "cles": ["numero_bl", "sens"]},
    "gestionnaires": {"table": "gestionnaires",
                      "colonnes": ["code_gestionnaire", "nom_affichage", "email"],
                      "cles": ["code_gestionnaire"]},
    "portefeuilles": {"table": "portefeuilles", "colonnes": ["code_gestionnaire", "nom_fournisseur"],
                      "cles": ["code_gestionnaire", "nom_fournisseur"]},
    "adresses": {"table": "adresses", "colonnes": ["adresse"], "cles": ["adresse"]},
    "sites_logistiques": {"table": "sites_logistiques", "colonnes": ["entite", "adresse"],
                          "cles": ["entite", "adresse"]},
    "roles": {"table": "roles_utilisateurs", "colonnes": ["utilisateur", "role"],
              "cles": ["utilisateur", "role"]},
}



def _table_referentiel(nom: str) -> tuple[str, list[str], list[str]]:
    cfg = REFERENTIELS[nom]  # KeyError = bug d'appel, pas une entrée utilisateur
    return f"{get_settings().pg_schema}.{cfg['table']}", cfg["colonnes"], cfg["cles"]


def lire_referentiel(nom: str, filtres: Optional[dict] = None) -> pd.DataFrame:
    table, colonnes, _ = _table_referentiel(nom)
    filtres = {k: v for k, v in (filtres or {}).items() if k in colonnes}
    where = " AND ".join(f"{c} = %({c})s" for c in filtres) or "1=1"
    ordre = ", ".join(colonnes)
    return _run(f"SELECT {', '.join(colonnes)} FROM {table} WHERE {where} ORDER BY {ordre}",
                params=filtres, fetch=True)


def _norme(valeur) -> str:
    """Valeur de cellule -> chaîne comparable ('' pour vide/None/NaN)."""
    if valeur is None:
        return ""
    txt = str(valeur).strip()
    return "" if txt.lower() in ("", "nan", "none", "nat") else txt


def _indexer(df: pd.DataFrame, visibles: list[str], cles_visibles: list[str],
             detecter_doublons: bool = False) -> dict:
    """{ clé -> ligne complète } pour les lignes dont toutes les colonnes-clés
    sont renseignées (lignes incomplètes en cours de saisie ignorées).
    detecter_doublons=True (grille éditée) : refuse deux lignes de même clé."""
    index = {}
    for _, ligne in df.iterrows():
        cle = tuple(_norme(ligne.get(c)) for c in cles_visibles)
        if all(cle):
            if detecter_doublons and cle in index:
                raise ValueError(
                    "Opération refusée : doublon dans la grille pour "
                    f"« {' / '.join(cle)} » (chaque clé doit être unique).")
            index[cle] = tuple(_norme(ligne.get(c)) for c in visibles)
    return index


def sauver_referentiel(nom: str, df_avant: pd.DataFrame, df_apres: pd.DataFrame,
                       valeurs_fixes: Optional[dict] = None,
                       utilisateur: str = "systeme") -> tuple[int, int]:
    """Applique le diff avant/après d'un éditeur de données. Une ligne modifiée
    (même clé, contenu changé) = suppression puis réinsertion. `valeurs_fixes`
    porte les colonnes masquées à l'écran (ex. sens='ACHAT'). df_avant est le
    jeu chargé (éventuellement filtré) : les lignes non chargées ne sont jamais
    touchées. Retourne (nb_ajouts/modifications, nb_suppressions)."""
    table, colonnes, cles = _table_referentiel(nom)
    valeurs_fixes = valeurs_fixes or {}
    visibles = [c for c in colonnes if c not in valeurs_fixes]
    cles_visibles = [c for c in cles if c not in valeurs_fixes]

    avant = _indexer(df_avant, visibles, cles_visibles)
    apres = _indexer(df_apres, visibles, cles_visibles, detecter_doublons=True)

    if nom == "roles":
        admin_index = visibles.index("role")
        if not any(values[admin_index] == "ADMIN_METIER" for values in apres.values()):
            raise ValueError(
                "Opération refusée : au moins un ADMIN_METIER doit rester déclaré. "
                "Les comptes de bootstrap ne remplacent pas ce contrôle."
            )

    cles_a_supprimer = {k for k in avant if k not in apres or apres[k] != avant[k]}
    cles_a_inserer = {k for k in apres if k not in avant or apres[k] != avant[k]}

    try:
        with database.transaction() as tx:
            if nom in {"tiers", "desadv"}:
                for cle in cles_a_supprimer:
                    params = dict(zip(cles_visibles, cle, strict=False)) | valeurs_fixes
                    where = " AND ".join(f"{column} = %({column})s" for column in params)
                    source = tx.fetch_one(
                        f"SELECT source_donnee FROM {table} WHERE {where}",
                        params,
                    )
                    if source and source["source_donnee"] == "ERP":
                        raise ValueError(
                            "Une donnée issue de l'ERP ne peut pas être modifiée ou supprimée "
                            "dans BLDEMAT. Corrigez-la dans le système source."
                        )
            for cle in cles_a_supprimer:
                params = dict(zip(cles_visibles, cle, strict=False)) | valeurs_fixes
                where = " AND ".join(f"{c} = %({c})s" for c in params)
                tx.execute(f"DELETE FROM {table} WHERE {where}", params)
            for cle in cles_a_inserer:
                valeurs = dict(zip(visibles, apres[cle], strict=False))
                params = {c: (v if v != "" else None) for c, v in valeurs.items()} | valeurs_fixes
                cols = ", ".join(params)
                marqueurs = ", ".join(f"%({c})s" for c in params)
                tx.execute(f"INSERT INTO {table} ({cols}) VALUES ({marqueurs})", params)
            if cles_a_supprimer or cles_a_inserer:
                tx.execute(
                    f"INSERT INTO {get_settings().pg_schema}.audit_evenements "
                    "(categorie, action, cible, acteur, details) "
                    "VALUES ('REFERENTIEL', 'MISE_A_JOUR', %(cible)s, %(acteur)s, %(details)s::jsonb)",
                    {
                        "cible": nom,
                        "acteur": utilisateur,
                        "details": json.dumps(
                            {
                                "insertions": len(cles_a_inserer),
                                "suppressions": len(cles_a_supprimer),
                            }
                        ),
                    },
                )
    except psycopg.errors.ForeignKeyViolation:
        raise ValueError(
            "Opération refusée : une valeur est encore référencée ailleurs "
            "(portefeuille, BL...) ou référence une entrée inexistante."
        ) from None
    except psycopg.errors.UniqueViolation:
        raise ValueError(
            "Opération refusée : ce numéro de BL / cette entrée existe déjà "
            "(doublon interdit)."
        ) from None

    vider_caches_referentiels()
    return len(cles_a_inserer), len(cles_a_supprimer)


# ---------------------------------------------------------------------------
# Lectures filtrées des vues (app Administration)
# ---------------------------------------------------------------------------
def lire_desadv(sens: str, numero: str = "", fournisseur: str = "",
                gestionnaire: str = "", date_min: Optional[datetime.date] = None,
                date_max: Optional[datetime.date] = None,
                commande: str = "") -> pd.DataFrame:
    """Avis d'expédition d'un sens (ACHAT/VENTE), avec filtres numéro de BL,
    tiers, gestionnaire (via portefeuille), commande et plage de dates
    d'intégration. Renvoie numero_bl, nom_fournisseur, commande,
    issuedatetime, integrationdate."""
    s = get_settings()
    conditions = ["sens = %(sens)s", "actif = true"]
    params: dict = {"sens": sens}
    if numero:
        conditions.append("lower(numero_bl) LIKE %(num)s")
        params["num"] = f"%{numero.lower()}%"
    if fournisseur:
        conditions.append("lower(nom_fournisseur) LIKE %(frs)s")
        params["frs"] = f"%{fournisseur.lower()}%"
    if gestionnaire:
        conditions.append(
            f"nom_fournisseur IN (SELECT nom_fournisseur FROM {s.pg_schema}.portefeuilles "
            "WHERE code_gestionnaire = ANY(%(gest)s))")
        params["gest"] = _codes(gestionnaire)
    if date_min:
        conditions.append("integrationdate >= %(dmin)s")
        params["dmin"] = date_min
    if date_max:
        conditions.append("integrationdate <= %(dmax)s")
        params["dmax"] = date_max
    if commande and commandes_disponibles():
        conditions.append("lower(commande) LIKE %(cmd)s")
        params["cmd"] = f"%{commande.lower()}%"
    depuis, p_depuis = _desadv_depuis(sens)
    params.update(p_depuis)
    where = " AND ".join(conditions) + depuis
    return _run(
        f"SELECT numero_bl, nom_fournisseur, {_col_commande()} AS commande, "
        "issuedatetime, integrationdate "
        f"FROM {s.pg_schema}.base_desadv WHERE {where} "
        "ORDER BY integrationdate DESC NULLS LAST, numero_bl",
        params=params, fetch=True)


def lire_sites_logistiques(entite: str = "", adresse: str = "") -> pd.DataFrame:
    """Sites logistiques avec filtres entité (tiers) et adresse (contient)."""
    s = get_settings()
    conditions = ["1=1"]
    params: dict = {}
    if entite:
        conditions.append("entite = %(ent)s")
        params["ent"] = entite
    if adresse:
        conditions.append("lower(adresse) LIKE %(adr)s")
        params["adr"] = f"%{adresse.lower()}%"
    where = " AND ".join(conditions)
    return _run(
        f"SELECT entite, adresse FROM {s.pg_schema}.sites_logistiques "
        f"WHERE {where} ORDER BY entite, adresse",
        params=params, fetch=True)


def lire_portefeuilles(gestionnaire: str = "", fournisseur: str = "") -> pd.DataFrame:
    """Portefeuilles avec filtres gestionnaire et fournisseur."""
    s = get_settings()
    conditions = ["1=1"]
    params: dict = {}
    if gestionnaire:
        conditions.append("code_gestionnaire = ANY(%(gest)s)")
        params["gest"] = _codes(gestionnaire)
    if fournisseur:
        conditions.append("lower(nom_fournisseur) LIKE %(frs)s")
        params["frs"] = f"%{fournisseur.lower()}%"
    where = " AND ".join(conditions)
    return _run(
        f"SELECT code_gestionnaire, nom_fournisseur FROM {s.pg_schema}.portefeuilles "
        f"WHERE {where} ORDER BY code_gestionnaire, nom_fournisseur",
        params=params, fetch=True)


# ---------------------------------------------------------------------------
# Scans reçus du copieur — file d'attente du pipeline
# ---------------------------------------------------------------------------
STATUT_SCAN_RECU = "RECU"
STATUT_SCAN_EN_ANALYSE = "EN_ANALYSE"
STATUT_SCAN_AUTO = "TRAITE_AUTO"
STATUT_SCAN_A_VALIDER = "A_VALIDER"
STATUT_SCAN_VALIDE = "VALIDE"
STATUT_SCAN_REJETE = "REJETE"
STATUT_SCAN_ERREUR = "ERREUR"
# Lots de plusieurs bordereaux (migration V002).
STATUT_SCAN_A_DECOUPER = "A_DECOUPER"   # découpage à confirmer par un humain
STATUT_SCAN_DECOUPE = "DECOUPE"         # lot réparti en scans fils

# Colonnes légères : la grille de supervision ne charge jamais le PDF.
_COLONNES_SCAN = (
    "id, message_id, source, expediteur, destinataire, objet, nom_fichier, "
    "taille_octets, nb_pages, sens, recu_le, ingere_le, statut, confiance, "
    "motif_validation, id_bl, verrouille_par, verrouille_le, analyse_le, "
    "traite_le, traite_par, tentatives, erreur, id_parent, page_debut, page_fin"
)


def verifier_schema_multi_bl() -> None:
    """Échoue avec un message clair si la migration V002 n'a pas été jouée.

    Sans elle, la première requête sur la file lèverait un « column id_parent
    does not exist » très loin de sa cause."""
    s = get_settings()
    try:
        _run(f"SELECT id_parent, page_debut, page_fin, decoupage "
             f"FROM {s.pg_schema}.scans_recus LIMIT 0", fetch=True)
    except Exception as exc:
        raise RuntimeError(
            "La table scans_recus n'a pas les colonnes des lots multi-BL : "
            "exécutez sql/migrations/V002__scans_multi_bl.sql dans l'éditeur "
            f"SQL Lakebase ({type(exc).__name__} : {exc})") from exc


def enregistrer_scan(message_id: str, source: str, expediteur: str,
                     destinataire: str, objet: str, nom_fichier: str,
                     contenu: bytes, nb_pages: Optional[int], sens: str,
                     recu_le: datetime.datetime) -> Optional[int]:
    """Dépose un scan dans la file. Renvoie son id, ou None si déjà présent.

    `message_id` est UNIQUE : c'est l'idempotence de tout le pipeline. Un mail
    livré deux fois, une relève rejouée ou un job relancé ne produisent qu'une
    seule ligne — et le None permet à l'appelant de le journaliser sans en
    faire une erreur."""
    s = get_settings()
    with database.transaction() as tx:
        ligne = tx.fetch_one(
            f"INSERT INTO {s.pg_schema}.scans_recus "
            "(message_id, source, expediteur, destinataire, objet, nom_fichier, "
            " contenu, taille_octets, nb_pages, sens, recu_le) "
            "VALUES (%(mid)s, %(src)s, %(exp)s, %(dest)s, %(obj)s, %(nom)s, "
            "        %(c)s, %(taille)s, %(pages)s, %(sens)s, %(recu)s) "
            "ON CONFLICT (message_id) DO NOTHING RETURNING id",
            {"mid": message_id, "src": source, "exp": expediteur or None,
             "dest": destinataire or None, "obj": objet or None,
             "nom": nom_fichier, "c": contenu, "taille": len(contenu),
             "pages": nb_pages, "sens": sens, "recu": recu_le})
    return int(ligne["id"]) if ligne else None


def prendre_scans_a_analyser(limite: int = 20) -> list[dict]:
    """Réserve des scans pour analyse et renvoie leur PDF.

    `FOR UPDATE SKIP LOCKED` puis passage en EN_ANALYSE dans la même
    transaction : deux exécutions simultanées du job ne traitent jamais le
    même scan, et un job interrompu laisse le scan en EN_ANALYSE — repris
    ensuite par la maintenance."""
    s = get_settings()
    with database.transaction() as tx:
        candidats = tx.fetch_dataframe(
            f"SELECT id FROM {s.pg_schema}.scans_recus "
            "WHERE statut = 'RECU' ORDER BY recu_le LIMIT %(lim)s "
            "FOR UPDATE SKIP LOCKED", {"lim": limite})
        if candidats is None or candidats.empty:
            return []
        ids = [int(x) for x in candidats["id"].tolist()]
        tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus "
            "SET statut = 'EN_ANALYSE', analyse_le = now(), "
            "    tentatives = tentatives + 1 "
            "WHERE id = ANY(%(ids)s)", {"ids": ids})
        lignes = tx.fetch_dataframe(
            f"SELECT id, contenu, sens, nb_pages, recu_le, nom_fichier, "
            f"expediteur, id_parent, decoupage FROM {s.pg_schema}.scans_recus "
            "WHERE id = ANY(%(ids)s) ORDER BY recu_le, id", {"ids": ids})
    return [{**ligne, "contenu": bytes(ligne["contenu"]),
             # pandas rend NaN pour un entier absent : on normalise en None.
             "id_parent": (None if pd.isna(ligne["id_parent"])
                           else int(ligne["id_parent"])),
             "decoupage": ligne["decoupage"] if isinstance(
                 ligne["decoupage"], dict) else {}}
            for ligne in lignes.to_dict("records")]


# ---------------------------------------------------------------------------
# Lots de plusieurs bordereaux
# ---------------------------------------------------------------------------
def enregistrer_decoupage(scan_id: int, decoupage_json: dict, *,
                          statut: str = "", motif: str = "",
                          nb_pages: Optional[int] = None) -> None:
    """Trace du découpage sur le lot (fiches des pages, coupes, incertitudes).

    Avec `statut=A_DECOUPER`, le lot part en confirmation humaine ; sans
    statut, seule la trace est écrite (lot d'un seul BL, traité dans la foulée).
    """
    s = get_settings()
    _run(
        f"UPDATE {s.pg_schema}.scans_recus SET decoupage = %(d)s::jsonb, "
        "statut = COALESCE(NULLIF(%(st)s, ''), statut), "
        "motif_validation = COALESCE(NULLIF(%(motif)s, ''), motif_validation), "
        "nb_pages = COALESCE(%(pages)s, nb_pages), "
        "verrouille_par = NULL, verrouille_le = NULL "
        "WHERE id = %(id)s",
        params={"id": scan_id, "st": statut, "motif": motif, "pages": nb_pages,
                "d": json.dumps(decoupage_json, ensure_ascii=False, default=str)})


def creer_segments(parent_id: int, charges: list[dict], utilisateur: str,
                   decoupage_json: Optional[dict] = None) -> list[int]:
    """Répartit un lot en scans fils — un par bordereau — en UNE transaction.

    Chaque fils reprend les métadonnées du lot (sens, expéditeur, date de
    réception) et entre dans la file à l'état RECU : il sera analysé comme
    n'importe quel scan d'un seul BL. Le lot passe à DECOUPE.

    Idempotent : la clé d'un fils dérive de celle du lot et de ses pages. Un
    job interrompu puis relancé ne recrée pas les fils déjà présents.
    Renvoie les ids des fils insérés."""
    if not charges:
        raise ValueError("Un découpage doit contenir au moins un groupe.")
    s = get_settings()
    with database.transaction() as tx:
        parent = tx.fetch_one(
            f"SELECT id, message_id, source, expediteur, destinataire, objet, "
            f"nom_fichier, sens, recu_le, statut, id_parent "
            f"FROM {s.pg_schema}.scans_recus WHERE id = %(id)s FOR UPDATE",
            {"id": parent_id})
        if parent is None:
            raise ValueError(f"Scan {parent_id} introuvable.")
        if parent["id_parent"] is not None:
            raise ValueError("Un groupe issu d'un lot ne se redécoupe pas.")
        if parent["statut"] not in (STATUT_SCAN_EN_ANALYSE, STATUT_SCAN_A_DECOUPER):
            raise ValueError(
                f"Le lot n'est plus à découper (statut {parent['statut']}).")
        base, extension = parent["nom_fichier"], ""
        if base.lower().endswith(".pdf"):
            base, extension = base[:-4], base[-4:]
        ids = []
        for charge in charges:
            debut, fin = int(charge["page_debut"]), int(charge["page_fin"])
            etendue = f"p. {debut}" if debut == fin else f"p. {debut}-{fin}"
            cle_pages = f"p{debut}-{fin}"
            # Pages déplacées par un gestionnaire : le groupe n'est pas une
            # suite de pages. Son nom et sa clé d'idempotence les énumèrent ;
            # `page_debut` / `page_fin` en restent la première et la dernière.
            if charge.get("consecutif") is False and charge.get("libelle_pages"):
                etendue = f"p. {charge['libelle_pages']}"
                cle_pages = "p" + str(charge["libelle_pages"]).replace(" ", "")
            ligne = tx.fetch_one(
                f"INSERT INTO {s.pg_schema}.scans_recus "
                "(message_id, source, expediteur, destinataire, objet, "
                " nom_fichier, contenu, taille_octets, nb_pages, sens, recu_le, "
                " id_parent, page_debut, page_fin, decoupage) "
                "VALUES (%(mid)s, %(src)s, %(exp)s, %(dest)s, %(obj)s, %(nom)s, "
                "        %(c)s, %(taille)s, %(pages)s, %(sens)s, %(recu)s, "
                "        %(parent)s, %(debut)s, %(fin)s, %(d)s::jsonb) "
                "ON CONFLICT (message_id) DO NOTHING RETURNING id",
                {"mid": f"{parent['message_id']}#{cle_pages}",
                 "src": parent["source"], "exp": parent["expediteur"],
                 "dest": parent["destinataire"], "obj": parent["objet"],
                 "nom": f"{base} [{etendue}]{extension}",
                 "c": charge["contenu"], "taille": len(charge["contenu"]),
                 "pages": charge.get("nb_pages"), "sens": parent["sens"],
                 "recu": parent["recu_le"], "parent": parent_id,
                 "debut": debut, "fin": fin,
                 "d": json.dumps(charge.get("decoupage") or {},
                                 ensure_ascii=False, default=str)})
            if ligne:
                ids.append(int(ligne["id"]))
        tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus SET statut = 'DECOUPE', "
            "traite_le = now(), traite_par = %(par)s, "
            "decoupage = COALESCE(%(d)s::jsonb, decoupage), "
            "motif_validation = NULL, erreur = NULL, "
            "verrouille_par = NULL, verrouille_le = NULL WHERE id = %(id)s",
            {"id": parent_id, "par": utilisateur,
             "d": json.dumps(decoupage_json, ensure_ascii=False, default=str)
                  if decoupage_json is not None else None})
    return ids


def segments_du_lot(parent_id: int) -> pd.DataFrame:
    """Les scans fils d'un lot, dans l'ordre des pages (sans leur PDF)."""
    s = get_settings()
    return _run(
        f"SELECT {_COLONNES_SCAN}, decoupage FROM {s.pg_schema}.scans_recus "
        "WHERE id_parent = %(id)s ORDER BY page_debut",
        params={"id": parent_id}, fetch=True)


def bl_issus_du_lot(parent_id: int) -> pd.DataFrame:
    """BL créés à partir des bordereaux d'un lot : numéro, tiers, origine, et
    s'ils ont été retouchés à la main depuis (`modifie_par`)."""
    s = get_settings()
    df = _run(
        f"SELECT DISTINCT b.id_bl, b.numero_bl, b.nom_fournisseur, b.origine, "
        "b.modifie_par, b.modifie_le, b.est_supprime "
        f"FROM {s.pg_schema}.scans_recus f "
        f"JOIN {s.pg_schema}.suivi_bl b ON b.id_bl = f.id_bl "
        "WHERE f.id_parent = %(id)s ORDER BY b.numero_bl",
        params={"id": parent_id}, fetch=True)
    return df if df is not None else pd.DataFrame(
        columns=["id_bl", "numero_bl", "nom_fournisseur", "origine",
                 "modifie_par", "modifie_le", "est_supprime"])


def rouvrir_decoupage(parent_id: int, utilisateur: str,
                      supprimer_bl: bool = False) -> str:
    """Annule le découpage d'un lot pour le refaire.

    Les groupes sont supprimés et le lot revient en confirmation. Renvoie une
    chaîne vide en cas de succès, sinon la raison du refus.

    Si des BL ont déjà été créés à partir du lot, il faut `supprimer_bl=True` :
    ils sont alors supprimés DÉFINITIVEMENT (et non logiquement, ce qui
    laisserait leur numéro réservé et empêcherait de les recréer), dans la même
    transaction. Deux garde-fous, pour ne jamais effacer un travail sans le
    dire :

    * un BL retouché à la main depuis sa création bloque l'opération ;
    * un BL auquel des pages d'un AUTRE scan ont été ajoutées aussi.

    Un BL que quelqu'un a déjà supprimé depuis la vue BL ne bloque pas."""
    s = get_settings()
    with database.transaction() as tx:
        parent = tx.fetch_one(
            f"SELECT statut, length(contenu) AS taille "
            f"FROM {s.pg_schema}.scans_recus WHERE id = %(id)s FOR UPDATE",
            {"id": parent_id})
        if parent is None or parent["statut"] != STATUT_SCAN_DECOUPE:
            return "Ce lot n'est pas dans l'état « découpé »."
        if int(parent["taille"] or 0) <= 1:
            return ("Le PDF du lot a été purgé (délai de conservation "
                    "dépassé) : il ne peut plus être redécoupé.")
        fils = tx.fetch_dataframe(
            f"SELECT id, statut, id_bl FROM {s.pg_schema}.scans_recus "
            "WHERE id_parent = %(id)s FOR UPDATE", {"id": parent_id})
        ids_bl: list[str] = []
        for _, ligne in (fils.iterrows() if fils is not None else []):
            if ligne["statut"] == STATUT_SCAN_EN_ANALYSE:
                return ("Le pipeline analyse ce lot en ce moment : réessayez "
                        "dans quelques minutes.")
            if not pd.isna(ligne["id_bl"]) and ligne["id_bl"] not in ids_bl:
                ids_bl.append(str(ligne["id_bl"]))
        if ids_bl and not supprimer_bl:
            return ("Un BL a déjà été créé à partir de ce lot : le redécouper "
                    "suppose de supprimer ce BL.")
        if ids_bl:
            bls = tx.fetch_dataframe(
                f"SELECT id_bl, numero_bl, modifie_par, est_supprime "
                f"FROM {s.pg_schema}.suivi_bl WHERE id_bl = ANY(%(ids)s) FOR UPDATE",
                {"ids": ids_bl})
            for _, bl in bls.iterrows():
                if bool(bl["est_supprime"]):
                    continue
                if isinstance(bl["modifie_par"], str) and bl["modifie_par"].strip():
                    return (f"Le BL « {bl['numero_bl']} » a été modifié par "
                            f"{bl['modifie_par']} depuis sa création : il n'est "
                            "pas supprimé automatiquement. Supprimez-le d'abord "
                            "depuis la vue BL si vous voulez redécouper ce lot.")
            ailleurs = tx.fetch_one(
                f"SELECT count(*) AS n FROM {s.pg_schema}.scans_recus "
                "WHERE id_bl = ANY(%(ids)s) "
                "AND id_parent IS DISTINCT FROM %(id)s AND id <> %(id)s",
                {"ids": ids_bl, "id": parent_id})
            if ailleurs and int(ailleurs["n"] or 0):
                return ("Des pages d'un autre scan ont été ajoutées à l'un des "
                        "BL de ce lot : il ne peut pas être supprimé "
                        "automatiquement.")
        # Les fils d'abord : ils référencent les BL.
        tx.execute(f"DELETE FROM {s.pg_schema}.scans_recus "
                   "WHERE id_parent = %(id)s", {"id": parent_id})
        if ids_bl:
            for _, bl in bls.iterrows():
                _auditer_tx(tx, str(bl["id_bl"]), "SUPPRESSION_DEFINITIVE",
                            utilisateur, avant=bl["numero_bl"],
                            apres=f"redécoupage du lot {parent_id}")
            tx.execute(f"DELETE FROM {s.pg_schema}.pieces_jointes_bl "
                       "WHERE id_bl = ANY(%(ids)s)", {"ids": ids_bl})
            tx.execute(f"DELETE FROM {s.pg_schema}.suivi_bl "
                       "WHERE id_bl = ANY(%(ids)s)", {"ids": ids_bl})
        tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus SET statut = 'A_DECOUPER', "
            "motif_validation = %(motif)s, traite_le = NULL, "
            "verrouille_par = %(u)s, verrouille_le = now() WHERE id = %(id)s",
            {"id": parent_id, "u": utilisateur,
             "motif": (f"Découpage rouvert par {utilisateur}"
                       + (f" ({len(ids_bl)} BL supprimé(s))." if ids_bl else "."))})
    return ""


def bl_existant(numero_bl: str, type_operation: str) -> Optional[dict]:
    """Le BL qui porte déjà ce numéro dans le sens de l'opération, ou None.
    Renvoie id_bl, numero_bl, nom_fournisseur, est_supprime et nb_pages."""
    s = get_settings()
    df = _run(
        f"SELECT b.id_bl, b.numero_bl, b.nom_fournisseur, b.est_supprime, "
        f"(SELECT count(*) FROM {s.pg_schema}.pieces_jointes_bl p "
        "  WHERE p.id_bl = b.id_bl) AS nb_pages "
        f"FROM {s.pg_schema}.suivi_bl b "
        "WHERE upper(b.numero_bl) = upper(%(num)s) AND b.sens = %(sens)s LIMIT 1",
        params={"num": (numero_bl or "").strip(),
                "sens": sens_operation(type_operation)}, fetch=True)
    if df is None or df.empty:
        return None
    ligne = df.iloc[0]
    return {"id_bl": str(ligne["id_bl"]), "numero_bl": str(ligne["numero_bl"]),
            "nom_fournisseur": ligne["nom_fournisseur"],
            "est_supprime": bool(ligne["est_supprime"]),
            "nb_pages": int(ligne["nb_pages"] or 0)}


def ajouter_pages_au_bl(scan_id: int, id_bl: str, pages: list[bytes],
                        utilisateur: str) -> int:
    """Ajoute les pages d'un scan à la SUITE d'un BL existant, puis clôt le
    scan sur ce BL — en une transaction.

    Cas d'usage : un bordereau coupé en deux par erreur, dont la première
    moitié a déjà donné un BL. Les pages rejoignent ce BL au lieu de buter sur
    « numéro déjà enregistré ». Le BL n'est pas marqué « modifié à la main » :
    il reste supprimable si le lot est redécoupé. Renvoie le nombre de pages
    ajoutées."""
    s = get_settings()
    if not pages:
        raise ValueError("Aucune page à ajouter.")
    with database.transaction() as tx:
        bl = tx.fetch_one(
            f"SELECT id_bl, numero_bl, est_supprime FROM {s.pg_schema}.suivi_bl "
            "WHERE id_bl = %(id)s FOR UPDATE", {"id": id_bl})
        if bl is None:
            raise ValueError("Ce BL n'existe plus.")
        if bl["est_supprime"]:
            raise ValueError(f"Le BL « {bl['numero_bl']} » est supprimé : "
                             "restaurez-le avant d'y ajouter des pages.")
        scan = tx.fetch_one(
            f"SELECT statut FROM {s.pg_schema}.scans_recus "
            "WHERE id = %(id)s FOR UPDATE", {"id": scan_id})
        if scan is None or scan["statut"] != STATUT_SCAN_A_VALIDER:
            raise ValueError("Ce scan n'est plus à valider.")
        suivant = tx.fetch_one(
            f"SELECT COALESCE(max(index_page), -1) + 1 AS n "
            f"FROM {s.pg_schema}.pieces_jointes_bl WHERE id_bl = %(id)s",
            {"id": id_bl})
        depart = int(suivant["n"])
        for decalage, image in enumerate(pages):
            if len(image) > s.max_image_bytes:
                raise ValueError(
                    f"La page {decalage + 1} dépasse la taille autorisée "
                    f"({len(image)} > {s.max_image_bytes} octets).")
            tx.execute(
                f"INSERT INTO {s.pg_schema}.pieces_jointes_bl "
                "(id_photo, id_bl, contenu, sha256, taille_octets, "
                " content_type, index_page) "
                "VALUES (%(idp)s, %(idb)s, %(c)s, %(sha)s, %(taille)s, "
                "        'image/jpeg', %(idx)s)",
                {"idp": str(uuid.uuid4()), "idb": id_bl, "c": image,
                 "sha": hashlib.sha256(image).hexdigest(),
                 "taille": len(image), "idx": depart + decalage})
        _auditer_tx(tx, id_bl, "AJOUT_PAGES", utilisateur,
                    apres=f"{len(pages)} page(s) du scan {scan_id}")
        tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus SET statut = %(st)s, "
            "id_bl = %(bl)s, traite_par = %(u)s, traite_le = now(), "
            "motif_validation = %(motif)s, verrouille_par = NULL, "
            "verrouille_le = NULL WHERE id = %(id)s",
            {"st": STATUT_SCAN_VALIDE, "bl": id_bl, "u": utilisateur,
             "id": scan_id,
             "motif": f"Pages ajoutées au BL « {bl['numero_bl']} »."})
    return len(pages)


def stats_lots(depuis: datetime.date) -> dict:
    """Compteurs propres aux lots : scans physiques reçus du copieur, lots de
    plusieurs BL, bordereaux qui en sont issus."""
    s = get_settings()
    df = _run(
        f"SELECT count(*) FILTER (WHERE id_parent IS NULL) AS scans, "
        "count(*) FILTER (WHERE statut IN ('DECOUPE', 'A_DECOUPER')) AS lots, "
        "count(*) FILTER (WHERE id_parent IS NOT NULL) AS issus "
        f"FROM {s.pg_schema}.scans_recus WHERE recu_le >= %(d)s",
        params={"d": depuis}, fetch=True)
    if df is None or df.empty:
        return {"scans": 0, "lots": 0, "issus": 0}
    return {cle: int(df[cle].iloc[0] or 0) for cle in ("scans", "lots", "issus")}


def cloturer_scan(scan_id: int, statut: str, *, confiance: str = "",
                  motif: str = "", extraction_json: Optional[dict] = None,
                  id_bl: Optional[str] = None, nb_pages: Optional[int] = None,
                  traite_par: str = "", erreur: str = "") -> None:
    """Fin de traitement d'un scan : statut, verdict et traces."""
    s = get_settings()
    _run(
        f"UPDATE {s.pg_schema}.scans_recus SET statut = %(st)s, "
        "confiance = %(conf)s, motif_validation = %(motif)s, "
        "extraction = COALESCE(%(ex)s::jsonb, extraction), "
        "id_bl = COALESCE(%(bl)s, id_bl), "
        "nb_pages = COALESCE(%(pages)s, nb_pages), "
        "traite_le = CASE WHEN %(st)s IN ('TRAITE_AUTO', 'VALIDE', 'REJETE') "
        "                 THEN now() ELSE traite_le END, "
        "traite_par = COALESCE(NULLIF(%(par)s, ''), traite_par), "
        "erreur = NULLIF(%(err)s, ''), "
        "verrouille_par = NULL, verrouille_le = NULL "
        "WHERE id = %(id)s",
        params={"id": scan_id, "st": statut, "conf": confiance or None,
                "motif": motif or None,
                "ex": json.dumps(extraction_json, ensure_ascii=False, default=str)
                      if extraction_json is not None else None,
                "bl": id_bl, "pages": nb_pages, "par": traite_par,
                "err": erreur})


def lister_scans(statuts: Optional[list[str]] = None, sens: str = "",
                 date_min: Optional[datetime.date] = None,
                 date_max: Optional[datetime.date] = None,
                 limite: int = 300) -> pd.DataFrame:
    """Catalogue des scans, **sans le PDF** (colonne lourde chargée à la
    demande par `telecharger_scan`)."""
    s = get_settings()
    conditions, params = ["true"], {"lim": limite}
    if statuts:
        conditions.append("statut = ANY(%(st)s)")
        params["st"] = list(statuts)
    if sens:
        conditions.append("sens = %(sens)s")
        params["sens"] = sens
    if date_min:
        conditions.append("recu_le >= %(dmin)s")
        params["dmin"] = date_min
    if date_max:
        conditions.append("recu_le < %(dmax)s")
        params["dmax"] = date_max + datetime.timedelta(days=1)
    return _run(
        f"SELECT {_COLONNES_SCAN}, extraction, decoupage "
        f"FROM {s.pg_schema}.scans_recus WHERE {' AND '.join(conditions)} "
        "ORDER BY recu_le DESC LIMIT %(lim)s", params=params, fetch=True)


def telecharger_scan(scan_id: int) -> Optional[dict]:
    """PDF et métadonnées d'un scan, ou None s'il n'existe plus."""
    s = get_settings()
    with database.transaction() as tx:
        ligne = tx.fetch_one(
            f"SELECT {_COLONNES_SCAN}, extraction, decoupage, contenu "
            f"FROM {s.pg_schema}.scans_recus WHERE id = %(id)s", {"id": scan_id})
    if ligne is None:
        return None
    ligne["contenu"] = bytes(ligne["contenu"])
    return ligne


def verrouiller_scan(scan_id: int, utilisateur: str,
                     expiration_minutes: int = 60) -> bool:
    """Prise en charge exclusive d'un scan à valider ou d'un lot à découper.

    Renvoie False si un autre gestionnaire l'a déjà pris et que son verrou
    n'a pas expiré — l'appelant affiche alors un message plutôt que d'ouvrir
    un écran de validation concurrent."""
    s = get_settings()
    with database.transaction() as tx:
        touchees = tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus "
            "SET verrouille_par = %(u)s, verrouille_le = now() "
            "WHERE id = %(id)s AND statut IN ('A_VALIDER', 'A_DECOUPER') "
            "  AND (verrouille_par IS NULL OR verrouille_par = %(u)s "
            "       OR verrouille_le < now() - make_interval(mins => %(exp)s))",
            {"id": scan_id, "u": utilisateur, "exp": expiration_minutes})
    return touchees > 0


def liberer_scan(scan_id: int) -> None:
    s = get_settings()
    _run(f"UPDATE {s.pg_schema}.scans_recus "
         "SET verrouille_par = NULL, verrouille_le = NULL WHERE id = %(id)s",
         params={"id": scan_id})


def purger_contenu_scans(jours: int) -> int:
    """Libère le PDF des scans terminés depuis plus de `jours`.

    La ligne (traces, extraction, lien vers le BL) est CONSERVÉE : seule la
    colonne lourde est vidée. Les images des pages restent attachées au BL."""
    s = get_settings()
    with database.transaction() as tx:
        return tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus SET contenu = ''::bytea, "
            "taille_octets = 1 "
            "WHERE statut IN ('TRAITE_AUTO', 'VALIDE', 'REJETE', 'DECOUPE') "
            "  AND traite_le < now() - make_interval(days => %(j)s) "
            "  AND length(contenu) > 1", {"j": jours})


# Libellés des statuts d'un scan, tels qu'un utilisateur les lit.
LIBELLES_STATUT_SCAN = {
    "RECU": "⏳ En attente d'analyse",
    "EN_ANALYSE": "⚙️ Analyse en cours",
    "TRAITE_AUTO": "✅ BL créé automatiquement",
    "A_VALIDER": "🟠 À valider",
    "VALIDE": "✅ BL créé après validation",
    "REJETE": "🗑️ Écarté",
    "ERREUR": "🔴 En erreur",
    "A_DECOUPER": "✂️ Lot à découper",
    "DECOUPE": "📑 Lot découpé",
}


def libelle_statut_scan(statut) -> str:
    return LIBELLES_STATUT_SCAN.get(str(statut), str(statut))


@cache_lecture(ttl=15)
def compteurs_file() -> dict:
    """Ce qui attend dans la file, par sens et par statut — pour les pastilles
    de la navigation : `{(sens, statut): nombre}`."""
    s = get_settings()
    df = _run(
        f"SELECT sens, statut, count(*) AS n FROM {s.pg_schema}.scans_recus "
        "WHERE statut IN ('RECU', 'EN_ANALYSE', 'A_VALIDER', 'A_DECOUPER', 'ERREUR') "
        "GROUP BY sens, statut", fetch=True)
    if df is None or df.empty:
        return {}
    return {(str(l["sens"]), str(l["statut"])): int(l["n"]) for _, l in df.iterrows()}


def prendre_scans_a_rattraper(sens: str, acteur: str, limite: int = 50,
                              expiration_minutes: int = 60) -> list[int]:
    """Réserve les scans « à valider » dont l'avis d'expédition est ARRIVÉ
    depuis leur analyse, et renvoie leurs identifiants.

    Un scan est retenu si le numéro de BL lu à l'analyse correspond
    aujourd'hui à un avis d'expédition actif du même sens. Sont écartés : les
    scans qu'un gestionnaire a ouverts (verrou non expiré), ceux dont le PDF a
    été purgé et ceux qui ont déjà un BL. Les lots à découper ne sont pas
    concernés (statut différent).

    Les scans retenus sont verrouillés au nom de `acteur` dans la même
    transaction (`FOR UPDATE SKIP LOCKED`) : deux exécutions simultanées ne
    rattrapent jamais le même scan, et un gestionnaire ne peut pas l'ouvrir
    pendant ce temps. L'appelant libère le verrou (`liberer_scan`) ou clôt le
    scan."""
    s = get_settings()
    depuis, p_depuis = _desadv_depuis(sens, "d.")
    with database.transaction() as tx:
        candidats = tx.fetch_dataframe(
            f"SELECT sc.id FROM {s.pg_schema}.scans_recus sc "
            "WHERE sc.statut = 'A_VALIDER' AND sc.sens = %(sens)s "
            "  AND sc.id_bl IS NULL AND length(sc.contenu) > 1 "
            "  AND (sc.verrouille_par IS NULL "
            "       OR sc.verrouille_le < now() - make_interval(mins => %(exp)s)) "
            "  AND btrim(COALESCE(sc.extraction->>'numero_bl', '')) <> '' "
            f"  AND EXISTS (SELECT 1 FROM {s.pg_schema}.base_desadv d "
            "              WHERE upper(d.numero_bl) = "
            "                    upper(btrim(sc.extraction->>'numero_bl')) "
            f"                AND d.sens = sc.sens AND d.actif = true{depuis}) "
            # Numéro déjà pris par un BL : la décision refuserait de toute
            # façon, inutile de recharger le PDF à chaque passage.
            f"  AND NOT EXISTS (SELECT 1 FROM {s.pg_schema}.suivi_bl b "
            "                  WHERE upper(b.numero_bl) = "
            "                        upper(btrim(sc.extraction->>'numero_bl')) "
            "                    AND b.sens = sc.sens) "
            "ORDER BY sc.recu_le LIMIT %(lim)s FOR UPDATE OF sc SKIP LOCKED",
            {"sens": sens, "lim": limite, "exp": expiration_minutes, **p_depuis})
        if candidats is None or candidats.empty:
            return []
        ids = [int(x) for x in candidats["id"].tolist()]
        tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus "
            "SET verrouille_par = %(u)s, verrouille_le = now() "
            "WHERE id = ANY(%(ids)s)", {"ids": ids, "u": acteur})
    return ids


def remettre_en_file(scan_id: int, utilisateur: str) -> bool:
    """Renvoie un scan en erreur ou écarté dans la file d'analyse. Refusé si
    son PDF a été purgé ou s'il a déjà donné un BL. Renvoie True si fait."""
    s = get_settings()
    with database.transaction() as tx:
        ligne = tx.fetch_one(
            f"UPDATE {s.pg_schema}.scans_recus SET statut = 'RECU', erreur = NULL, "
            "motif_validation = %(motif)s, traite_le = NULL, traite_par = NULL, "
            "verrouille_par = NULL, verrouille_le = NULL "
            "WHERE id = %(id)s AND statut IN ('ERREUR', 'REJETE') "
            "AND id_bl IS NULL AND length(contenu) > 1 RETURNING id",
            {"id": scan_id, "motif": f"Remis en file par {utilisateur}."})
    compteurs_file.clear()
    return ligne is not None


def stats_scans(depuis: datetime.date) -> dict:
    """Compteurs par statut depuis une date — supervision du pipeline."""
    s = get_settings()
    df = _run(
        f"SELECT statut, count(*) AS n FROM {s.pg_schema}.scans_recus "
        "WHERE recu_le >= %(d)s GROUP BY statut", params={"d": depuis},
        fetch=True)
    if df is None or df.empty:
        return {}
    return {str(ligne["statut"]): int(ligne["n"]) for _, ligne in df.iterrows()}


def dernier_scan_recu() -> Optional[datetime.datetime]:
    """Horodatage du dernier scan ingéré — sert à détecter un pipeline muet,
    panne bien plus dangereuse qu'une erreur bruyante."""
    s = get_settings()
    df = _run(f"SELECT max(recu_le) AS dernier FROM {s.pg_schema}.scans_recus",
              fetch=True)
    if df is None or df.empty or pd.isna(df["dernier"].iloc[0]):
        return None
    return df["dernier"].iloc[0]


def liberer_scans_abandonnes(heures: int) -> int:
    """Remet en file les scans bloqués : verrou de validation oublié, ou
    analyse interrompue par un job tué en cours d'exécution."""
    s = get_settings()
    with database.transaction() as tx:
        verrous = tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus "
            "SET verrouille_par = NULL, verrouille_le = NULL "
            "WHERE statut IN ('A_VALIDER', 'A_DECOUPER') "
            "  AND verrouille_le IS NOT NULL "
            "  AND verrouille_le < now() - make_interval(hours => %(h)s)",
            {"h": heures})
        analyses = tx.execute(
            f"UPDATE {s.pg_schema}.scans_recus SET statut = 'RECU' "
            "WHERE statut = 'EN_ANALYSE' "
            "  AND analyse_le < now() - make_interval(hours => %(h)s)",
            {"h": heures})
    return verrous + analyses


# ---------------------------------------------------------------------------
# Tableau de bord (agrégats calculés côté app pour l'interactivité)
# ---------------------------------------------------------------------------
def lire_bl_pour_dashboard(date_min: Optional[datetime.date] = None,
                           date_max: Optional[datetime.date] = None) -> pd.DataFrame:
    """BL non supprimés (colonnes utiles au tableau de bord), filtrés sur la
    date d'opération. Les agrégats/KPI sont calculés dans l'app."""
    s = get_settings()
    conditions = [
        "(est_supprime IS NULL OR est_supprime = false)",
        "document_statut = 'COMPLET'",
    ]
    params: dict = {}
    if date_min:
        conditions.append("date_reception >= %(dmin)s")
        params["dmin"] = date_min
    if date_max:
        conditions.append("date_reception <= %(dmax)s")
        params["dmax"] = date_max
    where = " AND ".join(conditions)
    return _run(
        f"SELECT id_bl, numero_bl, date_reception, type_operation, "
        f"statut_bl, nom_fournisseur, saisie_le "
        f"FROM {s.pg_schema}.suivi_bl WHERE {where}",
        params=params, fetch=True)


# ---------------------------------------------------------------------------
# Création d'un BL
# ---------------------------------------------------------------------------
def numero_bl_disponible(numero_bl: str, type_operation: str) -> bool:
    """Un numéro est unique par sens ACHAT/VENTE, suppression logique incluse."""
    s = get_settings()
    sens = sens_operation(type_operation)
    df = _run(
        f"SELECT 1 FROM {s.pg_schema}.suivi_bl "
        "WHERE upper(numero_bl) = upper(%(num)s) AND sens = %(sens)s LIMIT 1",
        params={"num": numero_bl, "sens": sens},
        fetch=True,
    )
    return df is None or df.empty


def creer_bl_depuis_scan(id_bl: str, numero_bl: str, nom_fournisseur: str,
                         type_operation: str, utilisateur: str,
                         pages: list[bytes], origine: str,
                         date_reception: Optional[datetime.date] = None,
                         commande: str = "") -> None:
    """Crée un BL COMPLET avec toutes ses pages, **en une seule transaction**.

    Contrairement à la saisie interactive (insertion, puis pages, puis
    finalisation — chaque étape reprenable si l'opérateur revient), un
    traitement automatisé n'a personne pour reprendre la main : soit le BL
    existe entièrement, soit il n'existe pas du tout. Un BROUILLON sans pages
    laissé par un job interrompu polluerait durablement les indicateurs.

    `origine` ∈ SCAN_AUTO (créé par le pipeline) | SCAN_RATTRAPE (créé par le
    pipeline une fois l'avis d'expédition arrivé) | SCAN_VALIDE (après
    validation humaine) | MANUEL. `commande` est facultative. Lève ValueError
    si le numéro existe déjà.
    """
    s = get_settings()
    numero_bl = normalize_bl_number(numero_bl)
    avec_commande = commandes_disponibles()
    # Le suffixe de livraison d'une commande PO (-1, -2…) n'est jamais stocké.
    commande = commande_sans_suffixe(commande)[:60] or None
    # Rapproché dès la création si un avis d'expédition porte déjà ce numéro
    # (même règle que la synchronisation ERP, qui tient l'indicateur à jour
    # ensuite) : un BL créé grâce à son avis n'attend pas la synchro suivante
    # pour le montrer.
    sens = sens_operation(type_operation)
    depuis, p_depuis = _desadv_depuis(sens, "d.")
    avis = (f"EXISTS (SELECT 1 FROM {s.pg_schema}.base_desadv d "
            "WHERE upper(d.numero_bl) = upper(%(num)s) AND d.sens = %(sens)s "
            f"AND d.actif = true{depuis})")
    if origine == ORIGINE_RATTRAPE and not avec_commande:
        origine = "SCAN_AUTO"          # la valeur n'existe qu'à partir de V005
    if not pages:
        raise ValueError("Un BL doit porter au moins une page scannée.")
    try:
        with database.transaction() as tx:
            tx.execute(
                f"""
                INSERT INTO {s.pg_schema}.suivi_bl
                  (id_bl, numero_bl, date_reception, nom_fournisseur,
                   saisie_par, saisie_le,
                   type_operation, est_supprime, source_donnee, document_statut,
                   origine, version, desadv_rapproche, desadv_rapproche_le
                   {", commande" if avec_commande else ""})
                VALUES
                  (%(id)s, %(num)s, %(dr)s, %(frs)s,
                   %(par)s, now(), %(op)s, false, 'MANUEL',
                   'COMPLET', %(orig)s, 1, {avis},
                   CASE WHEN {avis} THEN now() END
                   {", %(cmd)s" if avec_commande else ""})
                """,
                {"id": id_bl, "num": numero_bl, "dr": date_reception,
                 "frs": nom_fournisseur, "cmd": commande, "sens": sens, **p_depuis,
                 "par": utilisateur, "op": type_operation, "orig": origine})
            for index, image in enumerate(pages):
                if len(image) > s.max_image_bytes:
                    raise ValueError(
                        f"La page {index + 1} dépasse la taille autorisée "
                        f"({len(image)} > {s.max_image_bytes} octets).")
                tx.execute(
                    f"INSERT INTO {s.pg_schema}.pieces_jointes_bl "
                    "(id_photo, id_bl, contenu, sha256, taille_octets, "
                    " content_type, index_page) "
                    "VALUES (%(idp)s, %(idb)s, %(c)s, %(sha)s, %(taille)s, "
                    "        'image/jpeg', %(idx)s)",
                    {"idp": str(uuid.uuid4()), "idb": id_bl, "c": image,
                     "sha": hashlib.sha256(image).hexdigest(),
                     "taille": len(image), "idx": index})
            _auditer_tx(tx, id_bl, "CREATION", utilisateur, apres=numero_bl)
            _auditer_tx(tx, id_bl, f"ORIGINE_{origine}", utilisateur,
                        apres=f"{len(pages)} page(s)")
    except psycopg.errors.UniqueViolation:
        raise ValueError(f"Le numéro de BL « {numero_bl} » existe déjà.") from None





def enregistrer_page(id_bl: str, index_page: int, image_bytes: bytes) -> None:
    """Enregistre une page de manière idempotente (binaire en base, BYTEA).

    ON CONFLICT (id_bl, index_page) : rejouer l'enregistrement après un échec
    réseau ne crée jamais de doublon de page.
    """
    s = get_settings()
    id_photo = str(uuid.uuid4())
    if len(image_bytes) > s.max_image_bytes:
        raise ValueError(f"La page {index_page + 1} dépasse la taille autorisée.")

    with database.transaction() as tx:
        tx.execute(
            f"INSERT INTO {s.pg_schema}.pieces_jointes_bl "
            "(id_photo, id_bl, contenu, sha256, taille_octets, "
            "content_type, index_page) "
            "VALUES (%(idp)s, %(idb)s, %(contenu)s, %(sha)s, %(taille)s, "
            "'image/jpeg', %(idx)s) ON CONFLICT (id_bl, index_page) DO NOTHING",
            {
                "idp": id_photo,
                "idb": id_bl,
                "contenu": image_bytes,
                "sha": hashlib.sha256(image_bytes).hexdigest(),
                "taille": len(image_bytes),
                "idx": index_page,
            },
        )


def pages_enregistrees(id_bl: str) -> set[int]:
    """Index des pages déjà en base — reprise idempotente après un échec."""
    s = get_settings()
    df = _run(
        f"SELECT index_page FROM {s.pg_schema}.pieces_jointes_bl WHERE id_bl = %(id)s",
        params={"id": id_bl},
        fetch=True,
    )
    return set(df["index_page"].tolist()) if df is not None else set()


def finaliser_bl(id_bl: str, nombre_pages: int, utilisateur: str) -> None:
    """Passe un document à COMPLET uniquement si toutes ses pages sont présentes."""
    s = get_settings()
    with database.transaction() as tx:
        row = tx.fetch_one(
            f"SELECT document_statut FROM {s.pg_schema}.suivi_bl "
            "WHERE id_bl = %(id)s FOR UPDATE",
            {"id": id_bl},
        )
        if row is None:
            raise ValueError("Le BL à finaliser est introuvable.")
        page_row = tx.fetch_one(
            f"SELECT COUNT(*) AS pages FROM {s.pg_schema}.pieces_jointes_bl "
            "WHERE id_bl = %(id)s",
            {"id": id_bl},
        )
        pages = int(page_row["pages"] if page_row else 0)
        if pages != int(nombre_pages):
            raise RuntimeError(
                f"Document incomplet : {pages} page(s) enregistrée(s) "
                f"sur {nombre_pages}."
            )
        if row["document_statut"] != "COMPLET":
            tx.execute(
                f"UPDATE {s.pg_schema}.suivi_bl SET document_statut = 'COMPLET', "
                "modifie_par = %(par)s, modifie_le = now(), version = version + 1 "
                "WHERE id_bl = %(id)s",
                {"id": id_bl, "par": utilisateur},
            )
            _auditer_tx(tx, id_bl, "FINALISATION", utilisateur, apres=nombre_pages)


# ---------------------------------------------------------------------------
# Recherche / lecture (app Administration)
# ---------------------------------------------------------------------------
def _conditions_bl(numero, fournisseur, types, date_min, date_max,
                   gestionnaire, inclure_supprimes, prefixe: str = "",
                   champ_date: str = CHAMP_DATE_OPERATION,
                   commande: str = "") -> tuple[str, dict]:
    """Clause WHERE commune à la recherche paginée et aux statistiques KPI.

    `prefixe` (ex. 'b.') qualifie les colonnes de suivi_bl en cas de jointure.
    `champ_date` choisit la colonne visée par [date_min, date_max] :
    `date_reception` (date métier) ou `saisie_le` (date d'enregistrement — utile
    pour retrouver un archivage saisi hier sur un BL de 2024)."""
    s = get_settings()
    p = prefixe
    conditions = [f"{p}document_statut = 'COMPLET'"]
    params: dict = {}
    if not inclure_supprimes:
        conditions.append(f"({p}est_supprime IS NULL OR {p}est_supprime = false)")
    if types:
        conditions.append(f"{p}type_operation = ANY(%(types)s)")
        params["types"] = list(types)
    if fournisseur:
        conditions.append(f"lower({p}nom_fournisseur) LIKE %(frs)s")
        params["frs"] = f"%{fournisseur.lower()}%"
    if gestionnaire:
        conditions.append(
            f"{p}nom_fournisseur IN (SELECT nom_fournisseur FROM {s.pg_schema}.portefeuilles "
            "WHERE code_gestionnaire = ANY(%(gest)s))")
        params["gest"] = _codes(gestionnaire)
    if numero:
        conditions.append(f"lower({p}numero_bl) LIKE %(num)s")
        params["num"] = f"%{numero.lower()}%"
    if commande and commandes_disponibles():
        conditions.append(f"lower({p}commande) LIKE %(cmd)s")
        params["cmd"] = f"%{commande.lower()}%"
    if champ_date not in CHAMPS_DATE:
        raise ValueError(f"champ_date invalide : {champ_date!r}.")
    if champ_date == CHAMP_DATE_SAISIE:
        # saisie_le est un TIMESTAMPTZ : la borne haute doit couvrir la
        # journée entière, d'où « < lendemain » plutôt que « <= jour ».
        if date_min:
            conditions.append(f"{p}saisie_le >= %(dmin)s")
            params["dmin"] = date_min
        if date_max:
            conditions.append(f"{p}saisie_le < %(dmax)s")
            params["dmax"] = date_max + datetime.timedelta(days=1)
    else:
        if date_min:
            conditions.append(f"{p}date_reception >= %(dmin)s")
            params["dmin"] = date_min
        if date_max:
            conditions.append(f"{p}date_reception <= %(dmax)s")
            params["dmax"] = date_max
    return " AND ".join(conditions), params


def stats_bl(numero="", fournisseur="", types=None, date_min=None, date_max=None,
             gestionnaire="", inclure_supprimes=False,
             champ_date: str = CHAMP_DATE_OPERATION, commande: str = "") -> dict:
    """KPI du périmètre filtré : nombre de BL et de pages jointes."""
    s = get_settings()
    where, params = _conditions_bl(numero, fournisseur, types, date_min, date_max,
                                   gestionnaire, inclure_supprimes,
                                   champ_date=champ_date, commande=commande)
    df = _run(
        f"""
        SELECT COUNT(*) AS total
        FROM {s.pg_schema}.suivi_bl WHERE {where}
        """,
        params=params, fetch=True)
    where_b, params_b = _conditions_bl(numero, fournisseur, types, date_min, date_max,
                                       gestionnaire, inclure_supprimes, prefixe="b.",
                                       champ_date=champ_date, commande=commande)
    df_pages = _run(
        f"SELECT COUNT(*) AS n FROM {s.pg_schema}.pieces_jointes_bl p "
        f"JOIN {s.pg_schema}.suivi_bl b ON b.id_bl = p.id_bl WHERE {where_b}",
        params=params_b, fetch=True)
    if df is None or df.empty:
        return {"total": 0, "pages": 0}
    ligne = df.iloc[0]
    pages = int(df_pages["n"].iloc[0]) if df_pages is not None and not df_pages.empty else 0
    return {"total": int(ligne["total"]), "pages": pages}


def rechercher_bl(
    fournisseur: str = "",
    numero: str = "",
    types: Optional[list[str]] = None,
    date_min: Optional[datetime.date] = None,
    date_max: Optional[datetime.date] = None,
    gestionnaire: str = "",
    inclure_supprimes: bool = False,
    page: int = 1,
    page_size: int = 50,
    champ_date: str = CHAMP_DATE_OPERATION,
    commande: str = "",
) -> tuple[pd.DataFrame, int]:
    """Recherche multicritère insensible à la casse, paginée (50 par défaut).
    `types` restreint aux types d'opération donnés (vue achat / vue vente) ;
    `gestionnaire` filtre les BL dont le fournisseur est dans son portefeuille ;
    `champ_date` choisit la colonne visée par la période (date d'opération ou
    date de saisie)."""
    s = get_settings()
    where, params = _conditions_bl(numero, fournisseur, types, date_min, date_max,
                                   gestionnaire, inclure_supprimes,
                                   champ_date=champ_date, commande=commande)

    df_total = _run(
        f"SELECT COUNT(*) AS n FROM {s.pg_schema}.suivi_bl WHERE {where}", params=params, fetch=True
    )
    total = int(df_total["n"].iloc[0]) if df_total is not None else 0

    params_page = dict(params)
    params_page["lim"] = page_size
    params_page["off"] = max(page - 1, 0) * page_size
    df = _run(
        f"""
        SELECT id_bl, numero_bl, date_reception, nom_fournisseur, sens,
               {_col_commande()} AS commande, saisie_par, saisie_le, modifie_par, modifie_le,
               type_operation, origine, est_supprime, desadv_rapproche, version
        FROM {s.pg_schema}.suivi_bl
        WHERE {where}
        ORDER BY saisie_le DESC
        LIMIT %(lim)s OFFSET %(off)s
        """,
        params=params_page,
        fetch=True,
    )
    return (df if df is not None else pd.DataFrame()), total


def photos_pour_bls(ids_bl: list[str]) -> dict[str, list[str]]:
    """Identifiants des photos des BL affichés, en une seule requête."""
    if not ids_bl:
        return {}
    s = get_settings()
    params = {f"id_{i}": v for i, v in enumerate(ids_bl)}
    placeholders = ", ".join(f"%({k})s" for k in params)
    df = _run(
        f"SELECT id_bl, id_photo, index_page FROM {s.pg_schema}.pieces_jointes_bl "
        f"WHERE id_bl IN ({placeholders}) ORDER BY index_page",
        params=params,
        fetch=True,
    )
    if df is None or df.empty:
        return {}
    return df.groupby("id_bl")["id_photo"].apply(list).to_dict()


@cache_lecture(ttl=3600, max_entries=200)
def remplacer_pages_bl(id_bl: str, pages: dict, utilisateur: str) -> int:
    """Remplace le contenu de pages d'un BL — `{id_photo: nouvelle image}` —
    en une transaction. Sert à enregistrer une page redressée dans la
    visionneuse. Renvoie le nombre de pages remplacées."""
    if not pages:
        return 0
    s = get_settings()
    with database.transaction() as tx:
        for id_photo, image in pages.items():
            if len(image) > s.max_image_bytes:
                raise ValueError("La page pivotée dépasse la taille autorisée.")
            modifiees = tx.execute(
                f"UPDATE {s.pg_schema}.pieces_jointes_bl SET contenu = %(c)s, "
                "sha256 = %(sha)s, taille_octets = %(taille)s "
                "WHERE id_photo = %(idp)s AND id_bl = %(idb)s",
                {"c": image, "sha": hashlib.sha256(image).hexdigest(),
                 "taille": len(image), "idp": id_photo, "idb": id_bl})
            if not modifiees:
                raise ValueError("Cette page n'appartient plus à ce BL.")
        _auditer_tx(tx, id_bl, "ROTATION_PAGES", utilisateur,
                    apres=f"{len(pages)} page(s) pivotée(s)")
    return len(pages)


def telecharger_photo(id_photo: str) -> bytes:
    """Télécharge une page et vérifie son empreinte SHA-256."""
    s = get_settings()
    df = _run(
        f"SELECT contenu, sha256 FROM {s.pg_schema}.pieces_jointes_bl "
        "WHERE id_photo = %(id)s",
        params={"id": id_photo},
        fetch=True,
    )
    if df is None or df.empty:
        raise ValueError(f"Photo introuvable : {id_photo}")
    row = df.iloc[0]
    if row.get("contenu") is None:
        raise ValueError(f"Contenu manquant pour la photo {id_photo}.")
    contents = bytes(row["contenu"])
    expected = row.get("sha256")
    if expected and hashlib.sha256(contents).hexdigest() != expected:
        raise RuntimeError(f"Contrôle d'intégrité en échec pour la photo {id_photo}.")
    return contents


# ---------------------------------------------------------------------------
# Mise à jour / suppression logique (app Administration)
# ---------------------------------------------------------------------------
CHAMPS_MODIFIABLES = {"numero_bl", "date_reception", "nom_fournisseur", "commande"}


def mettre_a_jour_bl(
    id_bl: str,
    champs: dict,
    utilisateur: str,
    expected_version: int | None = None,
) -> None:
    """UPDATE des seuls champs autorisés (liste blanche), avec traçabilité et
    audit champ par champ. Lève ValueError si le numéro de BL est déjà pris."""
    a_modifier = {k: v for k, v in champs.items() if k in CHAMPS_MODIFIABLES}
    if "commande" in a_modifier:
        if commandes_disponibles():
            a_modifier["commande"] = commande_sans_suffixe(
                a_modifier["commande"])[:60] or None
        else:
            del a_modifier["commande"]
    if not a_modifier:
        return
    s = get_settings()
    if "numero_bl" in a_modifier:
        a_modifier["numero_bl"] = normalize_bl_number(str(a_modifier["numero_bl"]))
    set_clause = ", ".join(f"{k} = %({k})s" for k in a_modifier)
    params = dict(a_modifier)
    params["id"] = id_bl
    params["par"] = utilisateur
    params["version"] = expected_version
    try:
        with database.transaction() as tx:
            avant = tx.fetch_one(
                f"SELECT {', '.join(a_modifier)}, version FROM {s.pg_schema}.suivi_bl "
                "WHERE id_bl = %(id)s FOR UPDATE",
                {"id": id_bl},
            )
            if avant is None:
                raise ValueError("Le BL n'existe plus.")
            if expected_version is not None and int(avant["version"]) != int(expected_version):
                raise ValueError(
                    "Ce BL a été modifié par un autre utilisateur. "
                    "Actualisez la grille avant de recommencer."
                )
            updated = tx.execute(
                f"UPDATE {s.pg_schema}.suivi_bl SET {set_clause}, "
                "modifie_par = %(par)s, modifie_le = now(), version = version + 1 "
                "WHERE id_bl = %(id)s AND "
                "(%(version)s::integer IS NULL OR version = %(version)s::integer)",
                params,
            )
            if updated != 1:
                raise ValueError(
                    "Conflit de modification détecté. Actualisez la grille."
                )
            for champ, nouveau in a_modifier.items():
                ancien = avant.get(champ)
                if str(ancien if ancien is not None else "") != str(
                    nouveau if nouveau is not None else ""
                ):
                    _auditer_tx(
                        tx, id_bl, "MODIFICATION", utilisateur, champ, ancien, nouveau
                    )
    except psycopg.errors.UniqueViolation:
        raise ValueError(f"Le numéro de BL « {champs.get('numero_bl', '')} » existe déjà.") from None


def supprimer_bl(
    id_bl: str, utilisateur: str, expected_version: int | None = None
) -> None:
    """Suppression LOGIQUE : le BL et ses images restent en base."""
    s = get_settings()
    with database.transaction() as tx:
        count = tx.execute(
            f"UPDATE {s.pg_schema}.suivi_bl SET est_supprime = true, "
            "supprime_par = %(par)s, supprime_le = now(), version = version + 1 "
            "WHERE id_bl = %(id)s AND est_supprime = false "
            "AND (%(version)s::integer IS NULL OR version = %(version)s::integer)",
            {"id": id_bl, "par": utilisateur, "version": expected_version},
        )
        if count != 1:
            raise ValueError("BL déjà supprimé, introuvable ou modifié depuis la sélection.")
        _auditer_tx(tx, id_bl, "SUPPRESSION", utilisateur)


def restaurer_bl(
    id_bl: str, utilisateur: str, expected_version: int | None = None
) -> None:
    s = get_settings()
    with database.transaction() as tx:
        count = tx.execute(
            f"UPDATE {s.pg_schema}.suivi_bl SET est_supprime = false, "
            "supprime_par = NULL, supprime_le = NULL, modifie_par = %(par)s, "
            "modifie_le = now(), version = version + 1 "
            "WHERE id_bl = %(id)s AND est_supprime = true "
            "AND (%(version)s::integer IS NULL OR version = %(version)s::integer)",
            {"id": id_bl, "par": utilisateur, "version": expected_version},
        )
        if count != 1:
            raise ValueError("BL déjà actif, introuvable ou modifié depuis la sélection.")
        _auditer_tx(tx, id_bl, "RESTAURATION", utilisateur)


# ---------------------------------------------------------------------------
# Audit des BL (historique), écarts DESADV, qualité IA, écrans utilisateur
# ---------------------------------------------------------------------------
def _auditer_tx(
    tx: database.Transaction,
    id_bl: str,
    evenement: str,
    utilisateur: str,
    champ: str | None = None,
    avant=None,
    apres=None,
) -> None:
    s = get_settings()
    tx.execute(
        f"INSERT INTO {s.pg_schema}.audit_bl "
        "(id_bl, evenement, champ, valeur_avant, valeur_apres, modifie_par) "
        "VALUES (%(id)s, %(ev)s, %(ch)s, %(av)s, %(ap)s, %(par)s)",
        {"id": id_bl, "ev": evenement, "ch": champ,
         "av": None if avant is None else str(avant),
         "ap": None if apres is None else str(apres),
         "par": utilisateur},
    )


def _auditer(id_bl: str, evenement: str, utilisateur: str, champ: str | None = None,
             avant=None, apres=None) -> None:
    """API historique : audit obligatoire dans une transaction dédiée."""
    with database.transaction() as tx:
        _auditer_tx(tx, id_bl, evenement, utilisateur, champ, avant, apres)


def lire_audit_bl(id_bl: str) -> pd.DataFrame:
    s = get_settings()
    return _run(
        f"SELECT modifie_le, evenement, champ, valeur_avant, valeur_apres, modifie_par "
        f"FROM {s.pg_schema}.audit_bl WHERE id_bl = %(id)s ORDER BY modifie_le DESC",
        params={"id": id_bl}, fetch=True)


def lire_ecarts(sens: str, fournisseur: str = "", gestionnaire: str = "",
                date_min: Optional[datetime.date] = None,
                date_max: Optional[datetime.date] = None
                ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Rapprochement BL ⇄ DESADV d'un sens : (BL sans DESADV, DESADV sans BL),
    avec filtres tiers (contient), gestionnaire (portefeuille) et dates
    (date d'opération côté BL, date d'intégration côté DESADV). Comparaison
    des numéros insensible à la casse."""
    s = get_settings()
    types = TYPES_ACHAT if sens == SENS_ACHAT else TYPES_VENTE
    conds_bl, conds_dsd = [], []
    params: dict = {"types": list(types), "sens": sens}
    if fournisseur:
        conds_bl.append("lower(b.nom_fournisseur) LIKE %(frs)s")
        conds_dsd.append("lower(d.nom_fournisseur) LIKE %(frs)s")
        params["frs"] = f"%{fournisseur.lower()}%"
    if gestionnaire:
        sous_req = (f"IN (SELECT nom_fournisseur FROM {s.pg_schema}.portefeuilles "
                    "WHERE code_gestionnaire = ANY(%(gest)s))")
        conds_bl.append(f"b.nom_fournisseur {sous_req}")
        conds_dsd.append(f"d.nom_fournisseur {sous_req}")
        params["gest"] = _codes(gestionnaire)
    if date_min:
        conds_bl.append("b.date_reception >= %(dmin)s")
        conds_dsd.append("d.integrationdate >= %(dmin)s")
        params["dmin"] = date_min
    if date_max:
        conds_bl.append("b.date_reception <= %(dmax)s")
        conds_dsd.append("d.integrationdate <= %(dmax)s")
        params["dmax"] = date_max
    depuis, p_depuis = _desadv_depuis(sens, "d.")
    params.update(p_depuis)
    if sens == SENS_ACHAT and commandes_disponibles():
        # L'ERP n'émet d'avis d'achat que pour les commandes ouvertes (CO-…) :
        # un BL rattaché à une autre commande n'attend aucun avis.
        conds_bl.append("(b.commande IS NULL OR btrim(b.commande) = '' "
                        "OR upper(btrim(b.commande)) LIKE 'CO%%')")
    extra_bl = ("  AND " + "\n  AND ".join(conds_bl)) if conds_bl else ""
    extra_dsd = ("  AND " + "\n  AND ".join(conds_dsd)) if conds_dsd else ""
    bl_sans = _run(
        f"""
        SELECT numero_bl, date_reception, nom_fournisseur,
               {_col_commande("b.")} AS commande, saisie_par, saisie_le
        FROM {s.pg_schema}.suivi_bl b
        WHERE type_operation = ANY(%(types)s)
          AND (est_supprime IS NULL OR est_supprime = false)
          AND document_statut = 'COMPLET'
          AND NOT EXISTS (SELECT 1 FROM {s.pg_schema}.base_desadv d
                          WHERE upper(d.numero_bl) = upper(b.numero_bl)
                            AND d.sens = %(sens)s
                            AND d.actif = true{depuis})
        {extra_bl}
        ORDER BY date_reception DESC NULLS LAST, numero_bl
        """,
        params=params, fetch=True)
    desadv_sans = _run(
        f"""
        SELECT numero_bl, nom_fournisseur, {_col_commande("d.")} AS commande,
               integrationdate
        FROM {s.pg_schema}.base_desadv d
        WHERE sens = %(sens)s
          AND d.actif = true{depuis}
          AND NOT EXISTS (SELECT 1 FROM {s.pg_schema}.suivi_bl b
                          WHERE upper(b.numero_bl) = upper(d.numero_bl)
                            AND b.type_operation = ANY(%(types)s)
                            AND (b.est_supprime IS NULL OR b.est_supprime = false)
                            AND b.document_statut = 'COMPLET')
        {extra_dsd}
        ORDER BY integrationdate DESC NULLS LAST, numero_bl
        """,
        params=params, fetch=True)
    vide = pd.DataFrame()
    return (bl_sans if bl_sans is not None else vide,
            desadv_sans if desadv_sans is not None else vide)


@cache_lecture(ttl=120)
def fraicheur_desadv(sens: str) -> dict:
    """Fraîcheur du flux EDI d'un sens : dernière intégration et dernière
    création de message connues."""
    s = get_settings()
    df = _run(
        f"SELECT max(integrationdate) AS integration, max(issuedatetime) AS creation "
        f"FROM {s.pg_schema}.base_desadv WHERE sens = %(sens)s AND actif = true",
        params={"sens": sens}, fetch=True)
    if df is None or df.empty:
        return {"integration": None, "creation": None}
    return {"integration": df["integration"].iloc[0], "creation": df["creation"].iloc[0]}


def enregistrer_qualite_extraction(lignes: list[dict]) -> None:
    """Journalise la comparaison « valeur IA vs valeur validée » champ par
    champ (mesure du taux de précision de l'extraction). Best effort."""
    s = get_settings()
    try:
        with database.transaction() as tx:
            tx.executemany(
                f"INSERT INTO {s.pg_schema}.qualite_extraction "
                "(utilisateur, numero_bl, champ, valeur_ia, valeur_validee, identique, "
                "modele_endpoint, prompt_version) "
                "VALUES (%(u)s, %(n)s, %(c)s, %(ia)s, %(v)s, %(i)s, %(m)s, %(p)s)",
                [
                    {
                        "u": ligne.get("utilisateur"),
                        "n": ligne.get("numero_bl"),
                        "c": ligne["champ"],
                        "ia": ligne.get("valeur_ia"),
                        "v": ligne.get("valeur_validee"),
                        "i": bool(ligne["identique"]),
                        "m": s.llm_endpoint,
                        "p": s.llm_prompt_version,
                    }
                    for ligne in lignes
                ],
            )
    except Exception as e:
        logger.warning("Journal qualité IA indisponible : %s", e)


def stats_qualite_extraction() -> pd.DataFrame:
    """Taux de précision de l'extraction IA par champ."""
    s = get_settings()
    return _run(
        f"""
        SELECT champ, COUNT(*) AS mesures,
               COUNT(*) FILTER (WHERE identique) AS exactes,
               ROUND(100.0 * COUNT(*) FILTER (WHERE identique) / COUNT(*), 1) AS precision_pct
        FROM {s.pg_schema}.qualite_extraction
        GROUP BY champ ORDER BY champ
        """, fetch=True)


def lister_qualite_extraction(limite: int = 500) -> pd.DataFrame:
    s = get_settings()
    return _run(
        f"SELECT cree_le, numero_bl, champ, valeur_ia, valeur_validee, identique, utilisateur "
        f"FROM {s.pg_schema}.qualite_extraction ORDER BY cree_le DESC LIMIT %(lim)s",
        params={"lim": limite}, fetch=True)


# --- Écrans utilisateur (filtres/tri/colonnes sauvegardés par vue) ----------
def lister_ecrans(utilisateur: str, vue: str) -> pd.DataFrame:
    s = get_settings()
    df = _run(
        f"SELECT nom, est_defaut, etat FROM {s.pg_schema}.ecrans_utilisateur "
        "WHERE lower(utilisateur) = lower(%(u)s) AND vue = %(v)s ORDER BY nom",
        params={"u": utilisateur, "v": vue}, fetch=True)
    return df if df is not None else pd.DataFrame(columns=["nom", "est_defaut", "etat"])


def sauver_ecran(utilisateur: str, vue: str, nom: str, etat: str,
                 est_defaut: bool = False) -> None:
    s = get_settings()
    with database.transaction() as tx:
        if est_defaut:                              # un seul défaut par vue
            tx.execute(
                f"UPDATE {s.pg_schema}.ecrans_utilisateur SET est_defaut = false "
                "WHERE lower(utilisateur) = lower(%(u)s) AND vue = %(v)s",
                {"u": utilisateur, "v": vue},
            )
        tx.execute(
            f"INSERT INTO {s.pg_schema}.ecrans_utilisateur "
            "(utilisateur, vue, nom, est_defaut, etat) "
            "VALUES (%(u)s, %(v)s, %(n)s, %(d)s, %(e)s) "
            "ON CONFLICT (utilisateur, vue, nom) "
            "DO UPDATE SET etat = EXCLUDED.etat, est_defaut = EXCLUDED.est_defaut",
            {"u": utilisateur, "v": vue, "n": nom, "d": est_defaut, "e": etat},
        )


def supprimer_ecran(utilisateur: str, vue: str, nom: str) -> None:
    s = get_settings()
    _run(f"DELETE FROM {s.pg_schema}.ecrans_utilisateur "
         "WHERE lower(utilisateur) = lower(%(u)s) AND vue = %(v)s AND nom = %(n)s",
         params={"u": utilisateur, "v": vue, "n": nom})
