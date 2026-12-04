"""AppTest de la variante scan : navigation, validation, supervision."""
import datetime
import os
import sys
from pathlib import Path

import pandas as pd

# Racine du projet, déduite de l'emplacement du test : les tests
# doivent tourner depuis n'importe quel clone, pas seulement le mien.
ROOT = Path(__file__).resolve().parent.parent
AJD = datetime.date(2026, 7, 28)
MAINTENANT = datetime.datetime(2026, 7, 28, 10, 0)

os.environ.update({
    "BL_ENVIRONMENT": "local", "BL_RBAC_MODE": "disabled",
    "BL_PG_SCHEMA": "bl_scan", "BL_LOCAL_USER": "appro@emotors.com",
    "BL_LLM_ENDPOINT": "",
})

from streamlit.testing.v1 import AppTest  # noqa: E402

sys.path.insert(0, str(ROOT / "src/app_administration"))


def _pdf(nb_pages=3):
    import pymupdf
    doc = pymupdf.open()
    for i in range(nb_pages):
        doc.new_page(width=595, height=842).insert_text(
            (60, 90), f"BL-2026-{i:04d}", fontsize=14)
    return doc.tobytes()


SCAN = {
    "id": 7, "message_id": "<m1@copieur>", "source": "MAIL",
    "expediteur": "copieur@emotors.com", "destinataire": "scans-bl-reception@x",
    "objet": "BL-RECEPTION", "nom_fichier": "SKM_C450i.pdf",
    "taille_octets": 12345, "nb_pages": 3, "sens": "ACHAT",
    "recu_le": MAINTENANT, "ingere_le": MAINTENANT, "statut": "A_VALIDER",
    "confiance": "nom", "motif_validation": "Tiers rapproché sur la raison "
                                            "sociale seule : à confirmer.",
    "id_bl": None, "verrouille_par": None, "verrouille_le": None,
    "analyse_le": MAINTENANT, "traite_le": None, "traite_par": None,
    "tentatives": 1, "erreur": None,
    "extraction": {"numero_bl": "BL-2026-0001", "tiers": "FRN1",
                   "code_tiers": "", "date": "2026-07-28",
                   "adresse": ""},
}


def _cache(fonction):
    """Doublure d'une lecture mise en cache : l'application appelle `.clear()`
    dessus après une écriture."""
    fonction.clear = lambda: None
    return fonction


def _stub(repository):
    r = repository
    # Réglages : la table n'est pas interrogée dans ces tests.
    r.lire_parametres = _cache(lambda: {})
    r.parametres_disponibles = lambda: True
    r.compteurs_file = _cache(lambda: {("ACHAT", "A_VALIDER"): 1,
                                       ("ACHAT", "RECU"): 2})
    r.sauver_ecran = lambda *a, **k: None
    r.bl_issus_du_lot = lambda i: pd.DataFrame(columns=[
        "id_bl", "numero_bl", "nom_fournisseur", "origine", "modifie_par",
        "modifie_le", "est_supprime"])
    r.bl_existant = lambda numero, type_operation: None
    r.segments_du_lot = lambda i: pd.DataFrame()
    r.maintenant_local = lambda: MAINTENANT
    r.lister_gestionnaires = lambda: ["appro 1"]
    r.lister_tiers = lambda t: ["S-001 : FRN1"]
    r.lister_tous_tiers = lambda: ["S-001 : FRN1"]
    r.lister_adresses = lambda: ["1 rue des Docks"]
    r.adresses_par_tiers = lambda: {}
    r.numero_bl_disponible = lambda n, t=None: True
    r.fournisseur_pour_bl = lambda n, s: None
    r.bls_desadv_pour_tiers = lambda nom, sens: []
    r.lister_ecrans = lambda u, v: pd.DataFrame(columns=["nom", "est_defaut", "etat"])
    r.lire_referentiel = lambda nom, filtres=None: pd.DataFrame({"name": ["S-001 : FRN1"]})
    r.lire_desadv = (lambda *a, **k: pd.DataFrame(columns=[
        "numero_bl", "nom_fournisseur", "issuedatetime", "integrationdate"]))
    r.fraicheur_desadv = lambda sens: {"integration": None, "creation": None}
    r.lire_ecarts = lambda *a, **k: (pd.DataFrame(), pd.DataFrame())
    r.rechercher_bl = lambda **k: (pd.DataFrame(columns=[
        "id_bl", "numero_bl", "date_reception", "nom_fournisseur", "sens",
        "type_operation", "origine", "saisie_par", "saisie_le", "modifie_par",
        "modifie_le", "est_supprime", "desadv_rapproche", "version"]), 0)
    r.photos_pour_bls = lambda ids: {}
    r.stats_bl = lambda **k: {"total": 0, "pages": 0}
    r.lister_scans = lambda **k: pd.DataFrame([SCAN])
    r.telecharger_scan = lambda i: {**SCAN, "contenu": _pdf(3)}
    r.stats_scans = lambda depuis: {"TRAITE_AUTO": 12, "A_VALIDER": 1,
                                    "VALIDE": 4, "ERREUR": 0}
    r.stats_lots = lambda depuis: {"scans": 17, "lots": 0, "issus": 0}
    r.dernier_scan_recu = lambda: MAINTENANT
    r.verrouiller_scan = lambda i, u, m=60: True
    r.liberer_scan = lambda i: None
    r.rouvrir_decoupage = lambda i, u, supprimer_bl=False: ""


def _app(vue, **etat):
    from bl_core import repository
    _stub(repository)
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = vue
    for cle, valeur in etat.items():
        at.session_state[cle] = valeur
    at.run()
    assert not at.exception, at.exception
    return at


