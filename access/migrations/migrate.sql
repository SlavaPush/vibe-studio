CREATE TABLE IF NOT EXISTS access.migrations (
  name text PRIMARY KEY,
  applied_at timestamptz NOT NULL DEFAULT now()
);

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0001_access') AS pending \gset
\if :pending
\ir 0001_access.sql
INSERT INTO access.migrations (name) VALUES ('0001_access');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0002_environments') AS pending \gset
\if :pending
\ir 0002_environments.sql
INSERT INTO access.migrations (name) VALUES ('0002_environments');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0003_test_users') AS pending \gset
\if :pending
\ir 0003_test_users.sql
INSERT INTO access.migrations (name) VALUES ('0003_test_users');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0004_stage_requests') AS pending \gset
\if :pending
\ir 0004_stage_requests.sql
INSERT INTO access.migrations (name) VALUES ('0004_stage_requests');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0005_stage_research') AS pending \gset
\if :pending
\ir 0005_stage_research.sql
INSERT INTO access.migrations (name) VALUES ('0005_stage_research');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0006_factory_rename') AS pending \gset
\if :pending
\ir 0006_factory_rename.sql
INSERT INTO access.migrations (name) VALUES ('0006_factory_rename');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0007_stage_factory') AS pending \gset
\if :pending
\ir 0007_stage_factory.sql
INSERT INTO access.migrations (name) VALUES ('0007_stage_factory');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0008_panel_sessions') AS pending \gset
\if :pending
\ir 0008_panel_sessions.sql
INSERT INTO access.migrations (name) VALUES ('0008_panel_sessions');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0009_prod_rename') AS pending \gset
\if :pending
\ir 0009_prod_rename.sql
INSERT INTO access.migrations (name) VALUES ('0009_prod_rename');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0010_prod_factory') AS pending \gset
\if :pending
\ir 0010_prod_factory.sql
INSERT INTO access.migrations (name) VALUES ('0010_prod_factory');
\endif

SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0011_remove_qa') AS pending \gset
\if :pending
\ir 0011_remove_qa.sql
INSERT INTO access.migrations (name) VALUES ('0011_remove_qa');
\endif
