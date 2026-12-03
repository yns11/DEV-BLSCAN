"""Tests du pipeline de scan : règle de décision, Graph, ingestion."""
import datetime
import json
import os
import sys
from pathlib import Path

import pytest

# Racine du projet, déduite de l'emplacement du test : les tests
# doivent tourner depuis n'importe quel clone, pas seulement le mien.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared"))

os.environ.setdefault("BL_ENVIRONMENT", "local")
os.environ.setdefault("BL_RBAC_MODE", "strict")

PLAGES = (["00h-06h"] + [f"{h:02d}h-{h + 2:02d}h" for h in range(6, 20, 2)]
          + ["20h-00h"])
TIERS = ["S-000803 : MOLEX FRANCE", "S-000178 : ROSENBERGER HOCHFREQUENZTECHNIK"]
RECU = datetime.datetime(2026, 7, 28, 9, 30)


def _infos(**valeurs):
    from bl_core import extraction
    base = {champ: "" for champ in extraction.CHAMPS_ATTENDUS}
    base.update(valeurs)
    return base


def _decider(infos, **surcharges):
    from bl_core import decision
    options = {
        "desadv_pour_numero": lambda num: None,
        "numero_disponible": lambda num: True,
        "auto_sans_desadv": False,
    }
    options.update(surcharges)
    return decision.decider(infos, "ACHAT", "RECEPTION", TIERS, RECU, **options)


# ---------------------------------------------------------------------------
# Voie 1 : recoupement avec un avis d'expédition (confiance maximale)
# ---------------------------------------------------------------------------
def test_desadv_declenche_la_creation_automatique():
    from bl_core import decision
    verdict = _decider(
        _infos(numero_bl="8402002398", code_tiers="S-000803", tiers="MOLEX"),
        desadv_pour_numero=lambda num: "S-000803 : MOLEX FRANCE")
    assert verdict.automatique is True
    assert verdict.confiance == decision.CONFIANCE_DESADV
    assert verdict.statut_scan == "TRAITE_AUTO"
    assert verdict.champs["fournisseur"] == "S-000803 : MOLEX FRANCE"


def test_le_desadv_fait_foi_sur_le_tiers():
    """Si le scan et l'ERP divergent, c'est l'ERP qui gagne — mais l'écart est
    signalé au gestionnaire."""
    verdict = _decider(
        _infos(numero_bl="BL-1", code_tiers="S-000178", tiers="ROSENBERGER"),
        desadv_pour_numero=lambda num: "S-000803 : MOLEX FRANCE")
    assert verdict.automatique is True
    assert verdict.champs["fournisseur"] == "S-000803 : MOLEX FRANCE"
    assert "ROSENBERGER" in verdict.champs["ecart_tiers"]
    assert "MOLEX" in verdict.champs["ecart_tiers"]


def test_desadv_suffit_meme_si_le_tiers_est_illisible():
    """Le numéro seul, confirmé par l'ERP, suffit : c'est le cas d'un BL dont
    la raison sociale est mal imprimée ou masquée par un tampon."""
    verdict = _decider(_infos(numero_bl="8402002398"),
                       desadv_pour_numero=lambda num: "S-000803 : MOLEX FRANCE")
    assert verdict.automatique is True
    assert verdict.champs["fournisseur"] == "S-000803 : MOLEX FRANCE"


# ---------------------------------------------------------------------------
# Voie 2 : code tiers reconnu, sans DESADV
# ---------------------------------------------------------------------------
def test_code_tiers_seul_ne_cree_rien_par_defaut():
    """Garde-fou par défaut : sans confirmation de l'ERP, on demande."""
    from bl_core import decision
    verdict = _decider(_infos(numero_bl="BL-NEUF", code_tiers="S-000803",
                              tiers="MOLEX", date="2026-07-28"))
    assert verdict.automatique is False
    assert verdict.confiance == decision.CONFIANCE_CODE
    assert "Gestion ▸ Paramètres" in verdict.motif


def test_code_tiers_cree_si_loption_activee():
    from bl_core import decision
    verdict = _decider(_infos(numero_bl="BL-NEUF", code_tiers="S-000803",
                              tiers="MOLEX", date="2026-07-28"),
                       auto_sans_desadv=True)
    assert verdict.automatique is True
    assert verdict.confiance == decision.CONFIANCE_CODE
    assert verdict.champs["date_reception"] == datetime.date(2026, 7, 28)


