"""Application « Administration des BL » — V5.

Expérience « model-driven » modernisée :
  - navigation par sections, vues toujours visibles, filtrée par le RBAC ;
  - filtres en boutons (pills) avec icônes, périodes en boutons multi-
    sélection (ce mois / cette semaine / hier / aujourd'hui / personnalisé) ;
  - chips horizontales des filtres appliqués, retirables une à une ;
  - KPI sur les vues BL et DESADV ; tableau de bord enrichi (deltas) ;
  - toutes les grilles triables ; confirmation avant toute modification ou
    suppression ; visionneuse d'images plein format ;
  - RBAC strict et fermé par défaut : matrice bl_core/rbac.py + table
    roles_utilisateurs (Gestion ▸ Rôles).
"""

import datetime
import hashlib
import json
import logging
import time
import uuid

import pandas as pd
import streamlit as st
from bl_core import (extraction, parametres, pdf_bl, pipeline, rbac, repository,
                     scan_pdf, segmentation, ui)
from bl_core.config import get_settings
from bl_core.identity import get_current_user

st.set_page_config(page_title="Administration BL", page_icon="🗂️", layout="wide")

ui.configurer_logs()
ui.injecter_style()
logger = logging.getLogger("bl.administration")

utilisateur = get_current_user()
# Les réglages enregistrés dans l'application (Gestion ▸ Paramètres) priment
# sur app.yaml : ils sont appliqués avant toute lecture de la configuration.
parametres.appliquer()
SETTINGS = get_settings()
# Droits RÉELS de la personne connectée. Seul un administrateur métier peut
# ouvrir l'aperçu « Voir en tant que » : il a déjà tous les droits, l'aperçu
# ne peut donc que les restreindre.
CTX_REEL = rbac.contexte_rbac(utilisateur)
EST_ADMIN = rbac.ROLE_ADMIN in CTX_REEL["roles"]
# Aperçu en cours : {"type": "role" | "personne", "valeur": …, "libelle": …}.
APERCU = st.session_state.get("apercu") if EST_ADMIN else None
if APERCU and APERCU.get("type") == "personne":
    CTX_RBAC = rbac.contexte_simule(utilisateur=APERCU["valeur"])
elif APERCU:
    CTX_RBAC = rbac.contexte_simule(roles=[APERCU["valeur"]])
else:
    CTX_RBAC = CTX_REEL
# Lancer la relève, l'analyse ou l'actualisation des avis à la demande :
# approvisionneurs, ADV, administrateurs métier, et opérateurs désignés par
# BL_PIPELINE_OPERATEURS.
_identite_droits = (APERCU["valeur"] if APERCU and APERCU.get("type") == "personne"
                    else "" if APERCU else utilisateur)
PEUT_LANCER_PIPELINE = (rbac.peut_lancer_pipeline(CTX_RBAC)
                        or _identite_droits.strip().lower() in SETTINGS.pipeline_operateurs)
# Champ « Commande » et table des commandes : actifs une fois la migration
# V005 jouée. D'ici là, l'application fonctionne comme avant.
try:
    AVEC_COMMANDES = repository.commandes_disponibles()
except Exception:
    AVEC_COMMANDES = False
# Suivi des connexions : actif une fois la migration V006 jouée.
try:
    AVEC_CONNEXIONS = repository.connexions_disponibles()
except Exception:
    AVEC_CONNEXIONS = False
# Un onglet resté ouvert sans activité cesse de se signaler après ce délai :
# la base n'est pas tenue éveillée par un écran oublié.
BATTEMENT_SECONDES = 120
INACTIVITE_MAX_SECONDES = 30 * 60


def suivre_connexion(vue_courante: str = "") -> None:
    """Enregistre l'action en cours dans le journal des connexions. Un échec
    n'affecte jamais l'utilisation de l'application."""
    st.session_state["_derniere_action"] = time.time()
    if not AVEC_CONNEXIONS:
        return
    session = st.session_state.setdefault("_session_connexion", str(uuid.uuid4()))
    try:
        # Toujours la personne RÉELLEMENT connectée, même pendant un aperçu.
        repository.signaler_connexion(session, utilisateur, CTX_REEL["roles"],
                                      vue_courante, action=True)
    except Exception:
        logger.warning("Connexion non enregistrée", exc_info=True)


@st.fragment(run_every=BATTEMENT_SECONDES)
def battement_connexion() -> None:
    """Signale périodiquement que l'application est toujours ouverte, sans
    relancer la page. S'arrête après un long moment sans action."""
    session = st.session_state.get("_session_connexion")
    inactif = time.time() - st.session_state.get("_derniere_action", 0)
    # Rien à dire juste après une action (elle vient d'être enregistrée), ni
    # après un long moment sans action.
    if (not AVEC_CONNEXIONS or not session or inactif < BATTEMENT_SECONDES / 2
            or inactif > INACTIVITE_MAX_SECONDES):
        return
    try:
        repository.signaler_connexion(session, utilisateur, [], action=False)
    except Exception:
        pass


def _libelle_personne(email: str, nom: str = "", roles=None) -> str:
    roles = list(roles or [])
    return (f"👤 {nom} — {email}" if nom else f"👤 {email}") + (
        f"  ({', '.join(roles)})" if roles else "  (aucun rôle)")


def _changer_apercu() -> None:
    """Rappel du sélecteur « Voir en tant que » : exécuté avant le rendu, qui
    applique donc aussitôt les droits choisis."""
    choix = st.session_state.get("apercu_choix") or ""
    genre, _, valeur = choix.partition(":")
    # Un scan pris en charge est rendu à la file : la personne simulée n'y
    # aurait peut-être pas accès.
    ouvert = st.session_state.pop("scan_ouvert", None)
    st.session_state.pop("scan_pages_cache", None)
    if ouvert is not None:
        try:
            repository.liberer_scan(int(ouvert))
        except Exception:
            pass
    if genre not in ("role", "personne") or not valeur:
        st.session_state.pop("apercu", None)
        return
    libelle = (f"le rôle {valeur}" if genre == "role"
               else st.session_state.get("_apercu_libelles", {}).get(choix, valeur))
    st.session_state["apercu"] = {"type": genre, "valeur": valeur, "libelle": libelle}
    try:
        repository.tracer_evenement("RBAC", "APERCU", choix, utilisateur,
                                    {"libelle": libelle})
    except Exception:
        logger.warning("Aperçu non tracé", exc_info=True)


def _quitter_apercu() -> None:
    st.session_state["apercu_choix"] = ""
    _changer_apercu()


def bandeau_apercu() -> None:
    """Rappel permanent de l'aperçu en cours, avec la sortie à portée de clic."""
    if not APERCU:
        return
    roles = ", ".join(CTX_RBAC["roles"]) or "aucun rôle"
    with st.container(border=True):
        gauche, droite = st.columns([5, 1.3], vertical_alignment="center")
        gauche.markdown(
            f"👁️ **Aperçu des droits — vous voyez l'application comme "
            f"{APERCU['libelle']}** ({roles}). Les vues et les actions sont "
            "celles de ces droits. Vous restez connecté sous votre identité : "
            "**toute action que vous faites ici est réellement exécutée, et "
            "tracée à votre nom.**")
        droite.button("↩️ Quitter l'aperçu", key="apercu_quitter", type="primary",
                      width="stretch", on_click=_quitter_apercu)
TAILLE_PAGE = 50
EFFACER = "__effacer__"          # sentinelle : « retirer la clé » (défaut du widget)

VUE_SUIVI, VUE_VALIDATION = rbac.VUE_SUIVI, rbac.VUE_VALIDATION
VUE_BL, VUE_AVIS = rbac.VUE_BL, rbac.VUE_AVIS
VUE_RAPPROCHEMENT, VUE_GESTION = rbac.VUE_RAPPROCHEMENT, rbac.VUE_GESTION
# Achat et vente partagent les mêmes vues : le sens est une colonne et un
# filtre. Le menu suit le travail — traiter les scans, puis chercher un BL.
NAVIGATION = [
    ("Gestion des scans", [("📬", VUE_SUIVI), ("🧾", VUE_VALIDATION)]),
    ("Recherche de BL", [("📦", VUE_BL), ("📡", VUE_AVIS),
                         ("⚖️", VUE_RAPPROCHEMENT)]),
    ("Administration", [("⚙️", VUE_GESTION)]),
]
SECTION_DE_LA_VUE = {v: s for s, vues in NAVIGATION for _, v in vues}
# Libellé affiché quand il diffère du nom interne (clés nav/RBAC/routage).
LIBELLES_VUES = {VUE_GESTION: "Gestion et paramètres"}
# Ce que l'on fait dans chaque vue, en une phrase sous le titre.
AIDE_VUES = {
    VUE_SUIVI: "Tout ce qui est arrivé du copieur et ce que chaque scan est devenu.",
    VUE_VALIDATION: "Les bordereaux que la lecture automatique n'a pas pu créer "
                    "seule : vérifiez, corrigez, créez le BL.",
    VUE_BL: "Tous les BL, reçus et expédiés : recherche, pages scannées, "
            "export PDF, historique.",
    VUE_AVIS: "Les livraisons annoncées par les fournisseurs et les expéditions "
              "annoncées aux clients (venues de l'ERP).",
    VUE_RAPPROCHEMENT: "Les BL sans avis d'expédition, et les avis sans BL.",
    VUE_GESTION: "Référentiels, droits d'accès et réglages de la solution.",
}
# Vues qui exploitent toute la largeur : le fil d'Ariane y est remplacé par un
# titre compact, pour laisser la hauteur d'écran à l'image en relecture.
VUES_PLEIN_ECRAN = {VUE_VALIDATION}
SENS_LIBELLES = {repository.SENS_ACHAT: "Achat", repository.SENS_VENTE: "Vente"}
TYPES_DU_SENS = {repository.SENS_ACHAT: repository.TYPES_ACHAT,
                 repository.SENS_VENTE: repository.TYPES_VENTE}

# Colonne visée par le filtre de période des vues BL.
LIBELLES_CHAMP_DATE = ["📅 Date d'opération", "🖊️ Date de saisie"]
CHAMPS_DATE_PAR_LIBELLE = {
    LIBELLES_CHAMP_DATE[0]: repository.CHAMP_DATE_OPERATION,
    LIBELLES_CHAMP_DATE[1]: repository.CHAMP_DATE_SAISIE,
}

PERIODES = ["Aujourd'hui", "Hier", "Cette semaine", "Ce mois", "Personnalisé"]
ICONES_PERIODE = {"Aujourd'hui": "📅", "Hier": "🕑", "Cette semaine": "📆",
                  "Ce mois": "🗓️", "Personnalisé": "⚙️"}


def _vider_grille(cle: str) -> None:
    st.session_state.pop(cle, None)


# --- Validation des scans : un seul scan ouvert à la fois ------------------
def _fermer_scan_ouvert() -> None:
    """Quitter la vue libère le verrou : un scan pris par erreur ne reste pas
    bloqué pour les autres gestionnaires."""
    ouvert = st.session_state.pop("scan_ouvert", None)
    st.session_state.pop("scan_pages_cache", None)
    if ouvert is not None:
        try:
            repository.liberer_scan(int(ouvert))
        except Exception:
            logger.warning("Libération du scan %s impossible", ouvert)


# =====================================================================
# FILTRES : mises à jour différées, périodes en boutons, chips retirables
# =====================================================================
def _appliquer_maj_filtres() -> None:
    """Applique les modifications de filtres demandées par les chips AVANT
    l'instanciation des widgets (une valeur de widget ne peut pas être
    modifiée après coup dans le même run)."""
    for cle, valeur in st.session_state.pop("maj_filtres", {}).items():
        if isinstance(valeur, str) and valeur == EFFACER:
            st.session_state.pop(cle, None)
        else:
            st.session_state[cle] = valeur


def _demander_maj(cle: str, valeur) -> None:
    st.session_state.setdefault("maj_filtres", {})[cle] = valeur
    st.rerun()


def afficher_chips(chips: list[tuple[str, str, object]], cle_vue: str,
                   cles_effacer: list[str] | None = None) -> None:
    """Ligne horizontale des filtres appliqués : « libellé ✕ » ; un clic
    retire le filtre (valeur EFFACER = retour au défaut du widget).
    `cles_effacer` ajoute un bouton « Effacer les filtres » qui retire
    toutes les pills d'un coup (les clés reviennent à un état vide)."""
    if not chips:
        return
    with st.container(horizontal=True, key=f"chips_{cle_vue}", gap="small"):
        for i, (libelle, cle, valeur) in enumerate(chips):
            if st.button(f"{libelle}  ✕", key=f"chip_{cle_vue}_{i}"):
                _demander_maj(cle, valeur)
        if cles_effacer and st.button("🧹 Effacer les filtres", key=f"chip_raz_{cle_vue}"):
            maj = st.session_state.setdefault("maj_filtres", {})
            for cle in cles_effacer:
                # [] / "" / None selon le widget : une valeur « vide » explicite
                # (EFFACER ramènerait au DÉFAUT, pas à un état sans filtre).
                if cle.startswith("per_"):
                    maj[cle] = []
                elif cle.startswith(("f_num", "f_tiers", "pf_frs", "sl_adr", "sl_ent")):
                    maj[cle] = ""
                elif cle.startswith("f_sup"):
                    maj[cle] = False
                else:
                    maj[cle] = None
            st.rerun()


# =====================================================================
# ÉCRANS UTILISATEUR — capture/rappel des filtres, tri et colonnes d'une vue
# =====================================================================
def _serialiser_valeur(cle: str, valeur):
    if cle.startswith("perso_") and valeur:
        return [valeur[0].isoformat(), valeur[1].isoformat()]
    return valeur


def _deserialiser_valeur(cle: str, valeur):
    if cle.startswith("perso_") and valeur:
        return (datetime.date.fromisoformat(valeur[0]),
                datetime.date.fromisoformat(valeur[1]))
    return valeur


def gestion_ecrans(vue_id: str, cles: list[str]) -> None:
    """Contrôle discret « 🖥️ Écrans » : sauvegarde l'état courant (filtres,
    tri, colonnes) sous un nom et le rappelle d'un clic. Les derniers filtres
    utilisés sont, eux, mémorisés automatiquement (`memoriser_filtres`)."""
    with st.popover("🖥️ Écrans", width="content"):
        try:
            ecrans = repository.lister_ecrans(utilisateur, vue_id)
        except Exception as e:
            st.caption(f"Écrans indisponibles : {e}")
            return
        ecrans = ecrans[ecrans["nom"] != NOM_DERNIER_ETAT]
        if not ecrans.empty:
            st.caption("Mes écrans :")
            for _, ligne in ecrans.iterrows():
                c1, c2 = st.columns([5, 1])
                marque = " ⭐" if ligne["est_defaut"] else ""
                if c1.button(f"🖥️ {ligne['nom']}{marque}", key=f"ec_ap_{vue_id}_{ligne['nom']}",
                             width="stretch"):
                    try:
                        etat = json.loads(ligne["etat"])
                        maj = st.session_state.setdefault("maj_filtres", {})
                        for k in cles:                       # état complet : les clés
                            maj[k] = _deserialiser_valeur(k, etat.get(k))   # absentes -> None
                        st.rerun()
                    except Exception as e:
                        st.error(f"Écran illisible : {e}")
                if c2.button("🗑️", key=f"ec_sup_{vue_id}_{ligne['nom']}",
                             help="Supprimer cet écran"):
                    repository.supprimer_ecran(utilisateur, vue_id, ligne["nom"])
                    st.rerun()
            st.divider()
        nom = st.text_input("Nom de l'écran", key=f"ec_nom_{vue_id}",
                            placeholder="Ex. « Mes fournisseurs, cette semaine »").strip()
        defaut = st.checkbox("Écran de départ de cette vue", key=f"ec_def_{vue_id}",
                             help="Appliqué à votre toute première visite de la "
                                  "vue ; ensuite, vos derniers filtres sont repris.")
        if st.button("💾 Enregistrer l'écran actuel", key=f"ec_save_{vue_id}",
                     type="primary", width="stretch", disabled=not nom):
            etat = {k: _serialiser_valeur(k, st.session_state.get(k)) for k in cles}
            try:
                repository.sauver_ecran(utilisateur, vue_id, nom, json.dumps(etat), defaut)
                ui.set_flash("toast", f"Écran « {nom} » enregistré.")
                st.rerun()
            except Exception as e:
                st.error(f"Enregistrement impossible : {e}")


NOM_DERNIER_ETAT = "__dernier__"     # écran réservé : derniers filtres utilisés


def memoriser_filtres(vue_id: str, cles: list[str]) -> None:
    """Rend les filtres d'une vue PERSISTANTS.

    Streamlit oublie la valeur d'un filtre dès que son widget n'est plus
    affiché — donc à chaque changement de vue. Cette fonction, appelée au
    début de chaque vue (avant ses widgets) :

    * à l'ARRIVÉE sur la vue, restitue les derniers filtres utilisés : ceux de
      la session en cours, sinon ceux de la dernière visite (enregistrés par
      utilisateur), sinon l'écran par défaut choisi par l'utilisateur ;
    * ensuite, à chaque interaction, mémorise l'état courant.

    Les filtres survivent ainsi au changement de vue, au rechargement de la
    page et à la reconnexion."""
    memoire = st.session_state.setdefault("_filtres_memoire", {})
    restaures = st.session_state.setdefault("_filtres_restaures", set())
    if vue_id not in restaures:
        restaures.add(vue_id)
        etat = memoire.get(vue_id)
        if etat is None:
            try:
                ecrans = repository.lister_ecrans(utilisateur, vue_id)
                dernier = ecrans[ecrans["nom"] == NOM_DERNIER_ETAT]
                defaut = ecrans[ecrans["est_defaut"]]
                source = dernier if not dernier.empty else defaut
                etat = json.loads(source.iloc[0]["etat"]) if not source.empty else None
            except Exception:
                etat = None
        if etat:
            memoire[vue_id] = etat
            maj = {}
            for cle in cles:
                if cle not in etat:
                    continue
                valeur = _deserialiser_valeur(cle, etat[cle])
                if st.session_state.get(cle, None) != valeur:
                    maj[cle] = valeur
            if maj:
                st.session_state.setdefault("maj_filtres", {}).update(maj)
                st.rerun()
        return
    etat = {cle: _serialiser_valeur(cle, st.session_state[cle])
            for cle in cles if cle in st.session_state}
    if etat and etat != memoire.get(vue_id):
        memoire[vue_id] = etat
        if APERCU:
            return             # un aperçu ne modifie pas les filtres enregistrés
        try:
            repository.sauver_ecran(utilisateur, vue_id, NOM_DERNIER_ETAT,
                                    json.dumps(etat, default=str), False)
        except Exception:
            logger.warning("Filtres de « %s » non enregistrés", vue_id)


@st.dialog("🗓️ Période personnalisée")
def dialog_periode_perso(cle: str):
    ajd = repository.maintenant_local().date()
    stocke = st.session_state.get(f"perso_{cle}") or (ajd - datetime.timedelta(days=7), ajd)
    deb = st.date_input("Du", value=stocke[0], key=f"perso_deb_{cle}")
    fin = st.date_input("Au", value=stocke[1], key=f"perso_fin_{cle}")
    col_ok, col_ko = st.columns(2)
    if col_ok.button("✅ Appliquer", type="primary", width="stretch"):
        if deb > fin:
            st.error("La date de début doit précéder la date de fin.")
            st.stop()
        st.session_state[f"perso_{cle}"] = (deb, fin)
        st.session_state.pop(f"perso_demande_{cle}", None)
        st.rerun()
    if col_ko.button("Annuler", width="stretch"):
        sel = [o for o in st.session_state.get(f"per_{cle}", []) if o != "Personnalisé"]
        st.session_state.pop(f"perso_demande_{cle}", None)
        _demander_maj(f"per_{cle}", sel)