def test_demarrage_et_navigation():
    """Le menu suit le travail : gérer les scans, chercher un BL, administrer.
    Achat et vente partagent les mêmes vues."""
    at = _app("Scans à valider")
    labels = [b.label or "" for b in at.button if (b.key or "").startswith("nav_")]
    noms = [l.split("  ", 1)[1].split("  ·")[0] for l in labels]
    assert noms == ["Suivi des scans", "Scans à valider", "Bordereaux de livraison",
                    "Avis d'expédition", "Rapprochement BL / avis",
                    "Gestion et paramètres"], noms
    # La pastille annonce ce qui attend une décision.
    assert labels[1].rstrip().endswith("1"), labels
    sections = " ".join(m.value for m in at.sidebar.markdown)
    for section in ("Gestion des scans", "Recherche de BL", "Administration"):
        assert section.upper() in sections.upper(), (section, sections)
    for retire in ("Achat", "Vente", "réception", "expédition", "Tableau de bord"):
        assert not any(retire in n for n in noms if n != "Avis d'expédition"), retire
    print("OK : menu en trois parties")


VUES = ("Suivi des scans", "Scans à valider", "Bordereaux de livraison",
        "Avis d'expédition", "Rapprochement BL / avis", "Gestion")


def test_toutes_les_vues_s_affichent():
    """Aucune vue ne doit lever d'exception à l'ouverture."""
    for vue in VUES:
        at = _app(vue)
        assert not at.error, (vue, [e.value for e in at.error])


def _bl(numero, sens):
    return {"id_bl": f"id-{numero}", "numero_bl": numero, "date_reception": AJD,
            "nom_fournisseur": "S-001 : FRN1" if sens == "ACHAT" else "C-009 : CLI9",
            "sens": sens, "origine": "SCAN_AUTO", "saisie_par": "pipeline:scan",
            "type_operation": "RECEPTION" if sens == "ACHAT" else "EXPEDITION",
            "saisie_le": MAINTENANT, "modifie_par": None, "modifie_le": None,
            "est_supprime": False, "desadv_rapproche": True, "version": 1}


def test_les_bl_achat_et_vente_partagent_une_vue():
    """Le sens est une colonne et un filtre ; on parle de « Tiers »."""
    from bl_core import repository
    _stub(repository)
    demandes = []
    repository.rechercher_bl = lambda **k: (demandes.append(k["types"]) or pd.DataFrame(
        [_bl("BL-A", "ACHAT"), _bl("BL-V", "VENTE")]), 2)
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Bordereaux de livraison"
    at.run()
    assert not at.exception, at.exception
    grille = at.dataframe[0].value
    assert list(grille["Sens"]) == ["Achat", "Vente"]
    assert "Tiers" in grille.columns
    for retire in ("Fournisseur", "Client", "Plage", "Quai", "Commentaire"):
        assert retire not in grille.columns, retire
    # Sans filtre, les deux sens sont demandés à la base.
    assert set(demandes[-1]) == set(repository.TYPES_ACHAT) | set(repository.TYPES_VENTE)
    libelles = [w.label for w in at.text_input]
    assert "Tiers contient" in libelles, libelles
    assert any(str(o.content) == "Vente" for g in at.button_group for o in g.options)


def _avec_roles(roles, vue, operateurs=""):
    """Ouvre une vue avec le RBAC strict et les rôles donnés."""
    from bl_core import repository
    from bl_core.config import get_settings
    os.environ["BL_RBAC_MODE"] = "strict"
    os.environ["BL_PIPELINE_OPERATEURS"] = operateurs
    get_settings.cache_clear()
    repository.roles_utilisateur = lambda u: roles
    try:
        at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                               default_timeout=30)
        at.session_state["nav_vue"] = vue
        at.run()
        assert not at.exception, at.exception
        return at
    finally:
        os.environ["BL_RBAC_MODE"] = "disabled"
        os.environ["BL_PIPELINE_OPERATEURS"] = ""
        get_settings.cache_clear()


def test_les_droits_restent_attaches_au_sens():
    """Vues communes, droits distincts : un approvisionneur ne voit et ne
    traite que l'achat, l'ADV que la vente, la finance lit les deux."""
    from bl_core import rbac, repository
    _stub(repository)
    vente = {**SCAN, "id": 8, "sens": "VENTE", "nom_fichier": "expedition.pdf"}
    repository.lister_scans = lambda **k: pd.DataFrame([SCAN, vente])
    demandes = []
    repository.rechercher_bl = lambda **k: (demandes.append(k["types"]) or pd.DataFrame(
        columns=list(_bl("x", "ACHAT"))), 0)

    appro = _avec_roles(["APPROS"], "Scans à valider")
    assert list(appro.dataframe[0].value["nom_fichier"]) == ["SKM_C450i.pdf"]
    adv = _avec_roles(["ADV"], "Scans à valider")
    assert list(adv.dataframe[0].value["nom_fichier"]) == ["expedition.pdf"]
    admin = _avec_roles(["ADMIN_METIER"], "Scans à valider")
    assert list(admin.dataframe[0].value["sens_lisible"]) == ["Achat", "Vente"]

    _avec_roles(["APPROS"], "Bordereaux de livraison")
    assert set(demandes[-1]) == set(repository.TYPES_ACHAT)
    _avec_roles(["FINANCE"], "Bordereaux de livraison")
    assert set(demandes[-1]) == set(repository.TYPES_ACHAT) | set(repository.TYPES_VENTE)

    ctx = {"actif": True, "roles": ["APPROS"]}
    assert rbac.sens_autorises(rbac.VUE_BL, ctx, rbac.MODIFICATION) == ["ACHAT"]
    assert rbac.niveau_sens(rbac.VUE_VALIDATION, "VENTE", ctx) == rbac.AUCUN
    finance = {"actif": True, "roles": ["FINANCE"]}
    assert rbac.sens_autorises(rbac.VUE_BL, finance) == ["ACHAT", "VENTE"]
    assert rbac.sens_autorises(rbac.VUE_BL, finance, rbac.MODIFICATION) == []
    assert rbac.niveau_vue(rbac.VUE_VALIDATION, finance) == rbac.AUCUN
    try:
        rbac.exiger_vue(rbac.VUE_BL, ctx, rbac.MODIFICATION, sens="VENTE")
    except PermissionError:
        pass
    else:
        raise AssertionError("un approvisionneur a pu modifier la vente")