def test_code_tiers_sans_date_lisible_reste_a_valider():
    """Sans DESADV NI date lue, la date de réception serait devinée : on
    préfère la faire confirmer."""
    verdict = _decider(_infos(numero_bl="BL-NEUF", code_tiers="S-000803",
                              tiers="MOLEX"), auto_sans_desadv=True)
    assert verdict.automatique is False
    assert "date" in verdict.motif.lower()


# ---------------------------------------------------------------------------
# Voie 3 : tout le reste part en validation
# ---------------------------------------------------------------------------
def test_rapprochement_par_nom_seul_reste_a_valider():
    from bl_core import decision
    verdict = _decider(_infos(numero_bl="BL-NEUF", tiers="MOLEX FRANCE"),
                       auto_sans_desadv=True)
    assert verdict.automatique is False
    assert verdict.confiance == decision.CONFIANCE_NOM
    assert "raison sociale" in verdict.motif


def test_tiers_inconnu_reste_a_valider():
    from bl_core import decision
    verdict = _decider(_infos(numero_bl="BL-NEUF", tiers="SOCIETE FANTOME"),
                       auto_sans_desadv=True)
    assert verdict.automatique is False
    assert verdict.confiance == decision.CONFIANCE_AUCUNE
    assert "non identifié" in verdict.motif


def test_numero_illisible_bloque():
    verdict = _decider(_infos(code_tiers="S-000803", tiers="MOLEX"),
                       desadv_pour_numero=lambda num: "S-000803 : MOLEX FRANCE")
    assert verdict.automatique is False
    assert "illisible" in verdict.motif


def test_numero_deja_pris_bloque():
    """Deuxième envoi du même scan, ou erreur de lecture : jamais de doublon
    créé en silence."""
    verdict = _decider(_infos(numero_bl="8402002398"),
                       numero_disponible=lambda num: False,
                       desadv_pour_numero=lambda num: "S-000803 : MOLEX FRANCE")
    assert verdict.automatique is False
    assert "existe déjà" in verdict.motif


def test_base_indisponible_ne_cree_rien():
    """Si le contrôle d'unicité échoue, on ne crée RIEN à l'aveugle."""
    def boum(numero):
        raise ConnectionError("Lakebase injoignable")

    verdict = _decider(_infos(numero_bl="BL-1"), numero_disponible=boum,
                       desadv_pour_numero=lambda num: "S-000803 : MOLEX FRANCE")
    assert verdict.automatique is False
    assert "ConnectionError" in verdict.motif


def test_desadv_indisponible_bascule_en_validation_sans_planter():
    """Une panne de lecture DESADV ne doit pas faire échouer le traitement :
    le scan part simplement en validation."""
    def boum(numero):
        raise TimeoutError("requête trop longue")

    verdict = _decider(_infos(numero_bl="BL-1", code_tiers="S-000803",
                              tiers="MOLEX"), desadv_pour_numero=boum)
    assert verdict.automatique is False


# ---------------------------------------------------------------------------
# Champs dérivés
# ---------------------------------------------------------------------------
def test_date_de_repli_sur_la_reception_du_scan():
    verdict = _decider(_infos(numero_bl="BL-1"),
                       desadv_pour_numero=lambda num: "S-000803 : MOLEX FRANCE")
    assert verdict.champs["date_reception"] == RECU.date()
    assert verdict.champs["date_lue"] is False


def test_les_champs_sont_toujours_prepares_meme_en_validation():
    """L'écran de validation doit pouvoir pré-remplir même quand la décision
    est « à valider »."""
    verdict = _decider(_infos(numero_bl="BL-1", tiers="MOLEX FRANCE"))
    assert verdict.automatique is False
    for champ in ("numero", "fournisseur", "date_reception"):
        assert champ in verdict.champs, champ
    # Plage horaire, quai et commentaire ne font plus partie d'un BL.
    for retire in ("plage_horaire", "quai", "commentaire"):
        assert retire not in verdict.champs, retire


# ---------------------------------------------------------------------------
# La commande : une aide à l'identification, jamais un substitut à l'avis
# ---------------------------------------------------------------------------
MOLEX = "S-000803 : MOLEX FRANCE"
ROSENBERGER = "S-000178 : ROSENBERGER HOCHFREQUENZTECHNIK"


def _erp(commandes):
    """Doublure de `repository.chercher_commande`."""
    return lambda texte: commandes.get(texte.strip().upper())