def filtre_periode(cle: str, libelle: str = "Période",
                   defaut: tuple = ("Hier", "Aujourd'hui")):
    """Filtre de dates en boutons multi-sélection. Renvoie (dmin, dmax, sel) —
    l'enveloppe [min, max] des périodes cochées, None sans sélection."""
    sel = st.pills(libelle, PERIODES, selection_mode="multi", default=list(defaut),
                   key=f"per_{cle}",
                   format_func=lambda o: f"{ICONES_PERIODE[o]} {o}") or []
    ajd = repository.maintenant_local().date()
    hier = ajd - datetime.timedelta(days=1)
    bornes = []
    for o in sel:
        if o == "Aujourd'hui":
            bornes.append((ajd, ajd))
        elif o == "Hier":
            bornes.append((hier, hier))
        elif o == "Cette semaine":
            bornes.append((ajd - datetime.timedelta(days=ajd.weekday()), ajd))
        elif o == "Ce mois":
            bornes.append((ajd.replace(day=1), ajd))
        elif o == "Personnalisé":
            perso = st.session_state.get(f"perso_{cle}")
            if perso:
                bornes.append(tuple(perso))
                if st.button("✏️ Modifier la période personnalisée", key=f"editper_{cle}"):
                    dialog_periode_perso(cle)
            elif not st.session_state.get(f"perso_demande_{cle}"):
                st.session_state[f"perso_demande_{cle}"] = True
                dialog_periode_perso(cle)
            elif st.button("🗓️ Choisir les dates…", key=f"choisirper_{cle}"):
                dialog_periode_perso(cle)
    if not bornes:
        return None, None, sel
    return min(b[0] for b in bornes), max(b[1] for b in bornes), sel


def chips_periode(cle: str, sel: list) -> list[tuple[str, str, object]]:
    """Une chip par période sélectionnée (retirables une à une)."""
    chips = []
    for o in sel:
        libelle = f"{ICONES_PERIODE[o]} {o}"
        if o == "Personnalisé" and st.session_state.get(f"perso_{cle}"):
            deb, fin = st.session_state[f"perso_{cle}"]
            libelle = f"🗓️ Du {deb:%d/%m} au {fin:%d/%m}"
        chips.append((libelle, f"per_{cle}", [x for x in sel if x != o]))
    return chips


def _tri_grille(df: pd.DataFrame, cle: str,
                libelles: dict | None = None) -> tuple[pd.DataFrame, str]:
    """Tri des grilles éditables (le tri natif est désactivé quand l'ajout de
    lignes est possible) : colonne en pills + sens. Renvoie (df trié, suffixe
    de clé) — le suffixe fait recréer l'éditeur à chaque changement de tri,
    sinon les éditions en cours seraient réappliquées aux mauvaises lignes."""
    if df.empty or not len(df.columns):
        return df, ""
    libelles = libelles or {}
    with st.container(horizontal=True, vertical_alignment="bottom", gap="small"):
        col_tri = st.pills("Trier par", list(df.columns), key=f"tri_{cle}",
                           format_func=lambda c: libelles.get(c, c))
        sens = st.segmented_control("Sens", ["⬆️", "⬇️"], key=f"sens_tri_{cle}",
                                    default="⬆️", label_visibility="hidden")
    if not col_tri:
        return df, ""
    df = df.sort_values(col_tri, ascending=(sens != "⬇️"), kind="stable",
                        na_position="last").reset_index(drop=True)
    return df, f"_{col_tri}_{'d' if sens == '⬇️' else 'a'}"


# =====================================================================
# NAVIGATION LATÉRALE — sections texte + vues visibles, filtrée par le RBAC
# =====================================================================
_appliquer_maj_filtres()

# --- « Mon portefeuille » ----------------------------------------------------
# Proposé aux approvisionneurs et aux ADV : quand la bascule est activée (elle
# l'est par défaut), les BL, les avis d'expédition et le rapprochement ne
# montrent que les tiers du portefeuille de la personne. Son portefeuille est
# celui du ou des gestionnaires qui portent son adresse e-mail.
A_UN_PORTEFEUILLE = rbac.suit_un_portefeuille(CTX_RBAC)
try:
    MES_CODES = (repository.codes_gestionnaire(_identite_droits)
                 if A_UN_PORTEFEUILLE and _identite_droits else [])
except Exception:
    MES_CODES = []
# L'état de la bascule est tenu hors du widget : Streamlit oublie la valeur
# d'un widget dès qu'un rendu s'interrompt avant lui (changement de vue).
PORTEFEUILLE_ACTIF = bool(A_UN_PORTEFEUILLE and MES_CODES
                          and st.session_state.setdefault("portefeuille_actif", True))


def _basculer_portefeuille() -> None:
    st.session_state["portefeuille_actif"] = bool(
        st.session_state.get("mon_portefeuille"))


def bascule_portefeuille() -> None:
    """La bascule « Mon portefeuille » de l'en-tête."""
    if MES_CODES:
        aide = ("Activée : les BL, les avis d'expédition et le rapprochement ne "
                "montrent que les tiers de votre portefeuille ("
                + ", ".join(MES_CODES) + "). Désactivez-la pour tout voir.")
    elif APERCU and APERCU.get("type") == "role":
        aide = ("Aperçu d'un rôle : il n'y a pas de portefeuille à montrer. "
                "Choisissez une personne pour voir le sien.")
    else:
        aide = ("Aucun portefeuille n'est rattaché à cette adresse e-mail : un "
                "administrateur doit la renseigner sur un gestionnaire "
                "(Gestion ▸ Gestionnaires), puis lui attribuer des tiers "
                "(Gestion ▸ Portefeuilles).")
    st.session_state["mon_portefeuille"] = PORTEFEUILLE_ACTIF
    st.toggle("💼 Mon portefeuille", key="mon_portefeuille",
              disabled=not MES_CODES, on_change=_basculer_portefeuille, help=aide)


def filtre_gestionnaire(cle: str, aide: str):
    """Filtre « Gestionnaire » d'une vue. Avec « Mon portefeuille » activé, il
    est imposé : ce sont les codes de la personne. Sinon, un gestionnaire au
    choix (ou aucun). Renvoie une liste de codes, un code, ou ""."""
    if PORTEFEUILLE_ACTIF:
        st.caption("💼 **Mon portefeuille** est activé (bascule en haut à "
                   "droite) : seuls vos tiers sont affichés. Désactivez-la "
                   "pour choisir un autre gestionnaire, ou tout voir.")
        return list(MES_CODES)
    return st.pills("Gestionnaire", repository.lister_gestionnaires(),
                    key=cle, help=aide) or ""


def chip_gestionnaire(f_gest, cle: str) -> list:
    """La pastille du filtre gestionnaire : retirer celle du portefeuille
    désactive la bascule."""
    if PORTEFEUILLE_ACTIF:
        return [("💼 Mon portefeuille", "portefeuille_actif", False)]
    return [(f"👤 {f_gest}", cle, None)] if f_gest else []

NAV_VISIBLE = [(s, [(i, v) for i, v in vues
                    if rbac.niveau_vue(v, CTX_RBAC) != rbac.AUCUN])
               for s, vues in NAVIGATION]
NAV_VISIBLE = [(s, vues) for s, vues in NAV_VISIBLE if vues]
VUES_VISIBLES = [v for _, vues in NAV_VISIBLE for _, v in vues]

if not VUES_VISIBLES:
    ui.entete_app("Administration des BL")
    suivre_connexion("")
    if APERCU:
        bandeau_apercu()
        st.info("Avec ces droits, **aucune vue n'est accessible** : la personne "
                "verrait le message « Aucune vue ne vous est autorisée » et "
                "devrait demander un rôle.")
        st.stop()
    if CTX_RBAC.get("indisponible"):
        st.error(
            "Le contrôle des droits est indisponible. L'accès est fermé par sécurité."
        )
    else:
        st.error("Aucune vue ne vous est autorisée. Demandez un rôle à l'administrateur "
                 "métier (table roles_utilisateurs / vue Gestion ▸ Rôles).")
    st.stop()

st.session_state.setdefault("nav_vue", VUES_VISIBLES[0])
if st.session_state.nav_vue not in VUES_VISIBLES:
    st.session_state.nav_vue = VUES_VISIBLES[0]

try:
    FILE = repository.compteurs_file()
except Exception:
    FILE = {}


def _en_file(vue_nom: str, *statuts: str) -> int:
    """Nombre de scans dans ces statuts, sur les sens que l'utilisateur voit
    dans cette vue."""
    return sum(FILE.get((sens, statut), 0)
               for sens in rbac.sens_autorises(vue_nom, CTX_RBAC)
               for statut in statuts)


def filtre_sens(cle: str, vue_nom: str) -> list[str]:
    """Filtre « Sens » d'une vue. Renvoie les sens à afficher : celui choisi,
    sinon tous ceux que l'utilisateur a le droit de voir. Le filtre n'est pas
    proposé à qui ne voit qu'un seul sens."""
    autorises = rbac.sens_autorises(vue_nom, CTX_RBAC)
    if len(autorises) <= 1:
        return autorises
    choix = st.pills("Sens", autorises, key=cle, format_func=SENS_LIBELLES.get)
    return [choix] if choix in autorises else autorises


def modifiable(vue_nom: str, sens) -> bool:
    """L'utilisateur peut-il modifier, dans cette vue, tous les sens cités ?"""
    cibles = [sens] if isinstance(sens, str) else list(sens)
    return bool(cibles) and all(
        rbac.niveau_sens(vue_nom, s, CTX_RBAC) == rbac.MODIFICATION for s in cibles)


def aller_a(nouvelle_vue: str) -> None:
    """Change de vue. Les filtres de la vue d'arrivée sont restitués."""
    if nouvelle_vue != st.session_state.get("nav_vue"):
        _fermer_scan_ouvert()
    st.session_state.nav_vue = nouvelle_vue
    st.session_state.pop("_filtres_restaures", None)
    st.rerun()


with st.sidebar:
    ui.afficher_logo()
    st.divider()
    for section, vues in NAV_VISIBLE:
        ui.section_nav(section)
        for icone, v in vues:
            actif = st.session_state.nav_vue == v
            libelle = LIBELLES_VUES.get(v, v)
            # Pastille : ce qui attend une décision dans cette vue.
            attente = 0
            if v == VUE_VALIDATION:
                attente = _en_file(v, repository.STATUT_SCAN_A_VALIDER,
                                   repository.STATUT_SCAN_A_DECOUPER)
            elif v == VUE_SUIVI:
                attente = _en_file(v, repository.STATUT_SCAN_ERREUR)
            if attente:
                libelle = f"{libelle}  ·  {attente}"
            if st.button(f"{icone}  {libelle}", key=f"nav_{v}", width="stretch",
                         type="primary" if actif else "secondary"):
                aller_a(v)
    if EST_ADMIN:
        # Aperçu des droits : réservé aux administrateurs métier.
        st.divider()
        ui.section_nav("Aperçu des droits")
        try:
            personnes = repository.lister_personnes()
        except Exception:
            personnes = pd.DataFrame(columns=["email", "nom", "roles"])
        libelles = {"": "— Moi-même (aucun aperçu)"}
        libelles.update({f"role:{r}": f"🔐 Rôle {r}" for r in rbac.ROLES})
        for _, personne in personnes.iterrows():
            if str(personne["email"]).strip().lower() == utilisateur.strip().lower():
                continue
            libelles[f"personne:{personne['email']}"] = _libelle_personne(
                personne["email"], personne["nom"], personne["roles"])
        st.session_state["_apercu_libelles"] = {
            cle: (texte.split("  (")[0].removeprefix("👤 "))
            for cle, texte in libelles.items() if cle.startswith("personne:")}
        # L'aperçu en cours est tenu par `st.session_state["apercu"]`, pas par
        # ce sélecteur : Streamlit oublie la valeur d'un widget dès qu'un
        # rendu s'interrompt avant lui (changement de vue). Le sélecteur est
        # donc recalé sur l'aperçu à chaque rendu.
        courant = f"{APERCU['type']}:{APERCU['valeur']}" if APERCU else ""
        if courant not in libelles:         # personne retirée entre-temps
            st.session_state.pop("apercu", None)
            st.rerun()
        st.session_state["apercu_choix"] = courant
        st.selectbox(
            "Voir l'application en tant que", list(libelles),
            key="apercu_choix", format_func=libelles.get, on_change=_changer_apercu,
            help="Affiche les vues et les actions qu'aurait cette personne, ou "
                 "une personne ayant ce rôle. Vos propres droits ne changent "
                 "pas, et ce que vous faites reste tracé à votre nom.")

vue = st.session_state.nav_vue
section = SECTION_DE_LA_VUE.get(vue, "")
NIVEAU = rbac.niveau_vue(vue, CTX_RBAC)
LECTURE_SEULE = NIVEAU == rbac.LECTURE

PLEIN_ECRAN = vue in VUES_PLEIN_ECRAN
# Titre et contexte sur une seule ligne, y compris sur les vues plein écran :
# l'en-tête tient désormais sur une bande, la place gagnée reste à l'image.
ui.entete_app("Administration des BL", utilisateur=utilisateur,
              environnement=SETTINGS.environment, roles=CTX_RBAC["roles"],
              apercu=APERCU["libelle"] if APERCU else "",
              bascule=bascule_portefeuille if A_UN_PORTEFEUILLE else None)
suivre_connexion(vue)
battement_connexion()
bandeau_apercu()
ui.show_flash()


def _sens_du_bl(bl) -> str:
    """Sens (ACHAT / VENTE) d'une ligne de BL."""
    sens = bl.get("sens")
    if isinstance(sens, str) and sens in SENS_LIBELLES:
        return sens
    return repository.sens_operation(bl.get("type_operation") or repository.TYPE_RECEPTION)


@st.dialog("✏️ Fiche du BL", width="medium")
def dialog_modifier_bl(bl: dict, ids_photos: list[str], cle_grille: str):
    sens_bl = _sens_du_bl(bl)
    rbac.exiger_vue(VUE_BL, CTX_RBAC, rbac.MODIFICATION, sens=sens_bl)
    type_tiers = (repository.TIERS_CLIENT if sens_bl == repository.SENS_VENTE
                  else repository.TIERS_FOURNISSEUR)

    st.caption(f"{SENS_LIBELLES[sens_bl]} · enregistré par "
               f"{bl.get('saisie_par') or '?'} le {bl.get('saisie_le') or '?'}")

    with st.form("fiche_bl"):
        numero = st.text_input("Numéro de BL", value=bl["numero_bl"], max_chars=60)
        date_op = st.date_input("Date", value=bl.get("date_reception"),
                                format="DD/MM/YYYY")
        tiers_options = repository.lister_tiers(type_tiers)
        index_tiers = (tiers_options.index(bl["nom_fournisseur"])
                       if bl.get("nom_fournisseur") in tiers_options else None)
        nouveau_tiers = st.selectbox(
            "Tiers", options=tiers_options, index=index_tiers,
            placeholder="Tapez quelques lettres pour chercher…")
        commande = st.text_input(
            "Commande", value=bl.get("commande") or "", max_chars=60,
            disabled=not AVEC_COMMANDES,
            placeholder="Facultatif — ex. CO-000123, PO-1026035228, NPEM-000123",
            help="Reconnue sous sa forme courte ou longue si l'ERP la connaît.")

        if st.form_submit_button("💾 Enregistrer", type="primary", width="stretch"):
            champs_fiche = {
                "numero_bl": numero.strip(), "date_reception": date_op,
                "nom_fournisseur": nouveau_tiers}
            if AVEC_COMMANDES:
                connue = _commande_connue(commande, sens_bl)
                champs_fiche["commande"] = (connue["commande"] if connue
                                            else commande.strip())
            st.session_state["fiche_a_confirmer"] = champs_fiche

    # Confirmation en deux temps, dans la même boîte de dialogue.
    champs = st.session_state.get("fiche_a_confirmer")
    if champs is not None:
        st.warning(f"Enregistrer les modifications du BL « {champs['numero_bl']} » ?")
        connue = _commande_connue(champs.get("commande") or "", sens_bl)
        if connue and connue.get("tiers") and connue["tiers"] != champs["nom_fournisseur"]:
            st.caption(f"⚠️ La commande « {connue['commande']} » est passée chez "
                       f"« {connue['tiers']} ».")
        col_ok, col_ko = st.columns(2)
        if col_ok.button("✅ Confirmer", type="primary", width="stretch"):
            st.session_state.pop("fiche_a_confirmer", None)
            try:
                repository.mettre_a_jour_bl(
                    bl["id_bl"], champs, utilisateur, expected_version=bl.get("version")
                )
            except ValueError as e:            # numéro de BL déjà pris
                st.error(str(e))
                st.stop()
            ui.set_flash("success", f"BL {champs['numero_bl']} mis à jour.")
            _vider_grille(cle_grille)
            st.rerun()
        if col_ko.button("Annuler", width="stretch"):
            st.session_state.pop("fiche_a_confirmer", None)


@st.dialog("🖼️ Pages du BL", width="large")
def dialog_voir_images(bl: dict, ids_photos: list[str], cle_grille: str = ""):
    numero_bl, id_bl = bl.get("numero_bl", ""), bl.get("id_bl")
    if not ids_photos:
        st.info("Aucune page attachée à ce BL.")
        return
    pages, ids_lus, erreurs = [], [], 0
    for id_photo in ids_photos:
        try:
            pages.append(repository.telecharger_photo(id_photo))
            ids_lus.append(id_photo)
        except Exception:
            erreurs += 1
    if erreurs:
        st.warning(f"{erreurs} page(s) inaccessible(s).")
    if not pages:
        return
    rotations = ui.visionneuse_images(pages, f"BL {numero_bl}", cle=f"vis_bl_{id_bl}",
                                      reserve=170, ajustement="hauteur")
    # Une page redressée ici peut être enregistrée ainsi dans le BL.
    if rotations and modifiable(VUE_BL, _sens_du_bl(bl)):
        st.info(f"↻ {len(rotations)} page(s) pivotée(s). Enregistrez pour que le "
                "BL garde cette orientation.")
        if st.button("💾 Enregistrer l'orientation des pages", type="primary",
                     key=f"rot_bl_{id_bl}"):
            rbac.exiger_vue(VUE_BL, CTX_RBAC, rbac.MODIFICATION, sens=_sens_du_bl(bl))
            try:
                repository.remplacer_pages_bl(
                    id_bl, {ids_lus[index]: scan_pdf.pivoter(pages[index], angle)
                            for index, angle in rotations.items()}, utilisateur)
            except Exception as exc:
                st.error(f"Enregistrement impossible : {exc}")
            else:
                ui.set_flash("success", f"Orientation enregistrée pour "
                                        f"{len(rotations)} page(s) du BL {numero_bl}.")
                if cle_grille:
                    _vider_grille(cle_grille)
                st.rerun()
    elif rotations:
        st.caption("Rotation d'affichage seulement : vos droits ne permettent "
                   "pas de modifier ce BL.")


@st.dialog("📄 Export PDF du BL", width="medium")
def dialog_export_pdf(bl: dict, ids_photos: list[str]):
    """PDF d'archivage/litige : métadonnées + pages scannées."""
    numero = bl.get("numero_bl", "")
    meta = [
        ("Numéro de BL", numero),
        ("Sens", SENS_LIBELLES[_sens_du_bl(bl)]),
        ("Date", bl.get("date_reception")),
        ("Tiers", bl.get("nom_fournisseur")),
        ("Enregistré par / le", f"{bl.get('saisie_par') or '—'} · {bl.get('saisie_le') or '—'}"),
        ("Modifié par / le", f"{bl.get('modifie_par') or '—'} · {bl.get('modifie_le') or '—'}"),
    ]
    pages = []
    for id_photo in ids_photos:
        try:
            pages.append(repository.telecharger_photo(id_photo))
        except Exception:
            pass
    with st.spinner("Génération du PDF…"):
        try:
            octets = pdf_bl.generer_pdf_bl(meta, pages, f"BL {numero}")
        except Exception as e:
            st.error(f"Génération du PDF impossible : {e}")
            return
    st.success(f"PDF prêt : page de garde + {len(pages)} page(s) scannée(s).")
    st.download_button("⬇️ Télécharger le PDF", data=octets,
                       file_name=f"BL_{numero}.pdf".replace(" ", "_"),
                       mime="application/pdf", type="primary",
                       width="stretch")


