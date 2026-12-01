"""Réglages modifiables depuis l'application (Gestion ▸ Paramètres).

Une seule source de vérité, partagée par l'application et par les jobs : la
table `parametres`. L'ordre de priorité d'un réglage est toujours le même :

    1. la valeur enregistrée dans l'application (table `parametres`) ;
    2. à défaut, le paramètre du job ou la variable d'`app.yaml` ;
    3. à défaut, la valeur par défaut du code.

Mécanisme : chaque réglage correspond à une variable d'environnement lue par
`config.get_settings()`. `appliquer()` recopie les valeurs de la table dans
l'environnement du processus, puis vide le cache de la configuration. Tout le
code existant — qui lit `get_settings()` — voit donc la valeur réglée sans
avoir à connaître cette table.

Ce module ne dépend pas de Streamlit : les jobs l'utilisent aussi.
"""

from __future__ import annotations

import datetime
import logging
import os
from dataclasses import dataclass

from . import repository
from .config import get_settings

logger = logging.getLogger("bl.parametres")

BOOLEEN, ENTIER, TEXTE, DATE, LISTE = "booleen", "entier", "texte", "date", "liste"

GROUPE_RAPPROCHEMENT = "Rapprochement BL / avis d'expédition"
GROUPE_DECOUPAGE = "Scans de plusieurs bordereaux"
GROUPE_PIPELINE = "Relève et analyse des scans"
GROUPE_BOITE = "Connexion à la boîte de scan"
GROUPE_SYNC = "Synchronisation ERP"


@dataclass(frozen=True)
class Parametre:
    cle: str
    env: str
    libelle: str
    type: str
    groupe: str
    defaut: str = ""
    aide: str = ""
    minimum: int | None = None
    maximum: int | None = None
    technique: bool = False


DEFINITIONS: list[Parametre] = [
    # --- Rapprochement ----------------------------------------------------
    Parametre("rapprochement.debut_achat", "BL_RAPPROCHEMENT_DEBUT_ACHAT",
              "Début du rapprochement — achat", DATE, GROUPE_RAPPROCHEMENT,
              aide="Seuls les avis d'expédition ACHAT intégrés à partir de cette "
                   "date sont pris en compte (vues DESADV et Rapprochement, "
                   "création automatique des BL). Vide : tous les avis."),
    Parametre("rapprochement.debut_vente", "BL_RAPPROCHEMENT_DEBUT_VENTE",
              "Début du rapprochement — vente", DATE, GROUPE_RAPPROCHEMENT,
              aide="Même règle pour les avis d'expédition VENTE."),
    # --- Découpage des lots -----------------------------------------------
    Parametre("pipeline.multi_bl", "BL_SCAN_MULTI_BL",
              "Découper les scans de plusieurs bordereaux", BOOLEEN,
              GROUPE_DECOUPAGE, "true",
              aide="Désactivé : un scan est toujours traité comme un seul BL."),
    Parametre("pipeline.multi_bl_auto", "BL_SCAN_MULTI_BL_AUTO",
              "Découpage automatique quand il n'y a aucun doute", BOOLEEN,
              GROUPE_DECOUPAGE, "true",
              aide="Désactivé : tout découpage est confirmé par un gestionnaire "
                   "avant la création des BL."),
    Parametre("pipeline.max_pages_bl", "BL_SCAN_MAX_PAGES",
              "Pages maximum d'un bordereau", ENTIER, GROUPE_DECOUPAGE, "25",
              aide="Au-delà, un groupe de pages est signalé comme anormalement "
                   "long (coupe manquée ?).", minimum=1, maximum=100),
    Parametre("pipeline.max_pages_lot", "BL_SCAN_MAX_PAGES_LOT",
              "Pages maximum d'un scan", ENTIER, GROUPE_DECOUPAGE, "60",
              aide="Un scan plus long est refusé à la relève : scanner la pile "
                   "en deux fois.", minimum=1, maximum=200),
    # --- Pipeline ---------------------------------------------------------
    Parametre("pipeline.auto_sans_desadv", "BL_SCAN_AUTO_SANS_DESADV",
              "Créer le BL sans avis d'expédition si le code tiers est reconnu",
              BOOLEEN, GROUPE_PIPELINE, "false",
              aide="À n'activer qu'après avoir mesuré la précision de la "
                   "lecture sur vos documents (Gestion ▸ Qualité IA)."),
    Parametre("pipeline.expediteurs", "BL_SCAN_EXPEDITEURS",
              "Adresses autorisées à envoyer des scans", LISTE, GROUPE_PIPELINE,
              aide="Adresses des copieurs, séparées par des virgules. Vide : "
                   "tout expéditeur est accepté."),
    Parametre("pipeline.max_scans", "BL_SCAN_MAX_SCANS",
              "Scans analysés par passage", ENTIER, GROUPE_PIPELINE, "40",
              minimum=1, maximum=500),
    Parametre("pipeline.max_messages", "BL_SCAN_MAX_MESSAGES",
              "Messages relevés par passage", ENTIER, GROUPE_PIPELINE, "50",
              minimum=1, maximum=500),
    Parametre("pipeline.dpi", "BL_SCAN_DPI",
              "Finesse de lecture des pages (dpi)", ENTIER, GROUPE_PIPELINE,
              "150", aide="Plus élevé : lecture plus fine, analyse plus lente "
                          "et pages plus lourdes.", minimum=72, maximum=400),
    # --- Boîte de scan (technique) -----------------------------------------
    Parametre("boite.tenant_id", "BL_GRAPH_TENANT_ID",
              "Identifiant du tenant Microsoft 365", TEXTE, GROUPE_BOITE,
              technique=True),
    Parametre("boite.client_id", "BL_GRAPH_CLIENT_ID",
              "Identifiant de l'application Entra", TEXTE, GROUPE_BOITE,
              technique=True),
    Parametre("boite.adresse", "BL_SCAN_BOITE",
              "Adresse de la boîte relevée", TEXTE, GROUPE_BOITE, technique=True),
    Parametre("boite.alias_achat", "BL_SCAN_ALIAS_ACHAT",
              "Fragment d'adresse des réceptions", TEXTE, GROUPE_BOITE,
              "reception", technique=True),
    Parametre("boite.alias_vente", "BL_SCAN_ALIAS_VENTE",
              "Fragment d'adresse des expéditions", TEXTE, GROUPE_BOITE,
              "expedition", technique=True),
    Parametre("boite.dossier_traites", "BL_SCAN_DOSSIER_TRAITES",
              "Dossier des messages traités", TEXTE, GROUPE_BOITE, "Traites",
              technique=True),
    Parametre("boite.dossier_rejetes", "BL_SCAN_DOSSIER_REJETES",
              "Dossier des messages rejetés", TEXTE, GROUPE_BOITE, "Rejetes",
              technique=True),
    Parametre("boite.secret_scope", "BL_SECRET_SCOPE",
              "Secret scope Databricks", TEXTE, GROUPE_BOITE, "bldemat_scan",
              technique=True),
    Parametre("boite.secret_cle", "BL_SECRET_CLE_CLIENT",
              "Clé du secret de l'application Entra", TEXTE, GROUPE_BOITE,
              "graph_client_secret", technique=True),
    # --- Synchronisation ERP (technique) -----------------------------------
    Parametre("sync.job", "BL_SYNC_JOB",
              "Job de synchronisation ERP (nom ou identifiant)", TEXTE,
              GROUPE_SYNC, "sync_referentiels_erp", technique=True,
              aide="Le job lancé par « Actualiser les avis d'expédition ». Le "
                   "service principal de l'application doit avoir le droit "
                   "« Can manage run » sur ce job."),
]
PAR_CLE = {p.cle: p for p in DEFINITIONS}

