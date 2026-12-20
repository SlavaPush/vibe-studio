\set ON_ERROR_STOP on
\getenv stage_password CHAT_STAGE_PASSWORD
\getenv demo_a_password CHAT_DEMO_A_PASSWORD
\getenv registry_admin_password REGISTRY_ADMIN_PASSWORD
\getenv qa_api_password QA_API_PASSWORD
\set qa_runner_password ''
\getenv qa_runner_password QA_RUNNER_PASSWORD

BEGIN;

SELECT 'ALTER ROLE office RENAME TO factory'
WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = 'office')
  AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'factory')
\gexec

SELECT format('CREATE ROLE %I', name)
FROM (VALUES
  ('chat_stage'), ('chat_demo_a'), ('registry_owner'), ('registry_admin'), ('factory'), ('qa_api'), ('qa_runner')
) AS wanted (name)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
\gexec

ALTER ROLE chat_stage LOGIN PASSWORD :'stage_password';
ALTER ROLE chat_stage SET search_path = chat_stage;
CREATE SCHEMA IF NOT EXISTS chat_stage AUTHORIZATION chat_stage;

ALTER ROLE chat_demo_a LOGIN PASSWORD :'demo_a_password';
ALTER ROLE chat_demo_a SET search_path = chat_demo_a;
CREATE SCHEMA IF NOT EXISTS chat_demo_a AUTHORIZATION chat_demo_a;

ALTER ROLE registry_owner NOLOGIN;
ALTER ROLE registry_admin LOGIN PASSWORD :'registry_admin_password';
ALTER ROLE factory NOLOGIN;
\if :{?qa_api_password}
ALTER ROLE qa_api LOGIN PASSWORD :'qa_api_password';
\else
ALTER ROLE qa_api NOLOGIN;
\endif
SELECT :'qa_runner_password' <> '' AS runner_login \gset
\if :runner_login
ALTER ROLE qa_runner LOGIN PASSWORD :'qa_runner_password';
\else
ALTER ROLE qa_runner NOLOGIN;
\endif

CREATE SCHEMA IF NOT EXISTS access AUTHORIZATION registry_owner;
CREATE SCHEMA IF NOT EXISTS environments AUTHORIZATION registry_owner;

SET LOCAL ROLE registry_owner;
\i /migrations/migrate.sql

INSERT INTO access.applications AS a (role_name, app, environment)
VALUES
  ('chat_stage', 'chat', 'stage'),
  ('chat_demo_a', 'chat', 'demo-a'),
  ('factory', 'factory', NULL),
  ('qa_api', 'qa', NULL),
  ('qa_runner', 'qa_runner', NULL),
  ('registry_admin', 'admin', NULL)
ON CONFLICT (role_name) DO UPDATE
SET app = excluded.app, environment = excluded.environment
WHERE (a.app, a.environment) IS DISTINCT FROM (excluded.app, excluded.environment);

RESET ROLE;
COMMIT;