def test_gestion_regroupe_les_referentiels_en_onglets():
    at = _app("Gestion")
    libelles = [str(o.content) for o in at.button_group[0].options]
    for attendu in ("Fournisseurs", "Clients", "Gestionnaires", "Portefeuilles",
                    "Adresses", "Sites logistiques", "Rôles", "Qualité IA",
                    "Paramètres"):
        assert any(attendu in l for l in libelles), (attendu, libelles)
    # Les BL ne portent plus de quai : ni quais, ni protocole logistique.
    for retire in ("Quais", "PLA"):
        assert not any(retire in l for l in libelles), (retire, libelles)
    at = _app("Gestion", gestion_onglet="⚙️ Paramètres")
    etiquettes = ([w.label for w in at.date_input] + [w.label for w in at.toggle]
                  + [w.label for w in at.number_input])
    assert "Début du rapprochement — achat" in etiquettes, etiquettes
    assert "Début du rapprochement — vente" in etiquettes, etiquettes
    assert any("Enregistrer les paramètres" in (b.label or "") for b in at.button)


def test_enregistrer_un_parametre():
    """Une date de début de rapprochement est validée puis enregistrée ; une
    valeur revenue à son défaut retire le réglage."""
    from bl_core import parametres, repository
    _stub(repository)
    ecrits, retires = {}, []
    repository.lire_parametres = _cache(lambda: dict(ecrits))
    repository.ecrire_parametre = lambda c, v, u: ecrits.__setitem__(c, v)
    repository.supprimer_parametre = lambda c: (retires.append(c), ecrits.pop(c, None))
    try:
        modifiees = parametres.enregistrer(
            {"rapprochement.debut_achat": datetime.date(2026, 9, 1),
             "pipeline.multi_bl_auto": False, "pipeline.dpi": "150"}, "admin@x")
        assert set(modifiees) == {"rapprochement.debut_achat",
                                  "pipeline.multi_bl_auto", "pipeline.dpi"}
        assert ecrits["rapprochement.debut_achat"] == "2026-09-01"
        assert ecrits["pipeline.multi_bl_auto"] == "false"
        from bl_core.config import get_settings
        assert get_settings().rapprochement_debut_achat == datetime.date(2026, 9, 1)
        assert get_settings().scan_multi_bl_auto is False
        # Valeur vide = retour au défaut : la clé est retirée.
        parametres.enregistrer({"rapprochement.debut_achat": "",
                                "pipeline.multi_bl_auto": ""}, "admin@x")
        assert "rapprochement.debut_achat" in retires
        assert get_settings().rapprochement_debut_achat is None
        assert get_settings().scan_multi_bl_auto is True
        # Contrôle croisé : un scan ne peut pas être plus court qu'un bordereau.
        try:
            parametres.enregistrer({"pipeline.max_pages_lot": "10"}, "admin@x")
        except ValueError as exc:
            assert "inférieur" in str(exc)
        else:
            raise AssertionError("incohérence acceptée")
    finally:
        ecrits.clear()
        parametres.appliquer()


def test_qui_peut_lancer_le_pipeline():
    """Relève, analyse et actualisation des avis : approvisionneurs, ADV,
    administrateurs métier, et opérateurs désignés. Pas la finance."""
    from bl_core import repository
    _stub(repository)

    def boutons(roles, operateurs="", vue="Suivi des scans"):
        return [b.label or "" for b in _avec_roles(roles, vue, operateurs).button]

    for roles in (["APPROS"], ["ADV"], ["ADMIN_METIER"]):
        obtenus = boutons(roles)
        for attendu in ("Relever la boîte", "Analyser les scans",
                        "Actualiser les avis d'expédition"):
            assert any(attendu in l for l in obtenus), (roles, attendu, obtenus)
        # Le même bouton d'actualisation est proposé dans la vue des avis.
        assert any("Actualiser depuis l'ERP" in l
                   for l in boutons(roles, vue="Avis d'expédition")), roles
    assert not any("Relever la boîte" in l or "Analyser les scans" in l
                   for l in boutons(["FINANCE"]))
    # Un opérateur désigné le peut, quel que soit son rôle.
    assert any("Analyser les scans" in l
               for l in boutons(["FINANCE"], "appro@emotors.com"))


def test_regle_de_lancement_du_pipeline_et_du_portefeuille():
    from bl_core import rbac
    ctx = lambda *roles: {"actif": True, "roles": list(roles)}   # noqa: E731
    assert rbac.peut_lancer_pipeline(ctx("APPROS"))
    assert rbac.peut_lancer_pipeline(ctx("ADV"))
    assert rbac.peut_lancer_pipeline(ctx("ADMIN_METIER"))
    assert not rbac.peut_lancer_pipeline(ctx("FINANCE", "LOG"))
    assert not rbac.peut_lancer_pipeline(ctx())
    assert rbac.suit_un_portefeuille(ctx("APPROS")) and rbac.suit_un_portefeuille(ctx("ADV"))
    assert not rbac.suit_un_portefeuille(ctx("ADMIN_METIER", "FINANCE"))


def _app_portefeuille(roles, codes, vue="Bordereaux de livraison", **etat):
    """Ouvre une vue en RBAC strict ; renvoie (application, appels de recherche)."""
    from bl_core import repository
    from bl_core.config import get_settings
    _stub(repository)
    appels = []
    vide = repository.rechercher_bl()[0]
    repository.rechercher_bl = lambda **k: (appels.append(("bl", k.get("gestionnaire")))
                                            or (vide, 0))
    repository.lire_desadv = lambda *a, **k: (
        appels.append(("avis", a[3] if len(a) > 3 else k.get("gestionnaire")))
        or pd.DataFrame(columns=["numero_bl", "nom_fournisseur", "commande",
                                 "issuedatetime", "integrationdate"]))
    repository.lire_ecarts = lambda *a, **k: (
        appels.append(("ecarts", a[2] if len(a) > 2 else k.get("gestionnaire")))
        or (pd.DataFrame(), pd.DataFrame()))
    repository.codes_gestionnaire = lambda email: list(codes) if email else []
    repository.roles_utilisateur = lambda u: roles
    os.environ["BL_RBAC_MODE"] = "strict"
    get_settings.cache_clear()
    try:
        at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                               default_timeout=30)
        at.session_state["nav_vue"] = vue
        for cle, valeur in etat.items():
            at.session_state[cle] = valeur
        at.run()
        assert not at.exception, at.exception
        return at, appels
    finally:
        os.environ["BL_RBAC_MODE"] = "disabled"
        get_settings.cache_clear()


