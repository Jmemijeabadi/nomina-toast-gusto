-- Execute once as the database owner. Use a dedicated database for this app.
CREATE TABLE IF NOT EXISTS public.gusto_oauth_sessions (
 environment text NOT NULL CHECK (environment IN ('production','sandbox')),
 company_uuid uuid NOT NULL,
 ciphertext bytea NOT NULL,
 lease uuid,
 updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY (environment, company_uuid)
);
-- Optional least-privilege roles (create separately with your DB provider):
-- GRANT USAGE ON SCHEMA public TO gusto_runtime;
-- GRANT SELECT, UPDATE ON public.gusto_oauth_sessions TO gusto_runtime;
-- GRANT USAGE ON SCHEMA public TO gusto_importer;
-- GRANT SELECT, INSERT, UPDATE ON public.gusto_oauth_sessions TO gusto_importer;
-- Never enable access for anonymous/public client API roles.
