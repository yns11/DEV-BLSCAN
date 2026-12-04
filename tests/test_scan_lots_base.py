"""Un lot de bout en bout sur une VRAIE base PostgreSQL.

Les autres tests remplacent le dépôt par une doublure : ils ne prouvent rien
sur le SQL (contraintes, clés d'idempotence, verrous, transaction). Celui-ci
joue la migration réelle et le vrai `repository`. Seul le modèle est simulé.

Ignoré par défaut. Pour le lancer, sur une base JETABLE dont le nom contient
« test », migrations V001 à V006 jouées :

    BL_TEST_DSN="host=127.0.0.1 port=5432 dbname=bltest user=postgres" \\
        python -m pytest tests/test_scan_lots_base.py
"""
import datetime
import importlib
import os
import sys
import types
from pathlib import Path

import pytest

DSN = os.environ.get("BL_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "test" not in DSN,
    reason="BL_TEST_DSN absent (ou base dont le nom ne contient pas « test »)")

ROOT = Path(__file__).resolve().parent.parent
PREFIXE = "TSTLOT-"
RECU = datetime.datetime(2026, 11, 25, 9, 31, tzinfo=datetime.timezone.utc)


@pytest.fixture()
def env(monkeypatch):
    for nom, attrs in (("databricks", {}),
                       ("databricks.sdk", {"WorkspaceClient": object})):
        if nom not in sys.modules:
            module = types.ModuleType(nom)
            for cle, val in attrs.items():
                setattr(module, cle, val)
            sys.modules[nom] = module
    sys.path.insert(0, str(ROOT / "jobs"))
    sys.path.insert(0, str(ROOT / "shared"))
    monkeypatch.setenv("BL_ENVIRONMENT", "local")
    monkeypatch.setenv("BL_PG_SCHEMA", "bl_scan")
    monkeypatch.setenv("BL_DATABASE_DSN", DSN)
    monkeypatch.setenv("BL_SCAN_AUTO_SANS_DESADV", "false")
    monkeypatch.setenv("BL_SCAN_MULTI_BL", "true")
    monkeypatch.setenv("BL_SCAN_MULTI_BL_AUTO", "true")
    monkeypatch.setenv("BL_LLM_ENDPOINT", "simule")
    import importlib
    from bl_core import config, database, repository
    config.get_settings.cache_clear()
    database.close_pool()
    # Les tests d'écran remplacent des fonctions du dépôt par des doublures
    # sans les restaurer : on recharge le vrai module, quel que soit l'ordre
    # d'exécution des fichiers de test.
    importlib.reload(repository)
    import psycopg

    def nettoyer():
        with psycopg.connect(DSN, autocommit=True) as cx:
            cx.execute("DELETE FROM bl_scan.portefeuilles WHERE code_gestionnaire LIKE 'TST%'")
            cx.execute("DELETE FROM bl_scan.scans_recus WHERE message_id LIKE 'tstlot:%'")
            # Tables qui référencent un BL (pages, audit…) : d'abord elles.
            dependantes = cx.execute(
                "SELECT c.conrelid::regclass::text, a.attname "
                "FROM pg_constraint c JOIN pg_attribute a "
                "  ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
                "WHERE c.contype = 'f' "
                "  AND c.confrelid = 'bl_scan.suivi_bl'::regclass "
                "  AND c.conrelid <> 'bl_scan.scans_recus'::regclass").fetchall()
            for table, colonne in dependantes:
                cx.execute(
                    f"DELETE FROM {table} WHERE {colonne} IN (SELECT id_bl FROM "
                    "bl_scan.suivi_bl WHERE numero_bl LIKE %s)", (PREFIXE + "%",))
            cx.execute("DELETE FROM bl_scan.suivi_bl WHERE numero_bl LIKE %s",
                       (PREFIXE + "%",))
            cx.execute("DELETE FROM bl_scan.base_desadv WHERE numero_bl LIKE %s",
                       (PREFIXE + "%",))
            cx.execute("DELETE FROM bl_scan.base_tiers WHERE name LIKE 'S-TST%'")
            cx.execute("DELETE FROM bl_scan.commandes WHERE commande LIKE '%TST%'")
            cx.execute("DELETE FROM bl_scan.connexions WHERE session_id LIKE 'tst-%'")
            cx.execute("DELETE FROM bl_scan.roles_utilisateurs "
                       "WHERE utilisateur LIKE '%@tst.essai'")
            cx.execute("DELETE FROM bl_scan.gestionnaires WHERE code_gestionnaire LIKE 'TST%'")
            # L'audit n'a pas de clé étrangère : il survivrait d'un passage à l'autre.
            cx.execute("DELETE FROM bl_scan.audit_bl WHERE id_bl LIKE 'tst-TSTLOT-%'")

    nettoyer()
    with psycopg.connect(DSN, autocommit=True) as cx:
        # Le job traite TOUT ce qui attend dans la file : sur une base qui
        # porte d'autres scans, il créerait des BL à partir de données qui ne
        # sont pas celles du test. On refuse plutôt que de polluer.
        en_attente, = cx.execute(
            "SELECT count(*) FROM bl_scan.scans_recus "
            "WHERE statut IN ('RECU', 'EN_ANALYSE')").fetchone()
        if en_attente:
            pytest.skip(f"{en_attente} scan(s) en attente dans cette base : "
                        "le test exige une file vide (base jetable).")
        cx.execute("INSERT INTO bl_scan.base_tiers (name, type_tiers, source_donnee) "
                   "VALUES ('S-TST001 : FOURNISSEUR ESSAI', 'FOURNISSEUR', 'MANUEL')")
        for numero in ("A1", "B2"):                 # C3 n'a PAS d'avis d'expédition
            cx.execute(
                "INSERT INTO bl_scan.base_desadv (numero_bl, nom_fournisseur, sens, "
                "source_donnee) VALUES (%s, 'S-TST001 : FOURNISSEUR ESSAI', 'ACHAT', "
                "'MANUEL')", (PREFIXE + numero,))
    yield psycopg
    nettoyer()
    database.close_pool()
    config.get_settings.cache_clear()


def _pdf(textes):
    import pymupdf
    doc = pymupdf.open()
    for texte in textes:
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 90), texte, fontsize=16)
        for ligne in range(10):
            page.insert_text((60, 140 + 22 * ligne), f"article {ligne}", fontsize=11)
    return doc.tobytes()


