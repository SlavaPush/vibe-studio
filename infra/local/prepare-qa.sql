\set ON_ERROR_STOP on

BEGIN;

SELECT 'CREATE ROLE qa_owner'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'qa_owner')
\gexec

ALTER ROLE qa_owner NOLOGIN;
CREATE SCHEMA IF NOT EXISTS qa AUTHORIZATION qa_owner;

SET LOCAL ROLE qa_owner;
\i /qa/migrate.sql
RESET ROLE;

COMMIT;
