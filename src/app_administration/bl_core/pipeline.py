"""Le pipeline de scan : relève de la boîte, puis analyse de la file.

Ce module contient TOUTE la logique des deux étapes. Il est appelé par :

* les jobs Lakeflow `ingestion_scans` et `traitement_scans` (planifiés) ;
* l'application, quand un administrateur lance la relève ou l'analyse à la
  demande (Pipeline ▸ Scans reçus).

Les deux chemins exécutent donc exactement le même code, avec les mêmes
réglages (`config.get_settings()`, alimenté par Gestion ▸ Paramètres).

Aucune dépendance à Streamlit ni à `dbutils` : le secret de la boîte est passé
en argument par l'appelant, qui sait où le lire.
"""

from __future__ import annotations

import base64
import datetime
import logging
import types
import uuid
from typing import Callable, Optional

from . import decision, extraction, graph_mail, repository, scan_pdf, segmentation
from .config import get_settings

logger = logging.getLogger("bl.pipeline")

# Acteur porté par les BL créés sans intervention et par les écritures
# automatiques : distingue sans ambiguïté ce qui vient du pipeline.
ACTEUR = "pipeline:scan"

Progression = Optional[Callable[[str], None]]


def _dire(progression: Progression, texte: str) -> None:
    if progression is not None:
        try:
            progression(texte)
        except Exception:                      # l'affichage ne casse jamais le traitement
            pass


def modules_reels() -> tuple:
    """Les modules métier, dans l'ordre attendu par les fonctions ci-dessous.
    Les tests y substituent des doublures."""
    return (decision, extraction, repository, scan_pdf, segmentation)


def options_decoupage() -> types.SimpleNamespace:
    """Réglages du découpage en vigueur."""
    s = get_settings()
    return types.SimpleNamespace(
        multi_bl=s.scan_multi_bl, multi_bl_auto=s.scan_multi_bl_auto,
        max_pages_bl=s.scan_max_pages)


# ===========================================================================
# 1. RELÈVE DE LA BOÎTE DE SCAN
# ===========================================================================
def lire_secret_boite() -> str:
    """Secret de l'application Entra, lu dans le secret scope Databricks avec
    l'identité du processus (service principal de l'application).

    Les jobs, eux, le lisent par `dbutils.secrets` et le passent directement à
    `relever_boite`."""
    s = get_settings()
    try:
        from databricks.sdk import WorkspaceClient
        reponse = WorkspaceClient().secrets.get_secret(
            scope=s.secret_scope, key=s.secret_cle_client)
        return base64.b64decode(reponse.value).decode("utf-8").strip()
    except Exception as exc:
        raise RuntimeError(
            f"Le secret « {s.secret_cle_client} » du scope « {s.secret_scope} » "
            "n'est pas lisible par l'application. Donnez-lui le droit de "
            "lecture : page de l'app ▸ Edit ▸ Resources ▸ Add resource ▸ "
            f"Secret (scope {s.secret_scope}, clé {s.secret_cle_client}, "
            f"Can read). Détail : {type(exc).__name__} : {exc}") from exc


def _horodatage(iso: str) -> datetime.datetime:
    """Horodatage Graph (ISO 8601 UTC) vers datetime conscient du fuseau."""
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except Exception:
        return datetime.datetime.now(datetime.timezone.utc)


