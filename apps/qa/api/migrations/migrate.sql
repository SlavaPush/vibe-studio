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