@st.dialog("🕘 Historique du BL", width="large")
def dialog_historique_bl(numero_bl: str, id_bl: str):
    """Audit : qui a changé quoi, quand — avec impression."""
    try:
        df = repository.lire_audit_bl(id_bl)
    except Exception as e:
        st.error(f"Historique indisponible : {e} (migrations V5 exécutées ?)")
        return
    st.caption(f"BL {numero_bl}")
    if df is None or df.empty:
        st.info("Aucun événement d'historique pour ce BL (l'audit trace les "
                "créations et modifications depuis la V5).")
        return
    df_aff = df.rename(columns={
        "modifie_le": "Quand", "evenement": "Événement", "champ": "Champ",
        "valeur_avant": "Avant", "valeur_apres": "Après", "modifie_par": "Par"})
    st.dataframe(df_aff, hide_index=True, width="stretch")
    ui.bouton_imprimer_tableau(df_aff, f"Historique du BL {numero_bl}")


@st.dialog("🗑️ Confirmation")
def dialog_supprimer_bls(df: pd.DataFrame, ids: list[str], cle_grille: str):
    for sens_bl in set(df[df["id_bl"].isin(ids)]["sens"]):
        rbac.exiger_vue(VUE_BL, CTX_RBAC, rbac.MODIFICATION, sens=sens_bl)
    st.warning(f"Supprimer logiquement {len(ids)} BL ? Ils resteront restaurables "
               "(case « Inclure les BL supprimés »).")
    col_oui, col_non = st.columns(2)
    if col_oui.button("✅ Confirmer la suppression", type="primary", width="stretch"):
        for id_bl in ids:
            row = df[df["id_bl"] == id_bl].iloc[0]
            repository.supprimer_bl(
                id_bl, utilisateur, expected_version=int(row["version"])
            )
        ui.set_flash("success", f"{len(ids)} BL supprimé(s) logiquement.")
        _vider_grille(cle_grille)
        st.rerun()
    if col_non.button("Annuler", width="stretch"):
        st.rerun()


@st.dialog("✅ Confirmation")
def dialog_confirmer_grille(nom_ref: str, nom_vue: str, df_avant: pd.DataFrame,
                            df_apres: pd.DataFrame, valeurs_fixes: dict | None,
                            cle_grille: str):
    rbac.exiger_vue(vue, CTX_RBAC, rbac.MODIFICATION)
    st.warning(f"Appliquer les modifications de la grille « {nom_vue} » ? "
               "Les lignes supprimées le seront définitivement.")
    col_oui, col_non = st.columns(2)
    if col_oui.button("✅ Confirmer", type="primary", width="stretch"):
        try:
            ajouts, suppressions = repository.sauver_referentiel(
                nom_ref, df_avant, df_apres, valeurs_fixes, utilisateur)
            if ajouts or suppressions:
                ui.set_flash("success", f"{nom_vue} : {ajouts} ajout(s)/modification(s), "
                                        f"{suppressions} suppression(s).")
            else:
                ui.set_flash("info", "Aucune modification à enregistrer.")
        except ValueError as e:
            st.error(str(e))
            st.stop()
        except Exception as e:
            st.error(f"Échec de l'enregistrement : {e}")
            st.stop()
        _vider_grille(cle_grille)
        st.rerun()
    if col_non.button("Annuler", width="stretch"):
        st.rerun()


@st.dialog("♻️ Confirmation")
def dialog_confirmer_restauration(df: pd.DataFrame, ids: list[str], cle_grille: str):
    for sens_bl in set(df[df["id_bl"].isin(ids)]["sens"]):
        rbac.exiger_vue(VUE_BL, CTX_RBAC, rbac.MODIFICATION, sens=sens_bl)
    st.warning(f"Restaurer {len(ids)} BL supprimé(s) ?")
    col_oui, col_non = st.columns(2)
    if col_oui.button("✅ Confirmer", type="primary", width="stretch"):
        for id_bl in ids:
            row = df[df["id_bl"] == id_bl].iloc[0]
            repository.restaurer_bl(
                id_bl, utilisateur, expected_version=int(row["version"])
            )
        ui.set_flash("success", f"{len(ids)} BL restauré(s).")
        _vider_grille(cle_grille)
        st.rerun()
    if col_non.button("Annuler", width="stretch"):
        st.rerun()


# =====================================================================
# VUES « BL » (réception / expédition) — KPI + grille + ruban d'actions
# =====================================================================
ORIGINES_BL = {"SCAN_AUTO": "🤖 Automatique",
               "SCAN_RATTRAPE": "🤖 Automatique, à l'arrivée de l'avis",
               "SCAN_VALIDE": "👤 Validé", "MANUEL": "✍️ Manuel"}


def _etat_avis(sens, rapproche, commande) -> str:
    """Colonne « Avis d'expédition » d'un BL."""
    if pd.notna(rapproche) and bool(rapproche):
        return "🔗 trouvé"
    if pd.notna(commande) and not repository.avis_attendu(sens, commande):
        return "non attendu"
    return "—"


