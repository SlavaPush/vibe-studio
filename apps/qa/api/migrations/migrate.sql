CREATE TABLE IF NOT EXISTS qa.migrations (
  name text PRIMARY KEY,
  applied_at timestamptz NOT NULL DEFAULT now()
);

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0001_qa') AS pending \gset
\if :pending
\ir 0001_qa.sql
INSERT INTO qa.migrations (name) VALUES ('0001_qa');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0002_queue') AS pending \gset
\if :pending
\ir 0002_queue.sql
INSERT INTO qa.migrations (name) VALUES ('0002_queue');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0003_results') AS pending \gset
\if :pending
\ir 0003_results.sql
INSERT INTO qa.migrations (name) VALUES ('0003_results');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0004_model_calls') AS pending \gset
\if :pending
\ir 0004_model_calls.sql
INSERT INTO qa.migrations (name) VALUES ('0004_model_calls');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0005_research') AS pending \gset
\if :pending
\ir 0005_research.sql
INSERT INTO qa.migrations (name) VALUES ('0005_research');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0006_planning') AS pending \gset
\if :pending
\ir 0006_planning.sql
INSERT INTO qa.migrations (name) VALUES ('0006_planning');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0007_tests') AS pending \gset
\if :pending
\ir 0007_tests.sql
INSERT INTO qa.migrations (name) VALUES ('0007_tests');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0008_flow') AS pending \gset
\if :pending
\ir 0008_flow.sql
INSERT INTO qa.migrations (name) VALUES ('0008_flow');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0009_explanations') AS pending \gset
\if :pending
\ir 0009_explanations.sql
INSERT INTO qa.migrations (name) VALUES ('0009_explanations');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0010_publications') AS pending \gset
\if :pending
\ir 0010_publications.sql
INSERT INTO qa.migrations (name) VALUES ('0010_publications');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0011_publication_operations') AS pending \gset
\if :pending
\ir 0011_publication_operations.sql
INSERT INTO qa.migrations (name) VALUES ('0011_publication_operations');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0012_rejection_detail') AS pending \gset
\if :pending
\ir 0012_rejection_detail.sql
INSERT INTO qa.migrations (name) VALUES ('0012_rejection_detail');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0013_chat_reply') AS pending \gset
\if :pending
\ir 0013_chat_reply.sql
INSERT INTO qa.migrations (name) VALUES ('0013_chat_reply');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0014_prod_rename') AS pending \gset
\if :pending
\ir 0014_prod_rename.sql
INSERT INTO qa.migrations (name) VALUES ('0014_prod_rename');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0015_reconcile_call') AS pending \gset
\if :pending
\ir 0015_reconcile_call.sql
INSERT INTO qa.migrations (name) VALUES ('0015_reconcile_call');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0016_participant_limits') AS pending \gset
\if :pending
\ir 0016_participant_limits.sql
INSERT INTO qa.migrations (name) VALUES ('0016_participant_limits');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0017_video') AS pending \gset
\if :pending
\ir 0017_video.sql
INSERT INTO qa.migrations (name) VALUES ('0017_video');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0018_agent_runs') AS pending \gset
\if :pending
\ir 0018_agent_runs.sql
INSERT INTO qa.migrations (name) VALUES ('0018_agent_runs');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0019_agent_tests') AS pending \gset
\if :pending
\ir 0019_agent_tests.sql
INSERT INTO qa.migrations (name) VALUES ('0019_agent_tests');
\endif

SELECT NOT EXISTS (SELECT FROM qa.migrations WHERE name = '0020_healer') AS pending \gset
\if :pending
\ir 0020_healer.sql
INSERT INTO qa.migrations (name) VALUES ('0020_healer');
\endif
