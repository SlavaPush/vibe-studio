CREATE TABLE qa.researches (
  id text PRIMARY KEY CHECK (id ~ '^rsh_[0-9a-f]{24}$'),
  task_id text NOT NULL REFERENCES qa.tasks,
  plan_version integer NOT NULL,
  environment text NOT NULL CHECK (environment IN ('stage', 'demo-a')),
  target jsonb NOT NULL,
  lease_no bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
  lease_until timestamptz DEFAULT (clock_timestamp() + interval '15 seconds'),
  stage_request bigint,
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at timestamptz,
  status text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'running', 'finished', 'cancelled')),
  outcome text CHECK (outcome IN ('done', 'failed', 'blocked', 'replan', 'interrupted')),
  reasons text[] NOT NULL DEFAULT '{}',
  result jsonb,
  FOREIGN KEY (task_id, plan_version) REFERENCES qa.plans,
  CHECK ((status IN ('waiting', 'running')) = (finished_at IS NULL)),
  CHECK ((status = 'finished') = (outcome IS NOT NULL)),
  CHECK (status IN ('waiting', 'running') OR lease_until IS NULL),
  CHECK (environment = 'stage' OR stage_request IS NULL)
);
CREATE UNIQUE INDEX active_research ON qa.researches (task_id) WHERE status IN ('waiting', 'running');
GRANT SELECT, INSERT (id, task_id, plan_version, environment, target),
  UPDATE (lease_until, stage_request, status, outcome, reasons, result, finished_at) ON qa.researches TO qa_runner;

CREATE FUNCTION qa.revoke_research() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  UPDATE qa.researches SET lease_until = NULL WHERE task_id = NEW.task_id AND status IN ('waiting', 'running');
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.revoke_research() FROM PUBLIC;
CREATE TRIGGER revoke_research AFTER INSERT ON qa.cancellations
  FOR EACH ROW WHEN (NEW.task_id IS NOT NULL) EXECUTE FUNCTION qa.revoke_research();