def vue_bl() -> None:
    """Tous les BL — achat et vente — dans une seule vue : le sens est une
    colonne et un filtre. Chacun n'y voit que les sens que ses droits ouvrent,
    et ne peut modifier que ceux où il en a le droit."""
    cle_grille, cle_page = "grille_bl", "page_bl"
    cles_ecran = ["per_bl", "perso_bl", "f_num_bl", "f_tiers_bl", "f_sens_bl",
                  "f_gest_bl", "f_sup_bl", "cols_bl", "f_champdate_bl", "f_cmd_bl"]
    memoriser_filtres("bl", cles_ecran)

    # --- Filtres (boutons + saisies) ---
    with st.expander("🔍 Filtres", expanded=False):
        # La période s'applique au choix à la date du BL ou à la date
        # d'enregistrement : un BL de 2024 enregistré hier est introuvable par
        # sa seule date.
        libelle_champ = st.segmented_control(
            "La période porte sur", LIBELLES_CHAMP_DATE,
            default=LIBELLES_CHAMP_DATE[0], key="f_champdate_bl")
        champ_date = CHAMPS_DATE_PAR_LIBELLE.get(
            libelle_champ, repository.CHAMP_DATE_OPERATION)
        dmin, dmax, sel_per = filtre_periode("bl")
        c1, c2, c3 = st.columns(3)
        f_numero = c1.text_input("Numéro contient", key="f_num_bl").strip()
        f_tiers = c2.text_input("Tiers contient", key="f_tiers_bl").strip()
        f_cmd = c3.text_input("Commande contient", key="f_cmd_bl",
                              disabled=not AVEC_COMMANDES).strip()
        sens_affiches = filtre_sens("f_sens_bl", VUE_BL)
        f_gest = filtre_gestionnaire("f_gest_bl", "BL des tiers de son portefeuille.")
        f_suppr = st.checkbox("Inclure les BL supprimés", key="f_sup_bl")
    types = [t for sens in sens_affiches for t in TYPES_DU_SENS[sens]]

    # --- Écrans + colonnes affichées (contrôles discrets) ---
    colonnes_dispo = ["Numéro", "Date", "Sens", "Tiers", "Commande",
                      "Avis d'expédition", "Créé par", "Pages", "Enregistré par", "Enregistré le",
                      "Supprimé"]
    # Amorçage / assainissement AVANT le widget (valeurs venues d'un écran).
    actuel = st.session_state.get("cols_bl")
    valides = [c for c in (actuel or []) if c in colonnes_dispo]
    # Une colonne ajoutée par une nouvelle version s'affiche d'office, même
    # si le choix de colonnes mémorisé est antérieur.
    if valides and "Commande" not in valides \
            and not st.session_state.get("cols_bl_commande_vue"):
        valides.insert(min(4, len(valides)), "Commande")
    st.session_state["cols_bl_commande_vue"] = True
    st.session_state["cols_bl"] = valides or colonnes_dispo
    with st.container(horizontal=True, gap="small"):
        gestion_ecrans("bl", cles_ecran)
        with st.popover("🧩 Colonnes"):
            cols_choisies = st.multiselect("Colonnes affichées", colonnes_dispo,
                                           key="cols_bl")

    # --- Chips des filtres appliqués (retirables une à une ou toutes) ---
    chips = chips_periode("bl", sel_per)
    if sel_per and champ_date == repository.CHAMP_DATE_SAISIE:
        chips.append(("🖊️ Période sur la date d'enregistrement",
                      "f_champdate_bl", LIBELLES_CHAMP_DATE[0]))
    if f_numero:
        chips.append((f"N° « {f_numero} »", "f_num_bl", ""))
    if f_tiers:
        chips.append((f"Tiers « {f_tiers} »", "f_tiers_bl", ""))
    if f_cmd:
        chips.append((f"Commande « {f_cmd} »", "f_cmd_bl", ""))
    if st.session_state.get("f_sens_bl"):
        chips.append((SENS_LIBELLES[st.session_state["f_sens_bl"]], "f_sens_bl", None))
    chips += chip_gestionnaire(f_gest, "f_gest_bl")
    if f_suppr:
        chips.append(("🗑️ Supprimés inclus", "f_sup_bl", False))
    afficher_chips(chips, "blc", cles_effacer=[c for c in cles_ecran if c != "cols_bl"])

    # Pagination et sélection réinitialisées quand les filtres changent.
    signature = (f_numero, f_tiers, str(dmin), str(dmax), tuple(sens_affiches),
                 str(f_gest), f_suppr, champ_date, f_cmd)
    if st.session_state.get("sig_bl") != signature:
        st.session_state["sig_bl"] = signature
        st.session_state[cle_page] = 1
        _vider_grille(cle_grille)
    page = st.session_state.setdefault(cle_page, 1)

    try:
        df, total = repository.rechercher_bl(
            numero=f_numero, fournisseur=f_tiers, types=types,
            date_min=dmin, date_max=dmax, gestionnaire=f_gest,
            inclure_supprimes=f_suppr, page=page, page_size=TAILLE_PAGE,
            champ_date=champ_date, commande=f_cmd,
        )
        df = df.reset_index(drop=True)
        photos = repository.photos_pour_bls(df["id_bl"].tolist() if not df.empty else [])
        stats = repository.stats_bl(numero=f_numero, fournisseur=f_tiers, types=types,
                                    date_min=dmin, date_max=dmax, gestionnaire=f_gest,
                                    inclure_supprimes=f_suppr, champ_date=champ_date,
                                    commande=f_cmd)
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        st.stop()

    # --- KPI du périmètre filtré ---
    k = st.columns(4)
    k[0].metric("BL (périmètre)", stats["total"])
    k[1].metric("Pages jointes", stats["pages"])

    ruban = st.container()                     # rempli après la grille (sélection à jour)

    # --- Grille : un clic sur une ligne (cellule) la sélectionne ; cases à
    # cocher pour la sélection multiple. Tri natif par en-tête de colonne. ---
    ids_selection: list[str] = []
    if df.empty:
        st.info("Aucun BL ne correspond aux filtres.")
    else:
        if "sens" not in df.columns:
            df["sens"] = df["type_operation"].map(repository.sens_operation)
        rappro = (df["desadv_rapproche"] if "desadv_rapproche" in df.columns
                  else pd.Series([None] * len(df)))
        origine = (df["origine"] if "origine" in df.columns
                   else pd.Series([None] * len(df)))
        commandes = (df["commande"] if "commande" in df.columns
                     else pd.Series([None] * len(df)))
        df_aff = pd.DataFrame({
            "Numéro": df["numero_bl"],
            "Date": df["date_reception"],
            "Sens": df["sens"].map(lambda s: SENS_LIBELLES.get(s, s)),
            "Tiers": df["nom_fournisseur"],
            "Commande": commandes.fillna(""),
            "Avis d'expédition": [
                _etat_avis(s, r, c) for s, r, c in zip(df["sens"], rappro, commandes)],
            "Créé par": origine.map(lambda o: ORIGINES_BL.get(o, "") if pd.notna(o) else ""),
            "Pages": df["id_bl"].map(lambda i: len(photos.get(i, []))),
            "Enregistré par": df["saisie_par"],
            "Enregistré le": df["saisie_le"],
            "Supprimé": df["est_supprime"].fillna(False).map(lambda x: "🗑️" if x else ""),
        })
        evenement = st.dataframe(
            df_aff, hide_index=True, width="stretch", key=cle_grille,
            on_select="rerun", selection_mode=["multi-row", "multi-cell"],
            column_order=[c for c in colonnes_dispo if c in cols_choisies] or None,
            column_config={
                "Date": st.column_config.DateColumn("Date", format="DD/MM/YYYY"),
                "Enregistré le": st.column_config.DatetimeColumn(
                    "Enregistré le", format="DD/MM/YYYY HH:mm"),
                "Avis d'expédition": st.column_config.TextColumn(
                    "Avis d'expédition",
                    help="« trouvé » : un avis d'expédition porte ce numéro (mis à "
                         "jour par la synchronisation ERP). « non attendu » : BL "
                         "d'achat d'une commande ponctuelle, pour laquelle l'ERP "
                         "n'émet pas d'avis."),
            },
        )
        lignes = set(evenement.selection.rows)
        lignes.update(r for r, _ in evenement.selection.cells)
        lignes = {r for r in lignes if 0 <= r < len(df)}   # sélection périmée
        ids_selection = df.loc[sorted(lignes), "id_bl"].tolist()

    # --- Pagination (50 lignes par page) ---
    nb_pages = max((total + TAILLE_PAGE - 1) // TAILLE_PAGE, 1)
    if nb_pages > 1:
        col_prec, col_info, col_suiv = st.columns([1, 2, 1])
        if col_prec.button("⬅️", disabled=page <= 1, key="prec_bl", width="stretch"):
            st.session_state[cle_page] -= 1
            _vider_grille(cle_grille)
            st.rerun()
        col_info.markdown(f"<div style='text-align:center'>page {page} / {nb_pages}</div>",
                          unsafe_allow_html=True)
        if col_suiv.button("➡️", disabled=page >= nb_pages, key="suiv_bl",
                           width="stretch"):
            st.session_state[cle_page] += 1
            _vider_grille(cle_grille)
            st.rerun()

    # --- Ruban d'actions contextuel ---
    with ruban:
        n = len(ids_selection)
        selection = df[df["id_bl"].isin(ids_selection)] if n else df.iloc[0:0]
        # Modifier, supprimer, restaurer : seulement sur les sens où
        # l'utilisateur a le droit de modification.
        ecriture = bool(n) and modifiable(VUE_BL, set(selection["sens"]))
        une_ecriture_possible = bool(rbac.sens_autorises(VUE_BL, CTX_RBAC, rbac.MODIFICATION))
        specs = [
            ("🔄 Actualiser", "act", False, 1.3),
            ("🖼️ Voir les pages", "img", n != 1, 1.8),
            ("📄 PDF", "pdf", n != 1, 1.0),
            ("🕘 Historique", "his", n != 1, 1.4),
        ]
        # Restaurer n'a de sens que sur des BL effectivement supprimés :
        # sélection non vide ET entièrement composée de lignes supprimées.
        tous_supprimes = bool(n) and bool(
            selection["est_supprime"].fillna(False).astype(bool).all())
        if une_ecriture_possible:
            specs.insert(1, ("✏️ Modifier", "mod", n != 1 or not ecriture, 1.3))
            specs += [("🗑️ Supprimer", "sup", not ecriture, 1.4),
                      ("♻️ Restaurer", "res", not (ecriture and tous_supprimes), 1.4)]
        cols = st.columns([s[3] for s in specs] + [2.2])
        clics = {}
        for i, (label, code, disabled, _) in enumerate(specs):
            aide = ("Cliquez sur une ligne pour la sélectionner."
                    if code in ("mod", "img", "pdf", "his")
                    else "Sélectionnez uniquement des BL supprimés." if code == "res"
                    else None)
            clics[code] = cols[i].button(label, key=f"{code}_bl", disabled=disabled,
                                         width="stretch", help=aide)
        etat_droits = "" if une_ecriture_possible else " · 🔒 lecture seule"
        cols[-1].markdown(f"**{total}** BL · **{n}** sélectionné(s){etat_droits}")

        if clics["act"]:
            _vider_grille(cle_grille)
            st.rerun()
        if clics.get("mod"):
            ligne = df[df["id_bl"] == ids_selection[0]].iloc[0].to_dict()
            dialog_modifier_bl(ligne, photos.get(ids_selection[0], []), cle_grille)
        if clics["img"]:
            ligne = df[df["id_bl"] == ids_selection[0]].iloc[0].to_dict()
            dialog_voir_images(ligne, photos.get(ids_selection[0], []), cle_grille)
        if clics["pdf"]:
            ligne = df[df["id_bl"] == ids_selection[0]].iloc[0].to_dict()
            dialog_export_pdf(ligne, photos.get(ids_selection[0], []))
        if clics["his"]:
            ligne = df[df["id_bl"] == ids_selection[0]].iloc[0]
            dialog_historique_bl(ligne["numero_bl"], ligne["id_bl"])
        if clics.get("sup"):
            dialog_supprimer_bls(df, ids_selection, cle_grille)
        if clics.get("res"):
            dialog_confirmer_restauration(df, ids_selection, cle_grille)


# =====================================================================
# VUES « RÉFÉRENTIEL » — grille éditable triable (CRUD avec confirmation)
# =====================================================================
def vue_referentiel(nom_ref: str, nom_vue: str, valeurs_fixes: dict | None = None,
                    config_colonnes: dict | None = None,
                    df_charge: pd.DataFrame | None = None) -> None:
    if df_charge is None:
        try:
            df = repository.lire_referentiel(nom_ref, valeurs_fixes)
        except Exception as e:
            st.error(f"Erreur de lecture de la base : {e}")
            st.stop()
        visibles = [c for c in df.columns if c not in (valeurs_fixes or {})]
        df = df[visibles]
    else:
        df = df_charge
    df = df.reset_index(drop=True)
    cle = f"ref_{nom_vue}"
    libelles_tri = {c: (cfg.get("label") if isinstance(cfg, dict) else None) or c
                    for c, cfg in (config_colonnes or {}).items()}

    if LECTURE_SEULE:
        st.caption("🔒 Lecture seule (vos rôles ne permettent pas la modification).")
        st.dataframe(df, hide_index=True, width="stretch",
                     column_config=config_colonnes or {})
        st.markdown(f"**{len(df)}** enregistrement(s)")
        return

    ruban = st.container()
    df, suffixe_tri = _tri_grille(df, cle, libelles_tri)
    st.caption("Ajoutez une ligne en bas de la grille, modifiez une cellule ou supprimez des "
               "lignes (sélection + touche Suppr), puis cliquez sur **💾 Enregistrer**.")
    edite = st.data_editor(df, num_rows="dynamic", width="stretch",
                           key=f"{cle}{suffixe_tri}", hide_index=True,
                           column_config=config_colonnes or {})

    with ruban:
        c1, c2, c3 = st.columns([1.6, 1.4, 5])
        if c1.button("💾 Enregistrer", type="primary", key=f"save_{nom_vue}",
                     width="stretch"):
            dialog_confirmer_grille(nom_ref, nom_vue, df, edite, valeurs_fixes, cle)
        if c2.button("🔄 Actualiser", key=f"refresh_{nom_vue}", width="stretch"):
            _vider_grille(cle)
            st.rerun()
        c3.markdown(f"**{len(df)}** enregistrement(s)")


def actualiser_avis_expedition() -> None:
    """Lance la synchronisation ERP (tiers et avis d'expédition, achat et
    vente) et suit son exécution. La synchronisation lit l'ERP avec Spark :
    l'application déclenche donc le job Lakeflow existant, elle ne l'exécute
    pas elle-même."""
    with st.status("Actualisation des avis d'expédition…", expanded=True) as etat:
        try:
            run_id = pipeline.lancer_sync_erp()
        except Exception as exc:
            etat.update(label="Actualisation impossible", state="error")
            st.error(str(exc))
            return
        etat.write("Synchronisation lancée. Elle prend quelques minutes ; vous "
                   "pouvez quitter cet écran, elle se poursuivra.")
        suivi = st.empty()
        resultat = None
        for _ in range(180):                       # 15 minutes au plus à l'écran
            try:
                resultat = pipeline.etat_sync_erp(run_id)
            except Exception as exc:
                suivi.caption(f"État momentanément illisible : {exc}")
            else:
                suivi.caption(f"Synchronisation {resultat['etat']}…")
                if resultat["termine"]:
                    break
            time.sleep(5)
        if resultat and resultat["termine"] and resultat["succes"]:
            etat.update(label="Avis d'expédition à jour", state="complete")
        elif resultat and resultat["termine"]:
            etat.update(label="La synchronisation a échoué", state="error")
        else:
            etat.update(label="Synchronisation toujours en cours", state="running")
    repository.vider_caches_referentiels()
    try:
        repository.fraicheur_desadv.clear()
    except Exception:
        pass
    st.session_state["pipeline_bilan"] = ("sync", resultat or {})
    st.rerun()


# =====================================================================
# VUE « AVIS D'EXPÉDITION » — achat et vente, filtres + grille triable
# =====================================================================
def vue_desadv() -> None:
    cles_ecran = ["per_dsd", "perso_dsd", "f_num_dsd", "f_tiers_dsd", "f_sens_dsd",
                  "f_gest_dsd", "tri_desadv", "sens_tri_desadv", "f_cmd_dsd"]
    memoriser_filtres("desadv", cles_ecran)

    with st.expander("🔍 Filtres", expanded=False):
        dmin, dmax, sel_per = filtre_periode("dsd", "Période d'intégration")
        c1, c2, c3 = st.columns(3)
        f_num = c1.text_input("Numéro de BL contient", key="f_num_dsd").strip()
        f_tiers = c2.text_input("Tiers contient", key="f_tiers_dsd").strip()
        f_cmd = c3.text_input("Commande contient", key="f_cmd_dsd",
                              disabled=not AVEC_COMMANDES).strip()
        sens_affiches = filtre_sens("f_sens_dsd", VUE_AVIS)
        f_gest = filtre_gestionnaire("f_gest_dsd",
                                     "Avis des tiers de son portefeuille.")

    # Fraîcheur des avis et, pour qui en a le droit, actualisation immédiate.
    entete = st.columns([5, 2])
    lignes_fraicheur = []
    for sens in sens_affiches:
        try:
            integration = repository.fraicheur_desadv(sens).get("integration")
        except Exception:
            integration = None
        debut = (SETTINGS.rapprochement_debut_achat if sens == repository.SENS_ACHAT
                 else SETTINGS.rapprochement_debut_vente)
        lignes_fraicheur.append(
            f"**{SENS_LIBELLES[sens]}** — "
            + (f"dernière intégration le {integration:%d/%m/%Y}"
               if integration is not None and not pd.isna(integration)
               else "aucun avis intégré")
            + (f" · pris en compte à partir du {debut:%d/%m/%Y}" if debut else ""))
    entete[0].caption("📡 " + "  \n📡 ".join(lignes_fraicheur))
    if PEUT_LANCER_PIPELINE and entete[1].button(
            "🔄 Actualiser depuis l'ERP", key="sync_avis", width="stretch",
            help="Relance la synchronisation des tiers et des avis d'expédition "
                 "(achat et vente), sans attendre le passage quotidien."):
        actualiser_avis_expedition()
    afficher_bilan_pipeline("avis")

    with st.container(horizontal=True, gap="small"):
        gestion_ecrans("desadv", cles_ecran)

    chips = chips_periode("dsd", sel_per)
    if f_num:
        chips.append((f"N° « {f_num} »", "f_num_dsd", ""))
    if f_tiers:
        chips.append((f"Tiers « {f_tiers} »", "f_tiers_dsd", ""))
    if f_cmd:
        chips.append((f"Commande « {f_cmd} »", "f_cmd_dsd", ""))
    if st.session_state.get("f_sens_dsd"):
        chips.append((SENS_LIBELLES[st.session_state["f_sens_dsd"]], "f_sens_dsd", None))
    chips += chip_gestionnaire(f_gest, "f_gest_dsd")
    afficher_chips(chips, "dsdc",
                   cles_effacer=[c for c in cles_ecran if not c.startswith(("tri_", "sens_tri"))])

    try:
        morceaux = [repository.lire_desadv(sens, f_num, f_tiers, f_gest, dmin, dmax,
                                           commande=f_cmd)
                    .assign(sens=sens) for sens in sens_affiches]
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        st.stop()
    colonnes = ["sens", "numero_bl", "nom_fournisseur", "commande", "issuedatetime",
                "integrationdate"]
    df = (pd.concat(morceaux, ignore_index=True) if morceaux
          else pd.DataFrame(columns=colonnes)).reindex(columns=colonnes)
    df["commande"] = df["commande"].fillna("")
    df = df.sort_values(["integrationdate", "numero_bl"], ascending=[False, True],
                        na_position="last", kind="stable").reset_index(drop=True)

    k = st.columns(4)
    k[0].metric("Avis d'expédition (filtrés)", len(df))
    for rang, sens in enumerate(sens_affiches, start=1):
        k[rang].metric(SENS_LIBELLES[sens], int((df["sens"] == sens).sum()))

    config = {
        "sens": st.column_config.SelectboxColumn(
            "Sens", options=list(SENS_LIBELLES), required=True,
            help="ACHAT : livraison annoncée par un fournisseur. "
                 "VENTE : expédition annoncée à un client."),
        "numero_bl": st.column_config.TextColumn("Numéro de BL", required=True),
        "nom_fournisseur": st.column_config.SelectboxColumn(
            "Tiers", options=repository.lister_tous_tiers(), required=True),
        "commande": st.column_config.TextColumn(
            "Commande", disabled=True,
            help="Commande annoncée par l'ERP pour cet avis."),
        "issuedatetime": st.column_config.DatetimeColumn("Créé le", disabled=True),
        "integrationdate": st.column_config.DateColumn("Date d'intégration", disabled=True),
    }

    if not modifiable(VUE_AVIS, sens_affiches):
        st.dataframe(df, hide_index=True, width="stretch", column_config=config)
        st.markdown(f"**{len(df)}** avis d'expédition · 🔒 lecture seule")
        return

    cle = "desadv"
    ruban = st.container()
    df, suffixe_tri = _tri_grille(df, cle, {"sens": "Sens", "numero_bl": "Numéro de BL",
                                            "nom_fournisseur": "Tiers",
                                            "commande": "Commande",
                                            "issuedatetime": "Créé le",
                                            "integrationdate": "Date d'intégration"})
    st.caption("Ajoutez / modifiez / supprimez des lignes (numéro de BL unique par sens), "
               "puis **💾 Enregistrer**. « Commande », « Créé le » et « Date d'intégration » proviennent "
               "de l'ERP (lecture seule, rafraîchis par la synchronisation).")
    edite = st.data_editor(df, num_rows="dynamic", width="stretch",
                           key=f"{cle}{suffixe_tri}", hide_index=True, column_config=config)

    with ruban:
        c1, c2, c3 = st.columns([1.6, 1.4, 5])
        if c1.button("💾 Enregistrer", type="primary", key=f"save_{cle}", width="stretch"):
            dialog_confirmer_grille("desadv", "Avis d'expédition", df, edite, None, cle)
        if c2.button("🔄 Actualiser", key=f"refresh_{cle}", width="stretch"):
            _vider_grille(cle)
            st.rerun()
        c3.markdown(f"**{len(df)}** avis d'expédition")


# =====================================================================
# VUES filtrées du module Gestion (portefeuilles, sites, PLA, rôles)
# =====================================================================
def vue_portefeuilles() -> None:
    memoriser_filtres("gestion:portefeuilles", ["pf_gest", "pf_frs"])
    with st.expander("🔍 Filtres", expanded=False):
        f_gest = st.pills("Gestionnaire", repository.lister_gestionnaires(),
                          key="pf_gest") or ""
        f_frs = st.text_input("Tiers contient", key="pf_frs").strip()
    chips = []
    if f_gest:
        chips.append((f"👤 {f_gest}", "pf_gest", None))
    if f_frs:
        chips.append((f"🔎 « {f_frs} »", "pf_frs", ""))
    afficher_chips(chips, "pf")
    try:
        df = repository.lire_portefeuilles(f_gest, f_frs)
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        st.stop()
    vue_referentiel(
        "portefeuilles", "Portefeuilles", df_charge=df,
        config_colonnes={
            "code_gestionnaire": st.column_config.SelectboxColumn(
                "Gestionnaire", options=repository.lister_gestionnaires(), required=True),
            # Fournisseurs pour les approvisionneurs, clients pour l'ADV.
            "nom_fournisseur": st.column_config.SelectboxColumn(
                "Tiers", options=repository.lister_tous_tiers(), required=True),
        })


def vue_sites_logistiques() -> None:
    memoriser_filtres("gestion:sites", ["sl_ent", "sl_adr"])
    with st.expander("🔍 Filtres", expanded=False):
        c1, c2 = st.columns(2)
        tiers_options = [""] + repository.lister_tous_tiers()
        f_ent = c1.selectbox("Entité (fournisseur ou client)", tiers_options,
                             format_func=lambda t: t or "Toutes", key="sl_ent")
        f_adr = c2.text_input("Adresse contient", key="sl_adr").strip()
    chips = []
    if f_ent:
        chips.append((f"🏢 {f_ent}", "sl_ent", ""))
    if f_adr:
        chips.append((f"🔎 « {f_adr} »", "sl_adr", ""))
    afficher_chips(chips, "sl")
    try:
        df = repository.lire_sites_logistiques(f_ent, f_adr)
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        st.stop()
    vue_referentiel(
        "sites_logistiques", "Sites logistiques", df_charge=df,
        config_colonnes={
            "entite": st.column_config.SelectboxColumn(
                "Entité", options=repository.lister_tous_tiers(), required=True),
            "adresse": st.column_config.SelectboxColumn(
                "Adresse", options=repository.lister_adresses(), required=True,
                help="Les adresses se gèrent dans la vue Adresses."),
        })


def vue_roles() -> None:
    st.caption("Qui a accès à quoi : un rôle par ligne, par adresse e-mail. "
               "Sans rôle, aucun accès. APPROS : achat · ADV : vente · FINANCE : "
               "consultation · ADMIN_METIER : tout, y compris cet écran. Le "
               "dernier ADMIN_METIER ne peut pas être supprimé.")
    vue_referentiel(
        "roles", "Rôles",
        config_colonnes={
            "utilisateur": st.column_config.TextColumn(
                "Utilisateur (email)", required=True),
            "role": st.column_config.SelectboxColumn(
                "Rôle", options=rbac.ROLES, required=True),
        })


# =====================================================================
# VUE « RAPPROCHEMENT » — BL sans avis / avis sans BL (lecture seule)
# =====================================================================
def vue_ecarts() -> None:
    memoriser_filtres("ecarts", ["per_ec", "perso_ec", "f_tiers_ec", "f_sens_ec",
                                 "f_gest_ec"])
    with st.expander("🔍 Filtres", expanded=False):
        # Sans période sélectionnée : tout l'historique (les écarts s'accumulent).
        dmin, dmax, sel_per = filtre_periode("ec", defaut=())
        f_tiers = st.text_input("Tiers contient", key="f_tiers_ec").strip()
        sens_affiches = filtre_sens("f_sens_ec", VUE_RAPPROCHEMENT)
        f_gest = filtre_gestionnaire("f_gest_ec", "Tiers de son portefeuille.")

    rappels = []
    for sens in sens_affiches:
        debut = (SETTINGS.rapprochement_debut_achat if sens == repository.SENS_ACHAT
                 else SETTINGS.rapprochement_debut_vente)
        if debut:
            rappels.append(f"{SENS_LIBELLES[sens].lower()} : avis intégrés à partir "
                           f"du **{debut:%d/%m/%Y}**")
    st.caption("Les numéros sont comparés sans tenir compte des majuscules. Côté "
               "achat, l'ERP n'émet d'avis que pour les commandes ouvertes (CO-…) : "
               "un BL rattaché à une commande ponctuelle n'est pas un écart."
               + (" Pris en compte — " + " ; ".join(rappels)
                  + " (Gestion ▸ Paramètres)." if rappels else ""))

    chips = chips_periode("ec", sel_per)
    if f_tiers:
        chips.append((f"Tiers « {f_tiers} »", "f_tiers_ec", ""))
    if st.session_state.get("f_sens_ec"):
        chips.append((SENS_LIBELLES[st.session_state["f_sens_ec"]], "f_sens_ec", None))
    chips += chip_gestionnaire(f_gest, "f_gest_ec")
    afficher_chips(chips, "ec", cles_effacer=["per_ec", "f_tiers_ec", "f_sens_ec",
                                              "f_gest_ec"])

    bl_morceaux, avis_morceaux = [], []
    try:
        for sens in sens_affiches:
            bl_sans, avis_sans = repository.lire_ecarts(sens, f_tiers, f_gest, dmin, dmax)
            libelle = SENS_LIBELLES[sens]
            # Une commande absente s'affiche vide, pas « None ».
            bl_morceaux.append(bl_sans.assign(
                sens=libelle, commande=bl_sans.get("commande", pd.Series(dtype=str)).fillna("")))
            avis_morceaux.append(avis_sans.assign(
                sens=libelle, commande=avis_sans.get("commande", pd.Series(dtype=str)).fillna("")))
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        st.stop()
    bl_sans = pd.concat(bl_morceaux, ignore_index=True) if bl_morceaux else pd.DataFrame()
    avis_sans = pd.concat(avis_morceaux, ignore_index=True) if avis_morceaux else pd.DataFrame()

    k1, k2 = st.columns(2)
    k1.metric("BL sans avis d'expédition", len(bl_sans))
    k2.metric("Avis d'expédition sans BL", len(avis_sans))

    col_g, col_d = st.columns(2)
    with col_g:
        st.markdown("#### 📦 BL sans avis d'expédition")
        if bl_sans.empty:
            st.success("Aucun écart : tous les BL ont un avis d'expédition.")
        else:
            st.dataframe(bl_sans, hide_index=True, width="stretch",
                         column_order=["sens", "numero_bl", "date_reception",
                                       "nom_fournisseur", "commande", "saisie_par",
                                       "saisie_le"],
                         column_config={
                             "sens": st.column_config.TextColumn("Sens"),
                             "numero_bl": st.column_config.TextColumn("Numéro de BL"),
                             "date_reception": st.column_config.DateColumn("Date"),
                             "nom_fournisseur": st.column_config.TextColumn("Tiers"),
                             "commande": st.column_config.TextColumn("Commande"),
                             "saisie_par": st.column_config.TextColumn("Enregistré par"),
                             "saisie_le": st.column_config.DatetimeColumn("Enregistré le"),
                         })
    with col_d:
        st.markdown("#### 📡 Avis d'expédition sans BL")
        if avis_sans.empty:
            st.success("Aucun écart : tous les avis d'expédition ont un BL.")
        else:
            st.dataframe(avis_sans, hide_index=True, width="stretch",
                         column_order=["sens", "numero_bl", "nom_fournisseur",
                                       "commande", "integrationdate"],
                         column_config={
                             "sens": st.column_config.TextColumn("Sens"),
                             "numero_bl": st.column_config.TextColumn("Numéro de BL"),
                             "nom_fournisseur": st.column_config.TextColumn("Tiers"),
                             "commande": st.column_config.TextColumn("Commande"),
                             "integrationdate": st.column_config.DateColumn("Intégré le"),
                         })


# =====================================================================
# VUE « QUALITÉ IA » — précision de l'extraction, champ par champ
# =====================================================================
def vue_qualite_ia() -> None:
    st.caption("Comparaison « valeur IA vs valeur validée » journalisée par "
               "l'app Création au passage de l'étape 3 : taux de précision "
               "champ par champ, pour améliorer le prompt d'extraction.")
    try:
        stats = repository.stats_qualite_extraction()
    except Exception as e:
        st.error(f"Erreur de lecture : {e} (migrations V5 exécutées ?)")
        st.stop()
    if stats is None or stats.empty:
        st.info("Aucune mesure pour l'instant : les mesures s'accumulent à "
                "chaque BL validé avec l'extraction IA active.")
        return
    k = st.columns(min(len(stats), 6))
    for i, (_, ligne) in enumerate(stats.iterrows()):
        k[i % len(k)].metric(f"Précision « {ligne['champ']} »",
                             f"{ligne['precision_pct']} %",
                             help=f"{int(ligne['exactes'])}/{int(ligne['mesures'])} mesures exactes")
    st.dataframe(stats, hide_index=True, width="stretch",
                 column_config={
                     "champ": st.column_config.TextColumn("Champ"),
                     "mesures": st.column_config.NumberColumn("Mesures"),
                     "exactes": st.column_config.NumberColumn("Exactes"),
                     "precision_pct": st.column_config.NumberColumn("Précision (%)"),
                 })
    with st.expander("Journal détaillé (500 dernières mesures)"):
        try:
            st.dataframe(repository.lister_qualite_extraction(), hide_index=True,
                         width="stretch")
        except Exception as e:
            st.caption(f"Journal indisponible : {e}")


# =====================================================================
# VUE « SCANS À VALIDER » — bordereaux à confirmer et lots à découper
# =====================================================================
# Le pipeline (jobs/traitement_scans.py) a déjà analysé chaque scan et n'a
# renvoyé ici que deux sortes de travail :
#   * un BORDEREAU dont le rapprochement était insuffisant — le gestionnaire
#     corrige les champs pré-remplis et crée le BL, ou écarte le scan ;
#   * un LOT de plusieurs bordereaux dont le découpage est douteux — le
#     gestionnaire confirme où commence chaque BL.
# L'analyse n'est PAS refaite à l'ouverture : elle est lue depuis les colonnes
# `extraction` et `decoupage`, ce qui rend l'écran instantané et sans coût.
def _scan_referentiel(type_tiers: str, sens: str):
    """Même contexte de rapprochement que le job : liste des tiers, adresses
    de sites, numéros de BL connus par tiers."""
    try:
        tous_tiers = repository.lister_tiers(type_tiers)
    except Exception as exc:
        st.error(f"Référentiel des tiers indisponible : {exc}")
        tous_tiers = []
    try:
        adresses = repository.adresses_par_tiers()
    except Exception:
        adresses = {}
    return tous_tiers, extraction.Referentiel(
        tiers=tous_tiers,
        bls_pour_tiers=lambda nom: repository.bls_desadv_pour_tiers(nom, sens),
        adresses=adresses,
        commande_connue=lambda texte: repository.chercher_commande(texte, sens),
        bls_pour_commande=lambda c: repository.bls_desadv_pour_commande(c, sens))


def _commande_connue(texte: str, sens: str):
    """Commande de l'ERP correspondant à la saisie, ou None (y compris si la
    base ne répond pas : le champ reste alors une saisie libre)."""
    if not (texte or "").strip():
        return None
    try:
        return repository.chercher_commande(texte.strip(), sens)
    except Exception:
        return None


def champ_commande(valeur: str, sens: str, cle: str, tiers_choisi=None) -> str:
    """Champ « Commande » d'un BL, avec son retour immédiat. Renvoie la valeur
    à enregistrer : l'identifiant de l'ERP si la commande y est connue, sinon
    la saisie telle quelle (le champ est facultatif)."""
    saisie = st.text_input(
        "Commande", value=valeur or "", max_chars=60, key=cle,
        placeholder="Facultatif — ex. CO-000123, PO-1026035228, NPEM-000123",
        help="Numéro de la commande à laquelle le BL se rapporte. S'il est "
             "connu de l'ERP, il est reconnu sous sa forme courte ou longue et "
             "désigne le tiers.").strip()
    if not saisie:
        return ""
    connue = _commande_connue(saisie, sens)
    if connue is None:
        st.caption("ℹ️ Commande inconnue de l'ERP : elle sera enregistrée telle "
                   "quelle.")
        return saisie
    numero = connue["commande"]
    longue = f" ({connue['commande_longue']})" if connue.get("commande_longue") else ""
    st.caption(f"✅ Commande de l'ERP : **{numero}**{longue}"
               + (f" — {connue['tiers']}" if connue.get("tiers") else ""))
    if connue.get("tiers") and tiers_choisi and connue["tiers"] != tiers_choisi:
        st.warning(f"Cette commande est passée chez « {connue['tiers']} », pas "
                   f"chez « {tiers_choisi} ». Vérifiez le tiers ou la commande.")
    if not repository.avis_attendu(sens, numero):
        st.caption("Commande ponctuelle : l'ERP n'émet pas d'avis d'expédition "
                   "pour elle, ce BL ne sera pas compté comme un écart.")
    else:
        try:
            annonces = repository.bls_desadv_pour_commande(numero, sens)
        except Exception:
            annonces = []
        if annonces:
            st.caption("📡 Avis d'expédition de cette commande : "
                       + ", ".join(f"`{n}`" for n in annonces[:8])
                       + (f" … (+{len(annonces) - 8})" if len(annonces) > 8 else ""))
    return numero


def _scan_pages(scan_id: int, pdf: bytes) -> list[bytes]:
    """Pages rasterisées du scan, mémorisées pour la durée de la session : on
    ne relit le PDF qu'une fois par scan ouvert."""
    cache = st.session_state.setdefault("scan_pages_cache", {})
    if scan_id not in cache:
        cache.clear()                  # un seul scan ouvert à la fois
        cache[scan_id] = scan_pdf.rasteriser(pdf)
    return cache[scan_id]


@st.dialog("🗑️ Écarter ce scan", width="medium")
def dialog_ecarter_scan(scan_id: int, nom_fichier: str):
    st.caption(f"Scan « {nom_fichier} ». Le PDF et sa trace sont conservés ; "
               "aucun BL ne sera créé.")
    motif = st.text_area("Motif (obligatoire)", max_chars=500,
                         placeholder="Ex. : ce n'est pas un bordereau / "
                                     "doublon d'un scan déjà traité").strip()
    if st.button("Confirmer l'écartement", type="primary", width="stretch",
                 disabled=not motif):
        repository.cloturer_scan(scan_id, repository.STATUT_SCAN_REJETE,
                                 motif=motif, traite_par=utilisateur)
        st.session_state.pop("scan_ouvert", None)
        ui.set_flash("toast", "Scan écarté")
        st.rerun()


# Ce que la lecture automatique a réussi à reconnaître, en clair.
INDICES_LECTURE = {"desadv": "Avis d'expédition trouvé",
                   "code": "Code tiers reconnu",
                   "nom": "Nom du tiers reconnu",
                   "aucun": "Rien de sûr"}
ETAPES_VALIDATION = {1: "Choisir un scan", 2: "Vérifier et corriger",
                     3: "Créer le BL"}
ETAPES_DECOUPAGE = {1: "Choisir un scan", 2: "Placer les coupes",
                    3: "Confirmer le découpage"}


def vue_validation_scans() -> None:
    """Une seule file pour l'achat et la vente : le sens est une colonne et un
    filtre. Chacun n'y voit que les scans des sens que ses droits ouvrent."""
    sens_visibles = rbac.sens_autorises(VUE_VALIDATION, CTX_RBAC)
    ouvert = st.session_state.get("scan_ouvert")

    # -----------------------------------------------------------------
    # File d'attente
    # -----------------------------------------------------------------
    if not ouvert:
        ui.afficher_etapes(1, ETAPES_VALIDATION)
        # Ce qui n'a pas encore été analysé n'est pas encore « à valider » :
        # le dire évite de chercher un scan qui arrive dans quelques minutes.
        memoriser_filtres("validation", ["f_sens_scans"])
        sens_affiches = filtre_sens("f_sens_scans", VUE_VALIDATION)
        try:
            df = repository.lister_scans(
                statuts=[repository.STATUT_SCAN_A_VALIDER,
                         repository.STATUT_SCAN_A_DECOUPER])
        except Exception as exc:
            st.error(f"Erreur de lecture : {exc} (migrations V001 et V002 exécutées ?)")
            st.stop()
        if df is not None and not df.empty:
            df = df[df["sens"].isin(sens_affiches)]
        en_attente = _en_file(VUE_VALIDATION, repository.STATUT_SCAN_RECU,
                              repository.STATUT_SCAN_EN_ANALYSE)
        barre = st.columns([5, 2, 1.3])
        if en_attente:
            barre[0].info(
                f"⏳ **{en_attente} scan(s) en attente d'analyse automatique.** "
                "Ils apparaîtront ici, ou deviendront directement des BL, au "
                "prochain passage du pipeline (10 minutes au plus).")
            if PEUT_LANCER_PIPELINE and barre[1].button(
                    "🤖 Analyser maintenant", key="analyser_file",
                    width="stretch", type="primary"):
                with st.status("Analyse des scans en attente…", expanded=True) as etat:
                    try:
                        bilan = pipeline.analyser_la_file(progression=etat.write)
                    except Exception as exc:
                        etat.update(label="Analyse impossible", state="error")
                        st.error(str(exc))
                        st.stop()
                repository.compteurs_file.clear()
                ui.set_flash(
                    "success",
                    f"Analyse terminée : {bilan['crees_auto']} BL créé(s) "
                    f"automatiquement, {bilan['a_valider']} à valider"
                    + (f", {bilan['erreurs']} en erreur" if bilan["erreurs"] else "")
                    + ".")
                st.rerun()
        if barre[2].button("🔄 Actualiser", key="maj_scans", width="stretch"):
            repository.compteurs_file.clear()
            st.rerun()
        if df is None or df.empty:
            st.success(
                "✅ **Rien à valider.** Les scans lus sans ambiguïté sont déjà "
                "des BL, visibles dans « Bordereaux de livraison ».")
            return
        df = df.reset_index(drop=True)
        df = df.assign(
            nature=[_nature_scan(ligne) for _, ligne in df.iterrows()],
            confiance=df["confiance"].map(
                lambda c: INDICES_LECTURE.get(c if isinstance(c, str) else "", "")),
            motif_validation=df["motif_validation"].fillna(""),
            verrouille_par=df["verrouille_par"].fillna(""),
            sens_lisible=df["sens"].map(lambda s: SENS_LIBELLES.get(s, s)))
        selection = st.dataframe(
            df[["recu_le", "sens_lisible", "nature", "nom_fichier", "nb_pages",
                "confiance", "motif_validation", "verrouille_par"]],
            hide_index=True, width="stretch", height=min(430, 60 + 36 * len(df)),
            on_select="rerun", selection_mode="single-row",
            key="grille_scans",
            column_config={
                "sens_lisible": st.column_config.TextColumn("Sens"),
                "recu_le": st.column_config.DatetimeColumn(
                    "Reçu le", format="DD/MM/YYYY HH:mm"),
                "nature": st.column_config.TextColumn("À faire"),
                "nom_fichier": st.column_config.TextColumn("Fichier", width="medium"),
                "nb_pages": st.column_config.NumberColumn("Pages"),
                "confiance": st.column_config.TextColumn(
                    "Ce qui a été reconnu", width="medium"),
                "motif_validation": st.column_config.TextColumn(
                    "Pourquoi une validation", width="large"),
                "verrouille_par": st.column_config.TextColumn(
                    "En cours chez", help="Un collègue a déjà ouvert ce scan."),
            })
        lignes = (selection.selection.rows
                  if selection and selection.selection else [])
        if not lignes:
            st.caption("👆 Sélectionnez une ligne, puis « Prendre en charge » "
                       "(un bordereau) ou « Découper le lot » (une pile de "
                       "plusieurs bordereaux).")
            return
        scan = df.iloc[lignes[0]]
        actions = st.columns([2, 2, 4])
        est_lot = scan["statut"] == repository.STATUT_SCAN_A_DECOUPER
        if actions[0].button("✂️ Découper le lot" if est_lot
                             else "📖 Prendre en charge", type="primary",
                             width="stretch", disabled=LECTURE_SEULE):
            if repository.verrouiller_scan(int(scan["id"]), utilisateur,
                                           SETTINGS.scan_verrou_minutes):
                st.session_state.scan_ouvert = int(scan["id"])
                st.rerun()
            else:
                st.warning(f"Ce scan est déjà pris en charge par "
                           f"{scan['verrouille_par']}. Réessayez plus tard, ou "
                           "attendez la libération automatique du verrou.")
        if actions[1].button("🗑️ Écarter", width="stretch",
                             disabled=LECTURE_SEULE):
            dialog_ecarter_scan(int(scan["id"]), scan["nom_fichier"])
        return

    # -----------------------------------------------------------------
    # Écran de validation d'UN scan
    # -----------------------------------------------------------------
    detail = repository.telecharger_scan(ouvert)
    if detail is None or detail["statut"] not in (
            repository.STATUT_SCAN_A_VALIDER, repository.STATUT_SCAN_A_DECOUPER) \
            or detail["sens"] not in sens_visibles:
        st.session_state.pop("scan_ouvert", None)
        st.info("Ce scan n'est plus à valider (déjà traité par ailleurs).")
        st.rerun()
    # Le sens vient du scan lui-même (de la boîte qui l'a reçu).
    sens = detail["sens"]
    est_vente = sens == repository.SENS_VENTE
    type_operation = (repository.TYPE_EXPEDITION if est_vente
                      else repository.TYPE_RECEPTION)
    type_tiers = (repository.TIERS_CLIENT if est_vente
                  else repository.TIERS_FOURNISSEUR)

    pages = _scan_pages(ouvert, detail["contenu"])
    if detail["statut"] == repository.STATUT_SCAN_A_DECOUPER:
        ecran_decoupage(detail, pages)
        return
    tous_tiers, referentiel = _scan_referentiel(type_tiers, sens)
    infos = detail.get("extraction") or {}
    # Bordereau issu d'un lot : ses annexes ne sont pas relues comme des pages
    # de BL, et il peut être rendu au lot tant qu'aucun BL n'en est sorti.
    meta = detail.get("decoupage") or {}
    id_lot = detail.get("id_parent")
    id_lot = None if id_lot is None or pd.isna(id_lot) else int(id_lot)

    ui.afficher_etapes(2, ETAPES_VALIDATION)
    gauche, droite = st.columns([1, 2.3], gap="medium")

    with gauche:
        st.markdown(f"#### Scan « {detail['nom_fichier']} » · "
                    f"{SENS_LIBELLES.get(sens, sens).lower()}")
        st.caption(f"Reçu le {detail['recu_le']:%d/%m/%Y à %H:%M} de "
                   f"{detail['expediteur'] or '—'} · {len(pages)} page(s)")
        if id_lot is not None:
            st.caption(f"📑 Bordereau {meta.get('rang', '?')} sur "
                       f"{meta.get('total', '?')} d'un lot — pages "
                       f"{_pages_du_lot(detail)} du scan d'origine.")
        if detail.get("motif_validation"):
            st.warning(f"**Pourquoi cette validation :** "
                       f"{detail['motif_validation']}")
        if infos.get("ecart_tiers"):
            st.info(f"ℹ️ {infos['ecart_tiers']}")
        if infos.get("ecart_commande"):
            st.warning(f"⚠️ {infos['ecart_commande']}")

        if st.button("🔄 Relancer la lecture automatique", width="stretch",
                     disabled=LECTURE_SEULE,
                     help="Relit ce bordereau et remplit de nouveau les champs. "
                          "Utile après avoir corrigé le référentiel des tiers. "
                          "Pour un bordereau issu d'un lot mal découpé, utilisez "
                          "« Revoir le découpage du lot » en bas de l'écran."):
            with st.spinner("Analyse des pages du bordereau…"):
                try:
                    frais = extraction.extraire_infos_bl(
                        segmentation.pages_a_analyser(pages, meta),
                        "client" if est_vente else "fournisseur", referentiel)
                    repository.cloturer_scan(
                        ouvert, repository.STATUT_SCAN_A_VALIDER,
                        extraction_json={**infos, **frais},
                        motif=detail.get("motif_validation") or "")
                except Exception as exc:
                    st.error(f"Analyse impossible : {exc}")
                else:
                    st.rerun()

        st.markdown("##### Informations du BL")
        st.caption("Pré-remplies par la lecture automatique : vérifiez-les sur "
                   "les pages, à droite. Les champs marqués * sont obligatoires.")
        numero = st.text_input("Numéro du BL *", max_chars=60,
                               value=str(infos.get("numero_bl") or ""),
                               key=f"scan_num_{ouvert}")
        if infos.get("numero_bl"):
            st.caption(f"🔎 détecté : « {infos['numero_bl']} »")

        date_defaut = _parse_date_scan(infos.get("date_reception")) or \
            _parse_date_scan(infos.get("date")) or detail["recu_le"].date()
        date_bl = st.date_input(
            "Date du BL *",
            value=date_defaut, key=f"scan_date_{ouvert}", format="DD/MM/YYYY")

        reconnu, fiabilite = extraction.rapprocher_tiers(
            infos.get("code_tiers"), infos.get("tiers"), tous_tiers)
        # La commande lue, si l'ERP la connaît, désigne le tiers quand le
        # bordereau ne permet pas de le reconnaître.
        commande_lue = _commande_connue(str(infos.get("commande") or ""), sens)
        if not reconnu and commande_lue and commande_lue.get("tiers") in tous_tiers:
            reconnu, fiabilite = commande_lue["tiers"], "commande"
        options = tous_tiers
        index_tiers = options.index(reconnu) if reconnu in options else None
        fournisseur = st.selectbox(
            "Tiers *", options=options, index=index_tiers,
            placeholder="Tapez quelques lettres pour chercher…",
            key=f"scan_tiers_{ouvert}",
            help="Cliquez dans la liste et tapez un code ou un nom : elle se "
                 "réduit à ce qui correspond.")
        detecte = " / ".join(x for x in (infos.get("code_tiers"),
                                        infos.get("tiers")) if x)
        if detecte:
            marque = ("code ✓" if fiabilite == "code"
                      else "nom ✓" if fiabilite == "nom"
                      else "commande ✓" if fiabilite == "commande" else "")
            st.caption(f"🔎 détecté : « {detecte} »"
                       + (f" — reconnu ({marque}) : {reconnu}" if reconnu
                          else " — non trouvé au référentiel"))
        elif fiabilite == "commande":
            st.caption(f"🔎 tiers déduit de la commande : {reconnu}")

        commande = ""
        if AVEC_COMMANDES:
            commande = champ_commande(str(infos.get("commande") or ""), sens,
                                      f"scan_cmd_{ouvert}", fournisseur)

    with droite:
        # Visionneuse : zoom et ajustement sans rerun. Une page pivotée ici le
        # sera aussi dans le BL enregistré.
        rotations = ui.visionneuse_images(
            pages, f"Scan {detail['nom_fichier']}", hauteur=780, reserve=150,
            etiquettes=[f"Page {i + 1} / {len(pages)}" for i in range(len(pages))],
            avec_impression=False, cle=f"vis_scan_{ouvert}")
        if rotations:
            st.caption(f"↻ {len(rotations)} page(s) pivotée(s) : le BL sera "
                       "enregistré dans ce sens.")

    st.divider()
    anomalie = scan_pdf.controler_bl(
        numero, fournisseur or "",
        lambda num: repository.numero_bl_disponible(num, type_operation))
    if anomalie:
        st.error(f"⛔ {anomalie}")
    # Le numéro existe déjà : c'est souvent un bordereau coupé en deux, dont
    # la première moitié a déjà donné un BL. On propose d'y joindre ces pages.
    existant = None
    if anomalie and numero.strip():
        try:
            existant = repository.bl_existant(numero.strip(), type_operation)
        except Exception:
            existant = None
    if existant and not existant["est_supprime"]:
        with st.container(border=True):
            st.markdown(
                f"**Ces pages appartiennent au BL « {existant['numero_bl']} » ?** "
                f"Il existe déjà ({existant['nom_fournisseur'] or 'tiers inconnu'}, "
                f"{existant['nb_pages']} page(s)). Vous pouvez y ajouter les "
                f"{len(pages)} page(s) de ce scan, à la suite.")
            if st.button(f"➕ Ajouter ces pages au BL « {existant['numero_bl']} »",
                         key=f"joindre_{ouvert}", disabled=LECTURE_SEULE):
                rbac.exiger_vue(vue, CTX_RBAC, rbac.MODIFICATION)
                try:
                    ajoutees = repository.ajouter_pages_au_bl(
                        ouvert, existant["id_bl"],
                        scan_pdf.appliquer_rotations(pages, rotations), utilisateur)
                except Exception as exc:
                    st.error(f"Ajout impossible : {exc}")
                else:
                    repository.compteurs_file.clear()
                    st.session_state.pop("scan_ouvert", None)
                    st.session_state.pop("scan_pages_cache", None)
                    ui.set_flash("success",
                                 f"{ajoutees} page(s) ajoutée(s) au BL "
                                 f"« {existant['numero_bl']} ».")
                    st.rerun()
    elif existant:
        st.caption(f"Le BL « {existant['numero_bl']} » existe mais il est "
                   "supprimé : restaurez-le depuis la vue BL (filtre « Inclure "
                   "les BL supprimés ») pour y ajouter ces pages.")

    actions = st.columns([2, 1.6, 1.6, 3])
    if actions[0].button("✅ Créer le BL", type="primary", width="stretch",
                         disabled=bool(anomalie) or LECTURE_SEULE):
        rbac.exiger_vue(vue, CTX_RBAC, rbac.MODIFICATION)
        id_bl = str(uuid.uuid4())
        try:
            repository.creer_bl_depuis_scan(
                id_bl=id_bl, numero_bl=numero.strip(),
                nom_fournisseur=fournisseur,
                type_operation=type_operation, utilisateur=utilisateur,
                pages=scan_pdf.appliquer_rotations(pages, rotations),
                origine="SCAN_VALIDE", date_reception=date_bl,
                commande=commande)
        except Exception as exc:
            st.error(f"Création impossible : {exc}")
        else:
            repository.cloturer_scan(
                ouvert, repository.STATUT_SCAN_VALIDE, id_bl=id_bl,
                traite_par=utilisateur, extraction_json=infos)
            repository.compteurs_file.clear()
            st.session_state.pop("scan_ouvert", None)
            st.session_state.pop("scan_pages_cache", None)
            ui.set_flash(
                "success",
                f"✅ BL « {numero.strip()} » créé avec {len(pages)} page(s). Il est "
                "visible dans « Bordereaux de livraison ».")
            st.rerun()
    if actions[1].button("🗑️ Écarter", width="stretch"):
        dialog_ecarter_scan(ouvert, detail["nom_fichier"])
    if actions[2].button("↩️ Rendre à la file", width="stretch",
                         help="Libère le scan pour un autre gestionnaire."):
        repository.liberer_scan(ouvert)
        st.session_state.pop("scan_ouvert", None)
        st.session_state.pop("scan_pages_cache", None)
        st.rerun()
    if id_lot is not None and actions[3].button(
            "✂️ Revoir le découpage du lot", disabled=LECTURE_SEULE,
            help="Ce bordereau contient une page d'un autre BL, ou il lui en "
                 "manque une ? Rouvre le lot entier pour déplacer les coupes ou "
                 "relancer la lecture automatique. Si des BL ont déjà été créés "
                 "à partir du lot, une confirmation vous est demandée avant "
                 "leur suppression."):
        demander_reouverture_lot(id_lot, vue)


# ---------------------------------------------------------------------
# Écran de découpage d'un lot de plusieurs bordereaux
# ---------------------------------------------------------------------
_PASTILLES = ["🟦", "🟩", "🟪", "🟧"]
_PAGES_PAR_LIGNE = 6


def _pages_du_lot(ligne) -> str:
    """Pages du scan d'origine qui composent un bordereau issu d'un lot :
    « 3-4 », ou « 1-2, 5 » si un gestionnaire a déplacé des pages."""
    meta = ligne.get("decoupage")
    liste = meta.get("pages") if isinstance(meta, dict) else None
    if liste:
        try:
            return segmentation.libelle_pages(liste)
        except (TypeError, ValueError):
            pass
    debut, fin = ligne.get("page_debut"), ligne.get("page_fin")
    if debut is None or pd.isna(debut):
        return ""
    return str(int(debut)) if int(debut) == int(fin) else f"{int(debut)}-{int(fin)}"


def _nature_scan(ligne) -> str:
    """Ce qu'il y a à faire sur une ligne de la file."""
    if ligne.get("statut") == repository.STATUT_SCAN_A_DECOUPER:
        return "✂️ Lot à découper"
    parent = ligne.get("id_parent")
    if parent is not None and not pd.isna(parent):
        return f"📑 BL d'un lot (p. {_pages_du_lot(ligne)})"
    return "📄 BL à valider"


def ecran_decoupage(detail: dict, pages: list[bytes]) -> None:
    """Le gestionnaire confirme où commence chaque bordereau du lot.

    L'écran part de la proposition du pipeline (fiches des pages et coupes,
    lues dans la colonne `decoupage` — aucun appel au modèle). Chaque groupe
    confirmé devient un scan à part, analysé au passage suivant du pipeline."""
    scan_id = int(detail["id"])
    trace = detail.get("decoupage") or {}
    fiches = segmentation.fiches_depuis_json(trace.get("fiches"), len(pages))
    proposition_ecartees = set(trace.get("ecartees") or [])

    # L'état de l'écran : les GROUPES de pages (un par bordereau, pages dans
    # l'ordre voulu), que le gestionnaire remanie — coupes et déplacements.
    # Il part de la proposition enregistrée avec le lot. Les cases « Écarter »
    # sont indexées par « essai » : l'incrémenter les recrée à leur valeur
    # d'origine (« Revenir à la proposition »).
    etat = st.session_state.setdefault("decoupage_etat", {})
    if etat.get("scan") != scan_id:
        etat.clear()
        etat.update(scan=scan_id, essai=0)
    if "groupes" not in etat:
        etat["groupes"] = segmentation.groupes_initiaux(
            len(pages), set(trace.get("debuts") or []) | {0}, trace.get("ordre"))
    essai = etat["essai"]
    groupes = etat["groupes"]

    def _cle(nom: str, index: int) -> str:
        return f"dec_{nom}_{scan_id}_{essai}_{index}"

    def _coche(nom: str, index: int, defaut: bool) -> bool:
        return bool(st.session_state.get(_cle(nom, index), defaut))

    # Les remaniements passent par des rappels (`on_click` / `on_change`) :
    # ils s'exécutent avant le rendu, qui affiche donc toujours l'état à jour.
    def _remanier(operation, *arguments) -> None:
        try:
            etat["groupes"] = operation(etat["groupes"], *arguments)
        except ValueError:
            pass                      # page ou groupe disparu entre deux clics

    def _basculer_coupe(page: int) -> None:
        _remanier(segmentation.couper_avant
                  if st.session_state.get(_cle("debut", page))
                  else segmentation.reunir_au_precedent, page)

    def _ranger(page: int, rangs: dict) -> None:
        # `rangs` : du n° de bordereau affiché au groupe de l'écran, tels que
        # le gestionnaire les voyait en choisissant.
        choix = st.session_state.get(_cle("vers", page))
        if choix is not None:
            _remanier(segmentation.deplacer_vers, page,
                      None if choix == "nouveau" else rangs.get(int(choix)))

    ecartees = {i for i in range(len(pages))
                if _coche("ecart", i, i in proposition_ecartees)}
    decoupage = segmentation.composer(fiches, groupes, ecartees)
    groupe_de = {page: rang for rang, segment in enumerate(decoupage.segments)
                 for page in segment.pages}
    # Rang, parmi les groupes de l'écran, de chaque bordereau obtenu : un
    # groupe entièrement écarté ne donne pas de bordereau.
    rang_ecran = {}
    for rang, groupe in enumerate(groupes):
        retenues = [page for page in groupe if page not in ecartees]
        if retenues:
            rang_ecran[groupe_de[retenues[0]]] = rang
    ordre = [page for groupe in groupes for page in groupe]
    premieres = {groupe[0] for groupe in groupes}
    deplace = ordre != sorted(ordre)

    ui.afficher_etapes(2, ETAPES_DECOUPAGE)
    st.markdown(f"#### Lot « {detail['nom_fichier']} » · {len(pages)} pages")
    st.caption(f"Reçu le {detail['recu_le']:%d/%m/%Y à %H:%M} de "
               f"{detail['expediteur'] or '—'}. Ce scan contient plusieurs "
               "bordereaux : cochez **« Nouveau BL ici »** sur la première page "
               "de chacun. Une annexe (lettre de voiture…) reste avec le BL "
               "qui la précède. Les pages d'un même bordereau sont séparées "
               "dans la pile ? Déplacez-les avec **◀ ▶** ou **« Ranger dans… »**.")
    if detail.get("motif_validation"):
        st.warning(f"**Pourquoi cette confirmation :** "
                   f"{detail['motif_validation']}")
    if st.button("🔄 Relancer la lecture automatique du lot",
                 key=f"dec_relire_{scan_id}", disabled=LECTURE_SEULE,
                 help="Fait relire chaque page par le modèle et propose un "
                      "nouveau découpage. Vos coupes en cours sont remplacées "
                      "par cette nouvelle proposition."):
        rbac.exiger_vue(vue, CTX_RBAC, rbac.MODIFICATION)
        with st.status(f"Lecture des {len(pages)} pages…", expanded=True) as avancement:
            try:
                pipeline.reanalyser_lot(detail, progression=avancement.write)
            except Exception as exc:
                avancement.update(label="Lecture impossible", state="error")
                st.error(str(exc))
                st.stop()
        # La relance libère le verrou : on le reprend pour rester sur le lot.
        repository.verrouiller_scan(scan_id, utilisateur, SETTINGS.scan_verrou_minutes)
        st.session_state.pop("decoupage_etat", None)
        ui.set_flash("success", "Nouvelle proposition de découpage : vérifiez "
                                "les coupes, puis confirmez.")
        st.rerun()

    # Même numéro lu dans deux groupes : le plus souvent un bordereau dont les
    # pages ont été séparées dans la pile. Un clic les réunit.
    reunis = segmentation.regrouper_par_numero(fiches, groupes, ecartees)
    if reunis != groupes:
        with st.container(border=True):
            st.markdown("🧲 **Un même numéro de BL apparaît dans plusieurs "
                        "groupes de pages.** Si c'est un seul bordereau dont les "
                        "pages ont été séparées dans la pile, réunissez-les :")
            st.button("🧲 Réunir les pages de même numéro", type="primary",
                      key=f"dec_reunir_{scan_id}_{essai}", disabled=LECTURE_SEULE,
                      on_click=lambda: etat.update(groupes=reunis),
                      help="Les pages du second groupe rejoignent le premier, à "
                           "sa suite. Vous pouvez ensuite les réordonner avec "
                           "◀ ▶. S'il s'agit de deux exemplaires du même "
                           "bordereau, écartez plutôt les pages en double.")
    if deplace:
        st.info("↔️ Des pages ont été déplacées : elles sont présentées dans "
                "leur nouvel ordre, et chaque BL sera enregistré ainsi. "
                "« Revenir à la proposition » annule les déplacements.")

    # Les pages sont présentées dans l'ORDRE DES GROUPES : un déplacement se
    # voit aussitôt.
    cibles = {str(rang): f"{_PASTILLES[rang % len(_PASTILLES)]} BL {rang + 1} — "
                         f"{segment.etendue()}"
              for rang, segment in enumerate(decoupage.segments)}
    for debut_ligne in range(0, len(ordre), _PAGES_PAR_LIGNE):
        colonnes = st.columns(_PAGES_PAR_LIGNE)
        for position, index in enumerate(ordre[debut_ligne:debut_ligne + _PAGES_PAR_LIGNE]):
            # Cadre : une page blanche sur fond blanc ne se distinguerait pas.
            with colonnes[position], st.container(border=True):
                rang = groupe_de.get(index)
                appartenance = ("⬜ écartée" if rang is None else
                                f"{_PASTILLES[rang % len(_PASTILLES)]} BL {rang + 1}")
                st.markdown(f"**Page {index + 1}** · {appartenance}")
                st.image(pages[index], width="stretch")
                st.caption(fiches[index].libelle())
                # La case reflète les groupes : elle est recalée avant d'être
                # dessinée (une page déplacée peut ouvrir ou non un BL).
                st.session_state[_cle("debut", index)] = index in premieres
                st.checkbox("✂️ Nouveau BL ici", key=_cle("debut", index),
                            disabled=index == ordre[0] or LECTURE_SEULE,
                            on_change=_basculer_coupe, args=(index,))
                with st.container(horizontal=True, gap="small"):
                    st.button("◀", key=_cle("avant", index),
                              disabled=LECTURE_SEULE or index == ordre[0]
                              and len(groupes[0]) == 1,
                              on_click=_remanier,
                              args=(segmentation.deplacer_d_un_cran, index, -1),
                              help="Avance la page d'un cran : avant sa voisine, "
                                   "ou à la fin du BL précédent.")
                    st.button("▶", key=_cle("apres", index),
                              disabled=LECTURE_SEULE or index == ordre[-1]
                              and len(groupes[-1]) == 1,
                              on_click=_remanier,
                              args=(segmentation.deplacer_d_un_cran, index, 1),
                              help="Recule la page d'un cran : après sa voisine, "
                                   "ou au début du BL suivant.")
                    with st.popover("Ranger dans…", disabled=LECTURE_SEULE,
                                    help="Déplace la page directement dans un "
                                         "autre bordereau."):
                        options = [c for c in cibles
                                   if rang is None or int(c) != rang] + ["nouveau"]
                        st.radio(
                            f"Ranger la page {index + 1} à la fin de :", options,
                            index=None, key=_cle("vers", index),
                            format_func=lambda c: (
                                "➕ Un nouveau BL, en fin de lot" if c == "nouveau"
                                else cibles[c]))
                        st.button("Déplacer la page", key=_cle("ranger", index),
                                  type="primary", on_click=_ranger,
                                  args=(index, rang_ecran))
                st.checkbox("Écarter la page", key=_cle("ecart", index),
                            value=index in proposition_ecartees,
                            disabled=LECTURE_SEULE,
                            help="Page blanche, intercalaire, document étranger "
                                 "au lot : elle n'entrera dans aucun BL.")

    st.divider()
    st.markdown(f"##### {len(decoupage.segments)} bordereau(x) obtenu(s)")
    if decoupage.segments:
        st.dataframe(pd.DataFrame([{
            "BL": f"{_PASTILLES[rang % len(_PASTILLES)]} {rang + 1}",
            "Pages": segment.etendue(),
            "Numéro lu": segment.numero or "—",
            "Tiers lu": segment.tiers or "—",
            "Annexes": len(segment.annexes),
        } for rang, segment in enumerate(decoupage.segments)]),
            hide_index=True, width="stretch")
    else:
        st.error("⛔ Toutes les pages sont écartées : il ne reste aucun "
                 "bordereau. Utilisez « Écarter » pour rejeter le scan entier.")

    for alerte in decoupage.incertitudes:
        st.warning(f"⚠️ {alerte}")
    confirme = True
    if decoupage.incertitudes:
        confirme = st.checkbox(
            "Je confirme ce découpage malgré les alertes",
            key=f"dec_force_{scan_id}_{essai}",
            help="Le modèle a pu mal lire un numéro : vous restez juge.")

    actions = st.columns([2.6, 2.2, 1.4, 1.8, 1])
    if actions[0].button(
            f"✅ Confirmer le découpage ({len(decoupage.segments)} BL)",
            type="primary", width="stretch",
            disabled=LECTURE_SEULE or not decoupage.segments or not confirme):
        rbac.exiger_vue(vue, CTX_RBAC, rbac.MODIFICATION)
        try:
            charges = segmentation.charges_segments(
                decoupage,
                lambda index: scan_pdf.extraire_pages(detail["contenu"], index))
            # `debuts` et `ordre` suffisent à rouvrir l'écran sur ce découpage
            # si le lot est repris plus tard (« Revoir le découpage du lot »).
            repository.creer_segments(
                scan_id, charges, utilisateur,
                {**trace, "debuts": sorted(premieres), "ordre": ordre,
                 "ecartees": sorted(ecartees), "confirme_par": utilisateur})
        except Exception as exc:
            st.error(f"Découpage impossible : {exc}")
        else:
            st.session_state.pop("scan_ouvert", None)
            st.session_state.pop("scan_pages_cache", None)
            st.session_state.pop("decoupage_etat", None)
            repository.compteurs_file.clear()
            ui.set_flash(
                "success",
                f"✂️ Lot découpé en {len(charges)} bordereau(x). Chacun va être "
                "lu automatiquement : il deviendra un BL, ou reviendra dans "
                "cette file s'il faut le valider."
                + (" Cliquez sur « Analyser maintenant » pour ne pas attendre."
                   if PEUT_LANCER_PIPELINE else
                   " Cela prend 10 minutes au plus."))
            st.rerun()
    if actions[1].button("↩️ Revenir à la proposition", width="stretch",
                         help="Annule vos coupes, vos déplacements de pages et "
                              "vos pages écartées."):
        etat["essai"] = essai + 1
        etat.pop("groupes", None)
        st.rerun()
    if actions[2].button("🗑️ Écarter", width="stretch", disabled=LECTURE_SEULE,
                         key=f"dec_ecarter_{scan_id}"):
        dialog_ecarter_scan(scan_id, detail["nom_fichier"])
    if actions[3].button("↩️ Rendre à la file", width="stretch",
                         key=f"dec_rendre_{scan_id}",
                         help="Libère le lot pour un autre gestionnaire."):
        repository.liberer_scan(scan_id)
        st.session_state.pop("scan_ouvert", None)
        st.session_state.pop("scan_pages_cache", None)
        st.session_state.pop("decoupage_etat", None)
        st.rerun()

    with st.expander("🔍 Voir les pages en grand (zoom, rotation)"):
        ui.visionneuse_images(
            pages, f"Lot {detail['nom_fichier']}", hauteur=720, reserve=140,
            etiquettes=[f"Page {i + 1} / {len(pages)} — {fiches[i].libelle()}"
                        for i in range(len(pages))],
            avec_impression=False)


# =====================================================================
# VUE « SCANS REÇUS » — supervision du pipeline
# =====================================================================
@st.dialog("📄 Déposer un PDF manuellement", width="medium")
def dialog_depot_manuel():
    """Filet de sécurité : si la chaîne copieur → mail → Graph est en panne,
    un gestionnaire peut injecter un scan à la main. Le PDF rejoint la même
    file et suivra le même traitement."""
    st.caption("Le PDF peut contenir un bordereau ou une pile de plusieurs "
               f"bordereaux ({SETTINGS.scan_max_pages_lot} pages au plus). Il "
               "rejoindra la file et sera analysé — et découpé si besoin — par "
               "le prochain passage du job de traitement.")
    sens_choisi = st.radio("Sens", ["Achat (réception)", "Vente (expédition)"],
                           horizontal=True)
    fichier = st.file_uploader("Fichier PDF", type=["pdf"])
    if fichier is not None and st.button("📥 Déposer dans la file",
                                         type="primary", width="stretch"):
        octets = fichier.getvalue()
        if not octets.startswith(b"%PDF-"):
            st.error("Ce fichier n'est pas un PDF valide.")
            return
        try:
            nb_pages = scan_pdf.compter_pages(octets)
        except Exception as exc:
            st.error(f"PDF illisible : {exc}")
            return
        if nb_pages > SETTINGS.scan_max_pages_lot:
            st.error(f"{nb_pages} pages : au-delà de la limite de "
                     f"{SETTINGS.scan_max_pages_lot} pages par scan.")
            return
        sens = (repository.SENS_VENTE if sens_choisi.startswith("Vente")
                else repository.SENS_ACHAT)
        # Clé d'idempotence dérivée du contenu : redéposer le même fichier ne
        # crée pas de doublon.
        empreinte = hashlib.sha256(octets).hexdigest()[:32]
        identifiant = repository.enregistrer_scan(
            message_id=f"manuel:{empreinte}", source="MANUEL",
            expediteur=utilisateur, destinataire="(dépôt manuel)",
            objet=f"Dépôt manuel — {fichier.name}", nom_fichier=fichier.name,
            contenu=octets, nb_pages=nb_pages, sens=sens,
            recu_le=repository.maintenant_local())
        if identifiant is None:
            st.warning("Ce PDF est déjà dans la file (contenu identique).")
        else:
            ui.set_flash("toast", f"Scan déposé ({nb_pages} page(s))")
            st.rerun()


def _lot_scan(ligne) -> str:
    """Colonne « Lot » du journal : lot découpé, ou pages d'origine d'un BL."""
    if ligne.get("statut") in (repository.STATUT_SCAN_DECOUPE,
                               repository.STATUT_SCAN_A_DECOUPER):
        return "lot"
    parent = ligne.get("id_parent")
    if parent is not None and not pd.isna(parent):
        return f"p. {_pages_du_lot(ligne)}"
    return ""


STATUTS_SCAN = ["RECU", "EN_ANALYSE", "A_VALIDER", "A_DECOUPER", "TRAITE_AUTO",
                "VALIDE", "DECOUPE", "REJETE", "ERREUR"]


def bloc_lancement_pipeline() -> None:
    """Lancer à la demande ce que font les jobs planifiés : relever la boîte
    de scan, puis analyser la file. Réservé aux administrateurs métier et aux
    opérateurs désignés."""
    en_attente = sum(n for (_, statut), n in FILE.items()
                     if statut == repository.STATUT_SCAN_RECU)
    with st.container(border=True):
        st.markdown("##### ▶️ Lancer le pipeline maintenant")
        st.caption("Sans attendre le prochain passage automatique. C'est le même "
                   "traitement que les jobs planifiés, avec les réglages de "
                   "Gestion ▸ Paramètres.")
        c1, c2, c3 = st.columns(3)
        synchroniser = c3.button(
            "🔄 Actualiser les avis d'expédition", width="stretch",
            key="pipeline_sync",
            help="Relance la synchronisation ERP : tiers et avis d'expédition, "
                 "achat et vente.")
        relever = c1.button("📬 Relever la boîte de scan", width="stretch",
                            key="pipeline_relever",
                            help="Récupère les nouveaux scans envoyés par le copieur.")
        analyser = c2.button(
            f"🤖 Analyser les scans en attente ({en_attente})", width="stretch",
            key="pipeline_analyser", type="primary" if en_attente else "secondary",
            help="Découpe, lit et rapproche chaque scan : création du BL, ou "
                 "envoi en validation.")
        if relever:
            with st.status("Relève de la boîte de scan…", expanded=True) as etat:
                try:
                    secret = pipeline.lire_secret_boite()
                    resultat = pipeline.relever_boite(secret, progression=etat.write)
                except Exception as exc:
                    etat.update(label="Relève impossible", state="error")
                    st.error(str(exc))
                    return
                etat.update(label="Relève terminée", state="complete")
            repository.compteurs_file.clear()
            st.session_state["pipeline_bilan"] = ("releve", resultat)
            st.rerun()
        if analyser:
            with st.status("Analyse des scans en attente…", expanded=True) as etat:
                try:
                    resultat = pipeline.analyser_la_file(progression=etat.write)
                except Exception as exc:
                    etat.update(label="Analyse impossible", state="error")
                    st.error(f"{exc} (migrations V001 à V003 exécutées ?)")
                    return
                etat.update(label="Analyse terminée", state="complete")
            repository.compteurs_file.clear()
            st.session_state["pipeline_bilan"] = ("analyse", resultat)
            st.rerun()

        if synchroniser:
            actualiser_avis_expedition()
    afficher_bilan_pipeline("suivi")


def afficher_bilan_pipeline(cle: str) -> None:
    """Résultat de la dernière action lancée à la demande (relève, analyse,
    actualisation des avis). Reste affiché jusqu'à ce qu'on le masque."""
    bilan = st.session_state.get("pipeline_bilan")
    if not bilan:
        return
    nature, r = bilan
    if nature == "releve":
        texte = (f"**Relève terminée** — {r['messages']} message(s) lu(s), "
                 f"**{r['scans']} scan(s) ajouté(s) à la file**"
                 + (f", {r['doublons']} déjà connu(s)" if r["doublons"] else "")
                 + (f", {r['rejetes'] + r['sans_piece_jointe']} écarté(s)"
                    if r["rejetes"] or r["sans_piece_jointe"] else "") + ".")
        (st.success if r["scans"] else st.info)(texte)
        for motif in r.get("motifs_rejet", [])[:10]:
            st.caption(f"• Écarté — {motif}")
    elif nature == "analyse":
        rattrapes = int(r.get("rattrapes") or 0)
        suite = (f" **{rattrapes} BL créé(s) à l'arrivée de leur avis "
                 "d'expédition** (scans qui attendaient une validation)."
                 if rattrapes else "")
        if not r["scans"]:
            (st.success if rattrapes else st.info)(
                "**Analyse terminée** — aucun scan n'attendait." + suite)
        else:
            texte = (f"**Analyse terminée** — {r['scans']} scan(s) traité(s) : "
                     f"{r['crees_auto']} BL créé(s) automatiquement, "
                     f"{r['a_valider']} à valider"
                     + (f", {r['lots_decoupes']} lot(s) découpé(s)"
                        if r["lots_decoupes"] else "")
                     + (f", {r['lots_a_decouper']} lot(s) à découper"
                        if r["lots_a_decouper"] else "")
                     + (f", **{r['erreurs']} en erreur**" if r["erreurs"] else "")
                     + "." + suite)
            (st.warning if r["erreurs"] else st.success)(texte)
    else:
        lien = f" [Voir l'exécution]({r['url']})" if r.get("url") else ""
        if r.get("succes"):
            st.success("**Avis d'expédition à jour** — la synchronisation ERP "
                       f"s'est terminée correctement.{lien}")
        elif r.get("termine"):
            st.error(f"**La synchronisation ERP n'a pas abouti** ({r.get('etat')})"
                     + (f" : {r['message']}" if r.get("message") else ".") + lien)
        else:
            st.info("**Synchronisation ERP toujours en cours** — les avis seront "
                    f"à jour à sa fin.{lien}")
    if st.button("Masquer ce bilan", key=f"pipeline_bilan_masquer_{cle}"):
        st.session_state.pop("pipeline_bilan", None)
        st.rerun()


def vue_scans_recus() -> None:
    memoriser_filtres("scans_recus", ["scans_statuts", "per_scans", "perso_scans",
                                      "f_sens_suivi"])
    if PEUT_LANCER_PIPELINE:
        bloc_lancement_pipeline()

    with st.expander("🔍 Filtres", expanded=False):
        statuts = st.pills(
            "Où en est le scan", options=STATUTS_SCAN, selection_mode="multi",
            default=[], key="scans_statuts",
            format_func=repository.libelle_statut_scan)
        dmin, dmax, sel_per = filtre_periode("scans", libelle="Reçu", defaut=())
        sens_affiches = filtre_sens("f_sens_suivi", VUE_SUIVI)
    chips = chips_periode("scans", sel_per)
    if st.session_state.get("f_sens_suivi"):
        chips.append((SENS_LIBELLES[st.session_state["f_sens_suivi"]],
                      "f_sens_suivi", None))
    for statut_choisi in statuts or []:
        chips.append((repository.libelle_statut_scan(statut_choisi), "scans_statuts",
                      [s for s in statuts if s != statut_choisi]))
    afficher_chips(chips, "scans", cles_effacer=["scans_statuts", "per_scans",
                                                 "f_sens_suivi"])

    try:
        df = repository.lister_scans(statuts=list(statuts or []) or None,
                                     date_min=dmin, date_max=dmax)
        depuis = dmin or datetime.date.today() - datetime.timedelta(days=30)
        compteurs = repository.stats_scans(depuis)
        lots = repository.stats_lots(depuis)
        dernier = repository.dernier_scan_recu()
    except Exception as exc:
        st.error(f"Erreur de lecture : {exc} (migrations V001 et V002 exécutées ?)")
        st.stop()

    k = st.columns(5)
    # Un lot découpé n'est pas un bordereau : ses BL sont comptés un par un.
    a_traiter = (compteurs.get("A_VALIDER", 0) + compteurs.get("A_DECOUPER", 0))
    k[0].metric("Scans reçus", lots.get("scans", sum(compteurs.values())),
                help="PDF arrivés du copieur. Un scan peut contenir "
                     "plusieurs bordereaux.")
    k[1].metric("BL créés automatiquement", compteurs.get("TRAITE_AUTO", 0))
    k[2].metric("À valider", a_traiter,
                delta_color="inverse" if a_traiter else "off",
                help="Bordereaux à confirmer et lots à découper.")
    k[3].metric("En erreur", compteurs.get("ERREUR", 0),
                delta_color="inverse" if compteurs.get("ERREUR") else "off")
    # Un pipeline muet est une panne plus dangereuse qu'une erreur bruyante.
    if dernier is not None:
        heures = (repository.maintenant_local() - dernier).total_seconds() / 3600
        k[4].metric("Dernier scan", f"{heures:.0f} h",
                    help=f"Reçu le {dernier:%d/%m/%Y à %H:%M}",
                    delta_color="inverse" if heures > 8 else "off")
        if heures > 8:
            st.warning(f"⚠️ Aucun scan reçu depuis {heures:.0f} heures. "
                       "Vérifiez le copieur, la boîte de scan et le job "
                       "« ingestion_scans ».")
    else:
        k[4].metric("Dernier scan", "—")

    total = sum(compteurs.values()) - compteurs.get("DECOUPE", 0)
    if total:
        auto = compteurs.get("TRAITE_AUTO", 0)
        st.caption(f"Taux d'automatisation sur la période : "
                   f"**{100 * auto / total:.0f} %** ({auto} BL créés sans "
                   f"intervention sur {total} bordereaux reçus).")
    if lots.get("lots"):
        st.caption(f"📑 {lots['lots']} scan(s) contenaient plusieurs "
                   f"bordereaux ; {lots.get('issus', 0)} BL en sont issus.")

    if df is None or df.empty:
        st.info("Aucun scan pour ces critères.")
        if not LECTURE_SEULE and st.button("📄 Déposer un PDF à la main",
                                           key="depot_manuel_aucun"):
            dialog_depot_manuel()
        return
    df = df[df["sens"].isin(sens_affiches)].reset_index(drop=True)
    if df.empty:
        st.info("Aucun scan pour ces critères.")
        return
    df = df.assign(lot=[_lot_scan(ligne) for _, ligne in df.iterrows()],
                   etat=df["statut"].map(repository.libelle_statut_scan),
                   sens_brut=df["sens"],
                   sens=df["sens"].map(lambda s: SENS_LIBELLES.get(s, s)))
    for colonne in ("motif_validation", "erreur", "traite_par", "expediteur"):
        df[colonne] = df[colonne].fillna("")
    selection = st.dataframe(
        df[["recu_le", "sens", "nom_fichier", "lot", "nb_pages", "etat",
            "motif_validation", "erreur", "expediteur", "traite_le",
            "traite_par", "tentatives"]],
        hide_index=True, width="stretch", height=min(460, 60 + 36 * len(df)),
        on_select="rerun", selection_mode="single-row", key="grille_scans_recus",
        column_config={
            "recu_le": st.column_config.DatetimeColumn(
                "Reçu le", format="DD/MM/YYYY HH:mm"),
            "sens": st.column_config.TextColumn("Sens"),
            "nom_fichier": st.column_config.TextColumn("Fichier", width="medium"),
            "lot": st.column_config.TextColumn(
                "Lot", help="Scan de plusieurs bordereaux, ou bordereau issu "
                            "d'un tel scan (pages concernées)."),
            "nb_pages": st.column_config.NumberColumn("Pages"),
            "etat": st.column_config.TextColumn("Où il en est", width="medium"),
            "motif_validation": st.column_config.TextColumn("Motif", width="large"),
            "erreur": st.column_config.TextColumn("Erreur", width="medium"),
            "expediteur": st.column_config.TextColumn("Expéditeur"),
            "traite_le": st.column_config.DatetimeColumn(
                "Traité le", format="DD/MM/YYYY HH:mm"),
            "traite_par": st.column_config.TextColumn("Par"),
            "tentatives": st.column_config.NumberColumn("Essais"),
        })
    lignes = selection.selection.rows if selection and selection.selection else []
    if not lignes or lignes[0] >= len(df):
        st.caption("👆 Sélectionnez une ligne pour voir les pages du scan et les "
                   "actions possibles.")
        if not LECTURE_SEULE and st.button("📄 Déposer un PDF à la main",
                                           key="depot_manuel_vide",
                                           help="Si le copieur est indisponible."):
            dialog_depot_manuel()
        return
    scan = df.iloc[lignes[0]]
    scan_id, statut_scan = int(scan["id"]), scan["statut"]
    vue_sens = VUE_VALIDATION
    peut_valider = modifiable(VUE_VALIDATION, scan["sens_brut"])
    actions = st.columns([1.5, 2, 2.2, 3])
    if actions[0].button("👁️ Voir le scan", type="primary", key="voir_scan_recu",
                         width="stretch"):
        dialog_voir_scan(scan_id)
    if not LECTURE_SEULE and actions[3].button(
            "📄 Déposer un PDF à la main", key="depot_manuel", width="stretch",
            help="Si le copieur est indisponible."):
        dialog_depot_manuel()
    if statut_scan in (repository.STATUT_SCAN_A_VALIDER,
                       repository.STATUT_SCAN_A_DECOUPER) and peut_valider:
        if actions[1].button("➡️ Aller le traiter", key="aller_scan_recu",
                             width="stretch"):
            if repository.verrouiller_scan(scan_id, utilisateur,
                                           SETTINGS.scan_verrou_minutes):
                st.session_state.scan_ouvert = scan_id
                st.session_state.pop("scan_pages_cache", None)
                st.session_state.nav_vue = vue_sens
                st.session_state.pop("_filtres_restaures", None)
                st.rerun()
            st.warning(f"Ce scan est déjà pris en charge par "
                       f"{scan['verrouille_par']}.")
    if statut_scan == repository.STATUT_SCAN_DECOUPE and peut_valider:
        if actions[1].button("✂️ Revoir le découpage", key="rouvrir_scan_recu",
                             width="stretch",
                             help="Rouvre le lot pour déplacer les coupes, ou "
                                  "relancer la lecture automatique."):
            demander_reouverture_lot(scan_id, vue_sens)
    if statut_scan in (repository.STATUT_SCAN_ERREUR, repository.STATUT_SCAN_REJETE) \
            and (PEUT_LANCER_PIPELINE or peut_valider):
        if actions[1].button("🔁 Remettre dans la file", key="rejouer_scan_recu",
                             width="stretch",
                             help="Le scan sera analysé de nouveau au prochain "
                                  "passage du pipeline."):
            if repository.remettre_en_file(scan_id, utilisateur):
                ui.set_flash("success", f"« {scan['nom_fichier']} » est de nouveau "
                                        "en attente d'analyse.")
                _vider_grille("grille_scans_recus")
                st.rerun()
            st.warning("Ce scan ne peut pas être rejoué (PDF purgé, ou BL déjà "
                       "créé).")


# ---------------------------------------------------------------------
# Rouvrir un lot découpé — y compris quand des BL en sont déjà sortis
# ---------------------------------------------------------------------
def _rouvrir_lot(id_lot: int, vue_cible: str, supprimer_bl: bool) -> str:
    """Rouvre le lot et y conduit l'utilisateur. Renvoie le refus éventuel."""
    refus = repository.rouvrir_decoupage(id_lot, utilisateur,
                                         supprimer_bl=supprimer_bl)
    if refus:
        return refus
    repository.compteurs_file.clear()
    st.session_state.scan_ouvert = id_lot
    st.session_state.pop("scan_pages_cache", None)
    st.session_state.pop("decoupage_etat", None)
    st.session_state.nav_vue = vue_cible
    st.session_state.pop("_filtres_restaures", None)
    return ""


@st.dialog("✂️ Revoir le découpage du lot", width="medium")
def dialog_rouvrir_lot(id_lot: int, vue_cible: str):
    rbac.exiger_vue(vue_cible, CTX_RBAC, rbac.MODIFICATION)
    bls = repository.bl_issus_du_lot(id_lot)
    un_seul = len(bls) == 1
    st.warning(
        (f"**1 BL a déjà été créé à partir de ce lot.** Pour refaire le "
         "découpage, il sera **supprimé définitivement**, puis recréé "
         if un_seul else
         f"**{len(bls)} BL ont déjà été créés à partir de ce lot.** Pour refaire "
         "le découpage, ils seront **supprimés définitivement**, puis recréés ")
        + "à partir du nouveau découpage.")
    st.dataframe(
        bls.assign(retouche=bls["modifie_par"].fillna(""))[
            ["numero_bl", "nom_fournisseur", "origine", "retouche"]],
        hide_index=True, width="stretch",
        column_config={
            "numero_bl": st.column_config.TextColumn("Numéro de BL"),
            "nom_fournisseur": st.column_config.TextColumn("Tiers"),
            "origine": st.column_config.TextColumn("Créé par"),
            "retouche": st.column_config.TextColumn("Modifié à la main par"),
        })
    st.caption("Les pages ne sont pas perdues : elles restent dans le scan "
               "d'origine. Un BL modifié à la main depuis sa création n'est "
               "jamais supprimé automatiquement.")
    accord = st.checkbox("Je confirme la suppression définitive de "
                         + ("ce BL" if un_seul else "ces BL"),
                         key=f"rouvrir_accord_{id_lot}")
    c1, c2 = st.columns(2)
    if c1.button("✂️ Supprimer et redécouper", type="primary",
                 width="stretch", disabled=not accord):
        refus = _rouvrir_lot(id_lot, vue_cible, supprimer_bl=True)
        if refus:
            st.error(refus)
        else:
            ui.set_flash("success", f"Lot rouvert : {len(bls)} BL supprimé(s). "
                                    "Placez les coupes, puis confirmez.")
            st.rerun()
    if c2.button("Annuler", width="stretch"):
        st.rerun()


def demander_reouverture_lot(id_lot: int, vue_cible: str) -> None:
    """Rouvre directement un lot sans BL ; demande confirmation sinon."""
    rbac.exiger_vue(vue_cible, CTX_RBAC, rbac.MODIFICATION)
    try:
        bls = repository.bl_issus_du_lot(id_lot)
    except Exception as exc:
        st.error(f"Lecture du lot impossible : {exc}")
        return
    if not bls.empty:
        dialog_rouvrir_lot(id_lot, vue_cible)
        return
    refus = _rouvrir_lot(id_lot, vue_cible, supprimer_bl=False)
    if refus:
        st.warning(refus)
    else:
        st.rerun()


@st.dialog("📄 Scan reçu", width="large")
def dialog_voir_scan(scan_id: int) -> None:
    """Consultation seule d'un scan du journal : ses pages, telles qu'elles
    sont arrivées du copieur. Ne prend aucun verrou et ne modifie rien."""
    rbac.exiger_vue(vue, CTX_RBAC, rbac.LECTURE)
    try:
        scan = repository.telecharger_scan(scan_id)
    except Exception as exc:
        st.error(f"Lecture du scan impossible : {exc}")
        return
    if scan is None:
        st.info("Ce scan n'existe plus.")
        return
    lot = _lot_scan(scan)
    recu = scan.get("recu_le")
    recu_txt = f"{recu:%d/%m/%Y à %H:%M}" if hasattr(recu, "strftime") else "—"
    st.markdown(
        f"**{scan.get('nom_fichier') or 'scan.pdf'}** · reçu le {recu_txt} · "
        f"{repository.libelle_statut_scan(scan.get('statut'))}"
        + (" · scan de plusieurs bordereaux" if lot == "lot" else "")
        + (f" · {lot} du scan d'origine" if lot.startswith("p.") else ""))
    for libelle, cle in (("Motif", "motif_validation"), ("Erreur", "erreur")):
        valeur = scan.get(cle)
        if isinstance(valeur, str) and valeur.strip():
            st.caption(f"{libelle} : {valeur.strip()}")
    if scan.get("statut") == repository.STATUT_SCAN_DECOUPE:
        try:
            fils = repository.segments_du_lot(scan_id)
        except Exception:
            fils = None
        if fils is not None and not fils.empty:
            st.markdown("**Ce que ce lot est devenu :**")
            st.dataframe(pd.DataFrame({
                "Pages": [_pages_du_lot(ligne) for _, ligne in fils.iterrows()],
                "Où il en est": fils["statut"].map(repository.libelle_statut_scan),
                "Motif": fils["motif_validation"].fillna(""),
            }), hide_index=True, width="stretch")
    pdf = scan.get("contenu") or b""
    if len(pdf) <= 1:
        st.info("Le PDF de ce scan a été purgé (délai de conservation dépassé). "
                "Si un BL en est issu, ses pages restent consultables dans la "
                "vue BL (« Voir les images »).")
        return
    try:
        with st.spinner("Préparation des pages…"):
            pages = scan_pdf.rasteriser(pdf)
    except Exception as exc:
        st.error(f"Ce PDF ne peut pas être affiché : {exc}")
        pages = []
    if pages:
        debut = scan.get("page_debut")
        etiquettes = None
        if lot.startswith("p.") and debut is not None and not pd.isna(debut):
            # Pages d'origine : la liste enregistrée au découpage (des pages
            # ont pu être déplacées), à défaut la suite à partir de la première.
            meta_pages = (scan.get("decoupage") or {}).get("pages") or []
            origine = (list(meta_pages) if len(meta_pages) == len(pages)
                       else [int(debut) + i for i in range(len(pages))])
            etiquettes = [f"Page {i + 1} / {len(pages)} — page {origine[i]} "
                          "du scan d'origine" for i in range(len(pages))]
        ui.visionneuse_images(pages, scan.get("nom_fichier") or "Scan",
                              etiquettes=etiquettes, reserve=260,
                              ajustement="hauteur")
    st.download_button("⬇️ Télécharger le PDF d'origine", data=pdf,
                       file_name=scan.get("nom_fichier") or f"scan_{scan_id}.pdf",
                       mime="application/pdf", key=f"dl_scan_{scan_id}")


def _parse_date_scan(valeur):
    if isinstance(valeur, datetime.date):
        return valeur
    try:
        return datetime.date.fromisoformat(str(valeur or "")[:10])
    except Exception:
        return None


# =====================================================================
# VUE « GESTION » — référentiels, rôles, qualité et paramètres, en onglets
# =====================================================================
def vue_commandes() -> None:
    """Commandes d'achat et de vente connues de l'ERP (consultation)."""
    st.caption("Commandes d'achat et de vente lues dans l'ERP à chaque "
               "synchronisation. Elles servent à reconnaître le numéro de "
               "commande d'un bordereau et à en déduire le tiers. Lecture seule.")
    if not AVEC_COMMANDES:
        st.warning("La table des commandes n'existe pas encore : exécutez "
                   "`sql/migrations/V005__commandes.sql` dans l'éditeur SQL "
                   "Lakebase, puis relancez la synchronisation ERP.")
        return
    memoriser_filtres("gestion:commandes", ["cmd_txt", "cmd_tiers", "cmd_sens"])
    c1, c2, c3 = st.columns([2, 2, 1.4])
    f_txt = c1.text_input("Commande contient", key="cmd_txt").strip()
    f_tiers = c2.text_input("Tiers contient", key="cmd_tiers").strip()
    f_sens = c3.segmented_control("Sens", list(SENS_LIBELLES), key="cmd_sens",
                                  format_func=lambda s: SENS_LIBELLES[s]) or ""
    limite = 2000
    try:
        df = repository.lire_commandes(f_sens, f_txt, f_tiers, limite=limite)
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        return
    if df.empty:
        st.info("Aucune commande ne correspond. Si la liste est vide sans "
                "filtre, la synchronisation ERP n'a pas encore tourné depuis la "
                "migration V005 (Avis d'expédition ▸ « Actualiser depuis l'ERP »).")
        return
    df = df.assign(
        sens=df["sens"].map(lambda s: SENS_LIBELLES.get(s, s)),
        avis=[("attendus" if repository.avis_attendu(s, c) else "non émis")
              for s, c in zip(df["sens"], df["commande"])])
    st.dataframe(
        df, hide_index=True, width="stretch",
        column_order=["sens", "commande", "commande_longue", "tiers", "avis",
                      "last_seen_at"],
        column_config={
            "sens": st.column_config.TextColumn("Sens"),
            "commande": st.column_config.TextColumn("Commande"),
            "commande_longue": st.column_config.TextColumn(
                "Forme longue", help="Numéro imprimé sur les documents (PO-…)."),
            "tiers": st.column_config.TextColumn("Tiers"),
            "avis": st.column_config.TextColumn(
                "Avis d'expédition",
                help="Côté achat, l'ERP n'émet d'avis que pour les commandes "
                     "ouvertes (CO-…)."),
            "last_seen_at": st.column_config.DatetimeColumn(
                "Vue dans l'ERP le", format="DD/MM/YYYY HH:mm"),
        })
    st.markdown(f"**{len(df)}** commande(s)"
                + (f" · affichage limité aux {limite} premières : affinez les "
                   "filtres" if len(df) >= limite else ""))


def _duree(secondes) -> str:
    """Durée lisible : « 45 s », « 12 min », « 2 h 05 »."""
    if secondes is None or pd.isna(secondes):
        return "—"
    secondes = max(int(secondes), 0)
    if secondes < 60:
        return f"{secondes} s"
    if secondes < 3600:
        return f"{secondes // 60} min"
    return f"{secondes // 3600} h {secondes % 3600 // 60:02d}"


def _nom_vue(nom) -> str:
    """Libellé d'une vue dans les statistiques de connexion."""
    return "(aucune vue accessible)" if nom == "—" else LIBELLES_VUES.get(nom, nom)


# Sans action depuis ce délai, une personne connectée est dite « inactive ».
SEUIL_ACTIF_SECONDES = 5 * 60


def vue_connexions() -> None:
    """Qui utilise l'application : en ce moment, sur une période, et l'historique
    des sessions."""
    st.caption("Chaque ouverture de l'application dans un navigateur est une "
               "**session**. Une personne est dite connectée tant que "
               "l'application reste ouverte chez elle ; un onglet laissé sans "
               "action plus de 30 minutes n'est plus compté.")
    if not AVEC_CONNEXIONS:
        st.warning("Le suivi des connexions n'est pas activé : exécutez "
                   "`sql/migrations/V006__connexions.sql` dans l'éditeur SQL "
                   "Lakebase. Les connexions sont enregistrées à partir de ce "
                   "moment-là.")
        return
    memoriser_filtres("gestion:connexions", ["per_cnx", "perso_cnx", "cnx_personne"])

    # --- En ce moment -------------------------------------------------------
    entete = st.columns([5, 1.2], vertical_alignment="bottom")
    entete[0].markdown("##### 🟢 En ce moment")
    if entete[1].button("🔄 Actualiser", key="cnx_actualiser", width="stretch"):
        st.rerun()
    try:
        presents = repository.connexions_en_cours(minutes=5)
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        return
    actifs = presents[presents["inactif_s"] <= SEUIL_ACTIF_SECONDES] if not presents.empty \
        else presents
    k = st.columns(4)
    k[0].metric("Personnes connectées",
                presents["utilisateur"].nunique() if not presents.empty else 0)
    k[1].metric("dont actives (5 dernières minutes)",
                actifs["utilisateur"].nunique() if not presents.empty else 0)
    k[2].metric("Sessions ouvertes", len(presents))
    if presents.empty:
        st.info("Personne n'est connecté en ce moment.")
    else:
        st.dataframe(pd.DataFrame({
            "Personne": presents["utilisateur"],
            "Rôles": presents["roles"],
            "État": presents["inactif_s"].map(
                lambda s: "🟢 active" if s <= SEUIL_ACTIF_SECONDES
                else f"🟡 inactive depuis {_duree(s)}"),
            "Vue": presents["derniere_vue"].fillna("").map(_nom_vue),
            "Connectée depuis": presents["debut"],
            "Durée": presents["duree_s"].map(_duree),
            "Actions": presents["nb_actions"],
        }), hide_index=True, width="stretch", column_config={
            "Connectée depuis": st.column_config.DatetimeColumn(
                "Connectée depuis", format="DD/MM/YYYY HH:mm"),
            "Vue": st.column_config.TextColumn("Vue", help="Dernière vue consultée."),
        })

    # --- Statistiques sur une période ----------------------------------------
    st.divider()
    st.markdown("##### 📊 Statistiques")
    c1, c2 = st.columns([3, 2])
    with c1:
        dmin, dmax, _sel = filtre_periode("cnx", defaut=("Ce mois",))
    f_personne = c2.text_input("Personne contient", key="cnx_personne",
                               placeholder="ex. dupont").strip()
    try:
        par_personne = repository.stats_connexions(dmin, dmax, f_personne)
        par_jour = repository.connexions_par_jour(dmin, dmax, f_personne)
        par_vue = repository.vues_consultees(dmin, dmax, f_personne)
        historique = repository.historique_connexions(dmin, dmax, f_personne)
    except Exception as e:
        st.error(f"Erreur de lecture de la base : {e}")
        return
    if par_personne.empty:
        st.info("Aucune connexion sur cette période."
                + ("" if dmin else " Choisissez une période ci-dessus."))
        return

    sessions = int(par_personne["sessions"].sum())
    duree_totale = int(par_personne["duree_s"].sum())
    k = st.columns(4)
    k[0].metric("Personnes différentes", len(par_personne))
    k[1].metric("Sessions", sessions)
    k[2].metric("Temps passé", _duree(duree_totale),
                help="Somme des durées de session (de l'ouverture au dernier "
                     "signe de vie).")
    k[3].metric("Durée moyenne d'une session", _duree(duree_totale / max(sessions, 1)))

    if len(par_jour) > 1:
        import altair as alt
        st.caption("Personnes différentes et sessions, par jour")
        # Un jour = une étiquette (et non un axe du temps à l'heure près) ;
        # l'ordre est celui des dates.
        jours = pd.DataFrame({
            "Jour": par_jour["jour"].map(lambda d: f"{d:%d/%m}"),
            "Personnes": par_jour["personnes"].astype(int),
            "Sessions": par_jour["sessions"].astype(int),
        }).melt("Jour", var_name="Mesure", value_name="Nombre")
        st.altair_chart(
            alt.Chart(jours).mark_bar().encode(
                x=alt.X("Jour:N", sort=None, title=None,
                        axis=alt.Axis(labelAngle=0)),
                xOffset=alt.XOffset("Mesure:N", sort=None),
                y=alt.Y("Nombre:Q", title=None, axis=alt.Axis(tickMinStep=1)),
                color=alt.Color("Mesure:N", title=None, sort=None,
                                scale=alt.Scale(range=["#0F62A6", "#43B02A"]),
                                legend=alt.Legend(orient="top")),
                tooltip=["Jour", "Mesure", "Nombre"],
            ).properties(height=260), use_container_width=True)

    gauche, droite = st.columns([3, 2], gap="medium")
    with gauche:
        st.markdown("**Par personne**")
        st.dataframe(pd.DataFrame({
            "Personne": par_personne["utilisateur"],
            "Sessions": par_personne["sessions"],
            "Jours": par_personne["jours"],
            "Temps passé": par_personne["duree_s"].map(_duree),
            "Actions": par_personne["actions"],
            "Première connexion": par_personne["premiere"],
            "Dernière activité": par_personne["derniere"],
        }), hide_index=True, width="stretch", column_config={
            "Jours": st.column_config.NumberColumn(
                "Jours", help="Nombre de jours différents avec au moins une session."),
            "Première connexion": st.column_config.DatetimeColumn(
                "Première connexion", format="DD/MM/YYYY HH:mm"),
            "Dernière activité": st.column_config.DatetimeColumn(
                "Dernière activité", format="DD/MM/YYYY HH:mm"),
        })
    with droite:
        st.markdown("**Par vue**")
        st.dataframe(pd.DataFrame({
            "Vue": par_vue["vue"].map(_nom_vue),
            "Actions": par_vue["actions"],
            "Personnes": par_vue["personnes"],
        }), hide_index=True, width="stretch", column_config={
            "Actions": st.column_config.NumberColumn(
                "Actions", help="Clics, saisies et changements de vue."),
        })

    # --- Historique des sessions ----------------------------------------------
    with st.expander(f"🕘 Historique des sessions ({len(historique)})"):
        tableau = pd.DataFrame({
            "Personne": historique["utilisateur"],
            "Rôles": historique["roles"],
            "Début": historique["debut"],
            "Fin": historique["fin"],
            "Durée": historique["duree_s"].map(_duree),
            "Actions": historique["nb_actions"],
            "Vues": historique["vues"].map(
                lambda v: ", ".join(f"{_nom_vue(nom)} ({n})"
                                    for nom, n in sorted(
                                        (v or {}).items(), key=lambda x: -int(x[1])))
                if isinstance(v, dict) else ""),
        })
        st.dataframe(tableau, hide_index=True, width="stretch", column_config={
            "Début": st.column_config.DatetimeColumn("Début", format="DD/MM/YYYY HH:mm"),
            "Fin": st.column_config.DatetimeColumn(
                "Fin", format="DD/MM/YYYY HH:mm",
                help="Dernier signe de vie de la session."),
        })
        if len(historique) >= 1000:
            st.caption("Affichage limité aux 1 000 sessions les plus récentes : "
                       "réduisez la période pour voir le reste.")
        st.download_button(
            "⬇️ Exporter (CSV)", key="cnx_export",
            data=tableau.to_csv(index=False, sep=";").encode("utf-8-sig"),
            file_name="connexions.csv", mime="text/csv")


ONGLETS_GESTION = ["🏭 Fournisseurs", "🤝 Clients", "🧾 Commandes",
                   "👤 Gestionnaires", "💼 Portefeuilles", "📍 Adresses",
                   "🏢 Sites logistiques", "🔐 Rôles", "👥 Connexions",
                   "🤖 Qualité IA", "⚙️ Paramètres"]


def vue_gestion() -> None:
    # Un seul onglet est calculé à la fois : passer de l'un à l'autre ne
    # recharge pas les dix autres référentiels.
    memoriser_filtres("gestion", ["gestion_onglet"])
    onglet = st.segmented_control(
        "Onglet", ONGLETS_GESTION, key="gestion_onglet",
        default=ONGLETS_GESTION[0], label_visibility="collapsed")
    if not onglet:
        # Recliquer sur l'onglet actif le désélectionne : on y reste.
        _demander_maj("gestion_onglet",
                      st.session_state.get("_gestion_onglet") or ONGLETS_GESTION[0])
    st.session_state["_gestion_onglet"] = onglet
    nom = onglet.split(" ", 1)[1]
    st.markdown(f"#### {onglet}")

    if nom == "Fournisseurs":
        st.caption("Fournisseurs connus de la solution. Ceux de l'ERP sont mis "
                   "à jour par la synchronisation quotidienne.")
        vue_referentiel(
            "tiers", nom, valeurs_fixes={"type_tiers": repository.TIERS_FOURNISSEUR},
            config_colonnes={
                "name": st.column_config.TextColumn("Fournisseur", required=True)})
    elif nom == "Clients":
        st.caption("Clients connus de la solution. Ceux de l'ERP sont mis à "
                   "jour par la synchronisation quotidienne.")
        vue_referentiel(
            "tiers", nom, valeurs_fixes={"type_tiers": repository.TIERS_CLIENT},
            config_colonnes={
                "name": st.column_config.TextColumn("Client", required=True)})
    elif nom == "Commandes":
        vue_commandes()
    elif nom == "Gestionnaires":
        st.caption("Les approvisionneurs et les gestionnaires ADV. Chacun est "
                   "rattaché à ses tiers dans l'onglet Portefeuilles. "
                   "**L'e-mail est celui avec lequel la personne se connecte** : "
                   "c'est lui qui relie sa session à son portefeuille (bascule "
                   "« Mon portefeuille »).")
        vue_referentiel(
            "gestionnaires", nom,
            config_colonnes={
                "code_gestionnaire": st.column_config.TextColumn(
                    "Code gestionnaire", required=True),
                "nom_affichage": st.column_config.TextColumn(
                    "Nom affiché", help="Ex. « Younes El Hachi »"),
                "email": st.column_config.TextColumn(
                    "E-mail", help="Adresse de connexion de la personne, ex. "
                                   "prenom.nom@emotors.com. Sans elle, pas de "
                                   "« Mon portefeuille » pour cette personne."),
            })
    elif nom == "Portefeuilles":
        st.caption("Qui suit quel tiers — fournisseurs pour les "
                   "approvisionneurs, clients pour l'ADV. Sert à la bascule "
                   "« Mon portefeuille » et au filtre « Gestionnaire » des vues "
                   "Bordereaux de livraison, Avis d'expédition et Rapprochement.")
        vue_portefeuilles()
    elif nom == "Adresses":
        st.caption("Adresses de sites, rattachées aux tiers dans l'onglet "
                   "Sites logistiques.")
        vue_referentiel(
            "adresses", nom,
            config_colonnes={
                "adresse": st.column_config.TextColumn("Adresse", required=True)})
    elif nom == "Sites logistiques":
        st.caption("Adresses de chaque tiers : aident la lecture automatique à "
                   "reconnaître le bon fournisseur ou client.")
        vue_sites_logistiques()
    elif nom == "Rôles":
        vue_roles()
    elif nom == "Connexions":
        vue_connexions()
    elif nom == "Qualité IA":
        vue_qualite_ia()
    else:
        vue_parametres()


# ---------------------------------------------------------------------
# Onglet « Paramètres » — réglages partagés par l'application et les jobs
# ---------------------------------------------------------------------
def _champ_parametre(parametre) -> object:
    """Le widget d'un réglage, pré-rempli avec sa valeur en vigueur."""
    cle_widget = f"param_{parametre.cle}"
    actuelle = parametres.valeur(parametre.cle)
    defaut = parametres.valeur_par_defaut(parametre.cle)
    personnalise = parametres.est_personnalise(parametre.cle)
    aide = parametre.aide or None
    if parametre.type == parametres.BOOLEEN:
        valeur = st.toggle(parametre.libelle, value=actuelle == "true",
                           key=cle_widget, help=aide, disabled=LECTURE_SEULE)
        defaut_lisible = "oui" if defaut == "true" else "non"
    elif parametre.type == parametres.DATE:
        try:
            initiale = datetime.date.fromisoformat(actuelle) if actuelle else None
        except ValueError:
            initiale = None
        valeur = st.date_input(parametre.libelle, value=initiale, key=cle_widget,
                               help=aide, format="DD/MM/YYYY",
                               disabled=LECTURE_SEULE)
        defaut_lisible = "aucune (tous les avis)"
    elif parametre.type == parametres.ENTIER:
        valeur = st.number_input(
            parametre.libelle, value=int(actuelle or parametre.defaut or 0),
            min_value=parametre.minimum, max_value=parametre.maximum, step=1,
            key=cle_widget, help=aide, disabled=LECTURE_SEULE)
        defaut_lisible = defaut
    else:
        valeur = st.text_input(parametre.libelle, value=actuelle, key=cle_widget,
                               help=aide, disabled=LECTURE_SEULE)
        defaut_lisible = defaut or "vide"
    st.caption(f"✏️ Réglé dans l'application — valeur par défaut : {defaut_lisible}"
               if personnalise else "Valeur par défaut")
    return valeur


def vue_parametres() -> None:
    st.caption(
        "Ces réglages s'appliquent **à l'application et aux jobs planifiés**. "
        "Une valeur réglée ici prime sur le paramètre du job ; revenir à la "
        "valeur par défaut la retire.")
    if not repository.parametres_disponibles():
        st.warning("La table des réglages n'existe pas encore : exécutez la "
                   "migration `V003__parametres.sql` dans l'éditeur SQL "
                   "Lakebase. En attendant, les valeurs affichées sont celles "
                   "par défaut et ne peuvent pas être enregistrées.")
    saisies: dict[str, object] = {}
    groupes = []
    for parametre in parametres.DEFINITIONS:
        if parametre.groupe not in groupes:
            groupes.append(parametre.groupe)
    for groupe in groupes:
        definitions = [p for p in parametres.DEFINITIONS if p.groupe == groupe]
        technique = all(p.technique for p in definitions)
        conteneur = (st.expander(f"🔌 {groupe} (technique)", expanded=False)
                     if technique else st.container(border=True))
        with conteneur:
            if not technique:
                st.markdown(f"##### {groupe}")
            else:
                st.caption("Renseigné automatiquement par le job d'ingestion à "
                           "sa première exécution. À ne modifier que si la "
                           "boîte de scan change.")
            colonnes = st.columns(2)
            for rang, parametre in enumerate(definitions):
                with colonnes[rang % 2]:
                    saisies[parametre.cle] = _champ_parametre(parametre)

    if LECTURE_SEULE:
        return
    if st.button("💾 Enregistrer les paramètres", type="primary"):
        rbac.exiger_vue(vue, CTX_RBAC, rbac.MODIFICATION)
        modifications = {}
        for cle, saisie in saisies.items():
            parametre = parametres.PAR_CLE[cle]
            try:
                nouvelle = parametres.normaliser(parametre, saisie)
                defaut = parametres.normaliser(
                    parametre, parametres.valeur_par_defaut(cle))
            except ValueError as exc:
                st.error(str(exc))
                return
            # Revenir à la valeur par défaut = retirer le réglage.
            modifications[cle] = "" if nouvelle == defaut else nouvelle
        try:
            modifiees = parametres.enregistrer(modifications, utilisateur)
        except ValueError as exc:
            st.error(str(exc))
            return
        except Exception as exc:
            st.error(f"Enregistrement impossible : {exc} "
                     "(migration V003 exécutée ?)")
            return
        if modifiees:
            libelles = ", ".join(parametres.PAR_CLE[c].libelle for c in modifiees)
            ui.set_flash("success", f"Paramètres enregistrés : {libelles}.")
        else:
            ui.set_flash("info", "Aucun paramètre n'a changé.")
        st.rerun()


# =====================================================================
# ROUTAGE
# =====================================================================
def render_vue_courante() -> None:
    libelle = LIBELLES_VUES.get(vue, vue)
    if PLEIN_ECRAN:
        if not st.session_state.get("scan_ouvert"):
            st.markdown(f"### 🧾 {libelle}")
            st.caption(AIDE_VUES.get(vue, ""))
    else:
        st.markdown(f"### {libelle}")
        if AIDE_VUES.get(vue):
            st.caption(AIDE_VUES[vue])

    if vue == VUE_SUIVI:
        vue_scans_recus()
    elif vue == VUE_VALIDATION:
        vue_validation_scans()
    elif vue == VUE_BL:
        vue_bl()
    elif vue == VUE_AVIS:
        vue_desadv()
    elif vue == VUE_RAPPROCHEMENT:
        vue_ecarts()
    elif vue == VUE_GESTION:
        vue_gestion()


if not AVEC_CONNEXIONS and EST_ADMIN and not APERCU and vue == VUE_GESTION:
    st.caption("ℹ️ Suivi des connexions inactif : exécutez "
               "`sql/migrations/V006__connexions.sql` (onglet Connexions).")

if not AVEC_COMMANDES and rbac.ROLE_ADMIN in CTX_RBAC["roles"]:
    st.warning("🧾 Le champ « Commande » et la table des commandes sont "
               "inactifs : exécutez `sql/migrations/V005__commandes.sql` dans "
               "l'éditeur SQL Lakebase. Le reste de l'application fonctionne "
               "normalement.")

try:
    render_vue_courante()
except PermissionError as exc:
    logger.warning("Action refusée : %s", exc)
    st.error("Vous n'avez pas les droits nécessaires pour cette action.")
except Exception as exc:
    logger.exception("Échec de rendu de la vue %s", vue)
    st.error(
        "Le service de données est momentanément indisponible. "
        "Aucune modification n'a été appliquée ; réessayez dans quelques instants."
    )
    if not SETTINGS.is_production:
        st.code(f"{type(exc).__name__}: {exc}")