def test_un_lot_devient_trois_bordereaux_en_base(env):
    psycopg = env
    from bl_core import pipeline as job
    importlib.reload(job)
    from bl_core import decision, extraction, repository, scan_pdf, segmentation

    A, B, C = PREFIXE + "A1", PREFIXE + "B2", PREFIXE + "C3"
    plan = [("bl", A, "1/2"), ("bl", A, "2/2"), ("bl", B, "1/1"),
            ("cmr", "", ""), ("bl", C, "1/2"), ("bl", C, "2/2")]
    lot = _pdf([f"{genre} {numero} {page}" for genre, numero, page in plan])
    fiches_par_image = {}
    for image, (genre, numero, page) in zip(scan_pdf.rasteriser(lot), plan):
        fiches_par_image[image] = (
            {"type": "lettre_voiture", "numero_bl": "CMR-1"} if genre == "cmr" else
            {"type": "bl", "numero_bl": numero, "page": page,
             "debut": page.startswith("1/")})
    numeros_lus = iter([A, B, C])
    lectures = []
    faux_modele = types.SimpleNamespace(
        ficher_page=lambda image, client=None: fiches_par_image[image],
        extraire_infos_bl=lambda pages, tiers, ref: (
            lectures.append(len(pages)) or
            {**{c: "" for c in extraction.CHAMPS_ATTENDUS},
             "numero_bl": next(numeros_lus)}),
        endpoint_configure=lambda: "simule", Referentiel=extraction.Referentiel,
        CHAMPS_ATTENDUS=extraction.CHAMPS_ATTENDUS)
    modules = (decision, faux_modele, repository, scan_pdf, segmentation)

    repository.verifier_schema_multi_bl()
    parent = repository.enregistrer_scan(
        "tstlot:pile-1", "MAIL", "copieur@essai", "scans-bl-reception@essai",
        "Scan", "pile.pdf", lot, 6, "ACHAT", RECU)
    metriques = job.traiter_la_file(repository, modules, 150, max_scans=20)

    assert metriques == {"scans": 4, "crees_auto": 2, "a_valider": 1,
                         "lots_decoupes": 1, "lots_a_decouper": 0, "erreurs": 0}
    assert lectures == [2, 1, 2]        # la lettre de voiture n'est pas lue comme un BL

    with psycopg.connect(DSN) as cx:
        fils = cx.execute(
            "SELECT page_debut, page_fin, statut, nb_pages, id_bl IS NOT NULL "
            "FROM bl_scan.scans_recus WHERE id_parent = %s ORDER BY page_debut",
            (parent,)).fetchall()
        assert fils == [(1, 2, "TRAITE_AUTO", 2, True),
                        (3, 4, "TRAITE_AUTO", 2, True),
                        (5, 6, "A_VALIDER", 2, False)]
        assert cx.execute("SELECT statut FROM bl_scan.scans_recus WHERE id = %s",
                          (parent,)).fetchone() == ("DECOUPE",)
        bls = cx.execute(
            "SELECT b.numero_bl, b.nom_fournisseur, b.origine, "
            "       (SELECT count(*) FROM bl_scan.pieces_jointes_bl p "
            "         WHERE p.id_bl = b.id_bl) "
            "FROM bl_scan.suivi_bl b WHERE b.numero_bl LIKE %s ORDER BY 1",
            (PREFIXE + "%",)).fetchall()
        # Deux BL créés seuls, tiers repris de l'avis d'expédition ; la lettre
        # de voiture est restée attachée au 2e (2 pages).
        assert bls == [(A, "S-TST001 : FOURNISSEUR ESSAI", "SCAN_AUTO", 2),
                       (B, "S-TST001 : FOURNISSEUR ESSAI", "SCAN_AUTO", 2)]

    # Rejouer le job ne crée rien de plus.
    assert job.traiter_la_file(repository, modules, 150, max_scans=20)["scans"] == 0

    # Un BL existe déjà : pas de réouverture sans accord explicite.
    assert "déjà été créé" in repository.rouvrir_decoupage(parent, "appro@essai")
    # Le PDF de chaque fils ne contient que ses pages.
    restant = repository.lister_scans(statuts=["A_VALIDER"])
    restant = restant[restant["id_parent"] == parent]
    assert scan_pdf.compter_pages(
        repository.telecharger_scan(int(restant["id"].iloc[0]))["contenu"]) == 2

    # --- Option C : le 3e morceau rejoint un BL existant -------------------
    id_fils = int(restant["id"].iloc[0])
    cible = repository.bl_existant(A, repository.TYPE_RECEPTION)
    assert cible is not None and cible["nb_pages"] == 2 and not cible["est_supprime"]
    assert repository.bl_existant(PREFIXE + "INCONNU", repository.TYPE_RECEPTION) is None
    pages_fils = scan_pdf.rasteriser(repository.telecharger_scan(id_fils)["contenu"])
    assert repository.ajouter_pages_au_bl(
        id_fils, cible["id_bl"], pages_fils, "appro@essai") == 2
    assert repository.bl_existant(A, repository.TYPE_RECEPTION)["nb_pages"] == 4
    with psycopg.connect(DSN) as cx:
        assert cx.execute(
            "SELECT statut, id_bl FROM bl_scan.scans_recus WHERE id = %s",
            (id_fils,)).fetchone() == ("VALIDE", cible["id_bl"])
        # Les pages ajoutées suivent les pages d'origine, sans trou ni doublon.
        assert [i for i, in cx.execute(
            "SELECT index_page FROM bl_scan.pieces_jointes_bl WHERE id_bl = %s "
            "ORDER BY index_page", (cible["id_bl"],)).fetchall()] == [0, 1, 2, 3]
    with pytest.raises(ValueError, match="plus à valider"):
        repository.ajouter_pages_au_bl(id_fils, cible["id_bl"], pages_fils, "x@essai")

    # --- Rotation : une page redressée est enregistrée dans le BL ------------
    import io

    from PIL import Image
    with psycopg.connect(DSN) as cx:
        id_photo, contenu = cx.execute(
            "SELECT id_photo, contenu FROM bl_scan.pieces_jointes_bl WHERE id_bl = %s "
            "ORDER BY index_page LIMIT 1", (cible["id_bl"],)).fetchone()
    avant = Image.open(io.BytesIO(bytes(contenu))).size
    assert repository.remplacer_pages_bl(
        cible["id_bl"], {id_photo: scan_pdf.pivoter(bytes(contenu), 90)},
        "appro@essai") == 1
    apres = Image.open(io.BytesIO(repository.telecharger_photo(id_photo))).size
    assert apres == (avant[1], avant[0])                 # largeur et hauteur échangées
    with pytest.raises(ValueError, match="n'appartient plus"):
        repository.remplacer_pages_bl("autre-bl", {id_photo: bytes(contenu)}, "x@essai")
    with psycopg.connect(DSN) as cx:
        assert cx.execute("SELECT count(*) FROM bl_scan.audit_bl WHERE id_bl = %s "
                          "AND evenement = 'ROTATION_PAGES'",
                          (cible["id_bl"],)).fetchone() == (1,)

    # --- Option A : rouvrir le lot alors que des BL en sont sortis ----------
    issus = repository.bl_issus_du_lot(parent)
    assert sorted(issus["numero_bl"]) == [A, B]
    id_b = issus[issus["numero_bl"] == B]["id_bl"].iloc[0]
    # Garde-fou : un BL retouché à la main n'est jamais supprimé d'office.
    repository.mettre_a_jour_bl(
        id_b, {"date_reception": datetime.date(2026, 11, 26)}, "appro@essai")
    refus = repository.rouvrir_decoupage(parent, "appro@essai", supprimer_bl=True)
    assert "modifié par appro@essai" in refus
    with psycopg.connect(DSN) as cx:
        assert cx.execute("SELECT count(*) FROM bl_scan.suivi_bl WHERE numero_bl "
                          "LIKE %s", (PREFIXE + "%",)).fetchone() == (2,)
        assert cx.execute("SELECT statut FROM bl_scan.scans_recus WHERE id = %s",
                          (parent,)).fetchone() == ("DECOUPE",)
    # Supprimé depuis la vue BL, il ne bloque plus.
    repository.supprimer_bl(id_b, "appro@essai")
    assert repository.rouvrir_decoupage(parent, "appro@essai", supprimer_bl=True) == ""
    with psycopg.connect(DSN) as cx:
        assert cx.execute("SELECT count(*) FROM bl_scan.suivi_bl WHERE numero_bl "
                          "LIKE %s", (PREFIXE + "%",)).fetchone() == (0,)
        assert cx.execute("SELECT count(*) FROM bl_scan.scans_recus WHERE id_parent "
                          "= %s", (parent,)).fetchone() == (0,)
        assert cx.execute("SELECT statut FROM bl_scan.scans_recus WHERE id = %s",
                          (parent,)).fetchone() == ("A_DECOUPER",)
        # La suppression définitive laisse une trace dans l'historique.
        assert cx.execute(
            "SELECT count(*) FROM bl_scan.audit_bl WHERE evenement = "
            "'SUPPRESSION_DEFINITIVE' AND id_bl = ANY(%s)",
            (list(issus["id_bl"]),)).fetchone() == (2,)
        cx.execute("DELETE FROM bl_scan.audit_bl WHERE id_bl = ANY(%s)",
                   (list(issus["id_bl"]),))
    # Les numéros sont de nouveau libres : le lot peut être redécoupé et recréé.
    assert repository.numero_bl_disponible(A, repository.TYPE_RECEPTION)

    # --- Un scan en erreur se remet dans la file ----------------------------
    repository.cloturer_scan(parent, repository.STATUT_SCAN_ERREUR, erreur="essai")
    assert repository.remettre_en_file(parent, "admin@essai") is True
    assert repository.remettre_en_file(parent, "admin@essai") is False   # déjà en file
    assert repository.compteurs_file().get(("ACHAT", "RECU")) == 1