def relever_boite(secret: str, progression: Progression = None,
                  boite=None) -> dict:
    """Relève les messages non lus et dépose chaque PDF dans la file.

    Renvoie les compteurs de la relève et, sous `motifs_rejet`, la raison de
    chaque message ou pièce écartée. `boite` permet d'injecter une doublure."""
    s = get_settings()
    for nom, valeur in (("identifiant du tenant", s.graph_tenant_id),
                        ("identifiant de l'application", s.graph_client_id),
                        ("adresse de la boîte", s.scan_boite)):
        if not valeur and boite is None:
            raise ValueError(
                f"Boîte de scan non configurée ({nom} manquant). Renseignez la "
                "connexion dans Gestion ▸ Paramètres, ou lancez une fois le "
                "job « ingestion_scans » : il la transmet à l'application.")
    if boite is None:
        boite = graph_mail.BoiteMail(
            tenant_id=s.graph_tenant_id, client_id=s.graph_client_id,
            client_secret=secret, boite=s.scan_boite)

    expediteurs = s.scan_expediteurs_autorises
    max_pages = s.scan_max_pages_lot
    metriques = {"messages": 0, "scans": 0, "doublons": 0, "rejetes": 0,
                 "sans_piece_jointe": 0}
    motifs_rejet: list[str] = []

    for message in boite.messages_non_lus(limite=s.scan_max_messages):
        metriques["messages"] += 1
        _dire(progression, f"Message {metriques['messages']} : "
                           f"{message.objet or '(sans objet)'}")
        rejets = []

        # --- Contrôle de l'expéditeur ------------------------------------
        if expediteurs and message.expediteur not in expediteurs:
            rejets.append(f"expéditeur non autorisé ({message.expediteur})")

        # --- Sens du flux -------------------------------------------------
        # Exchange résout l'alias vers l'adresse principale dans le champ
        # destinataire : on cherche donc le fragment aussi dans le sujet et
        # dans les en-têtes de routage, où le destinataire d'enveloppe survit.
        entetes = boite.texte_routage(message.id)
        signaux = [*message.destinataires, message.objet, entetes]
        sens = decision.sens_du_destinataire(
            signaux, s.scan_alias_achat, s.scan_alias_vente)
        if sens is None:
            vus = ", ".join(message.destinataires) or "(aucun)"
            rejets.append(
                f"sens indéterminé — destinataires vus : [{vus}], "
                f"sujet : « {message.objet} », en-têtes de routage : "
                f"{'oui' if entetes else 'illisibles'} "
                f"(alias attendus : « {s.scan_alias_achat} » / "
                f"« {s.scan_alias_vente} »)")

        if rejets:
            metriques["rejetes"] += 1
            motifs_rejet.append(f"{message.objet or message.id} : "
                                + " ; ".join(rejets))
            logger.warning("Message rejeté — %s", " ; ".join(rejets))
            boite.marquer_lu(message.id)
            boite.deplacer(message.id, s.scan_dossier_rejetes)
            continue

        # --- Pièces jointes PDF -------------------------------------------
        pieces = boite.pieces_jointes(message.id, extensions=(".pdf",),
                                      taille_max=s.scan_max_octets_pdf)
        if not pieces:
            metriques["sans_piece_jointe"] += 1
            motifs_rejet.append(f"{message.objet or message.id} : aucun PDF "
                                "exploitable en pièce jointe")
            logger.warning("Message sans PDF exploitable : %s", message.objet)
            boite.marquer_lu(message.id)
            boite.deplacer(message.id, s.scan_dossier_rejetes)
            continue

        recu_le = _horodatage(message.recu_le)
        insere = 0
        for index, piece in enumerate(pieces):
            # Un mail peut porter plusieurs PDF (copieur configuré en
            # « un fichier par page », ou envoi groupé) : chacun devient un
            # scan distinct, avec une clé d'idempotence dérivée.
            cle = (message.internet_message_id if len(pieces) == 1
                   else f"{message.internet_message_id}#{index}")

            if not piece.contenu.startswith(b"%PDF-"):
                metriques["rejetes"] += 1
                motifs_rejet.append(f"{piece.nom} : ce n'est pas un PDF "
                                    "(octets d'en-tête invalides)")
                continue
            try:
                nb_pages = scan_pdf.compter_pages(piece.contenu)
            except Exception as exc:
                metriques["rejetes"] += 1
                motifs_rejet.append(f"{piece.nom} : PDF illisible ({exc})")
                continue
            if nb_pages > max_pages:
                metriques["rejetes"] += 1
                motifs_rejet.append(
                    f"{piece.nom} : {nb_pages} pages, au-delà de la limite "
                    f"de {max_pages} pages par scan. Scanner la pile en "
                    "deux fois.")
                continue

            scan_id = repository.enregistrer_scan(
                message_id=cle, source="MAIL", expediteur=message.expediteur,
                destinataire=", ".join(message.destinataires),
                objet=message.objet, nom_fichier=piece.nom,
                contenu=piece.contenu, nb_pages=nb_pages, sens=sens,
                recu_le=recu_le)
            if scan_id is None:
                metriques["doublons"] += 1
                logger.info("Scan déjà ingéré (idempotence) : %s", cle)
            else:
                metriques["scans"] += 1
                insere += 1
                logger.info("Scan %d ingéré : %s, %d page(s), sens %s",
                            scan_id, piece.nom, nb_pages, sens)

        # Rangement APRÈS insertion : si le traitement meurt avant, la relève
        # suivante retrouve le message et l'idempotence évite le doublon.
        boite.marquer_lu(message.id)
        boite.deplacer(message.id, s.scan_dossier_traites if insere
                       else s.scan_dossier_rejetes)

    if motifs_rejet:
        # Les rejets sont journalisés mais ne font PAS échouer la relève : un
        # scan mal formé ne doit pas masquer une relève par ailleurs réussie.
        logger.warning("Scans écartés (%d) : %s", len(motifs_rejet),
                       " | ".join(motifs_rejet[:20]))
    return {**metriques, "motifs_rejet": motifs_rejet}