def test_la_commande_designe_le_tiers_quand_le_bordereau_ne_le_dit_pas():
    from bl_core import decision
    verdict = _decider(
        _infos(numero_bl="BL-1", commande="po-1026035228"),
        commande_connue=_erp({"PO-1026035228": {"commande": "035228", "tiers": MOLEX}}))
    assert verdict.automatique is False                    # pas d'avis : on demande
    assert verdict.confiance == decision.CONFIANCE_COMMANDE
    assert verdict.champs["fournisseur"] == MOLEX
    assert verdict.champs["commande"] == "035228"          # forme de l'ERP
    assert verdict.champs["commande_erp"] is True
    # Commande ponctuelle d'achat : aucun avis ne viendra, et on le dit.
    assert "n'est pas une commande ouverte" in verdict.motif


def test_commande_ouverte_sans_avis_le_motif_attend_l_avis():
    verdict = _decider(
        _infos(numero_bl="BL-1", commande="CO-000012"),
        commande_connue=_erp({"CO-000012": {"commande": "CO-000012", "tiers": MOLEX}}))
    assert verdict.automatique is False
    assert "Aucun avis d'expédition pour « BL-1 »" in verdict.motif


def test_la_commande_cree_si_l_option_est_activee():
    from bl_core import decision
    verdict = _decider(
        _infos(numero_bl="BL-1", commande="035228", date="2026-07-27"),
        commande_connue=_erp({"035228": {"commande": "035228", "tiers": MOLEX}}),
        auto_sans_desadv=True)
    assert verdict.automatique is True
    assert verdict.confiance == decision.CONFIANCE_COMMANDE


def test_commande_et_tiers_lu_en_desaccord_restent_a_valider():
    """Le code tiers dit Rosenberger, la commande est passée chez Molex : même
    avec la création sans avis activée, un humain tranche."""
    verdict = _decider(
        _infos(numero_bl="BL-1", code_tiers="S-000178", commande="035228",
               date="2026-07-27"),
        commande_connue=_erp({"035228": {"commande": "035228", "tiers": MOLEX}}),
        auto_sans_desadv=True)
    assert verdict.automatique is False
    assert "est passée chez « S-000803 : MOLEX FRANCE »" in verdict.motif
    assert verdict.champs["fournisseur"] == ROSENBERGER     # la lecture est conservée
    assert "ecart_commande" in verdict.champs


def test_commande_et_raison_sociale_concordantes_valent_un_code():
    from bl_core import decision
    verdict = _decider(
        _infos(numero_bl="BL-1", tiers="Molex France", commande="035228",
               date="2026-07-27"),
        commande_connue=_erp({"035228": {"commande": "035228", "tiers": MOLEX}}),
        auto_sans_desadv=True)
    assert verdict.automatique is True
    assert verdict.confiance == decision.CONFIANCE_COMMANDE


def test_l_avis_d_expedition_prime_sur_la_commande_lue():
    """L'avis fait foi pour le tiers ET pour la commande ; un désaccord entre
    le scan et la commande lue ne bloque plus."""
    from bl_core import decision
    verdict = _decider(
        _infos(numero_bl="BL-1", code_tiers="S-000178", commande="035228"),
        commande_connue=_erp({"035228": {"commande": "035228", "tiers": ROSENBERGER}}),
        desadv_pour_numero=lambda num: MOLEX,
        commande_desadv=lambda num: "CO-000012")
    assert verdict.automatique is True
    assert verdict.confiance == decision.CONFIANCE_DESADV
    assert verdict.champs["fournisseur"] == MOLEX
    assert verdict.champs["commande"] == "CO-000012"
    assert verdict.champs["commande_erp"] is True
    assert "ecart_commande" not in verdict.champs


def test_commande_inconnue_de_l_erp_n_identifie_rien():
    verdict = _decider(
        _infos(numero_bl="BL-1", commande="ABC-42"), commande_connue=_erp({}))
    assert verdict.automatique is False
    assert verdict.champs["fournisseur"] == ""
    assert verdict.champs["commande"] == "ABC-42"          # gardée pour le formulaire
    assert verdict.champs["commande_erp"] is False