def test_reglages_et_debut_de_rapprochement(env):
    """Les réglages enregistrés dans l'application sont lus, appliqués à la
    configuration, et la date de début de rapprochement filtre réellement les
    avis d'expédition — vues ET création automatique."""
    import datetime

    psycopg = env
    from bl_core import parametres, repository
    from bl_core.config import get_settings

    importlib.reload(parametres)
    tiers = "S-TST001 : FOURNISSEUR ESSAI"
    ancien, recent = PREFIXE + "VIEUX", PREFIXE + "NEUF"
    with psycopg.connect(DSN, autocommit=True) as cx:
        cx.execute("DELETE FROM bl_scan.parametres")
        for numero, jour in ((ancien, "2026-01-10"), (recent, "2026-06-10")):
            cx.execute(
                "INSERT INTO bl_scan.base_desadv (numero_bl, nom_fournisseur, sens, "
                "source_donnee, integrationdate) VALUES (%s, %s, 'ACHAT', 'MANUEL', %s)",
                (numero, tiers, jour))
    try:
        assert repository.parametres_disponibles()
        parametres.appliquer()
        assert repository.fournisseur_pour_bl(ancien, "ACHAT") == tiers

        modifiees = parametres.enregistrer(
            {"rapprochement.debut_achat": datetime.date(2026, 3, 1),
             "pipeline.dpi": 300}, "admin@essai")
        assert sorted(modifiees) == ["pipeline.dpi", "rapprochement.debut_achat"]
        assert repository.lire_parametres() == {
            "rapprochement.debut_achat": "2026-03-01", "pipeline.dpi": "300"}
        assert get_settings().rapprochement_debut_achat == datetime.date(2026, 3, 1)
        assert get_settings().scan_dpi == 300
        assert parametres.est_personnalise("pipeline.dpi")
        assert parametres.valeur_par_defaut("pipeline.dpi") == "150"

        # L'avis intégré AVANT la date n'existe plus pour la solution…
        assert repository.fournisseur_pour_bl(ancien, "ACHAT") is None
        assert repository.fournisseur_pour_bl(recent, "ACHAT") == tiers
        vus = set(repository.lire_desadv("ACHAT", numero=PREFIXE)["numero_bl"])
        assert recent in vus and ancien not in vus
        proposes = repository.bls_desadv_pour_tiers(tiers, "ACHAT")
        assert recent in proposes and ancien not in proposes
        _bl_sans, desadv_sans = repository.lire_ecarts("ACHAT", fournisseur="essai")
        assert ancien not in set(desadv_sans["numero_bl"])
        assert recent in set(desadv_sans["numero_bl"])
        # …mais un avis sans aucune date (saisi à la main) reste pris en compte,
        # et le sens VENTE n'est pas concerné.
        assert repository.fournisseur_pour_bl(PREFIXE + "A1", "ACHAT") == tiers
        assert get_settings().rapprochement_debut_vente is None

        # Le job transmet la boîte qu'il relève, sans jamais écraser un réglage.
        assert repository.amorcer_parametres(
            {"boite.adresse": "scans@essai.invalid", "pipeline.dpi": "72",
             "boite.tenant_id": ""}, "job:ingestion_scans") == 1
        assert repository.lire_parametres()["pipeline.dpi"] == "300"
        assert repository.lire_parametres()["boite.adresse"] == "scans@essai.invalid"
        parametres.appliquer()
        assert get_settings().scan_boite == "scans@essai.invalid"

        # Revenir à la valeur par défaut retire le réglage.
        parametres.enregistrer({"rapprochement.debut_achat": "", "pipeline.dpi": ""},
                               "admin@essai")
        assert "pipeline.dpi" not in repository.lire_parametres()
        assert get_settings().scan_dpi == 150
        assert repository.fournisseur_pour_bl(ancien, "ACHAT") == tiers
    finally:
        with psycopg.connect(DSN, autocommit=True) as cx:
            cx.execute("DELETE FROM bl_scan.parametres")
        parametres.appliquer()