# Valeurs d'environnement d'origine (app.yaml ou paramètres du job), relevées
# avant le premier écrasement : elles redeviennent actives si un réglage est
# retiré de la table.
_ORIGINE: dict[str, str | None] = {}


def normaliser(parametre: Parametre, valeur) -> str:
    """Valide une valeur et la met sous sa forme enregistrée (texte). Chaîne
    vide = « pas de valeur » (le réglage est retiré). Lève ValueError."""
    if valeur is None or (isinstance(valeur, str) and not valeur.strip()):
        return ""
    if parametre.type == BOOLEEN:
        if isinstance(valeur, bool):
            return "true" if valeur else "false"
        texte = str(valeur).strip().lower()
        if texte in ("true", "1", "oui", "yes"):
            return "true"
        if texte in ("false", "0", "non", "no"):
            return "false"
        raise ValueError(f"{parametre.libelle} : valeur oui/non attendue.")
    if parametre.type == DATE:
        if isinstance(valeur, datetime.date):
            return valeur.isoformat()
        texte = str(valeur).strip()
        if not texte:
            return ""
        try:
            return datetime.date.fromisoformat(texte[:10]).isoformat()
        except ValueError:
            raise ValueError(f"{parametre.libelle} : date invalide.") from None
    if parametre.type == ENTIER:
        texte = str(valeur).strip()
        if not texte:
            return ""
        try:
            nombre = int(texte)
        except ValueError:
            raise ValueError(f"{parametre.libelle} : nombre entier attendu.") from None
        if parametre.minimum is not None and nombre < parametre.minimum:
            raise ValueError(f"{parametre.libelle} : minimum {parametre.minimum}.")
        if parametre.maximum is not None and nombre > parametre.maximum:
            raise ValueError(f"{parametre.libelle} : maximum {parametre.maximum}.")
        return str(nombre)
    if parametre.type == LISTE:
        elements = [e.strip().lower() for e in str(valeur).replace(";", ",").split(",")]
        return ",".join(e for e in elements if e)
    return str(valeur).strip()