# ===========================================================================
# 2. ANALYSE DE LA FILE
# ===========================================================================
def decouper_lot(scan: dict, pages: list, modules, options,
                 toujours_confirmer: bool = False):
    """Découpe un scan reçu du copieur. Renvoie `(statut, meta)`.

    * `statut` non vide : le sort du scan est réglé ici — lot réparti en
      scans fils (DECOUPE) ou envoyé en confirmation humaine (A_DECOUPER) ;
    * `statut` vide : c'est UN bordereau, le traitement continue comme avant.
      `meta` indique alors les pages à ne pas lire comme des pages de BL
      (annexes, versos blancs) et les avertissements éventuels.

    `toujours_confirmer` : la proposition est soumise à un gestionnaire même
    si elle est sans doute — c'est le cas d'une relance demandée à la main.
    """
    _decision, extraction, repository, scan_pdf, segmentation = modules
    scan_id = int(scan["id"])
    fiches = segmentation.ficher_lot(
        pages, lire_page=extraction.ficher_page, est_blanche=scan_pdf.est_blanche)
    lisibles = [f for f in fiches if f.type != segmentation.TYPE_BLANCHE]
    if lisibles and all(f.type == segmentation.TYPE_ILLISIBLE for f in lisibles):
        # Modèle indisponible sur toutes les pages : on ne sait rien du lot.
        # Repli sur le comportement d'origine plutôt que d'envoyer chaque scan
        # en confirmation de découpage.
        logger.warning("Scan %d : aucune page analysée, découpage ignoré.",
                       scan_id)
        return "", {}

    decoupage = segmentation.decouper(fiches, max_pages_bl=options.max_pages_bl)
    trace = decoupage.vers_json(fiches)

    if decoupage.sur and not decoupage.multi and not toujours_confirmer:
        repository.enregistrer_decoupage(scan_id, trace, nb_pages=len(pages))
        segment = decoupage.segments[0] if decoupage.segments else None
        return "", {
            "annexes": sorted(set(decoupage.ecartees)
                              | set(segment.annexes if segment else [])),
            "avertissements": list(segment.avertissements) if segment else [],
        }

    if decoupage.sur and options.multi_bl_auto and not toujours_confirmer:
        charges = segmentation.charges_segments(
            decoupage, lambda index: scan_pdf.extraire_pages(scan["contenu"], index))
        repository.creer_segments(scan_id, charges, ACTEUR, trace)
        logger.info("Scan %d : lot de %d pages découpé en %d bordereaux (%s)",
                    scan_id, len(pages), len(charges),
                    ", ".join(s.etendue() for s in decoupage.segments))
        return repository.STATUT_SCAN_DECOUPE, {}

    if decoupage.incertitudes:
        motif = " ".join(decoupage.incertitudes)
    elif toujours_confirmer:
        motif = (f"Nouvelle proposition de découpage : "
                 f"{len(decoupage.segments)} bordereau(x). À confirmer.")
    else:
        motif = (f"Lot de {len(decoupage.segments)} bordereaux : confirmation "
                 "demandée (découpage automatique des lots désactivé).")
    repository.enregistrer_decoupage(
        scan_id, trace, statut=repository.STATUT_SCAN_A_DECOUPER, motif=motif,
        nb_pages=len(pages))
    logger.info("Scan %d : découpage à confirmer — %s", scan_id, motif)
    return repository.STATUT_SCAN_A_DECOUPER, {}