def _modele_qui_lit(extraction, lectures):
    """Doublure du modèle : renvoie, pour chaque scan, la lecture prévue."""
    file = iter(lectures)
    return types.SimpleNamespace(
        ficher_page=lambda image, client=None: {"type": "bl"},
        extraire_infos_bl=lambda pages, tiers, ref: {
            **{c: "" for c in extraction.CHAMPS_ATTENDUS}, **next(file)},
        endpoint_configure=lambda: "simule", Referentiel=extraction.Referentiel,
        CHAMPS_ATTENDUS=extraction.CHAMPS_ATTENDUS)


def test_rattrapage_a_l_arrivee_de_l_avis(env):
    """t1 : le scan part en validation faute d'avis d'expédition. t2 : l'avis
    est arrivé — le rattrapage crée le BL sans relire le scan, et laisse
    intacts les scans qu'un gestionnaire a ouverts."""
    psycopg = env
    from bl_core import pipeline as job
    importlib.reload(job)
    from bl_core import decision, extraction, repository, scan_pdf, segmentation

    C, D, E = PREFIXE + "C3", PREFIXE + "D4", PREFIXE + "E5"
    modele = _modele_qui_lit(extraction, [{"numero_bl": C}, {"numero_bl": D},
                                          {"numero_bl": E}])
    modules = (decision, modele, repository, scan_pdf, segmentation)
    ids = {}
    for rang, numero in enumerate((C, D, E)):
        ids[numero] = repository.enregistrer_scan(
            f"tstlot:rattrapage-{rang}", "MAIL", "copieur@essai",
            "scans-bl-reception@essai", "Scan", f"{numero}.pdf",
            _pdf([f"bl {numero}"]), 1, "ACHAT",
            RECU + datetime.timedelta(minutes=rang))
    metriques = job.traiter_la_file(repository, modules, 150, max_scans=20)
    assert (metriques["a_valider"], metriques["crees_auto"]) == (3, 0)

    # Rien n'est arrivé : rien n'est rattrapé, rien n'est verrouillé.
    assert job.rattraper_validations(modules=modules) == {
        "examines": 0, "rattrapes": 0, "erreurs": 0}

    # t2 : les avis de C3 et D4 arrivent ; un gestionnaire a ouvert D4.
    with psycopg.connect(DSN, autocommit=True) as cx:
        cx.execute("INSERT INTO bl_scan.commandes (sens, commande, tiers_source_key) "
                   "VALUES ('ACHAT', 'CO-TST01', 'KTST1')")
        for numero in (C, D):
            cx.execute(
                "INSERT INTO bl_scan.base_desadv (numero_bl, nom_fournisseur, sens, "
                "source_donnee, commande) VALUES (%s, 'S-TST001 : FOURNISSEUR ESSAI', "
                "'ACHAT', 'MANUEL', 'CO-TST01')", (numero,))
    assert repository.verrouiller_scan(ids[D], "gestionnaire@essai")

    assert job.rattraper_validations(modules=modules) == {
        "examines": 1, "rattrapes": 1, "erreurs": 0}

    with psycopg.connect(DSN) as cx:
        assert cx.execute(
            "SELECT b.numero_bl, b.nom_fournisseur, b.origine, b.commande, b.saisie_par, "
            "       b.document_statut, b.desadv_rapproche, (SELECT count(*) FROM bl_scan.pieces_jointes_bl p "
            "                            WHERE p.id_bl = b.id_bl) "
            "FROM bl_scan.suivi_bl b WHERE b.numero_bl LIKE %s", (PREFIXE + "%",)
        ).fetchall() == [(C, "S-TST001 : FOURNISSEUR ESSAI", "SCAN_RATTRAPE",
                          "CO-TST01", "pipeline:scan", "COMPLET", True, 1)]
        etats = dict((numero, cx.execute(
            "SELECT statut, confiance, id_bl IS NOT NULL, verrouille_par, traite_par "
            "FROM bl_scan.scans_recus WHERE id = %s", (ids[numero],)).fetchone())
            for numero in (C, D, E))
    assert etats[C] == ("TRAITE_AUTO", "desadv", True, None, "pipeline:scan")
    # Ouvert par un gestionnaire : intact, toujours à lui.
    assert (etats[D][0], etats[D][2], etats[D][3]) == (
        "A_VALIDER", False, "gestionnaire@essai")
    # Toujours sans avis : intact, non verrouillé.
    assert etats[E][0] == "A_VALIDER" and etats[E][3] is None

    # Rejouer ne crée rien de plus ; D4 est rattrapé dès que le gestionnaire le rend.
    assert job.rattraper_validations(modules=modules)["rattrapes"] == 0
    repository.liberer_scan(ids[D])
    assert job.rattraper_validations(modules=modules)["rattrapes"] == 1
    # Un numéro déjà pris par un BL n'est plus candidat (pas de PDF rechargé).
    assert repository.prendre_scans_a_rattraper("ACHAT", "pipeline:scan") == []


