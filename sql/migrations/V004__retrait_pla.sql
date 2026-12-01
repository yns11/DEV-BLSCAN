-- ===========================================================================
-- V004 — Retrait du protocole logistique (PLA)
--
-- Les BL ne portent plus ni quai, ni plage horaire, ni commentaire : le
-- protocole logistique, qui ne servait qu'à proposer un quai, est supprimé.
--
-- ⚠️ DESTRUCTIF : la table bl_scan.pla et son contenu sont définitivement
-- supprimés. Les colonnes plage_horaire, quai_reception et comment_bl de
-- bl_scan.suivi_bl sont CONSERVÉES (les BL existants gardent leurs valeurs),
-- mais ne sont plus ni affichées ni alimentées. La table bl_scan.quais est
-- conservée elle aussi : suivi_bl y fait encore référence.
--
-- À exécuter après V003, dans l'éditeur SQL Lakebase. Idempotent.
-- ===========================================================================

DROP TABLE IF EXISTS bl_scan.pla;