def _bascule(at):
    return [x for x in at.toggle if x.key == "mon_portefeuille"]


def test_mon_portefeuille_est_active_par_defaut_et_filtre_les_vues():
    for vue, nature in (("Bordereaux de livraison", "bl"),
                        ("Avis d'expédition", "avis"),
                        ("Rapprochement BL / avis", "ecarts")):
        at, appels = _app_portefeuille(["APPROS"], ["CMA", "CMB"], vue)
        bascule, = _bascule(at)
        assert bascule.value is True and not bascule.disabled, vue
        # Le filtre porte sur TOUS les codes de la personne.
        assert appels and all(a == (nature, ["CMA", "CMB"]) for a in appels), (vue, appels)
        # Le filtre « Gestionnaire » libre n'est plus proposé ; une pastille
        # rappelle le filtre en vigueur.
        assert not [x for x in at.button_group if (x.key or "").startswith("f_gest")]
        assert any("Mon portefeuille" in (b.label or "") and "✕" in b.label
                   for b in at.button), vue


def test_mon_portefeuille_desactive_montre_tout():
    at, appels = _app_portefeuille(["ADV"], ["HBE"], portefeuille_actif=False)
    bascule, = _bascule(at)
    assert bascule.value is False and not bascule.disabled
    assert appels and all(a == ("bl", "") for a in appels)
    assert [x for x in at.button_group if x.key == "f_gest_bl"]      # filtre libre de retour
    assert not any("Mon portefeuille" in (b.label or "") and "✕" in b.label
                   for b in at.button)


def test_mon_portefeuille_sans_gestionnaire_rattache():
    """L'adresse de la personne n'est portée par aucun gestionnaire : la
    bascule est grisée, et rien n'est filtré."""
    at, appels = _app_portefeuille(["APPROS"], [])
    bascule, = _bascule(at)
    assert bascule.disabled and bascule.value is False
    assert "Gestion ▸ Gestionnaires" in (bascule.help or "")
    assert appels and all(a == ("bl", "") for a in appels)


def test_mon_portefeuille_n_est_pas_propose_aux_autres_roles():
    for roles in (["FINANCE"], ["ADMIN_METIER"]):
        at, appels = _app_portefeuille(roles, ["CMA"])
        assert not _bascule(at), roles
        assert appels and all(a == ("bl", "") for a in appels)
    # Un administrateur qui est aussi approvisionneur l'a.
    at, appels = _app_portefeuille(["ADMIN_METIER", "APPROS"], ["CMA"])
    assert _bascule(at)[0].value is True
    assert all(a == ("bl", ["CMA"]) for a in appels)


def test_file_des_scans_a_valider():
    at = _app("Scans à valider")
    # Ce qui n'est pas encore analysé est annoncé, pour ne pas le chercher.
    assert "2 scan(s) en attente d'analyse" in " ".join(i.value for i in at.info)
    # Sans sélection, l'écran guide l'utilisateur plutôt que d'afficher des
    # actions inertes (même convention que les vues BL).
    captions = " ".join(c.value or "" for c in at.caption)
    assert "Sélectionnez une ligne" in captions, captions
    assert not any("Prendre en charge" in (b.label or "") for b in at.button)
    print("OK : file d'attente des scans")


def test_ecran_de_validation_prerempli():
    """Les champs viennent de la colonne `extraction` : aucun appel modèle."""
    at = _app("Scans à valider", scan_ouvert=7)
    valeurs = [w.value for w in at.text_input]
    assert "BL-2026-0001" in valeurs, valeurs
    labels = [b.label for b in at.button]
    for attendu in ("Créer le BL", "Écarter", "Rendre à la file",
                    "Relancer la lecture"):
        assert any(attendu in (l or "") for l in labels), (attendu, labels)
    # Le motif de la validation est expliqué au gestionnaire.
    textes = " ".join(w.value for w in at.warning)
    assert "raison sociale" in textes
    print("OK : écran de validation pré-rempli")


def test_supervision_du_pipeline():
    at = _app("Suivi des scans")
    labels = {m.label: m.value for m in at.metric}
    assert labels.get("Scans reçus") == "17", labels
    assert labels.get("BL créés automatiquement") == "12", labels
    captions = " ".join(c.value or "" for c in at.caption)
    assert "Taux d'automatisation" in captions
    # Le journal est sélectionnable : une ligne choisie ouvre ses pages.
    assert "Sélectionnez une ligne pour voir les pages du scan" in captions
    # Les statuts sont lisibles, pas des codes.
    assert "🟠 À valider" in list(at.dataframe[0].value["etat"])
    print("OK : supervision du pipeline")


def test_alerte_pipeline_muet():
    """Un pipeline silencieux est la panne la plus dangereuse."""
    from bl_core import repository
    _stub(repository)
    repository.dernier_scan_recu = lambda: MAINTENANT - datetime.timedelta(hours=30)
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Suivi des scans"
    at.run()
    assert not at.exception, at.exception
    alertes = " ".join(w.value for w in at.warning)
    assert "Aucun scan reçu depuis" in alertes, alertes
    print("OK : alerte pipeline muet")


# ---------------------------------------------------------------------------
# Lots de plusieurs bordereaux
# ---------------------------------------------------------------------------
def _trace_lot():
    """Proposition du pipeline pour un lot de 6 pages : 2 + 2 (dont une lettre
    de voiture) + 2, avec un doute sur le dernier groupe."""
    from bl_core import segmentation as seg
    bruts = [
        {"type": "bl", "numero_bl": "8402002398", "page": "1/2", "debut": True},
        {"type": "bl", "numero_bl": "8402002398", "page": "2/2"},
        {"type": "bl", "numero_bl": "RB-774512", "page": "1/1", "debut": True},
        {"type": "lettre_voiture"},
        {"type": "bl", "numero_bl": "", "page": "", "debut": True},
        {"type": "bl", "numero_bl": "8402002415", "page": "", "debut": False},
    ]
    fiches = [seg.fiche_depuis_modele(i, b) for i, b in enumerate(bruts)]
    decoupage = seg.decouper(fiches)
    return decoupage.vers_json(fiches), " ".join(decoupage.incertitudes)