def test_commande_reconnue_tiers_et_ecarts(env):
    """La commande lue est reconnue sous ses deux formes, désigne le tiers,
    est portée par le BL, et retire des écarts les BL d'achat d'une commande
    ponctuelle (l'ERP n'émet d'avis que pour les commandes ouvertes)."""
    psycopg = env
    from bl_core import pipeline as job
    importlib.reload(job)
    from bl_core import decision, extraction, repository, scan_pdf, segmentation

    TIERS = "S-TST001 : FOURNISSEUR ESSAI"
    with psycopg.connect(DSN, autocommit=True) as cx:
        cx.execute("UPDATE bl_scan.base_tiers SET source_key = 'KTST1' WHERE name = %s",
                   (TIERS,))
        cx.execute(
            "INSERT INTO bl_scan.commandes (sens, commande, commande_longue, "
            "tiers_source_key) VALUES ('ACHAT', 'TST035228', 'PO-TST1026035228', 'KTST1'), "
            "('ACHAT', 'CO-TST01', NULL, 'KTST1'), ('VENTE', 'NPEM-TST062', NULL, 'KTSTC')")
    assert repository.commandes_disponibles()
    repository.vider_caches_referentiels()

    attendu = {"commande": "TST035228", "commande_longue": "PO-TST1026035228",
               "tiers": TIERS}
    for saisie in ("TST035228", "po-tst1026035228", "PO TST 1026 035228",
                   "TST1026035228", " tst035228 "):
        assert repository.chercher_commande(saisie, "ACHAT") == attendu, saisie
    # Suffixe de livraison (-1, -2…) ajouté sur les bordereaux, absent de l'ERP.
    for saisie in ("PO-TST1026035228-1", "po-tst1026035228 - 2", "TST1026035228-3",
                   "TST035228-1", "PO-TST1026035228/12"):
        assert repository.chercher_commande(saisie, "ACHAT") == attendu, saisie
    assert repository.chercher_commande("PO-TST1026035228-123", "ACHAT") is None
    assert repository.chercher_commande("CO-TST01", "ACHAT")["commande"] == "CO-TST01"
    assert repository.chercher_commande("TST035228", "VENTE") is None
    assert repository.chercher_commande("TST999999", "ACHAT") is None
    assert repository.chercher_commande("12", "ACHAT") is None
    # Commande de vente dont le client n'est pas au référentiel : reconnue, sans tiers.
    assert repository.chercher_commande("NPEM-TST062", "VENTE") == {
        "commande": "NPEM-TST062", "commande_longue": "", "tiers": None}

    # Le modèle ne lit pas le tiers, mais lit la commande (forme longue).
    F, G, H = PREFIXE + "F6", PREFIXE + "G7", PREFIXE + "H8"
    modele = _modele_qui_lit(extraction, [
        {"numero_bl": F, "commande": "PO-TST1026035228"},
        {"numero_bl": G, "commande": "CO-TST01", "tiers": "Fournisseur Essai"}])
    modules = (decision, modele, repository, scan_pdf, segmentation)
    ids = [repository.enregistrer_scan(
        f"tstlot:commande-{rang}", "MAIL", "copieur@essai", "scans-bl-reception@essai",
        "Scan", f"{numero}.pdf", _pdf([f"bl {numero}"]), 1, "ACHAT",
        RECU + datetime.timedelta(minutes=rang)) for rang, numero in enumerate((F, G))]
    assert job.traiter_la_file(repository, modules, 150, max_scans=20)["a_valider"] == 2
    with psycopg.connect(DSN) as cx:
        lignes = [cx.execute(
            "SELECT confiance, motif_validation, extraction->>'commande', "
            "       extraction->>'fournisseur', extraction->>'commande_erp' "
            "FROM bl_scan.scans_recus WHERE id = %s", (i,)).fetchone() for i in ids]
    # Tiers déduit de la commande ; commande ramenée à sa forme ERP.
    assert lignes[0][0] == "commande" and lignes[0][2:] == ("TST035228", TIERS, "True")
    assert "n'est pas une commande ouverte" in lignes[0][1]
    assert lignes[1][0] == "commande" and lignes[1][2] == "CO-TST01"
    assert "Aucun avis d'expédition" in lignes[1][1]

    # BL créés à la validation, avec leur commande.
    for numero, commande in ((F, "TST035228"), (G, "CO-TST01"), (PREFIXE + "H8", "")):
        repository.creer_bl_depuis_scan(
            id_bl=f"tst-{numero}", numero_bl=numero, nom_fournisseur=TIERS,
            type_operation="RECEPTION", utilisateur="gestionnaire@essai",
            pages=[b"\xff\xd8page"], origine="SCAN_VALIDE", commande=commande)
    # Une commande PO inconnue de l'ERP est enregistrée sans son suffixe.
    repository.creer_bl_depuis_scan(
        id_bl=f"tst-{PREFIXE}I9", numero_bl=PREFIXE + "I9", nom_fournisseur=TIERS,
        type_operation="RECEPTION", utilisateur="gestionnaire@essai",
        pages=[b"\xff\xd8page"], origine="SCAN_VALIDE", commande="PO-1099999999-2")
    repository.mettre_a_jour_bl(f"tst-{H}", {"commande": "po 1088888888 - 1"},
                                "gestionnaire@essai")
    with psycopg.connect(DSN) as cx:
        assert dict(cx.execute(
            "SELECT numero_bl, commande FROM bl_scan.suivi_bl WHERE id_bl IN (%s, %s)",
            (f"tst-{PREFIXE}I9", f"tst-{H}")).fetchall()) == {
                PREFIXE + "I9": "PO-1099999999", H: "po 1088888888"}
    repository.mettre_a_jour_bl(f"tst-{H}", {"commande": ""}, "gestionnaire@essai")
    df, total = repository.rechercher_bl(numero=PREFIXE, commande="tst0352")
    assert total == 1 and df["commande"].tolist() == ["TST035228"]
    df, _ = repository.rechercher_bl(numero=PREFIXE)
    assert sorted(c or "" for c in df["commande"]) == [
        "", "CO-TST01", "PO-1099999999", "TST035228"]

    # Écarts : le BL de la commande ponctuelle n'attend aucun avis.
    bl_sans, _avis = repository.lire_ecarts("ACHAT", fournisseur="fournisseur essai")
    numeros = set(bl_sans["numero_bl"])
    assert F not in numeros and {G, H} <= numeros
    assert bl_sans.set_index("numero_bl").loc[G, "commande"] == "CO-TST01"

    # Corriger la commande d'un BL : tracé, et l'écart suit.
    repository.mettre_a_jour_bl(f"tst-{F}", {"commande": "CO-TST01"}, "gestionnaire@essai")
    bl_sans, _avis = repository.lire_ecarts("ACHAT", fournisseur="fournisseur essai")
    assert F in set(bl_sans["numero_bl"])
    repository.mettre_a_jour_bl(f"tst-{F}", {"commande": ""}, "gestionnaire@essai")
    with psycopg.connect(DSN) as cx:
        assert cx.execute("SELECT commande FROM bl_scan.suivi_bl WHERE id_bl = %s",
                          (f"tst-{F}",)).fetchone() == (None,)
        assert cx.execute(
            "SELECT count(*) FROM bl_scan.audit_bl WHERE id_bl = %s AND champ = 'commande'",
            (f"tst-{F}",)).fetchone() == (2,)

    # Avis d'expédition de la commande : aide à retrouver un numéro mal lu.
    with psycopg.connect(DSN, autocommit=True) as cx:
        cx.execute("UPDATE bl_scan.base_desadv SET commande = 'CO-TST01' "
                   "WHERE numero_bl = %s", (PREFIXE + "A1",))
    repository.vider_caches_referentiels()
    assert repository.bls_desadv_pour_commande("co-tst01", "ACHAT") == [PREFIXE + "A1"]
    assert repository.commande_du_desadv(PREFIXE + "A1", "ACHAT") == "CO-TST01"
    avis = repository.lire_desadv("ACHAT", numero=PREFIXE, commande="co-tst")
    assert avis["numero_bl"].tolist() == [PREFIXE + "A1"]
    assert not repository.lire_commandes("ACHAT", texte="tst035").empty


