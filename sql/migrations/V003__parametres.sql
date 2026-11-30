-- ===========================================================================
-- V003 — Réglages modifiables depuis l'application
--
-- Table clé/valeur des réglages (Gestion ▸ Paramètres) : dates de début de
-- rapprochement, règles du pipeline de scan, connexion à la boîte de scan.
-- Une valeur présente ici PRIME sur le paramètre du job et sur app.yaml ;
-- une clé absente laisse la valeur par défaut s'appliquer.
--
-- À exécuter après V002, dans l'éditeur SQL Lakebase. Idempotent. Aucune
-- donnée existante n'est modifiée.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS bl_scan.parametres (
  cle         TEXT PRIMARY KEY,
  valeur      TEXT NOT NULL,
  modifie_par TEXT NOT NULL,
  modifie_le  TIMESTAMPTZ NOT NULL DEFAULT now()
);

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
    EXECUTE format('GRANT %s ON bl_scan.parametres TO %I',
                   droit.privilege_type, droit.grantee);
  END LOOP;
END $$;

-- Reprise d'un découpage après création de BL : l'identité des jobs peut être
-- amenée à supprimer les BL d'un lot que l'on redécoupe (relance depuis
-- l'application). Sans effet si ces droits existent déjà.
DO $$
DECLARE
  droit RECORD;
BEGIN
  FOR droit IN
    SELECT DISTINCT grantee
      FROM information_schema.role_table_grants
     WHERE table_schema = 'bl_scan' AND table_name = 'scans_recus'
       AND privilege_type = 'DELETE'
       AND grantee <> 'PUBLIC' AND grantee <> current_user
  LOOP
    EXECUTE format('GRANT DELETE ON bl_scan.suivi_bl, bl_scan.pieces_jointes_bl '
                   'TO %I', droit.grantee);
  END LOOP;
END $$;
