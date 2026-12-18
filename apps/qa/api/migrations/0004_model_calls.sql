CREATE VIEW qa.model_limits AS
SELECT 8 AS calls_per_task, 5 AS participant_tasks, 20 AS total_tasks,
       128000 AS task_tokens, 320000 AS participant_tokens, 1280000 AS total_tokens;

GRANT SELECT ON qa.model_limits TO qa_api, qa_runner;

CREATE INDEX text_tasks_by_date ON qa.tasks (created_at, author_id) WHERE kind = 'text';

CREATE FUNCTION qa.task_quota(p_author text, p_at timestamptz)
RETURNS TABLE (participant_remaining bigint, total_remaining bigint, resets_at timestamptz)
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
  WITH day AS (SELECT date_trunc('day', p_at, 'UTC') AS start_at)
  SELECT greatest(0, l.participant_tasks - used.participant),
         greatest(0, l.total_tasks - used.total), start_at + interval '24 hours'
  FROM qa.model_limits l, day, LATERAL (
    SELECT count(*) AS total, count(*) FILTER (WHERE author_id = p_author) AS participant
    FROM qa.tasks WHERE kind = 'text' AND created_at >= start_at AND created_at < start_at + interval '24 hours'
  ) used
$$;
REVOKE ALL ON FUNCTION qa.task_quota(text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION qa.task_quota(text, timestamptz) TO qa_api;

CREATE FUNCTION qa.check_task_quota() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  quota record;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('qa.text_tasks'));
  NEW.created_at := clock_timestamp();
  NEW.updated_at := NEW.created_at;
  SELECT * INTO quota FROM qa.task_quota(NEW.author_id, NEW.created_at);
  IF quota.participant_remaining = 0 OR quota.total_remaining = 0 THEN
    RAISE check_violation USING CONSTRAINT = 'task_quota',
      DETAIL = ceil(extract(epoch FROM quota.resets_at - NEW.created_at))::text;
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.check_task_quota() FROM PUBLIC;
CREATE TRIGGER check_task_quota BEFORE INSERT ON qa.tasks
  FOR EACH ROW WHEN (NEW.kind = 'text') EXECUTE FUNCTION qa.check_task_quota();

CREATE TABLE qa.model_calls (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  client_id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  task_id text NOT NULL REFERENCES qa.tasks,
  task_version integer NOT NULL,
  participant_id text NOT NULL REFERENCES qa.profiles,
  purpose text NOT NULL CHECK (purpose IN ('plan', 'research', 'verify', 'explain')),
  provider text NOT NULL CHECK (provider IN ('openai', 'anthropic')),
  model text NOT NULL,
  price_version text NOT NULL,
  input_price numeric NOT NULL CHECK (input_price > 0),
  cached_price numeric NOT NULL CHECK (cached_price > 0),
  output_price numeric NOT NULL CHECK (output_price > 0),
  created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  finished_at timestamptz,
  state text NOT NULL DEFAULT 'reserved' CHECK (state IN ('reserved','sent','ok','failed','unknown','cancelled')),
  reserved_input integer NOT NULL CHECK (reserved_input > 0),
  reserved_output integer NOT NULL CHECK (reserved_output > 0),
  input_tokens integer CHECK (input_tokens >= 0),
  cached_tokens integer CHECK (cached_tokens BETWEEN 0 AND input_tokens),
  output_tokens integer CHECK (output_tokens >= 0),
  cost_usd numeric GENERATED ALWAYS AS (
    ((input_tokens - cached_tokens) * input_price + cached_tokens * cached_price + output_tokens * output_price)
    / 1000000
  ) STORED,
  request_id text,
  reason text,
  reconciled_at timestamptz,
  CHECK ((state IN ('reserved','sent')) = (finished_at IS NULL)),
  CHECK ((state IN ('failed','unknown','cancelled')) = (reason IS NOT NULL)),
  CHECK (state = 'unknown' OR reconciled_at IS NULL),
  CHECK (state NOT IN ('reserved','sent','unknown') OR reconciled_at IS NOT NULL
         OR num_nonnulls(input_tokens, cached_tokens, output_tokens) = 0)
);

CREATE UNIQUE INDEX pending_model_call ON qa.model_calls (task_id)
  WHERE state IN ('reserved','sent') OR (state = 'unknown' AND reconciled_at IS NULL);
CREATE INDEX calls_by_task ON qa.model_calls (task_id);
CREATE INDEX calls_by_date ON qa.model_calls (created_at);

CREATE FUNCTION qa.check_call_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF OLD.state = 'reserved' AND NEW.state IN ('sent','cancelled','unknown')
     OR OLD.state = 'sent' AND NEW.state IN ('ok','failed','unknown')
     OR current_user = 'qa_owner' AND OLD.state = 'unknown' AND NEW.state = 'unknown'
        AND OLD.reconciled_at IS NULL AND NEW.reconciled_at IS NOT NULL THEN
    RETURN NEW;
  END IF;
  RAISE insufficient_privilege USING MESSAGE = 'Изменение обращения запрещено.';
END
$$;
REVOKE ALL ON FUNCTION qa.check_call_transition() FROM PUBLIC;
CREATE TRIGGER check_call_transition BEFORE UPDATE ON qa.model_calls
  FOR EACH ROW EXECUTE FUNCTION qa.check_call_transition();

GRANT SELECT, INSERT (task_id, task_version, participant_id, purpose, provider, model, price_version,
                      input_price, cached_price, output_price, reserved_input, reserved_output),
  UPDATE (state, finished_at, input_tokens, cached_tokens, output_tokens, request_id, reason)
  ON qa.model_calls TO qa_runner;
GRANT SELECT (id, task_id, state, model, input_tokens, output_tokens, cost_usd) ON qa.model_calls TO qa_api;