def test_un_bordereau_aux_pages_separees_est_reuni_par_un_gestionnaire(env):
    """La pile contient A (2 pages), B, puis la 3e page de A : le lot part en
    confirmation, le gestionnaire réunit les pages de A, et chaque BL est créé
    avec SES pages — dans l'ordre choisi."""
    psycopg = env
    from bl_core import pipeline as job
    importlib.reload(job)
    from bl_core import decision, extraction, repository, scan_pdf, segmentation

    A, B = PREFIXE + "A1", PREFIXE + "B2"           # tous deux ont un avis d'expédition
    plan = [(A, "1/3", True), (A, "2/3", False), (B, "1/1", True), (A, "3/3", False)]
    lot = _pdf([f"bl {numero} {page}" for numero, page, _ in plan])
    images = scan_pdf.rasteriser(lot)
    fiche_de = {image: {"type": "bl", "numero_bl": numero, "page": page, "debut": debut}
                for image, (numero, page, debut) in zip(images, plan)}
    numero_de = {image: numero for image, (numero, _p, _d) in zip(images, plan)}
    modele = types.SimpleNamespace(
        ficher_page=lambda image, client=None: fiche_de[image],
        extraire_infos_bl=lambda pages, tiers, ref: {
            **{c: "" for c in extraction.CHAMPS_ATTENDUS},
            "numero_bl": numero_de[pages[0]]},
        endpoint_configure=lambda: "simule", Referentiel=extraction.Referentiel,
        CHAMPS_ATTENDUS=extraction.CHAMPS_ATTENDUS)
    modules = (decision, modele, repository, scan_pdf, segmentation)

    parent = repository.enregistrer_scan(
        "tstlot:melange", "MAIL", "copieur@essai", "scans-bl-reception@essai",
        "Scan", "melange.pdf", lot, 4, "ACHAT", RECU)
    metriques = job.traiter_la_file(repository, modules, 150, max_scans=20)
    assert metriques["lots_a_decouper"] == 1 and metriques["crees_auto"] == 0
    detail = repository.telecharger_scan(parent)
    assert "apparaît dans deux groupes" in detail["motif_validation"]

    # Le gestionnaire : « Réunir les pages de même numéro », puis confirme.
    trace = detail["decoupage"]
    fiches = segmentation.fiches_depuis_json(trace["fiches"], 4)
    depart = segmentation.groupes_initiaux(4, set(trace["debuts"]) | {0})
    reunis = segmentation.regrouper_par_numero(fiches, depart)
    assert reunis == [[0, 1, 3], [2]]
    decoupage = segmentation.composer(fiches, reunis)
    assert not decoupage.incertitudes
    charges = segmentation.charges_segments(
        decoupage, lambda index: scan_pdf.extraire_pages(lot, index))
    repository.creer_segments(
        parent, charges, "gestionnaire@essai",
        {**trace, "debuts": [0, 2], "ordre": [0, 1, 3, 2]})
    # Rejouer la confirmation ne crée rien de plus (clé d'idempotence).
    with psycopg.connect(DSN, autocommit=True) as cx:
        cx.execute("UPDATE bl_scan.scans_recus SET statut = 'A_DECOUPER' WHERE id = %s",
                   (parent,))
    assert repository.creer_segments(parent, charges, "gestionnaire@essai") == []

    metriques = job.traiter_la_file(repository, modules, 150, max_scans=20)
    assert (metriques["scans"], metriques["crees_auto"]) == (2, 2)
    with psycopg.connect(DSN) as cx:
        fils = cx.execute(
            "SELECT nom_fichier, page_debut, page_fin, nb_pages, decoupage->'pages', statut "
            "FROM bl_scan.scans_recus WHERE id_parent = %s ORDER BY page_debut",
            (parent,)).fetchall()
        assert fils == [("melange [p. 1-2, 4].pdf", 1, 4, 3, [1, 2, 4], "TRAITE_AUTO"),
                        ("melange [p. 3].pdf", 3, 3, 1, [3], "TRAITE_AUTO")]
        pages_bl = dict(cx.execute(
            "SELECT b.numero_bl, count(p.*) FROM bl_scan.suivi_bl b "
            "JOIN bl_scan.pieces_jointes_bl p ON p.id_bl = b.id_bl "
            "WHERE b.numero_bl LIKE %s GROUP BY 1", (PREFIXE + "%",)).fetchall())
        assert pages_bl == {A: 3, B: 1}
        # Les pages du BL A sont celles du scan, dans l'ordre choisi : 1, 2, 4.
        contenus = [bytes(c) for c, in cx.execute(
            "SELECT p.contenu FROM bl_scan.pieces_jointes_bl p JOIN bl_scan.suivi_bl b "
            "ON b.id_bl = p.id_bl WHERE b.numero_bl = %s ORDER BY p.index_page", (A,))]
    attendues = scan_pdf.rasteriser(scan_pdf.extraire_pages(lot, [0, 1, 3]))
    assert contenus == attendues
    # Le lot, repris plus tard, se rouvre sur le découpage confirmé.
    relu = repository.telecharger_scan(parent)["decoupage"]
    assert segmentation.groupes_initiaux(4, set(relu["debuts"]) | {0}, relu["ordre"]) == [
        [0, 1, 3], [2]]


