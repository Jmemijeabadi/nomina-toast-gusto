-- Run once in Neon SQL Editor. Existing OAuth table is not modified.
BEGIN;
CREATE TABLE IF NOT EXISTS public.payroll_mapping_state (
 environment text NOT NULL CHECK (environment IN ('production','sandbox')),
 company_uuid uuid NOT NULL,
 toast_location_uuid uuid NOT NULL,
 revision bigint NOT NULL CHECK (revision >= 0),
 ciphertext bytea NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(environment,company_uuid,toast_location_uuid)
);
CREATE TABLE IF NOT EXISTS public.payroll_mapping_audit (
 environment text NOT NULL,
 company_uuid uuid NOT NULL,
 toast_location_uuid uuid NOT NULL,
 revision bigint NOT NULL CHECK (revision > 0),
 ciphertext bytea NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(environment,company_uuid,toast_location_uuid,revision),
 FOREIGN KEY(environment,company_uuid,toast_location_uuid) REFERENCES public.payroll_mapping_state(environment,company_uuid,toast_location_uuid)
);
COMMIT;