def appliquer() -> bool:
    """Recopie les réglages enregistrés dans l'environnement du processus et
    rafraîchit la configuration. Renvoie True si quelque chose a changé.

    Une valeur enregistrée devenue invalide (bornes modifiées, saisie directe
    en base…) est ignorée et signalée dans le journal : elle ne doit jamais
    empêcher l'application de démarrer."""
    try:
        enregistres = repository.lire_parametres()
    except Exception as exc:
        logger.warning("Réglages non appliqués : %s", exc)
        return False
    change = False
    for parametre in DEFINITIONS:
        if parametre.env not in _ORIGINE:
            _ORIGINE[parametre.env] = os.environ.get(parametre.env)
        brut = enregistres.get(parametre.cle)
        cible = _ORIGINE[parametre.env]
        if brut is not None:
            try:
                valeur = normaliser(parametre, brut)
            except ValueError as exc:
                logger.warning("Réglage ignoré — %s", exc)
                valeur = ""
            if valeur != "" or parametre.type in (LISTE, TEXTE):
                cible = valeur
        if os.environ.get(parametre.env) != cible:
            if cible is None:
                os.environ.pop(parametre.env, None)
            else:
                os.environ[parametre.env] = cible
            change = True
    if change:
        get_settings.cache_clear()
        try:
            get_settings()
        except RuntimeError as exc:
            # Combinaison invalide (ex. deux alias identiques) : retour aux
            # valeurs d'origine plutôt qu'une application inutilisable.
            logger.error("Réglages incohérents, valeurs d'origine rétablies : %s", exc)
            for parametre in DEFINITIONS:
                origine = _ORIGINE.get(parametre.env)
                if origine is None:
                    os.environ.pop(parametre.env, None)
                else:
                    os.environ[parametre.env] = origine
            get_settings.cache_clear()
        for fonction in (repository.fournisseur_pour_bl,
                         repository.bls_desadv_pour_tiers):
            try:
                fonction.clear()
            except Exception:
                pass
    return change


def valeur(cle: str) -> str:
    """Valeur en vigueur d'un réglage, sous forme de texte."""
    parametre = PAR_CLE[cle]
    return os.environ.get(parametre.env, parametre.defaut) or parametre.defaut


def valeur_par_defaut(cle: str) -> str:
    """Valeur qui s'applique quand rien n'est enregistré dans l'application
    (paramètre du job, `app.yaml`, ou défaut du code)."""
    parametre = PAR_CLE[cle]
    origine = _ORIGINE.get(parametre.env, os.environ.get(parametre.env))
    return origine if origine not in (None, "") else parametre.defaut


def est_personnalise(cle: str) -> bool:
    return cle in repository.lire_parametres()


def enregistrer(modifications: dict, utilisateur: str) -> list[str]:
    """Enregistre plusieurs réglages d'un coup. Une valeur vide retire le
    réglage (retour à la valeur par défaut). Tout est validé AVANT la première
    écriture ; renvoie la liste des clés réellement modifiées."""
    normalisees = {cle: normaliser(PAR_CLE[cle], brut)
                   for cle, brut in modifications.items()}
    # Contrôles croisés, sur l'état qui résulterait de l'enregistrement.
    def futur(cle: str) -> str:
        return normalisees[cle] if normalisees.get(cle) else (
            valeur_par_defaut(cle) if cle in normalisees else valeur(cle))
    if int(futur("pipeline.max_pages_lot")) < int(futur("pipeline.max_pages_bl")):
        raise ValueError("Le maximum de pages d'un scan ne peut pas être "
                         "inférieur au maximum de pages d'un bordereau.")
    if futur("boite.alias_achat") == futur("boite.alias_vente"):
        raise ValueError("Les fragments d'adresse des réceptions et des "
                         "expéditions doivent différer.")
    actuels = repository.lire_parametres()
    modifiees = []
    for cle, nouvelle in normalisees.items():
        if nouvelle == "":
            if cle in actuels:
                repository.supprimer_parametre(cle)
                modifiees.append(cle)
        elif actuels.get(cle) != nouvelle:
            repository.ecrire_parametre(cle, nouvelle, utilisateur)
            modifiees.append(cle)
    if modifiees:
        appliquer()
    return modifiees


def amorcer_depuis_environnement(cles: list[str], utilisateur: str) -> int:
    """Enregistre la valeur en vigueur des réglages cités, s'ils sont absents
    de la table. Le job d'ingestion s'en sert pour transmettre à l'application
    la boîte qu'il relève : la relève peut alors être lancée depuis
    l'application sans aucune ressaisie."""
    valeurs = {cle: os.environ.get(PAR_CLE[cle].env, "") for cle in cles}
    return repository.amorcer_parametres(valeurs, utilisateur)