def _lot():
    trace, motif = _trace_lot()
    return {**SCAN, "id": 9, "nom_fichier": "pile_0931.pdf", "nb_pages": 6,
            "statut": "A_DECOUPER", "confiance": None, "motif_validation": motif,
            "extraction": {}, "decoupage": trace, "id_parent": None,
            "page_debut": None, "page_fin": None}


def _app_lot(creations=None, **etat):
    from bl_core import repository
    _stub(repository)
    lot = _lot()
    repository.lister_scans = lambda **k: pd.DataFrame([
        {**SCAN, "id_parent": None, "page_debut": None, "page_fin": None}, lot])
    repository.telecharger_scan = lambda i: {**lot, "contenu": _pdf(6)}
    repository.creer_segments = (
        lambda parent, charges, utilisateur, trace=None:
        (creations if creations is not None else []).append(
            (parent, charges, utilisateur, trace)) or [101, 102, 103])
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Scans à valider"
    for cle, valeur in etat.items():
        at.session_state[cle] = valeur
    at.run()
    assert not at.exception, at.exception
    return at


def _bouton(at, fragment):
    return next(b for b in at.button if fragment in (b.label or ""))


def test_un_lot_a_decouper_figure_dans_la_file():
    at = _app_lot()
    grille = at.dataframe[0].value
    assert len(grille) == 2
    assert list(grille["nature"]) == ["📄 BL à valider", "✂️ Lot à découper"]


def test_ecran_de_decoupage_part_de_la_proposition_du_pipeline():
    """Aucun appel au modèle : fiches et coupes viennent de la colonne
    `decoupage`. Le motif du doute est affiché."""
    at = _app_lot(scan_ouvert=9)
    debuts = [c for c in at.checkbox if "Nouveau BL ici" in c.label]
    assert len(debuts) == 6
    assert [c.value for c in debuts] == [True, False, True, False, True, False]
    assert debuts[0].disabled                    # la première page ouvre toujours un BL
    assert "(3 BL)" in _bouton(at, "Confirmer le découpage").label
    assert "sans numéro de BL" in " ".join(w.value for w in at.warning)
    recap = at.dataframe[0].value
    assert list(recap["Numéro lu"]) == ["8402002398", "RB-774512", "8402002415"]
    assert list(recap["Annexes"]) == [0, 1, 0]   # la lettre de voiture suit le 2e BL
    legendes = " ".join(c.value or "" for c in at.caption)
    assert "Lettre de voiture" in legendes


def test_reunir_deux_bl_declenche_une_alerte_et_exige_une_confirmation():
    at = _app_lot(scan_ouvert=9)
    coupe = [c for c in at.checkbox if "Nouveau BL ici" in c.label][2]
    coupe.uncheck().run()                        # réunit les BL 1 et 2
    assert not at.exception, at.exception
    bouton = _bouton(at, "Confirmer le découpage")
    assert "(2 BL)" in bouton.label
    assert "numéros de BL différents" in " ".join(w.value for w in at.warning)
    assert bouton.disabled                       # tant que l'alerte n'est pas assumée
    next(c for c in at.checkbox if "malgré les alertes" in c.label).check().run()
    assert not _bouton(at, "Confirmer le découpage").disabled


def test_revenir_a_la_proposition():
    at = _app_lot(scan_ouvert=9)
    [c for c in at.checkbox if "Nouveau BL ici" in c.label][2].uncheck().run()
    _bouton(at, "Revenir à la proposition").click().run()
    assert not at.exception, at.exception
    assert "(3 BL)" in _bouton(at, "Confirmer le découpage").label


def test_confirmer_cree_un_scan_par_bordereau():
    """Chaque groupe devient un PDF autonome ; la page écartée n'y entre pas."""
    import pymupdf
    creations = []
    at = _app_lot(creations, scan_ouvert=9)
    # Le gestionnaire écarte la page 5 (début de document illisible).
    [c for c in at.checkbox if "Écarter la page" in c.label][4].check().run()
    assert "(3 BL)" in _bouton(at, "Confirmer le découpage").label
    _bouton(at, "Confirmer le découpage").click().run()
    assert not at.exception, at.exception
    (parent, charges, auteur, trace), = creations
    assert parent == 9 and auteur == "appro@emotors.com"
    assert [(c["page_debut"], c["page_fin"]) for c in charges] == [(1, 2), (3, 4), (6, 6)]
    tailles = [pymupdf.open(stream=c["contenu"], filetype="pdf").page_count
               for c in charges]
    assert tailles == [2, 2, 1]
    assert charges[1]["decoupage"]["annexes"] == [1]
    assert trace["ecartees"] == [4] and trace["confirme_par"] == auteur


def test_bordereau_issu_dun_lot_peut_rouvrir_le_decoupage():
    from bl_core import repository
    _stub(repository)
    fils = {**SCAN, "id": 101, "id_parent": 9, "page_debut": 3, "page_fin": 4,
            "nom_fichier": "pile_0931 [p. 3-4].pdf",
            "decoupage": {"rang": 2, "total": 3, "annexes": [1],
                          "avertissements": []}}
    repository.lister_scans = lambda **k: pd.DataFrame([fils])
    repository.telecharger_scan = lambda i: {**fils, "contenu": _pdf(2)}
    rouverts = []
    repository.rouvrir_decoupage = (
        lambda i, u, supprimer_bl=False: rouverts.append((i, u, supprimer_bl)) or "")
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Scans à valider"
    at.session_state["scan_ouvert"] = 101
    at.run()
    assert not at.exception, at.exception
    assert "Bordereau 2 sur 3" in " ".join(c.value or "" for c in at.caption)
    _bouton(at, "Revoir le découpage du lot").click().run()
    # Aucun BL n'est sorti du lot : réouverture directe, sans suppression.
    assert rouverts == [(9, "appro@emotors.com", False)]
    assert at.session_state["scan_ouvert"] == 9         # on bascule sur le lot


