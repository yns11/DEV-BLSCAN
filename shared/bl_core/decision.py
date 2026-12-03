"""Création automatique ou validation humaine : la règle de décision.

Un scan arrive, le modèle en extrait des champs. Faut-il créer le BL
directement, ou le soumettre à un gestionnaire ?

Principe directeur
------------------
**Un BL créé à tort coûte plus cher qu'un BL à valider.** Une création
erronée pollue le rapprochement DESADV, fausse les indicateurs et se corrige
à la main ; une validation de trop coûte trente secondes à un gestionnaire.
La règle est donc volontairement **conservatrice** : en cas de doute, on
demande.

Les trois niveaux de confiance, du plus fort au plus faible :

1. **desadv** — le numéro lu correspond à un avis d'expédition actif de l'ERP
   pour ce sens. C'est un recoupement avec un système tiers : le tiers est
   alors pris **dans le DESADV**, pas dans la lecture du modèle. Confiance
   maximale, création automatique.
2. **code** ou **commande** — pas de DESADV, mais le modèle a lu un *code
   tiers* (`S-000000` / `C-000000`) qui existe au référentiel, ou un *numéro
   de commande* connu de l'ERP, qui désigne son tiers. Un identifiant est bien
   plus robuste qu'une raison sociale : peu de caractères, format contraint.
   La création automatique est possible mais **désactivée par défaut**
   (`BL_SCAN_AUTO_SANS_DESADV`), le temps de mesurer la précision réelle sur
   parc de fournisseurs. Si le tiers lu et celui de la commande se
   contredisent, validation humaine.
3. **nom** ou **aucun** — rapprochement par raison sociale, ou tiers non
   identifié : validation humaine, toujours.

Ce module ne fait aucun accès base ni aucun appel réseau : les dépendances
(recherche DESADV, disponibilité du numéro) sont **injectées**, ce qui le rend
testable de bout en bout.
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import extraction
from .validation import avis_attendu, commande_sans_suffixe

logger = logging.getLogger("bl.decision")

# Niveaux de confiance, du plus fort au plus faible.
CONFIANCE_DESADV = "desadv"
CONFIANCE_CODE = "code"
CONFIANCE_COMMANDE = "commande"
CONFIANCE_NOM = "nom"
CONFIANCE_AUCUNE = "aucun"


@dataclass
class Decision:
    """Verdict pour un scan analysé.

    `automatique` : le BL peut être créé sans intervention.
    `motif` : raison de la validation humaine (affichée au gestionnaire).
    `champs` : valeurs retenues, prêtes pour l'insertion ou le pré-remplissage.
    """
    automatique: bool
    confiance: str
    motif: str = ""
    champs: dict = field(default_factory=dict)

    @property
    def statut_scan(self) -> str:
        return "TRAITE_AUTO" if self.automatique else "A_VALIDER"


def sens_du_destinataire(textes: list[str], alias_achat: str,
                         alias_vente: str) -> Optional[str]:
    """ACHAT / VENTE déduit de l'alias visé par le mail.

    Deux alias distincts sur la même boîte suffisent à router les scans sans
    rien demander au réceptionniste : il appuie sur « BL Réception » ou
    « BL Expédition » sur l'écran du copieur.

    `textes` n'est pas seulement la liste des destinataires : Exchange Online
    **résout l'alias vers l'adresse principale** de la boîte dans le champ
    destinataire, si bien qu'un mail envoyé à `scans-bl-reception@…` y apparaît
    comme `scans-bl@…`. Le sens serait alors perdu. On cherche donc le fragment
    dans un ensemble plus large — destinataires **plus** sujet **plus** en-têtes
    de routage (voir `graph_mail.texte_routage`), où le destinataire d'enveloppe
    survit.

    None si aucun fragment ne ressort, **ou si les deux apparaissent** (chaîne
    de transfert, mail ambigu) : le scan est écarté plutôt que rangé au hasard,
    une erreur de sens étant coûteuse à rattraper."""
    blob = " ".join((t or "").lower() for t in textes)
    achat = bool(alias_achat) and alias_achat.lower() in blob
    vente = bool(alias_vente) and alias_vente.lower() in blob
    if achat and not vente:
        return "ACHAT"
    if vente and not achat:
        return "VENTE"
    return None


def _date_lue(texte: str) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat((texte or "")[:10])
    except Exception:
        return None


def decider(infos: dict, sens: str, type_operation: str, tiers_connus: list[str],
            recu_le: datetime.datetime, *,
            desadv_pour_numero: Callable[[str], Optional[str]],
            numero_disponible: Callable[[str], bool],
            auto_sans_desadv: bool = False,
            commande_connue: Optional[Callable[[str], Optional[dict]]] = None,
            commande_desadv: Optional[Callable[[str], Optional[str]]] = None,
            ) -> Decision:
    """Décide du sort d'un scan analysé et prépare les champs du BL.

    `infos` sort de `extraction.extraire_infos_bl` (toutes les pages du
    bordereau analysées ensemble). Les fonctions injectées interrogent la base :

    * ``desadv_pour_numero(numero)`` -> tiers annoncé par l'ERP, ou None ;
    * ``numero_disponible(numero)``  -> False si le numéro existe déjà ;
    * ``commande_connue(texte)``     -> commande de l'ERP correspondant au
      numéro de commande lu (`{commande, tiers}`), ou None ;
    * ``commande_desadv(numero)``    -> commande annoncée par l'avis
      d'expédition de ce numéro de BL, ou "".

    La commande est une AIDE : reconnue dans l'ERP, elle identifie le tiers
    aussi sûrement que son code, et signale un désaccord avec le tiers lu.
    Elle ne remplace jamais l'avis d'expédition.
    """
    numero = (infos.get("numero_bl") or "").strip()
    tiers_reconnu, fiabilite = extraction.rapprocher_tiers(
        infos.get("code_tiers"), infos.get("tiers"), tiers_connus)

    # --- Commande lue sur le bordereau, confrontée à l'ERP ---------------
    commande_lue = (infos.get("commande") or "").strip()
    connue = None
    if commande_lue and commande_connue is not None:
        try:
            connue = commande_connue(commande_lue)
        except Exception as exc:
            logger.warning("Recherche de la commande « %s » impossible : %s",
                           commande_lue, exc)
    # Inconnue de l'ERP : gardée telle que lue pour le formulaire, sans le
    # suffixe de livraison des commandes PO (-1, -2…), absent de l'ERP.
    commande = connue["commande"] if connue else commande_sans_suffixe(commande_lue)
    tiers_commande = (connue or {}).get("tiers")
    if tiers_commande not in tiers_connus:
        tiers_commande = None
    desaccord = ""
    if tiers_commande:
        if not tiers_reconnu:
            tiers_reconnu, fiabilite = tiers_commande, CONFIANCE_COMMANDE
        elif tiers_reconnu == tiers_commande:
            if fiabilite == "nom":             # deux indices concordants
                fiabilite = CONFIANCE_COMMANDE
        else:
            desaccord = (
                f"Le scan indique « {tiers_reconnu} », mais la commande "
                f"« {commande} » est passée chez « {tiers_commande} ».")

    # --- Champs communs, quelle que soit l'issue -------------------------
    date_bl = _date_lue(infos.get("date", "")) or recu_le.date()
    champs = {
        "numero": numero,
        "fournisseur": tiers_reconnu or "",
        "date_reception": date_bl,
        "date_lue": bool(_date_lue(infos.get("date", ""))),
        "fiabilite_tiers": fiabilite,
        # Meilleure valeur connue de la commande (pré-remplissage) ;
        # `commande_erp` dit si elle est attestée par l'ERP — seule une
        # commande attestée est portée sur un BL créé sans intervention.
        "commande": commande,
        "commande_erp": bool(connue),
    }
    if desaccord:
        champs["ecart_commande"] = desaccord

    def _refuser(motif: str, confiance: str) -> Decision:
        return Decision(False, confiance, motif, champs)

    # --- Contrôles bloquants ---------------------------------------------
    if not numero:
        return _refuser("Numéro de BL illisible sur le scan.", CONFIANCE_AUCUNE)
    try:
        if not numero_disponible(numero):
            return _refuser(
                f"Le numéro « {numero} » existe déjà en base : doublon probable "
                "(scan envoyé deux fois) ou erreur de lecture.",
                CONFIANCE_AUCUNE)
    except Exception as exc:
        # Base indisponible : on ne crée RIEN à l'aveugle.
        return _refuser(f"Contrôle d'unicité impossible ({type(exc).__name__}).",
                        CONFIANCE_AUCUNE)

    # --- Voie 1 : recoupement avec un avis d'expédition de l'ERP ----------
    try:
        tiers_desadv = desadv_pour_numero(numero)
    except Exception as exc:
        logger.warning("Consultation DESADV impossible pour %s : %s", numero, exc)
        tiers_desadv = None

    if tiers_desadv:
        # Le DESADV fait foi sur le tiers : c'est la donnée de l'ERP.
        champs["fournisseur"] = tiers_desadv
        if tiers_reconnu and tiers_reconnu != tiers_desadv:
            # Divergence à signaler sans bloquer : l'ERP reste la référence,
            # mais le gestionnaire doit pouvoir le savoir.
            champs["ecart_tiers"] = (
                f"Le scan indique « {tiers_reconnu} », l'avis d'expédition "
                f"« {tiers_desadv} ».")
        # La commande de l'avis fait foi, elle aussi.
        if commande_desadv is not None:
            try:
                annoncee = (commande_desadv(numero) or "").strip()
            except Exception:
                annoncee = ""
            if annoncee:
                champs["commande"], champs["commande_erp"] = annoncee, True
        champs.pop("ecart_commande", None)     # l'avis a tranché
        return Decision(True, CONFIANCE_DESADV, "", champs)

    # --- Voie 2 : tiers identifié par son code ou par la commande ---------
    if fiabilite in ("code", CONFIANCE_COMMANDE) and tiers_reconnu:
        confiance = (CONFIANCE_COMMANDE if fiabilite == CONFIANCE_COMMANDE
                     else CONFIANCE_CODE)
        if desaccord:
            return _refuser(f"{desaccord} À confirmer.", confiance)
        par = ("la commande" if fiabilite == CONFIANCE_COMMANDE
               else "son code")
        if connue and not avis_attendu(sens, commande):
            # Commande d'achat ponctuelle : aucun avis ne viendra jamais.
            contexte = (f"La commande « {commande} » n'est pas une commande "
                        "ouverte (CO-…) : l'ERP n'émet pas d'avis d'expédition "
                        "pour elle.")
        else:
            contexte = f"Aucun avis d'expédition pour « {numero} »."
        if not auto_sans_desadv:
            return _refuser(
                f"{contexte} Le tiers est identifié par {par}, mais la "
                "création automatique sans avis d'expédition est désactivée "
                "(Gestion ▸ Paramètres).", confiance)
        if not champs["date_lue"]:
            return _refuser(
                f"{contexte} Aucune date lisible sur le scan : la date de "
                "réception doit être confirmée.", confiance)
        return Decision(True, confiance, "", champs)

    # --- Voie 3 : tout le reste -> validation humaine ---------------------
    if tiers_reconnu:
        return _refuser(
            f"Tiers rapproché sur la raison sociale seule (« {tiers_reconnu} ») "
            "et aucun avis d'expédition : à confirmer."
            + (f" {desaccord}" if desaccord else ""), CONFIANCE_NOM)
    detecte = " / ".join(x for x in (infos.get("code_tiers"),
                                     infos.get("tiers")) if x)
    return _refuser(
        f"Tiers non identifié au référentiel{f' (lu : « {detecte} »)' if detecte else ''}.",
        CONFIANCE_AUCUNE)
