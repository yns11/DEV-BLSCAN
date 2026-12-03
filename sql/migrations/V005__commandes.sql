-- ===========================================================================
-- V005 — Commandes de l'ERP, champ « Commande » des BL, rattrapage
--
-- 1. Table `commandes` : commandes d'achat et de vente connues de l'ERP,
--    alimentée par le job `sync_referentiels_erp`. Elle sert à reconnaître le
--    numéro de commande lu sur un bordereau et à en déduire le tiers.
-- 2. Colonne `commande` sur les BL (facultative) et sur les avis d'expédition
--    (la commande annoncée par l'ERP).
-- 3. Origine `SCAN_RATTRAPE` : BL créé automatiquement APRÈS coup, quand
--    l'avis d'expédition attendu est arrivé dans l'ERP.
--
-- À exécuter après V004, dans l'éditeur SQL Lakebase. Idempotent. Aucune
-- donnée existante n'est modifiée ni supprimée.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS bl_scan.commandes (
  sens              TEXT NOT NULL CHECK (sens IN ('ACHAT', 'VENTE')),
  -- Identifiant court de l'ERP : purchid (« CO-000012 », « 035228 »,
  -- « R01362 ») ou salesid (« NPEM-000062 », « PCO-000002 »).
  commande          TEXT NOT NULL CHECK (length(btrim(commande)) BETWEEN 1 AND 60),
  -- Version longue imprimée sur les documents (« PO-1026035228 »), achat
  -- uniquement ; NULL sinon.
  commande_longue   TEXT,
  -- Compte du tiers dans l'ERP : se rattache à base_tiers.source_key.
  tiers_source_key  TEXT,
  actif             BOOLEAN NOT NULL DEFAULT true,
  last_seen_at      TIMESTAMPTZ,
  PRIMARY KEY (sens, commande)
);
-- Recherche d'un numéro lu sur un bordereau : comparaison sans casse ni
-- séparateurs (« po 1026035228 » retrouve « PO-1026035228 »).
CREATE INDEX IF NOT EXISTS idx_commandes_norme
  ON bl_scan.commandes (sens, (regexp_replace(upper(commande), '[^A-Z0-9]', '', 'g')));
CREATE INDEX IF NOT EXISTS idx_commandes_longue_norme
  ON bl_scan.commandes (sens, (regexp_replace(upper(commande_longue), '[^A-Z0-9]', '', 'g')))
  WHERE commande_longue IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_commandes_tiers
  ON bl_scan.commandes (tiers_source_key);

ALTER TABLE bl_scan.suivi_bl
  ADD COLUMN IF NOT EXISTS commande TEXT
    CHECK (commande IS NULL OR length(commande) <= 60);
CREATE INDEX IF NOT EXISTS idx_suivi_bl_commande
  ON bl_scan.suivi_bl (upper(commande)) WHERE commande IS NOT NULL;

ALTER TABLE bl_scan.base_desadv
  ADD COLUMN IF NOT EXISTS commande TEXT;
CREATE INDEX IF NOT EXISTS idx_base_desadv_commande
  ON bl_scan.base_desadv (sens, upper(commande)) WHERE commande IS NOT NULL;

-- Origine des BL : une valeur de plus. La contrainte d'origine est anonyme :
-- on retire toute contrainte CHECK qui porte sur la colonne, quel que soit le
-- nom que Postgres lui a donné, puis on la repose.
DO $$
DECLARE
  contrainte RECORD;
BEGIN
  FOR contrainte IN
    SELECT c.conname
      FROM pg_constraint c
      JOIN pg_class t ON t.oid = c.conrelid
      JOIN pg_namespace n ON n.oid = t.relnamespace
     WHERE n.nspname = 'bl_scan' AND t.relname = 'suivi_bl'
       AND c.contype = 'c'
       AND pg_get_constraintdef(c.oid) LIKE '%SCAN_VALIDE%'
  LOOP
    EXECUTE format('ALTER TABLE bl_scan.suivi_bl DROP CONSTRAINT %I',
                   contrainte.conname);
  END LOOP;
END $$;

ALTER TABLE bl_scan.suivi_bl
  ADD CONSTRAINT suivi_bl_origine_check CHECK (origine IN (
    'SCAN_AUTO',      -- créé par le pipeline à la lecture du scan
    'SCAN_RATTRAPE',  -- créé par le pipeline quand l'avis d'expédition est arrivé
    'SCAN_VALIDE',    -- créé après validation humaine
    'MANUEL'));

-- La nouvelle table reçoit les mêmes droits que la file de scans : le service
-- principal de l'application et l'identité des jobs y accèdent donc sans
-- GRANT à saisir à la main.
DO $$
DECLARE
  droit RECORD;
BEGIN
  FOR droit IN
    SELECT DISTINCT grantee, privilege_type
      FROM information_schema.role_table_grants
     WHERE table_schema = 'bl_scan' AND table_name = 'scans_recus'
       AND privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE')
       AND grantee <> 'PUBLIC'
       AND grantee <> current_user
  LOOP
    EXECUTE format('GRANT %s ON bl_scan.commandes TO %I',
                   droit.privilege_type, droit.grantee);
  END LOOP;
END $$;