def _decider(decision, repository, infos: dict, sens: str, type_operation: str,
             tiers_connus: list, recu_le):
    """La règle de décision, branchée sur la base. Commune à l'analyse d'un
    scan et au rattrapage : les deux appliquent exactement la même règle."""
    return decision.decider(
        infos, sens, type_operation, tiers_connus, recu_le,
        desadv_pour_numero=lambda num: repository.fournisseur_pour_bl(num, sens),
        numero_disponible=lambda num: repository.numero_bl_disponible(
            num, type_operation),
        auto_sans_desadv=get_settings().scan_auto_sans_desadv,
        commande_connue=lambda texte: repository.chercher_commande(texte, sens),
        commande_desadv=lambda num: repository.commande_du_desadv(num, sens))


def _trace(infos: dict, verdict) -> dict:
    """Ce qui est conservé avec le scan : la lecture, puis les valeurs retenues."""
    return {**infos, **{cle: str(val) for cle, val in verdict.champs.items()}}


def _commande_attestee(champs: dict) -> str:
    """Commande portée sur un BL créé sans intervention : uniquement si l'ERP
    la connaît. Une commande simplement lue sur le scan attend un regard."""
    return str(champs.get("commande") or "") if champs.get("commande_erp") else ""


def traiter_un_scan(scan: dict, modules, dpi: int, options=None) -> str:
    """Analyse et conclut un scan. Renvoie le statut appliqué.

    Chaque scan est traité indépendamment : une exception ici ne concerne que
    ce scan, qui repart en ERREUR et pourra être rejoué."""
    decision, extraction, repository, scan_pdf, segmentation = modules
    options = options or options_decoupage()
    scan_id = int(scan["id"])
    sens = scan["sens"]
    est_vente = sens == repository.SENS_VENTE
    type_operation = (repository.TYPE_EXPEDITION if est_vente
                      else repository.TYPE_RECEPTION)
    type_tiers = (repository.TIERS_CLIENT if est_vente
                  else repository.TIERS_FOURNISSEUR)
    tiers_libelle = "client" if est_vente else "fournisseur"

    # --- 1. PDF -> images ------------------------------------------------
    pages = scan_pdf.rasteriser(scan["contenu"], dpi=dpi)

    # --- 1 bis. Un bordereau, ou une pile de bordereaux ? -----------------
    # Un scan fils est déjà un groupe : il ne se redécoupe pas. Sans modèle,
    # aucune page ne peut être lue : le scan est traité comme un seul BL.
    est_groupe = scan.get("id_parent") is not None
    meta = dict(scan.get("decoupage") or {}) if est_groupe else {}
    if (options.multi_bl and not est_groupe and len(pages) > 1
            and extraction.endpoint_configure()):
        statut_lot, meta = decouper_lot(scan, pages, modules, options)
        if statut_lot:
            return statut_lot
    # Les annexes restent attachées au BL, mais ne sont pas lues comme des
    # pages de bordereau.
    pages_bl = segmentation.pages_a_analyser(pages, meta)
    avertissements = [str(a) for a in meta.get("avertissements") or []]

    # --- 2. Extraction, avec le même référentiel que la validation ---------
    tiers_connus = repository.lister_tiers(type_tiers)
    try:
        adresses = repository.adresses_par_tiers()
    except Exception:
        adresses = {}
    referentiel = extraction.Referentiel(
        tiers=tiers_connus,
        bls_pour_tiers=lambda nom: repository.bls_desadv_pour_tiers(nom, sens),
        adresses=adresses,
        commande_connue=lambda texte: repository.chercher_commande(texte, sens),
        bls_pour_commande=lambda c: repository.bls_desadv_pour_commande(c, sens))

    if extraction.endpoint_configure():
        infos = extraction.extraire_infos_bl(pages_bl, tiers_libelle, referentiel)
    else:
        # Sans modèle, tout part en validation humaine : le pipeline reste
        # utilisable, il ne pré-remplit simplement rien.
        infos = {champ: "" for champ in extraction.CHAMPS_ATTENDUS}
        logger.warning("Aucun endpoint LLM : scan %d envoyé en validation "
                       "sans pré-remplissage.", scan_id)

    # --- 3. Décision ------------------------------------------------------
    verdict = _decider(decision, repository, infos, sens, type_operation,
                       tiers_connus, scan["recu_le"])

    trace = _trace(infos, verdict)
    if avertissements:
        trace["avertissements_decoupage"] = avertissements

    if not verdict.automatique:
        motif = " ".join([verdict.motif, *avertissements]).strip()
        repository.cloturer_scan(
            scan_id, repository.STATUT_SCAN_A_VALIDER,
            confiance=verdict.confiance, motif=motif,
            extraction_json=trace, nb_pages=len(pages))
        logger.info("Scan %d en validation humaine : %s", scan_id, motif)
        return repository.STATUT_SCAN_A_VALIDER

    # --- 4. Création automatique ------------------------------------------
    champs = verdict.champs
    id_bl = str(uuid.uuid4())
    repository.creer_bl_depuis_scan(
        id_bl=id_bl, numero_bl=champs["numero"],
        nom_fournisseur=champs["fournisseur"],
        type_operation=type_operation, utilisateur=ACTEUR, pages=pages,
        origine="SCAN_AUTO", date_reception=champs["date_reception"],
        commande=_commande_attestee(champs))
    repository.cloturer_scan(
        scan_id, repository.STATUT_SCAN_AUTO, confiance=verdict.confiance,
        extraction_json=trace, id_bl=id_bl, nb_pages=len(pages),
        traite_par=ACTEUR)
    logger.info("Scan %d : BL %s créé automatiquement (confiance %s)",
                scan_id, champs["numero"], verdict.confiance)
    return repository.STATUT_SCAN_AUTO


