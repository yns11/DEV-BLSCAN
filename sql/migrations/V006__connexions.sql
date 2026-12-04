-- ===========================================================================
-- V006 — Connexions à l'application
--
-- Une ligne par SESSION (une ouverture de l'application dans un navigateur) :
-- qui, depuis quand, jusqu'à quand, combien d'actions, quelles vues. Sert à
-- l'onglet Gestion ▸ Connexions : personnes connectées en ce moment,
-- statistiques et historique.
--
-- À exécuter après V005, dans l'éditeur SQL Lakebase. Idempotent. Aucune
-- donnée existante n'est modifiée. Sans cette migration, l'application
-- fonctionne normalement : les connexions ne sont simplement pas suivies.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS bl_scan.connexions (
  session_id        TEXT PRIMARY KEY,
  utilisateur       TEXT NOT NULL CHECK (utilisateur = lower(utilisateur)),
  roles             TEXT NOT NULL DEFAULT '',   -- rôles au moment de la session
  debut             TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- Dernière ACTION de la personne (clic, saisie, changement de vue).
  derniere_action   TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- Dernier SIGNE de vie de l'onglet : action, ou battement envoyé
  -- périodiquement tant que l'application reste ouverte.
  dernier_signe     TIMESTAMPTZ NOT NULL DEFAULT now(),
  nb_actions        INTEGER NOT NULL DEFAULT 1 CHECK (nb_actions >= 0),
  derniere_vue      TEXT,
  -- Nombre d'actions par vue : {"Scans à valider": 12, …}
  vues              JSONB NOT NULL DEFAULT '{}'::jsonb,
  CHECK (derniere_action >= debut AND dernier_signe >= debut)
);
CREATE INDEX IF NOT EXISTS idx_connexions_signe
  ON bl_scan.connexions (dernier_signe DESC);
CREATE INDEX IF NOT EXISTS idx_connexions_utilisateur
  ON bl_scan.connexions (utilisateur, debut DESC);
CREATE INDEX IF NOT EXISTS idx_connexions_debut
  ON bl_scan.connexions (debut DESC);

-- La nouvelle table reçoit les mêmes droits que la file de scans : le service
-- principal de l'application y accède donc sans GRANT à saisir à la main.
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
    EXECUTE format('GRANT %s ON bl_scan.connexions TO %I',
                   droit.privilege_type, droit.grantee);
  END LOOP;
END $$;