def test_commande_dont_le_tiers_est_hors_referentiel_ou_base_en_panne():
    def en_panne(texte):
        raise RuntimeError("base indisponible")
    for recherche in (_erp({"035228": {"commande": "035228", "tiers": "S-9 : INCONNU"}}),
                      _erp({"035228": {"commande": "035228", "tiers": None}}), en_panne):
        verdict = _decider(_infos(numero_bl="BL-1", commande="035228"),
                           commande_connue=recherche)
        assert verdict.automatique is False
        assert verdict.champs["fournisseur"] == ""


def test_avis_attendu_selon_le_sens_et_la_commande():
    from bl_core.validation import avis_attendu, norme_commande
    assert norme_commande(" po-1026 035228 ") == "PO1026035228"
    assert avis_attendu("ACHAT", "CO-000012") and avis_attendu("ACHAT", "co000012")
    assert not avis_attendu("ACHAT", "035228")
    assert not avis_attendu("ACHAT", "R01362")
    assert avis_attendu("ACHAT", "") and avis_attendu("ACHAT", None)   # inconnue
    assert avis_attendu("VENTE", "NPEM-000062") and avis_attendu("VENTE", "PCO-000002")


def test_le_modele_est_interroge_sur_la_commande():
    from bl_core import extraction
    assert "commande" in extraction.CHAMPS_ATTENDUS
    achat, vente = extraction._prompt("fournisseur"), extraction._prompt("client")
    assert '"commande"' in achat and "CO-000123" in achat and "PO-1026035228" in achat
    assert "NPEM-000123" in vente and "PCO-000012" in vente
    assert extraction._parser_json('{"numero_bl": "X", "commande": " CO-1 "}')[
        "commande"] == "CO-1"


def test_le_referentiel_reconnait_la_commande_et_y_cherche_le_numero():
    """Rapprochement du numéro de BL : la commande reconnue ramène sa forme
    ERP et ses avis d'expédition, liste la plus courte où chercher."""
    from bl_core import extraction
    ref = extraction.Referentiel(
        tiers=TIERS,
        commande_connue=lambda t: {"commande": "CO-000012", "tiers": MOLEX}
        if "12" in t else None,
        bls_pour_commande=lambda c: ["8402002398"] if c == "CO-000012" else [])
    assert ref.commande("co 12") == {"commande": "CO-000012", "tiers": MOLEX}
    assert ref.commande("") is None and ref.commande("zzz") is None
    assert ref.bls_pour_commande("CO-000012") == ["8402002398"]
    assert extraction.Referentiel(tiers=TIERS).commande("CO-000012") is None

    def casse(_):
        raise RuntimeError("panne")
    assert extraction.Referentiel(commande_connue=casse).commande("X-1") is None


# ---------------------------------------------------------------------------
# Sens du flux d'après l'alias destinataire
# ---------------------------------------------------------------------------
def test_sens_deduit_de_lalias():
    """Logique pure, dans bl_core : testable sans le SDK Databricks."""
    from bl_core.decision import sens_du_destinataire
    assert sens_du_destinataire(
        ["scans-bl-reception@emotors.com"], "reception", "expedition") == "ACHAT"
    assert sens_du_destinataire(
        ["scans-bl-expedition@emotors.com"], "reception", "expedition") == "VENTE"
    # Alias inconnu : None -> le scan est rejeté plutôt que rangé au hasard.
    assert sens_du_destinataire(
        ["autre@emotors.com"], "reception", "expedition") is None
    # Casse indifférente, et un destinataire en copie ne perturbe pas.
    assert sens_du_destinataire(
        ["Direction@emotors.com", "SCANS-BL-Reception@emotors.com"],
        "reception", "expedition") == "ACHAT"


def test_sens_recupere_dans_les_entetes_quand_exchange_reecrit():
    """Cas RÉEL : Exchange résout l'alias vers l'adresse principale dans le
    destinataire (« scans-bl@ »), mais le destinataire d'enveloppe survit dans
    la clause « for » d'une ligne Received. Le fragment doit y être retrouvé."""
    from bl_core.decision import sens_du_destinataire
    destinataire_reecrit = "scans-bl@themachineye.onmicrosoft.com"
    entete_received = ("from mail.example.com by outlook.office365.com "
                       "for <scans-bl-reception@themachineye.onmicrosoft.com>; "
                       "wed, 30 jul 2026 07:25:00 +0000")
    signaux = [destinataire_reecrit, "TR: LETS GO", entete_received]
    assert sens_du_destinataire(signaux, "reception", "expedition") == "ACHAT"