def traiter_la_file(repository, modules, dpi: int, max_scans: int,
                    taille_lot: int = 10, progression: Progression = None) -> dict:
    """Vide la file par petits paquets, dans la limite de `max_scans`.

    La file est relue après chaque paquet : les bordereaux issus d'un lot
    découpé à l'instant y entrent à l'état RECU et sont donc analysés dans la
    MÊME exécution, sans attendre le passage suivant."""
    metriques = {"scans": 0, "crees_auto": 0, "a_valider": 0,
                 "lots_decoupes": 0, "lots_a_decouper": 0, "erreurs": 0}
    compteur = {repository.STATUT_SCAN_AUTO: "crees_auto",
                repository.STATUT_SCAN_A_VALIDER: "a_valider",
                repository.STATUT_SCAN_DECOUPE: "lots_decoupes",
                repository.STATUT_SCAN_A_DECOUPER: "lots_a_decouper"}
    restant = max_scans
    while restant > 0:
        scans = repository.prendre_scans_a_analyser(limite=min(restant, taille_lot))
        if not scans:
            break
        restant -= len(scans)
        for scan in scans:
            metriques["scans"] += 1
            _dire(progression, f"Analyse du scan {metriques['scans']} : "
                               f"{scan.get('nom_fichier') or scan.get('id')}")
            try:
                statut = traiter_un_scan(scan, modules, dpi)
                metriques[compteur.get(statut, "a_valider")] += 1
            except Exception as exc:
                # Le scan repart en ERREUR : visible dans la vue Scans reçus,
                # et rejouable après correction (référentiel, endpoint, PDF).
                metriques["erreurs"] += 1
                logger.exception("Traitement du scan %s en échec", scan.get("id"))
                try:
                    repository.cloturer_scan(
                        int(scan["id"]), repository.STATUT_SCAN_ERREUR,
                        erreur=f"{type(exc).__name__} : {exc}")
                except Exception:
                    logger.exception("Impossible de tracer l'échec du scan %s",
                                     scan.get("id"))
    return metriques


