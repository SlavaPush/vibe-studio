DROP TRIGGER check_task_quota ON qa.tasks;
DROP FUNCTION qa.check_task_quota();
DROP FUNCTION qa.task_quota(text, timestamptz);
DROP VIEW qa.model_limits;
DROP INDEX qa.text_tasks_by_date;

CREATE TABLE qa.agent_runs (
  id text PRIMARY KEY CHECK (id ~ '^agr_[0-9a-f]{24}$'),
  task_id text NOT NULL REFERENCES qa.tasks,
  plan_version integer NOT NULL,
  run_id text REFERENCES qa.runs,
  kind text NOT NULL CHECK (kind IN ('planner', 'generator', 'healer')),
  provider text NOT NULL CHECK (provider IN ('anthropic', 'openai')),
  model text NOT NULL,
  fallback_of text REFERENCES qa.agent_runs,
  status text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'running', 'finished', 'cancelled')),
  outcome text CHECK (outcome IN ('done', 'unchanged', 'rejected', 'failed', 'provider_error', 'timeout', 'interrupted')),
  reason text CHECK (char_length(reason) BETWEEN 1 AND 300),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  started_at timestamptz,
  finished_at timestamptz,
  turns integer CHECK (turns >= 0),
  cost_usd numeric CHECK (cost_usd >= 0),
  plan_md text CHECK (octet_length(plan_md) BETWEEN 1 AND 65536),
  test_id text REFERENCES qa.tests,
  diff text CHECK (octet_length(diff) BETWEEN 1 AND 65536),
  summary text CHECK (char_length(summary) <= 2000),
  next_run_id text REFERENCES qa.runs,
  lease_no bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
  lease_until timestamptz DEFAULT (clock_timestamp() + interval '15 seconds'),
  stage_request bigint,
  token_sha256 text UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
  FOREIGN KEY (task_id, plan_version) REFERENCES qa.plans,
  CHECK ((kind = 'healer') = (run_id IS NOT NULL)),
  CHECK ((status IN ('waiting', 'running')) = (finished_at IS NULL)),
  CHECK ((status = 'finished') = (outcome IS NOT NULL)),
  CHECK (status IN ('waiting', 'running') OR lease_until IS NULL),
  CHECK (status <> 'waiting' OR started_at IS NULL),
  CHECK ((status = 'running') = (token_sha256 IS NOT NULL))
);
CREATE UNIQUE INDEX active_agent_run ON qa.agent_runs (task_id) WHERE status IN ('waiting', 'running');
CREATE INDEX agent_runs_by_task ON qa.agent_runs (task_id, created_at);
GRANT SELECT, INSERT (id, task_id, plan_version, run_id, kind, provider, model, fallback_of),
  UPDATE (status, outcome, reason, started_at, finished_at, turns, cost_usd, plan_md, test_id, diff, summary,
          next_run_id, lease_until, stage_request, token_sha256) ON qa.agent_runs TO qa_runner;
GRANT SELECT (id, task_id, plan_version, run_id, kind, provider, model, fallback_of, status, outcome, reason,
              created_at, started_at, finished_at, turns, cost_usd, plan_md, test_id, diff, summary, next_run_id)
  ON qa.agent_runs TO qa_api;

CREATE FUNCTION qa.revoke_agent_run() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  UPDATE qa.agent_runs SET lease_until = NULL WHERE task_id = NEW.task_id AND status IN ('waiting', 'running');
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.revoke_agent_run() FROM PUBLIC;
CREATE TRIGGER revoke_agent_run AFTER INSERT ON qa.cancellations
  FOR EACH ROW WHEN (NEW.task_id IS NOT NULL) EXECUTE FUNCTION qa.revoke_agent_run();

ALTER TABLE qa.model_calls
  ALTER COLUMN reserved_input DROP NOT NULL,
  ALTER COLUMN reserved_output DROP NOT NULL,
  DROP CONSTRAINT model_calls_purpose_check,
  DROP COLUMN cost_usd,
  ADD COLUMN agent_run_id text REFERENCES qa.agent_runs,
  ADD COLUMN cache_write_tokens integer DEFAULT 0,
  ADD COLUMN cache_write_price numeric NOT NULL DEFAULT 0 CHECK (cache_write_price >= 0);
ALTER TABLE qa.model_calls
  ADD COLUMN cost_usd numeric GENERATED ALWAYS AS (
    ((input_tokens - cached_tokens - cache_write_tokens) * input_price + cached_tokens * cached_price
     + cache_write_tokens * cache_write_price + output_tokens * output_price) / 1000000
  ) STORED,
  ADD CHECK (purpose IN ('plan', 'research', 'verify', 'explain', 'planner', 'generator', 'healer')),
  ADD CHECK ((purpose IN ('planner', 'generator', 'healer')) = (agent_run_id IS NOT NULL)),
  ADD CHECK (agent_run_id IS NULL OR state IN ('ok', 'failed')),
  ADD CHECK (cache_write_tokens BETWEEN 0 AND input_tokens - cached_tokens),
  ADD CHECK (cache_write_tokens = 0 OR cache_write_price > 0);
CREATE INDEX calls_by_agent_run ON qa.model_calls (agent_run_id) WHERE agent_run_id IS NOT NULL;

GRANT INSERT (agent_run_id, state, created_at, finished_at, input_tokens, cached_tokens, cache_write_tokens,
              cache_write_price, output_tokens, request_id, reason, detail) ON qa.model_calls TO qa_runner;
GRANT SELECT (cost_usd) ON qa.model_calls TO qa_api;
