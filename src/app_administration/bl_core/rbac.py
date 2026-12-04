"""Contrôle d'accès basé sur les rôles (RBAC), strict par défaut.

Cette variante « scan » n'a plus d'application de saisie : les BL entrent par
le pipeline (copieur -> mail -> job) et, à défaut de rapprochement certain, par
l'écran de validation. Il n'y a donc plus de matrice OPERATIONS_CREATION.

Les RÔLES d'un utilisateur (email Databricks) sont lus dans la table
`roles_utilisateurs` (gérée dans l'application, Gestion ▸ onglet Rôles).
La MATRICE des droits par vue est portée ici, dans le code : elle change avec
les évolutions fonctionnelles de la solution et est donc versionnée avec elle.

Niveaux : AUCUN (vue masquée), LECTURE (consultation seule),
MODIFICATION (toutes les actions). En mode strict, une table vide, une erreur
de lecture ou un utilisateur inconnu donne ZÉRO droit. Le bootstrap initial se
fait explicitement avec BL_BOOTSTRAP_ADMINS, puis par l'écran Rôles.
"""

import logging

from . import repository
from .config import get_settings

logger = logging.getLogger("bl.rbac")

ROLE_LOG = "LOG"
ROLE_APPROS = "APPROS"
ROLE_ADV = "ADV"
ROLE_FINANCE = "FINANCE"
ROLE_ADMIN = "ADMIN_METIER"
ROLES = [ROLE_LOG, ROLE_APPROS, ROLE_ADV, ROLE_FINANCE, ROLE_ADMIN]

AUCUN, LECTURE, MODIFICATION = "aucun", "lecture", "modification"
_ORDRE = {AUCUN: 0, LECTURE: 1, MODIFICATION: 2}

# --- Matrice des droits : niveau par vue, par SENS et par rôle. -------------
# Les vues ne sont plus séparées en achat et vente : chacune affiche les deux
# sens. Les droits, eux, restent attachés au sens — un approvisionneur agit sur
# l'achat, l'ADV sur la vente. Une vue montre donc à chacun les sens qu'il peut
# lire, et n'autorise la modification que sur ceux où il en a le droit.
ACHAT, VENTE = "ACHAT", "VENTE"
SENS = (ACHAT, VENTE)

VUE_SUIVI = "Suivi des scans"
VUE_VALIDATION = "Scans à valider"
VUE_BL = "Bordereaux de livraison"
VUE_AVIS = "Avis d'expédition"
VUE_RAPPROCHEMENT = "Rapprochement BL / avis"
VUE_GESTION = "Gestion"

_TOUT_ADMIN = {ROLE_ADMIN: MODIFICATION}
VUES_ADMINISTRATION = {
    # Validation des scans que le pipeline n'a pas pu rapprocher. Créer un BL
    # depuis un scan est une écriture, d'où MODIFICATION.
    VUE_VALIDATION: {ACHAT: {ROLE_APPROS: MODIFICATION, **_TOUT_ADMIN},
                     VENTE: {ROLE_ADV: MODIFICATION, **_TOUT_ADMIN}},
    VUE_BL: {ACHAT: {ROLE_APPROS: MODIFICATION, ROLE_FINANCE: LECTURE, **_TOUT_ADMIN},
             VENTE: {ROLE_ADV: MODIFICATION, ROLE_FINANCE: LECTURE, **_TOUT_ADMIN}},
    VUE_AVIS: {ACHAT: {ROLE_APPROS: LECTURE, **_TOUT_ADMIN},
               VENTE: {ROLE_ADV: LECTURE, **_TOUT_ADMIN}},
    VUE_RAPPROCHEMENT: {
        ACHAT: {ROLE_APPROS: LECTURE, ROLE_FINANCE: LECTURE, **_TOUT_ADMIN},
        VENTE: {ROLE_ADV: LECTURE, ROLE_FINANCE: LECTURE, **_TOUT_ADMIN}},
    # Journal du pipeline : lecture pour les métiers, sur leur sens ; dépôt
    # manuel de secours réservé aux administrateurs.
    VUE_SUIVI: {ACHAT: {ROLE_APPROS: LECTURE, ROLE_FINANCE: LECTURE, **_TOUT_ADMIN},
                VENTE: {ROLE_ADV: LECTURE, ROLE_FINANCE: LECTURE, **_TOUT_ADMIN}},
    # Référentiels, rôles, qualité de la lecture et paramètres : une seule vue
    # à onglets, réservée aux administrateurs métier.
    VUE_GESTION: {ACHAT: dict(_TOUT_ADMIN), VENTE: dict(_TOUT_ADMIN)},
}