def test_connexions_en_cours_statistiques_et_historique(env):
    """Le journal des connexions sur une vraie base : sessions, battements,
    personnes connectées, statistiques par personne, par jour et par vue."""
    psycopg = env
    from bl_core import repository
    assert repository.connexions_disponibles()

    PAUL, MARIE = "paul@tst.essai", "marie@tst.essai"
    # Paul : trois actions sur deux vues, puis un battement d'onglet ouvert.
    repository.signaler_connexion("tst-paul-1", " Paul@TST.essai ", ["APPROS"],
                                  "Scans à valider")
    repository.signaler_connexion("tst-paul-1", PAUL, ["APPROS"], "Scans à valider")
    repository.signaler_connexion("tst-paul-1", PAUL, ["APPROS"], "Bordereaux de livraison")
    repository.signaler_connexion("tst-paul-1", PAUL, [], action=False)
    # Un battement pour une session inconnue ne crée rien.
    repository.signaler_connexion("tst-fantome", PAUL, [], action=False)
    repository.signaler_connexion("tst-marie-1", MARIE, ["FINANCE", "ADV"],
                                  "Bordereaux de livraison")
    with psycopg.connect(DSN, autocommit=True) as cx:
        assert cx.execute("SELECT count(*) FROM bl_scan.connexions "
                          "WHERE session_id = 'tst-fantome'").fetchone() == (0,)
        assert cx.execute(
            "SELECT utilisateur, roles, nb_actions, derniere_vue, vues, "
            "       dernier_signe >= derniere_action "
            "FROM bl_scan.connexions WHERE session_id = 'tst-paul-1'").fetchone() == (
                PAUL, "APPROS", 3, "Bordereaux de livraison",
                {"Scans à valider": 2, "Bordereaux de livraison": 1}, True)
        # Deux sessions passées : Paul il y a trois jours (50 min), et une
        # session de Marie restée ouverte sans signe de vie depuis une heure.
        cx.execute(
            "INSERT INTO bl_scan.connexions (session_id, utilisateur, roles, debut, "
            "derniere_action, dernier_signe, nb_actions, derniere_vue, vues) VALUES "
            "('tst-paul-0', %s, 'APPROS', now() - interval '3 days', "
            " now() - interval '3 days' + interval '40 min', "
            " now() - interval '3 days' + interval '50 min', 20, 'Scans à valider', "
            " '{\"Scans à valider\": 20}'), "
            "('tst-marie-0', %s, 'FINANCE', now() - interval '2 hours', "
            " now() - interval '90 min', now() - interval '1 hour', 4, "
            " 'Rapprochement BL / avis', '{\"Rapprochement BL / avis\": 4}')",
            (PAUL, MARIE))

    # --- En ce moment : les sessions qui ont donné signe de vie récemment.
    presents = repository.connexions_en_cours(minutes=5)
    presents = presents[presents["utilisateur"].str.endswith("@tst.essai")]
    assert sorted(presents["utilisateur"]) == [MARIE, PAUL]
    paul = presents.set_index("utilisateur").loc[PAUL]
    assert (paul["nb_actions"], paul["derniere_vue"]) == (3, "Bordereaux de livraison")
    assert 0 <= paul["inactif_s"] < 60 and 0 <= paul["duree_s"] < 60

    # --- Statistiques par personne.
    stats = repository.stats_connexions(utilisateur="@tst.essai").set_index("utilisateur")
    assert (stats.loc[PAUL, "sessions"], stats.loc[PAUL, "jours"],
            stats.loc[PAUL, "actions"]) == (2, 2, 23)
    assert 50 * 60 <= stats.loc[PAUL, "duree_s"] < 51 * 60
    assert (stats.loc[MARIE, "sessions"], stats.loc[MARIE, "actions"]) == (2, 5)
    assert 60 * 60 <= stats.loc[MARIE, "duree_s"] < 61 * 60
    # Filtres : la personne, et la période (sessions COMMENCÉES dans la période).
    assert list(repository.stats_connexions(utilisateur="paul@tst")["utilisateur"]) == [PAUL]
    ajd = repository.maintenant_local().date()
    recentes = repository.stats_connexions(ajd - datetime.timedelta(days=1), ajd,
                                           "@tst.essai").set_index("utilisateur")
    assert recentes.loc[PAUL, "sessions"] == 1
    assert repository.stats_connexions(ajd + datetime.timedelta(days=1), None,
                                       "@tst.essai").empty

    # --- Par jour, par vue, historique.
    jours = repository.connexions_par_jour(utilisateur="@tst.essai")
    assert int(jours["sessions"].sum()) == 4 and int(jours["personnes"].max()) == 2
    assert list(jours["jour"]) == sorted(jours["jour"])
    vues = repository.vues_consultees(utilisateur="@tst.essai").set_index("vue")
    assert vues.loc["Scans à valider", "actions"] == 22
    assert (vues.loc["Bordereaux de livraison", "actions"],
            vues.loc["Bordereaux de livraison", "personnes"]) == (2, 2)
    historique = repository.historique_connexions(utilisateur="@tst.essai")
    assert len(historique) == 4
    assert list(historique["debut"]) == sorted(historique["debut"], reverse=True)
    assert historique.iloc[-1]["vues"] == {"Scans à valider": 20}
    assert len(repository.historique_connexions(utilisateur="@tst.essai", limite=1)) == 1