def test_supervision_distingue_scans_et_bordereaux():
    """Un lot découpé n'est pas un bordereau : le taux d'automatisation se
    compte par BL, pas par PDF reçu."""
    from bl_core import repository
    _stub(repository)
    repository.stats_scans = lambda depuis: {"TRAITE_AUTO": 6, "A_VALIDER": 1,
                                             "A_DECOUPER": 1, "DECOUPE": 2}
    repository.stats_lots = lambda depuis: {"scans": 5, "lots": 3, "issus": 5}
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Suivi des scans"
    at.run()
    assert not at.exception, at.exception
    labels = {m.label: m.value for m in at.metric}
    assert labels.get("Scans reçus") == "5" and labels.get("À valider") == "2"
    captions = " ".join(c.value or "" for c in at.caption)
    assert "75 %" in captions            # 6 sur 8 bordereaux (lots découpés exclus)
    assert "3 scan(s) contenaient plusieurs bordereaux" in captions


def test_un_numero_deja_pris_propose_de_joindre_les_pages():
    """Option C : le morceau porte le numéro d'un BL existant — on propose
    d'ajouter ses pages à ce BL plutôt que de buter sur le doublon."""
    from bl_core import repository
    _stub(repository)
    repository.numero_bl_disponible = lambda n, t=None: False
    repository.bl_existant = lambda numero, type_operation: {
        "id_bl": "bl-1", "numero_bl": "BL-2026-0001",
        "nom_fournisseur": "S-001 : FRN1", "est_supprime": False, "nb_pages": 2}
    ajouts = []
    repository.ajouter_pages_au_bl = (
        lambda scan_id, id_bl, pages, u: ajouts.append((scan_id, id_bl, len(pages), u))
        or len(pages))
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Scans à valider"
    at.session_state["scan_ouvert"] = 7
    at.run()
    assert not at.exception, at.exception
    assert _bouton(at, "Créer le BL").disabled           # le numéro est pris
    _bouton(at, "Ajouter ces pages au BL").click().run()
    assert not at.exception, at.exception
    assert ajouts == [(7, "bl-1", 3, "appro@emotors.com")]
    assert "scan_ouvert" not in at.session_state


def test_rouvrir_un_lot_dont_des_bl_existent_demande_confirmation():
    """Option A : les BL à supprimer sont listés, et rien n'est supprimé sans
    la case de confirmation."""
    from bl_core import repository
    _stub(repository)
    fils = {**SCAN, "id": 101, "id_parent": 9, "page_debut": 3, "page_fin": 4,
            "decoupage": {"rang": 2, "total": 3}}
    repository.lister_scans = lambda **k: pd.DataFrame([fils])
    repository.telecharger_scan = lambda i: {**fils, "contenu": _pdf(2)}
    repository.bl_issus_du_lot = lambda i: pd.DataFrame([{
        "id_bl": "bl-1", "numero_bl": "8402002398", "nom_fournisseur": "S-001 : FRN1",
        "origine": "SCAN_AUTO", "modifie_par": None, "modifie_le": None,
        "est_supprime": False}])
    rouverts = []
    repository.rouvrir_decoupage = (
        lambda i, u, supprimer_bl=False: rouverts.append((i, supprimer_bl)) or "")
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Scans à valider"
    at.session_state["scan_ouvert"] = 101
    at.run()
    _bouton(at, "Revoir le découpage du lot").click().run()
    assert not at.exception, at.exception
    assert rouverts == []                                 # rien sans confirmation
    assert "supprimé définitivement" in " ".join(w.value for w in at.warning)
    # Le bouton reste inerte tant que la case n'est pas cochée. (La suite — la
    # suppression elle-même — est vérifiée sur une vraie base dans
    # test_scan_lots_base : AppTest ne rejoue pas une boîte de dialogue.)
    assert _bouton(at, "Supprimer et redécouper").disabled
    assert any("suppression définitive" in c.label for c in at.checkbox)


if __name__ == "__main__":
    test_demarrage_et_navigation()
    test_file_des_scans_a_valider()
    test_ecran_de_validation_prerempli()
    test_supervision_du_pipeline()
    test_alerte_pipeline_muet()
    print("\nTOUS LES TESTS APP SCAN OK")


def test_deplacer_des_pages_pour_reunir_un_bordereau():
    """Les pages d'un même bordereau sont séparées dans la pile : le
    gestionnaire les déplace, et chaque BL est créé avec ses pages, dans
    l'ordre choisi."""
    import pymupdf
    creations = []
    at = _app_lot(creations, scan_ouvert=9)

    def cle(nom, page):
        return f"dec_{nom}_9_0_{page}"

    # ◀ sur la page 5, première du 3e BL : elle rejoint la fin du 2e.
    next(b for b in at.button if b.key == cle("avant", 4)).click().run()
    assert not at.exception, at.exception
    assert "(3 BL)" in _bouton(at, "Confirmer le découpage").label
    coupes = {c.key: c.value for c in at.checkbox if "Nouveau BL ici" in c.label}
    assert coupes[cle("debut", 4)] is False and coupes[cle("debut", 5)] is True
    assert "pages ont été déplacées" not in " ".join(i.value for i in at.info)

    # « Ranger dans… » : la page 6 part à la fin du 1er BL.
    next(r for r in at.radio if r.key == cle("vers", 5)).set_value("0")
    next(b for b in at.button if b.key == cle("ranger", 5)).click().run()
    assert not at.exception, at.exception
    assert "(2 BL)" in _bouton(at, "Confirmer le découpage").label
    assert "pages ont été déplacées" in " ".join(i.value for i in at.info)
    assert list(at.dataframe[0].value["Pages"]) == ["pages 1-2, 6", "pages 3 à 5"]

    alerte = [c for c in at.checkbox if "malgré les alertes" in c.label]
    if alerte:
        alerte[0].check().run()
    _bouton(at, "Confirmer le découpage").click().run()
    assert not at.exception, at.exception
    (_parent, charges, _auteur, trace), = creations
    assert [c["decoupage"]["pages"] for c in charges] == [[1, 2, 6], [3, 4, 5]]
    assert [(c["page_debut"], c["page_fin"], c["consecutif"]) for c in charges] == [
        (1, 6, False), (3, 5, True)]
    assert [pymupdf.open(stream=c["contenu"], filetype="pdf").page_count
            for c in charges] == [3, 3]
    # De quoi rouvrir l'écran sur ce découpage si le lot est repris.
    assert trace["ordre"] == [0, 1, 5, 2, 3, 4] and trace["debuts"] == [0, 2]


