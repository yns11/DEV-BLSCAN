"""La relève de la boîte de scan, telle que l'exécutent le job d'ingestion ET
le bouton « Relever la boîte de scan » de l'application.

La boîte et le dépôt sont des doublures ; le tri des messages, le sens du flux
et les contrôles des pièces jointes sont les vrais."""
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared"))


def _pdf(nb_pages=1):
    import pymupdf
    doc = pymupdf.open()
    for _ in range(nb_pages):
        doc.new_page(width=595, height=842).insert_text((60, 90), "BL", fontsize=14)
    return doc.tobytes()


def _message(identifiant, destinataire, objet="Scan", expediteur="copieur@essai"):
    return types.SimpleNamespace(
        id=identifiant, internet_message_id=f"<{identifiant}@copieur>",
        expediteur=expediteur, destinataires=[destinataire], objet=objet,
        recu_le="2026-11-25T09:31:00Z")


class Boite:
    """Doublure de `graph_mail.BoiteMail`."""

    def __init__(self, messages, pieces):
        self.messages, self.pieces = messages, pieces
        self.lus, self.ranges = [], {}

    def messages_non_lus(self, limite=50):
        return self.messages[:limite]

    def texte_routage(self, identifiant):
        return ""

    def pieces_jointes(self, identifiant, extensions=(".pdf",), taille_max=0):
        return self.pieces.get(identifiant, [])

    def marquer_lu(self, identifiant):
        self.lus.append(identifiant)

    def deplacer(self, identifiant, dossier):
        self.ranges[identifiant] = dossier


@pytest.fixture()
def pipeline(monkeypatch):
    monkeypatch.setenv("BL_ENVIRONMENT", "local")
    monkeypatch.setenv("BL_SCAN_ALIAS_ACHAT", "reception")
    monkeypatch.setenv("BL_SCAN_ALIAS_VENTE", "expedition")
    monkeypatch.setenv("BL_SCAN_MAX_PAGES_LOT", "60")
    monkeypatch.setenv("BL_SCAN_EXPEDITEURS", "")
    monkeypatch.setenv("BL_SCAN_DOSSIER_TRAITES", "Traites")
    monkeypatch.setenv("BL_SCAN_DOSSIER_REJETES", "Rejetes")
    from bl_core import pipeline as module
    from bl_core.config import get_settings
    get_settings.cache_clear()
    deposes = []

    def enregistrer_scan(**champs):
        if any(d["message_id"] == champs["message_id"] for d in deposes):
            return None                                   # idempotence
        deposes.append(champs)
        return len(deposes)

    monkeypatch.setattr(module.repository, "enregistrer_scan", enregistrer_scan)
    module.deposes = deposes
    yield module
    get_settings.cache_clear()


def test_releve_depose_les_pdf_et_range_les_messages(pipeline):
    piece = lambda nom, contenu: types.SimpleNamespace(nom=nom, contenu=contenu)
    boite = Boite(
        [_message("m1", "scans-bl-reception@essai"),
         _message("m2", "scans-bl-expedition@essai"),
         _message("m3", "inconnu@essai"),                      # sens indéterminable
         _message("m4", "scans-bl-reception@essai"),           # sans PDF
         _message("m5", "scans-bl-reception@essai")],          # faux PDF + trop long
        {"m1": [piece("a.pdf", _pdf(3))],
         "m2": [piece("b.pdf", _pdf(1))],
         "m5": [piece("faux.pdf", b"PK\x03\x04pas un pdf"),
                piece("long.pdf", _pdf(61))]})
    etapes = []
    bilan = pipeline.relever_boite("secret", progression=etapes.append, boite=boite)

    assert {k: bilan[k] for k in ("messages", "scans", "doublons", "rejetes",
                                  "sans_piece_jointe")} == {
        "messages": 5, "scans": 2, "doublons": 0, "rejetes": 3,
        "sans_piece_jointe": 1}
    assert [(d["nom_fichier"], d["sens"], d["nb_pages"]) for d in pipeline.deposes] == [
        ("a.pdf", "ACHAT", 3), ("b.pdf", "VENTE", 1)]
    # Chaque message est lu puis rangé : traité s'il a donné un scan, rejeté sinon.
    assert boite.lus == ["m1", "m2", "m3", "m4", "m5"]
    assert boite.ranges == {"m1": "Traites", "m2": "Traites", "m3": "Rejetes",
                            "m4": "Rejetes", "m5": "Rejetes"}
    motifs = " | ".join(bilan["motifs_rejet"])
    assert "sens indéterminé" in motifs and "aucun PDF" in motifs
    assert "ce n'est pas un PDF" in motifs and "61 pages" in motifs
    assert len(etapes) == 5                              # un point d'avancement par message


def test_releve_rejouee_ne_cree_pas_de_doublon(pipeline):
    piece = types.SimpleNamespace(nom="a.pdf", contenu=_pdf(2))
    for _ in range(2):
        boite = Boite([_message("m1", "scans-bl-reception@essai")], {"m1": [piece]})
        bilan = pipeline.relever_boite("secret", boite=boite)
    assert bilan["scans"] == 0 and bilan["doublons"] == 1
    assert len(pipeline.deposes) == 1
    assert boite.ranges == {"m1": "Rejetes"}             # rien de neuf dans ce message


def test_liste_blanche_des_expediteurs(pipeline, monkeypatch):
    from bl_core.config import get_settings
    monkeypatch.setenv("BL_SCAN_EXPEDITEURS", "copieur-quai@essai")
    get_settings.cache_clear()
    boite = Boite([_message("m1", "scans-bl-reception@essai", expediteur="intrus@essai")],
                  {"m1": [types.SimpleNamespace(nom="a.pdf", contenu=_pdf(1))]})
    bilan = pipeline.relever_boite("secret", boite=boite)
    assert bilan["scans"] == 0 and bilan["rejetes"] == 1
    assert "expéditeur non autorisé" in bilan["motifs_rejet"][0]


def test_boite_non_configuree_message_explicite(pipeline):
    """Sans tenant, application ni adresse, l'erreur dit quoi faire."""
    for cle in ("BL_GRAPH_TENANT_ID", "BL_GRAPH_CLIENT_ID", "BL_SCAN_BOITE"):
        os.environ.pop(cle, None)
    from bl_core.config import get_settings
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="Boîte de scan non configurée"):
        pipeline.relever_boite("secret")