# Lancer à la demande la relève de la boîte, l'analyse des scans en attente et
# l'actualisation des avis d'expédition : ceux qui traitent les scans au
# quotidien, et les administrateurs.
ROLES_PIPELINE = (ROLE_APPROS, ROLE_ADV, ROLE_ADMIN)
# Rôles qui suivent un portefeuille de tiers (bascule « Mon portefeuille »).
ROLES_PORTEFEUILLE = (ROLE_APPROS, ROLE_ADV)


def peut_lancer_pipeline(ctx: dict) -> bool:
    """La personne peut-elle lancer la relève, l'analyse et l'actualisation
    des avis depuis l'application ?"""
    return not ctx["actif"] or any(r in ROLES_PIPELINE for r in ctx["roles"])


def suit_un_portefeuille(ctx: dict) -> bool:
    """La bascule « Mon portefeuille » est-elle proposée à cette personne ?"""
    return any(r in ROLES_PORTEFEUILLE for r in ctx["roles"])


def contexte_rbac(utilisateur: str) -> dict:
    """Retourne le contexte d'autorisation sans jamais ouvrir les droits sur
    une erreur technique."""
    settings = get_settings()
    normalized = (utilisateur or "").strip().lower()
    if settings.rbac_mode == "disabled":
        return {"actif": False, "roles": list(ROLES), "indisponible": False}
    if normalized in settings.bootstrap_admins:
        return {"actif": True, "roles": [ROLE_ADMIN], "indisponible": False}
    try:
        roles = repository.roles_utilisateur(normalized)
        invalid = sorted(set(roles) - set(ROLES))
        if invalid:
            logger.error("Rôles inconnus ignorés pour %s : %s", normalized, invalid)
        return {
            "actif": True,
            "roles": [role for role in roles if role in ROLES],
            "indisponible": False,
        }
    except Exception as exc:
        logger.exception("RBAC indisponible pour %s", normalized)
        return {
            "actif": True,
            "roles": [],
            "indisponible": True,
            "erreur": str(exc),
        }


def contexte_simule(roles: list[str] | None = None,
                    utilisateur: str | None = None) -> dict:
    """Contexte d'autorisation d'UNE AUTRE personne, ou d'un rôle : sert à
    l'aperçu « Voir en tant que » des administrateurs métier.

    Avec `utilisateur`, ses rôles sont lus comme à sa connexion (table des
    rôles, comptes de bootstrap) ; sinon ce sont les `roles` donnés. Le
    contexte est toujours actif — même si le contrôle des droits est désactivé
    dans cet environnement, c'est bien la matrice qui doit s'appliquer.

    Ne donne jamais plus de droits que ceux de la personne simulée : en cas
    d'erreur de lecture, aucun rôle. C'est à l'appelant de n'ouvrir l'aperçu
    qu'à un administrateur, qui a déjà tous les droits."""
    indisponible = False
    if utilisateur is not None:
        normalized = (utilisateur or "").strip().lower()
        if normalized in get_settings().bootstrap_admins:
            roles = [ROLE_ADMIN]
        else:
            try:
                roles = repository.roles_utilisateur(normalized)
            except Exception:
                logger.exception("Rôles illisibles pour l'aperçu de %s", normalized)
                roles, indisponible = [], True
    return {"actif": True, "simule": True, "indisponible": indisponible,
            "roles": [role for role in ROLES if role in set(roles or [])]}


def niveau_sens(vue: str, sens: str, ctx: dict) -> str:
    """Niveau d'accès de l'utilisateur sur une vue, pour un sens donné."""
    if not ctx["actif"]:
        return MODIFICATION
    droits = VUES_ADMINISTRATION.get(vue, {}).get(sens, {})
    niveaux = [droits.get(r, AUCUN) for r in ctx["roles"]] or [AUCUN]
    return max(niveaux, key=_ORDRE.get)


def niveau_vue(vue: str, ctx: dict) -> str:
    """Niveau d'accès sur une vue, tous sens confondus (le plus élevé)."""
    return max((niveau_sens(vue, sens, ctx) for sens in SENS), key=_ORDRE.get)


def sens_autorises(vue: str, ctx: dict, niveau: str = LECTURE) -> list[str]:
    """Les sens (ACHAT, VENTE) sur lesquels l'utilisateur a au moins `niveau`
    dans cette vue."""
    return [sens for sens in SENS
            if _ORDRE[niveau_sens(vue, sens, ctx)] >= _ORDRE[niveau]]


def exiger_vue(vue: str, ctx: dict, niveau: str = LECTURE,
               sens: str | None = None) -> None:
    """Garde serveur réutilisable avant une action sensible. Avec `sens`, le
    droit est exigé sur ce sens précisément."""
    obtenu = niveau_sens(vue, sens, ctx) if sens else niveau_vue(vue, ctx)
    if _ORDRE[obtenu] < _ORDRE[niveau]:
        raise PermissionError(f"Accès {niveau} refusé pour la vue « {vue} »"
                              + (f" ({sens.lower()})." if sens else "."))