def test_revenir_a_la_proposition_annule_les_deplacements():
    at = _app_lot(scan_ouvert=9)
    next(b for b in at.button if b.key == "dec_avant_9_0_4").click().run()
    _bouton(at, "Revenir à la proposition").click().run()
    assert not at.exception, at.exception
    assert list(at.dataframe[0].value["Pages"]) == [
        "pages 1 à 2", "pages 3 à 4", "pages 5 à 6"]


# ---------------------------------------------------------------------------
# Aperçu « Voir en tant que » et suivi des connexions
# ---------------------------------------------------------------------------
def _app_apercu(signaux=None, evenements=None, **etat):
    # Départ sur l'écran de validation d'un scan : l'outil de test ne sait pas
    # rejouer les filtres à boutons (non sélectionnés) des autres vues.
    etat.setdefault("nav_vue", "Scans à valider")
    etat.setdefault("scan_ouvert", 7)
    from bl_core import repository
    _stub(repository)
    repository.lister_personnes = lambda: pd.DataFrame([
        {"email": "marie.finance@emotors.com", "nom": "", "code_gestionnaire": "",
         "roles": ["FINANCE"]},
        {"email": "paul.appro@emotors.com", "nom": "Paul Appro",
         "code_gestionnaire": "PAP", "roles": ["APPROS"]},
        {"email": "sans.role@emotors.com", "nom": "Sans Rôle",
         "code_gestionnaire": "SRO", "roles": []}])
    roles = {"marie.finance@emotors.com": ["FINANCE"],
             "paul.appro@emotors.com": ["APPROS"]}
    repository.roles_utilisateur = lambda u: roles.get(u, [])
    repository.connexions_disponibles = lambda: signaux is not None
    repository.signaler_connexion = (
        lambda session, utilisateur, roles, vue="", action=True:
        signaux.append((session, utilisateur, vue, action)))
    repository.tracer_evenement = (
        lambda *a, **k: (evenements if evenements is not None else []).append(a))
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    for cle, valeur in etat.items():
        at.session_state[cle] = valeur
    at.run()
    assert not at.exception, at.exception
    return at


def _menu(at):
    return [b.label.split("  ")[1].split("  ·")[0].strip()
            for b in at.sidebar.button if (b.key or "").startswith("nav_")]


def test_un_admin_voit_l_application_comme_un_role():
    evenements = []
    at = _app_apercu(evenements=evenements)
    assert "Gestion et paramètres" in _menu(at)
    selecteur = next(s for s in at.sidebar.selectbox if s.key == "apercu_choix")
    assert "role:FINANCE" in selecteur.options or any(
        "FINANCE" in o for o in selecteur.options)
    selecteur.set_value("role:FINANCE").run()
    assert not at.exception, at.exception
    # La finance lit les BL, le rapprochement et le suivi — rien d'autre.
    assert _menu(at) == ["Suivi des scans", "Bordereaux de livraison",
                         "Rapprochement BL / avis"]
    bandeau = " ".join(m.value for m in at.markdown)
    assert "Aperçu des droits" in bandeau and "le rôle FINANCE" in bandeau
    assert "tracée à votre nom" in bandeau
    # L'aperçu est tracé, au nom de l'administrateur.
    assert evenements and evenements[0][:4] == (
        "RBAC", "APERCU", "role:FINANCE", "appro@emotors.com")


def test_changer_de_vue_ne_fait_pas_sortir_de_l_apercu():
    """Défaut réel, corrigé : le sélecteur perdait sa valeur quand le rendu
    s'interrompait avant lui (clic dans le menu), et l'aperçu avec."""
    evenements = []
    at = _app_apercu(evenements=evenements)
    next(s for s in at.sidebar.selectbox if s.key == "apercu_choix").set_value(
        "role:APPROS").run()
    next(b for b in at.sidebar.button if b.key == "nav_Bordereaux de livraison"
         ).click().run()
    assert not at.exception, at.exception
    assert at.session_state["nav_vue"] == "Bordereaux de livraison"
    assert at.session_state["apercu"]["valeur"] == "APPROS"
    assert "Aperçu des droits" in " ".join(m.value for m in at.markdown)
    assert "Gestion et paramètres" not in _menu(at)
    assert next(s for s in at.sidebar.selectbox if s.key == "apercu_choix"
                ).value == "role:APPROS"
    assert len(evenements) == 1                    # pas de nouvelle trace


def test_un_admin_voit_l_application_comme_une_personne():
    at = _app_apercu()
    selecteur = next(s for s in at.sidebar.selectbox if s.key == "apercu_choix")
    selecteur.set_value("personne:paul.appro@emotors.com").run()
    assert not at.exception, at.exception
    # Un approvisionneur : tout sauf la gestion.
    assert _menu(at) == ["Suivi des scans", "Scans à valider",
                         "Bordereaux de livraison", "Avis d'expédition",
                         "Rapprochement BL / avis"]
    assert "Paul Appro" in " ".join(m.value for m in at.markdown)
    # Sortie : tout revient.
    next(b for b in at.button if b.key == "apercu_quitter").click().run()
    assert not at.exception, at.exception
    assert "Gestion et paramètres" in _menu(at)
    assert "apercu" not in at.session_state
    # Une personne sans rôle : aucune vue, mais l'administrateur peut ressortir.
    at = _app_apercu(apercu={"type": "personne", "valeur": "sans.role@emotors.com",
                             "libelle": "Sans Rôle"})
    assert not at.exception, at.exception
    assert "aucune vue n'est accessible" in " ".join(i.value for i in at.info)
    assert not _menu(at)
    next(b for b in at.button if b.key == "apercu_quitter").click().run()
    assert "Gestion et paramètres" in _menu(at)


