CREATE TABLE qa.runner (
  id boolean PRIMARY KEY DEFAULT true CHECK (id),
  heartbeat timestamptz
);
INSERT INTO qa.runner DEFAULT VALUES;
GRANT SELECT ON qa.runner TO qa_api, qa_runner;
GRANT UPDATE (heartbeat) ON qa.runner TO qa_runner;

CREATE TABLE qa.attempts (
  id text PRIMARY KEY CHECK (id ~ '^att_[A-Za-z0-9_-]{1,64}$'),
  run_id text NOT NULL REFERENCES qa.runs,
  scenario_id text NOT NULL,
  number integer NOT NULL CHECK (number IN (1, 2)),
  lease_no bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
  lease_until timestamptz DEFAULT (clock_timestamp() + interval '15 seconds'),
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at timestamptz,
  status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'finished', 'cancelled')),
  result text CHECK (result IN ('passed', 'failed', 'blocked', 'stale')),
  reasons text[] NOT NULL DEFAULT '{}',
  UNIQUE (run_id, scenario_id, number),
  CHECK ((status = 'running') = (finished_at IS NULL)),
  CHECK ((status = 'finished') = (result IS NOT NULL)),
  CHECK (status = 'running' OR lease_until IS NULL)
);
CREATE UNIQUE INDEX active_attempt ON qa.attempts (status) WHERE status = 'running';
GRANT SELECT, INSERT (id, run_id, scenario_id, number),
  UPDATE (lease_until, finished_at, status, result, reasons) ON qa.attempts TO qa_runner;

CREATE FUNCTION qa.revoke_attempt() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  UPDATE qa.attempts SET lease_until = NULL WHERE run_id = NEW.run_id AND status = 'running';
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.revoke_attempt() FROM PUBLIC;
CREATE TRIGGER revoke_attempt AFTER INSERT ON qa.cancellations
  FOR EACH ROW WHEN (NEW.run_id IS NOT NULL) EXECUTE FUNCTION qa.revoke_attempt();

CREATE TABLE qa.attempt_users (
  account_id uuid PRIMARY KEY,
  attempt_id text NOT NULL,
  environment text NOT NULL CHECK (environment IN ('stage', 'demo-a')),
  expires_at timestamptz NOT NULL,
  revoked_at timestamptz
);
GRANT SELECT, INSERT, UPDATE (revoked_at) ON qa.attempt_users TO qa_runner;