def analyser_la_file(progression: Progression = None,
                     max_scans: Optional[int] = None) -> dict:
    """Analyse les scans en attente avec les réglages en vigueur, puis
    rattrape les scans à valider dont l'avis d'expédition est arrivé."""
    s = get_settings()
    repository.verifier_schema_multi_bl()
    metriques = traiter_la_file(repository, modules_reels(), s.scan_dpi,
                                max_scans or s.scan_max_scans,
                                progression=progression)
    rattrapage = rattraper_validations(progression=progression)
    metriques["rattrapes"] = rattrapage["rattrapes"]
    metriques["erreurs_rattrapage"] = rattrapage["erreurs"]
    return metriques


# ===========================================================================
# 2 bis. RATTRAPAGE DES SCANS À VALIDER
# ===========================================================================
# Un scan part en validation à l'instant t1 parce qu'aucun avis d'expédition
# ne porte son numéro. À t2 l'avis est arrivé dans l'ERP : la même règle de
# décision conclurait à une création automatique. Le rattrapage la rejoue sur
# la lecture DÉJÀ enregistrée — aucun appel au modèle — pour les seuls scans
# dont le numéro correspond désormais à un avis.
def rattraper_un_scan(scan_id: int, modules, dpi: int) -> bool:
    """Rejoue la décision sur un scan à valider. Renvoie True si le BL a été
    créé ; False si le scan doit rester en validation (il est alors intact).

    Le BL n'est créé que si l'avis d'expédition le justifie (confiance
    « desadv ») : le rattrapage n'applique aucune autre voie de création
    automatique, même si un réglage a changé depuis l'analyse."""
    decision, _extraction, repository, scan_pdf, _segmentation = modules
    scan = repository.telecharger_scan(scan_id)
    if (scan is None or scan.get("statut") != repository.STATUT_SCAN_A_VALIDER
            or scan.get("id_bl")):
        return False
    infos = scan.get("extraction") or {}
    if isinstance(infos, str):
        import json
        infos = json.loads(infos or "{}")
    infos = {cle: ("" if valeur is None else str(valeur))
             for cle, valeur in dict(infos).items()}
    sens = scan["sens"]
    est_vente = sens == repository.SENS_VENTE
    type_operation = (repository.TYPE_EXPEDITION if est_vente
                      else repository.TYPE_RECEPTION)
    tiers_connus = repository.lister_tiers(
        repository.TIERS_CLIENT if est_vente else repository.TIERS_FOURNISSEUR)
    verdict = _decider(decision, repository, infos, sens, type_operation,
                       tiers_connus, scan["recu_le"])
    if not (verdict.automatique and verdict.confiance == decision.CONFIANCE_DESADV):
        return False

    pages = scan_pdf.rasteriser(scan["contenu"], dpi=dpi)
    champs = verdict.champs
    id_bl = str(uuid.uuid4())
    repository.creer_bl_depuis_scan(
        id_bl=id_bl, numero_bl=champs["numero"],
        nom_fournisseur=champs["fournisseur"],
        type_operation=type_operation, utilisateur=ACTEUR, pages=pages,
        origine=repository.ORIGINE_RATTRAPE,
        date_reception=champs["date_reception"],
        commande=_commande_attestee(champs))
    repository.cloturer_scan(
        scan_id, repository.STATUT_SCAN_AUTO, confiance=verdict.confiance,
        motif="BL créé automatiquement à l'arrivée de l'avis d'expédition.",
        extraction_json=_trace(infos, verdict), id_bl=id_bl,
        nb_pages=len(pages), traite_par=ACTEUR)
    logger.info("Scan %d rattrapé : BL %s créé à l'arrivée de l'avis d'expédition",
                scan_id, champs["numero"])
    return True