def test_sens_recupere_dans_le_sujet():
    """Repli copieur : le multifonction met « RECEPTION » dans le sujet."""
    from bl_core.decision import sens_du_destinataire
    signaux = ["scans-bl@x", "RECEPTION quai 12", ""]
    assert sens_du_destinataire(signaux, "reception", "expedition") == "ACHAT"


def test_sens_ambigu_rejete_plutot_que_devine():
    """Les deux fragments présents (chaîne de transfert) : on n'invente pas un
    sens, on écarte — une erreur de sens coûte cher à rattraper."""
    from bl_core.decision import sens_du_destinataire
    signaux = ["scans-bl@x", "Fwd: reception ET expedition", ""]
    assert sens_du_destinataire(signaux, "reception", "expedition") is None


def test_sens_none_si_rien_ne_ressort():
    from bl_core.decision import sens_du_destinataire
    assert sens_du_destinataire(
        ["scans-bl@x", "TR: LETS GO", ""], "reception", "expedition") is None


def test_la_commande_evite_un_second_appel_au_modele(monkeypatch):
    """Tiers non lu, numéro de BL tronqué — mais la commande est connue : son
    tiers et ses avis d'expédition suffisent, sans resoumettre le bordereau au
    modèle avec toute la liste des tiers."""
    import types

    from bl_core import extraction
    if "databricks.sdk" not in sys.modules:
        paquet = types.ModuleType("databricks")
        sdk = types.ModuleType("databricks.sdk")
        sdk.WorkspaceClient = object
        monkeypatch.setitem(sys.modules, "databricks", paquet)
        monkeypatch.setitem(sys.modules, "databricks.sdk", sdk)
    else:
        monkeypatch.setattr(sys.modules["databricks.sdk"], "WorkspaceClient",
                            lambda *a, **k: object(), raising=False)
    appels = []

    def faux_appel(client, pages, prompt):
        appels.append(prompt)
        return {**{c: "" for c in extraction.CHAMPS_ATTENDUS},
                "numero_bl": "840200239", "commande": "co 12"}

    monkeypatch.setattr(extraction, "_appel", faux_appel)
    monkeypatch.setattr(extraction, "endpoint_configure", lambda: True)
    referentiel = extraction.Referentiel(
        tiers=TIERS,
        bls_pour_tiers=lambda nom: ["AUTRE-1"],
        commande_connue=lambda t: {"commande": "CO-000012", "tiers": MOLEX},
        bls_pour_commande=lambda c: ["8402002398"])
    infos = extraction.extraire_infos_bl([b"page"], "fournisseur", referentiel)
    assert len(appels) == 1
    assert infos["numero_bl"] == "8402002398"      # numéro de l'avis de la commande
    assert infos["commande"] == "CO-000012"        # forme de l'ERP


def test_le_suffixe_de_livraison_d_une_commande_po_est_ignore():
    """Sur les bordereaux, la commande PO est souvent suivie de -1, -2, -3… :
    ce suffixe n'existe pas dans l'ERP."""
    from bl_core.validation import commande_sans_suffixe as sans
    assert sans("PO-1026035228-1") == "PO-1026035228"
    assert sans("po 1026035228 - 12") == "po 1026035228"
    assert sans("PO1026035228/2") == "PO1026035228"
    assert sans(" PO-1026035228 ") == "PO-1026035228"          # rien à retirer
    assert sans("PO-1026035228-123") == "PO-1026035228-123"    # pas un suffixe
    # Hors PO, une saisie n'est jamais modifiée…
    for intacte in ("CO-000012", "CO-000012-1", "035228-1", "NPEM-000062", "R01362"):
        assert sans(intacte) == intacte
    # … mais la recherche dans l'ERP, elle, retente sans le suffixe.
    assert sans("035228-1", tout_numero=True) == "035228"
    assert sans("1026035228-3", tout_numero=True) == "1026035228"
    assert sans("CO-000012", tout_numero=True) == "CO-000012"
    assert sans("NPEM-000062", tout_numero=True) == "NPEM-000062"
    assert sans(None) == "" and sans("") == ""


def test_une_commande_po_inconnue_est_gardee_sans_son_suffixe():
    verdict = _decider(_infos(numero_bl="BL-1", commande="PO-1099999999-2"),
                       commande_connue=_erp({}))
    assert verdict.champs["commande"] == "PO-1099999999"
    assert verdict.champs["commande_erp"] is False