def test_l_apercu_est_refuse_a_qui_n_est_pas_administrateur(monkeypatch):
    """Même si l'état de session le réclame, un non-administrateur garde ses
    propres droits et ne voit pas le sélecteur."""
    from bl_core import config
    monkeypatch.setenv("BL_RBAC_MODE", "strict")
    monkeypatch.setenv("BL_LOCAL_USER", "marie.finance@emotors.com")
    config.get_settings.cache_clear()
    try:
        at = _app_apercu(apercu={"type": "role", "valeur": "ADMIN_METIER",
                                 "libelle": "le rôle ADMIN_METIER"})
        assert _menu(at) == ["Suivi des scans", "Bordereaux de livraison",
                             "Rapprochement BL / avis"]
        assert not [s for s in at.sidebar.selectbox if s.key == "apercu_choix"]
        assert not [b for b in at.button if b.key == "apercu_quitter"]
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()


def test_le_contexte_simule_ne_donne_que_les_droits_de_la_personne():
    from bl_core import rbac, repository
    repository.roles_utilisateur = lambda u: {"a@x": ["APPROS", "INCONNU"]}.get(u, [])
    ctx = rbac.contexte_simule(utilisateur=" A@X ")
    assert ctx["roles"] == ["APPROS"] and ctx["actif"] and ctx["simule"]
    assert rbac.niveau_sens(rbac.VUE_VALIDATION, "ACHAT", ctx) == rbac.MODIFICATION
    assert rbac.niveau_sens(rbac.VUE_VALIDATION, "VENTE", ctx) == rbac.AUCUN
    assert rbac.niveau_vue(rbac.VUE_GESTION, ctx) == rbac.AUCUN
    assert rbac.contexte_simule(roles=["FINANCE", "N_IMPORTE"])["roles"] == ["FINANCE"]
    assert rbac.contexte_simule(utilisateur="personne@x")["roles"] == []

    def panne(u):
        raise RuntimeError("base indisponible")
    repository.roles_utilisateur = panne
    ctx = rbac.contexte_simule(utilisateur="a@x")
    assert ctx["roles"] == [] and ctx["indisponible"]        # jamais d'ouverture


def test_chaque_action_est_enregistree_au_nom_de_la_personne_reelle():
    signaux = []
    at = _app_apercu(signaux)
    # Une action = un enregistrement ; pas de battement juste derrière.
    assert len(signaux) == 1
    session, qui, vue, action = signaux[0]
    assert (qui, action) == ("appro@emotors.com", True) and vue == "Scans à valider"
    # Pendant un aperçu, c'est toujours l'administrateur qui est enregistré.
    next(s for s in at.sidebar.selectbox if s.key == "apercu_choix").set_value(
        "personne:paul.appro@emotors.com").run()
    assert {s[1] for s in signaux} == {"appro@emotors.com"}
    assert {s[0] for s in signaux} == {session}             # une seule session
    assert len([s for s in signaux if s[3]]) >= 2


def test_onglet_connexions():
    from bl_core import repository
    signaux = []
    _stub(repository)
    maintenant = MAINTENANT
    repository.connexions_en_cours = lambda minutes=5: pd.DataFrame([
        {"utilisateur": "paul.appro@emotors.com", "roles": "APPROS",
         "derniere_vue": "Scans à valider", "nb_actions": 14, "debut": maintenant,
         "duree_s": 1260, "inactif_s": 40},
        {"utilisateur": "marie.finance@emotors.com", "roles": "FINANCE",
         "derniere_vue": "Bordereaux de livraison", "nb_actions": 3,
         "debut": maintenant, "duree_s": 4000, "inactif_s": 900}])
    repository.stats_connexions = lambda dmin=None, dmax=None, u="": pd.DataFrame([
        {"utilisateur": "paul.appro@emotors.com", "sessions": 6, "jours": 4,
         "premiere": maintenant, "derniere": maintenant, "duree_s": 7500, "actions": 210}])
    repository.connexions_par_jour = lambda dmin=None, dmax=None, u="": pd.DataFrame([
        {"jour": AJD, "personnes": 1, "sessions": 2, "actions": 30},
        {"jour": AJD - datetime.timedelta(days=1), "personnes": 1, "sessions": 4,
         "actions": 180}])
    repository.vues_consultees = lambda dmin=None, dmax=None, u="": pd.DataFrame([
        {"vue": "Scans à valider", "actions": 150, "personnes": 1},
        {"vue": "Gestion", "actions": 60, "personnes": 1}])
    repository.historique_connexions = (
        lambda dmin=None, dmax=None, u="", limite=1000: pd.DataFrame([
            {"utilisateur": "paul.appro@emotors.com", "roles": "APPROS",
             "debut": maintenant, "fin": maintenant, "duree_s": 1260, "nb_actions": 14,
             "derniere_vue": "Scans à valider",
             "vues": {"Scans à valider": 10, "Gestion": 4}}]))
    repository.lister_personnes = lambda: pd.DataFrame(
        columns=["email", "nom", "code_gestionnaire", "roles"])
    repository.connexions_disponibles = lambda: True
    repository.signaler_connexion = lambda *a, **k: signaux.append(a)
    at = AppTest.from_file(str(ROOT / "src/app_administration/app.py"),
                           default_timeout=30)
    at.session_state["nav_vue"] = "Gestion"
    at.session_state["gestion_onglet"] = "👥 Connexions"
    at.run()
    assert not at.exception, at.exception
    mesures = {m.label: m.value for m in at.metric}
    assert mesures["Personnes connectées"] == "2"
    assert mesures["dont actives (5 dernières minutes)"] == "1"
    assert mesures["Sessions"] == "6" and mesures["Temps passé"] == "2 h 05"
    assert mesures["Durée moyenne d'une session"] == "20 min"
    presents = at.dataframe[0].value
    assert list(presents["État"]) == ["🟢 active", "🟡 inactive depuis 15 min"]
    assert list(at.dataframe[2].value["Vue"]) == ["Scans à valider",
                                                  "Gestion et paramètres"]
    assert "Scans à valider (10), Gestion et paramètres (4)" in list(
        at.dataframe[3].value["Vues"])