def rattraper_validations(progression: Progression = None, limite: int = 50,
                          modules=None) -> dict:
    """Crée les BL des scans « à valider » dont l'avis d'expédition est arrivé
    depuis leur analyse. Appelé à la fin de l'analyse de la file et à la fin
    de la synchronisation ERP.

    Renvoie `{examines, rattrapes, erreurs}`. Une erreur sur un scan ne
    concerne que lui : il reste à valider, verrou libéré."""
    modules = modules or modules_reels()
    repository = modules[2]
    metriques = {"examines": 0, "rattrapes": 0, "erreurs": 0}
    try:
        # Les avis viennent peut-être d'être synchronisés : pas de cache.
        repository.vider_caches_referentiels()
    except Exception:
        pass
    dpi = get_settings().scan_dpi
    for sens in (repository.SENS_ACHAT, repository.SENS_VENTE):
        try:
            ids = repository.prendre_scans_a_rattraper(sens, ACTEUR, limite)
        except Exception:
            metriques["erreurs"] += 1
            logger.exception("Rattrapage %s : lecture de la file impossible", sens)
            continue
        if ids:
            _dire(progression, f"Rattrapage : {len(ids)} scan(s) à valider dont "
                               "l'avis d'expédition est arrivé…")
        for scan_id in ids:
            metriques["examines"] += 1
            cree = False
            try:
                cree = rattraper_un_scan(scan_id, modules, dpi)
            except Exception:
                metriques["erreurs"] += 1
                logger.exception("Rattrapage du scan %s en échec", scan_id)
            if cree:
                metriques["rattrapes"] += 1
            else:
                try:
                    repository.liberer_scan(scan_id)
                except Exception:
                    logger.exception("Verrou du scan %s non libéré", scan_id)
    if metriques["examines"]:
        logger.info("Rattrapage terminé : %s", metriques)
    return metriques


def reanalyser_lot(scan: dict, progression: Progression = None) -> str:
    """Relance la lecture page par page d'un lot et enregistre une NOUVELLE
    proposition de découpage, toujours soumise à confirmation.

    `scan` est la ligne complète du lot (avec son PDF), à l'état A_DECOUPER.
    Renvoie le motif de la nouvelle proposition ; lève RuntimeError si le
    modèle n'est pas disponible ou n'a lu aucune page."""
    if not extraction.endpoint_configure():
        raise RuntimeError("Aucun modèle d'analyse n'est configuré "
                           "(BL_LLM_ENDPOINT vide).")
    _dire(progression, "Préparation des pages…")
    pages = scan_pdf.rasteriser(scan["contenu"], dpi=get_settings().scan_dpi)
    _dire(progression, f"Lecture des {len(pages)} pages par le modèle…")
    statut, _meta = decouper_lot(scan, pages, modules_reels(),
                                 options_decoupage(), toujours_confirmer=True)
    if statut != repository.STATUT_SCAN_A_DECOUPER:
        raise RuntimeError("Le modèle n'a pu lire aucune page : la proposition "
                           "précédente est conservée.")
    return statut