def test_personnes_dont_on_peut_previsualiser_les_droits(env):
    psycopg = env
    from bl_core import rbac, repository
    with psycopg.connect(DSN, autocommit=True) as cx:
        cx.execute(
            "INSERT INTO bl_scan.roles_utilisateurs (utilisateur, role, attribue_par) "
            "VALUES ('paul@tst.essai', 'APPROS', 'test'), "
            "       ('paul@tst.essai', 'FINANCE', 'test'), "
            "       ('marie@tst.essai', 'ADV', 'test')")
        cx.execute(
            "INSERT INTO bl_scan.roles_utilisateurs (utilisateur, role, attribue_par, "
            "attribue_le, expire_le) VALUES ('ancien@tst.essai', 'ADMIN_METIER', 'test', "
            "now() - interval '2 days', now() - interval '1 day')")
        cx.execute(
            "INSERT INTO bl_scan.gestionnaires (code_gestionnaire, email, nom_affichage) "
            "VALUES ('TSTPAU', ' Paul@TST.essai ', 'Paul Essai'), "
            "       ('TSTNEW', 'nouveau@tst.essai', 'Nouveau Venu'), "
            "       ('TSTNOM', NULL, 'Sans Adresse')")
    personnes = repository.lister_personnes()
    personnes = personnes[personnes["email"].str.endswith("@tst.essai")].set_index("email")
    # Rôle expiré et gestionnaire sans adresse n'y figurent pas ; un
    # gestionnaire sans rôle y figure, avec zéro rôle.
    assert sorted(personnes.index) == ["marie@tst.essai", "nouveau@tst.essai",
                                       "paul@tst.essai"]
    assert personnes.loc["paul@tst.essai", "roles"] == ["APPROS", "FINANCE"]
    assert personnes.loc["paul@tst.essai", "nom"] == "Paul Essai"
    assert personnes.loc["nouveau@tst.essai", "roles"] == []
    assert personnes.loc["marie@tst.essai", "nom"] == ""

    # Le contexte simulé lit les mêmes rôles que la connexion réelle.
    assert rbac.contexte_simule(utilisateur="Paul@tst.essai")["roles"] == [
        "APPROS", "FINANCE"]
    assert rbac.contexte_simule(utilisateur="ancien@tst.essai")["roles"] == []

    repository.tracer_evenement("RBAC", "APERCU", "role:FINANCE", "admin@tst.essai",
                                {"libelle": "le rôle FINANCE"})
    with psycopg.connect(DSN, autocommit=True) as cx:
        assert cx.execute(
            "SELECT action, cible, details->>'libelle' FROM bl_scan.audit_evenements "
            "WHERE acteur = 'admin@tst.essai' ORDER BY id DESC LIMIT 1").fetchone() == (
                "APERCU", "role:FINANCE", "le rôle FINANCE")
        cx.execute("DELETE FROM bl_scan.audit_evenements WHERE acteur = 'admin@tst.essai'")


def test_mon_portefeuille_relie_la_personne_a_ses_tiers(env):
    """L'adresse de connexion désigne un ou plusieurs gestionnaires, dont le
    portefeuille filtre les BL, les avis d'expédition et le rapprochement."""
    psycopg = env
    from bl_core import repository
    MIEN, AUTRE = "S-TST001 : FOURNISSEUR ESSAI", "S-TST002 : AUTRE FOURNISSEUR"
    with psycopg.connect(DSN, autocommit=True) as cx:
        cx.execute("INSERT INTO bl_scan.base_tiers (name, type_tiers, source_donnee) "
                   "VALUES (%s, 'FOURNISSEUR', 'MANUEL')", (AUTRE,))
        cx.execute(
            "INSERT INTO bl_scan.gestionnaires (code_gestionnaire, email, nom_affichage, "
            "actif) VALUES ('TSTG1', ' Paul@TST.essai ', 'Paul', true), "
            "('TSTG2', 'paul@tst.essai', 'Paul (bis)', true), "
            "('TSTG3', 'paul@tst.essai', 'Paul (ancien)', false), "
            "('TSTG4', 'marie@tst.essai', 'Marie', true)")
        cx.execute("INSERT INTO bl_scan.portefeuilles VALUES ('TSTG2', %s), ('TSTG4', %s)",
                   (MIEN, AUTRE))
        cx.execute("INSERT INTO bl_scan.base_desadv (numero_bl, nom_fournisseur, sens, "
                   "source_donnee) VALUES (%s, %s, 'ACHAT', 'MANUEL')",
                   (PREFIXE + "Z9", AUTRE))
    # La personne : ses codes actifs, quelle que soit la casse de l'adresse.
    assert repository.codes_gestionnaire("PAUL@tst.essai ") == ["TSTG1", "TSTG2"]
    assert repository.codes_gestionnaire("inconnu@tst.essai") == []
    assert repository.codes_gestionnaire("") == []

    for numero, tiers in ((PREFIXE + "P1", MIEN), (PREFIXE + "P2", AUTRE)):
        repository.creer_bl_depuis_scan(
            id_bl=f"tst-{numero}", numero_bl=numero, nom_fournisseur=tiers,
            type_operation="RECEPTION", utilisateur="gestionnaire@essai",
            pages=[b"\xff\xd8page"], origine="SCAN_VALIDE")

    def bl(gestionnaire):
        df, total = repository.rechercher_bl(numero=PREFIXE, gestionnaire=gestionnaire)
        assert total == len(df)
        return sorted(df["numero_bl"])

    mes_codes = repository.codes_gestionnaire("paul@tst.essai")
    assert bl(mes_codes) == [PREFIXE + "P1"]                 # tous ses codes
    assert bl("TSTG2") == [PREFIXE + "P1"]                   # un code, comme avant
    assert bl("TSTG1") == [] and bl(["TSTG1"]) == []         # portefeuille vide
    assert bl("") == [PREFIXE + "P1", PREFIXE + "P2"]        # pas de filtre
    assert bl(["TSTG2", "TSTG4"]) == [PREFIXE + "P1", PREFIXE + "P2"]
    assert repository.stats_bl(numero=PREFIXE, gestionnaire=mes_codes)["total"] == 1

    avis = repository.lire_desadv("ACHAT", PREFIXE, "", mes_codes)
    assert sorted(avis["numero_bl"]) == [PREFIXE + "A1", PREFIXE + "B2"]
    assert sorted(repository.lire_desadv("ACHAT", PREFIXE, "", ["TSTG4"])["numero_bl"]) == [
        PREFIXE + "Z9"]
    bl_sans, avis_sans = repository.lire_ecarts("ACHAT", "", mes_codes)
    assert set(bl_sans["nom_fournisseur"]) == {MIEN}
    assert set(avis_sans["nom_fournisseur"]) == {MIEN}
    assert list(repository.lire_portefeuilles(mes_codes)["code_gestionnaire"]) == ["TSTG2"]
