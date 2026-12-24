\set ON_ERROR_STOP on
\getenv stage_password CHAT_STAGE_PASSWORD
\getenv prod_password CHAT_PROD_PASSWORD
\getenv registry_admin_password REGISTRY_ADMIN_PASSWORD
\set factory_password ''
\getenv factory_password FACTORY_DB_PASSWORD

BEGIN;

SELECT 'ALTER ROLE office RENAME TO factory'
WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = 'office')
  AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'factory')
\gexec

SELECT 'ALTER ROLE chat_demo_a RENAME TO chat_prod'
WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = 'chat_demo_a')
  AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'chat_prod')
\gexec

SELECT 'ALTER SCHEMA chat_demo_a RENAME TO chat_prod'
WHERE EXISTS (SELECT FROM pg_namespace WHERE nspname = 'chat_demo_a')
  AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = 'chat_prod')
\gexec

SELECT format('CREATE ROLE %I', name)
FROM (VALUES
  ('chat_stage'), ('chat_prod'), ('registry_owner'), ('registry_admin'), ('factory')
) AS wanted (name)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
\gexec

SELECT format('CREATE ROLE %I', name)
FROM (VALUES ('qa_api'), ('qa_runner')) AS wanted (name)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
  AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = 'access')
\gexec

SELECT format('ALTER ROLE %I NOLOGIN PASSWORD NULL', rolname)
FROM pg_roles
WHERE rolname IN ('qa_api', 'qa_runner')
\gexec

ALTER ROLE chat_stage LOGIN PASSWORD :'stage_password';
ALTER ROLE chat_stage SET search_path = chat_stage;
CREATE SCHEMA IF NOT EXISTS chat_stage AUTHORIZATION chat_stage;

ALTER ROLE chat_prod LOGIN PASSWORD :'prod_password';
ALTER ROLE chat_prod SET search_path = chat_prod;
CREATE SCHEMA IF NOT EXISTS chat_prod AUTHORIZATION chat_prod;

ALTER ROLE registry_owner NOLOGIN;
ALTER ROLE registry_admin LOGIN PASSWORD :'registry_admin_password';
SELECT :'factory_password' <> '' AS factory_login \gset
\if :factory_login
ALTER ROLE factory LOGIN PASSWORD :'factory_password';
\else
ALTER ROLE factory NOLOGIN;
\endif

CREATE SCHEMA IF NOT EXISTS access AUTHORIZATION registry_owner;
CREATE SCHEMA IF NOT EXISTS environments AUTHORIZATION registry_owner;

SET LOCAL ROLE registry_owner;
\i /migrations/migrate.sql

INSERT INTO access.applications AS a (role_name, app, environment)
VALUES
  ('chat_stage', 'chat', 'stage'),
  ('chat_prod', 'chat', 'prod'),
  ('factory', 'factory', NULL),
  ('registry_admin', 'admin', NULL)
ON CONFLICT (role_name) DO UPDATE
SET app = excluded.app, environment = excluded.environment
WHERE (a.app, a.environment) IS DISTINCT FROM (excluded.app, excluded.environment);

RESET ROLE;
COMMIT;