# ===========================================================================
# 3. ACTUALISATION DES AVIS D'EXPÉDITION (synchronisation ERP)
# ===========================================================================
# La synchronisation lit l'ERP avec Spark : elle ne peut pas tourner dans
# l'application. Celle-ci DÉCLENCHE donc le job Lakeflow existant et suit son
# exécution. Le service principal de l'application doit avoir « Can manage
# run » sur ce job.
def _client_jobs():
    from databricks.sdk import WorkspaceClient
    return WorkspaceClient().jobs


def lancer_sync_erp(jobs=None) -> int:
    """Lance le job de synchronisation ERP. Renvoie l'identifiant de
    l'exécution. `jobs` permet d'injecter une doublure du client."""
    cible = get_settings().sync_job
    if not cible:
        raise RuntimeError("Aucun job de synchronisation n'est configuré "
                           "(Gestion ▸ Paramètres ▸ Synchronisation ERP).")
    jobs = jobs or _client_jobs()
    droit = ("Vérifiez que le service principal de l'application a le droit "
             "« Can manage run » sur ce job (page du job ▸ Permissions).")
    try:
        if cible.isdigit():
            job_id = int(cible)
        else:
            trouves = [j for j in jobs.list(name=cible)]
            if not trouves:
                raise RuntimeError(
                    f"Le job « {cible} » est introuvable ou invisible pour "
                    f"l'application. {droit}")
            if len(trouves) > 1:
                raise RuntimeError(
                    f"Plusieurs jobs s'appellent « {cible} » : indiquez "
                    "l'identifiant numérique du bon job dans Gestion ▸ "
                    "Paramètres ▸ Synchronisation ERP.")
            job_id = int(trouves[0].job_id)
        attente = jobs.run_now(job_id=job_id)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(
            f"Le job « {cible} » n'a pas pu être lancé. {droit} "
            f"Détail : {type(exc).__name__} : {exc}") from exc
    run_id = getattr(attente, "run_id", None)
    if run_id is None:
        run_id = getattr(getattr(attente, "response", None), "run_id", None)
    if run_id is None:
        raise RuntimeError("Le job a été lancé, mais son exécution n'a pas pu "
                           "être identifiée : suivez-la dans Jobs & Pipelines.")
    logger.info("Synchronisation ERP lancée (job %s, exécution %s)", job_id, run_id)
    return int(run_id)


def etat_sync_erp(run_id: int, jobs=None) -> dict:
    """Où en est une exécution de la synchronisation : `termine`, `succes`,
    `etat` (libellé), `message`, `url` (page de l'exécution)."""
    jobs = jobs or _client_jobs()
    run = jobs.get_run(run_id=run_id)
    etat = getattr(run, "state", None)
    cycle = str(getattr(getattr(etat, "life_cycle_state", None), "value",
                        getattr(etat, "life_cycle_state", "")) or "")
    resultat = str(getattr(getattr(etat, "result_state", None), "value",
                           getattr(etat, "result_state", "")) or "")
    termine = cycle in ("TERMINATED", "SKIPPED", "INTERNAL_ERROR")
    libelles = {"PENDING": "en attente de démarrage", "QUEUED": "en file d'attente",
                "RUNNING": "en cours", "TERMINATING": "en cours de finalisation",
                "TERMINATED": "terminée", "SKIPPED": "ignorée (une autre "
                "synchronisation est déjà en cours)",
                "INTERNAL_ERROR": "en erreur interne", "BLOCKED": "bloquée",
                "WAITING_FOR_RETRY": "en attente d'un nouvel essai"}
    return {"termine": termine,
            "succes": termine and cycle == "TERMINATED" and resultat == "SUCCESS",
            "etat": libelles.get(cycle, cycle or "inconnu"),
            "message": str(getattr(etat, "state_message", "") or ""),
            "url": str(getattr(run, "run_page_url", "") or "")}

