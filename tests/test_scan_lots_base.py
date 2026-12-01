"""Un lot de bout en bout sur une VRAIE base PostgreSQL.

Les autres tests remplacent le dépôt par une doublure : ils ne prouvent rien
sur le SQL (contraintes, clés d'idempotence, verrous, transaction). Celui-ci
joue la migration réelle et le vrai `repository`. Seul le modèle est simulé.

Ignoré par défaut. Pour le lancer, sur une base JETABLE dont le nom contient
« test », migrations V001 et V002 jouées :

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

