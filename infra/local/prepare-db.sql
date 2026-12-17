\set ON_ERROR_STOP on
\getenv stage_password CHAT_STAGE_PASSWORD
\getenv demo_a_password CHAT_DEMO_A_PASSWORD

BEGIN;

SELECT format('CREATE ROLE %I LOGIN', name)
FROM (VALUES ('chat_stage'), ('chat_demo_a')) AS wanted (name)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
\gexec

ALTER ROLE chat_stage PASSWORD :'stage_password';
ALTER ROLE chat_stage SET search_path = chat_stage;
CREATE SCHEMA IF NOT EXISTS chat_stage AUTHORIZATION chat_stage;

ALTER ROLE chat_demo_a PASSWORD :'demo_a_password';
ALTER ROLE chat_demo_a SET search_path = chat_demo_a;
CREATE SCHEMA IF NOT EXISTS chat_demo_a AUTHORIZATION chat_demo_a;

COMMIT;
