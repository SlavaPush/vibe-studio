CREATE TABLE qa.explanations (
  run_id text PRIMARY KEY REFERENCES qa.runs,
  task_id text NOT NULL UNIQUE REFERENCES qa.tasks,
  status text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'requested', 'accepted', 'failed', 'skipped')),
  reason text CHECK (reason ~ '^[a-z][a-z_]{0,63}$'),
  text text CHECK (char_length(text) BETWEEN 1 AND 500),
  call_id bigint UNIQUE REFERENCES qa.model_calls,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  CHECK ((status IN ('failed', 'skipped')) = (reason IS NOT NULL)),
  CHECK ((status = 'accepted') = (text IS NOT NULL)),
  CHECK ((status = 'accepted') = (call_id IS NOT NULL))
);
CREATE INDEX open_explanations ON qa.explanations (status) WHERE status IN ('waiting', 'requested');

CREATE FUNCTION qa.check_explanation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status = 'waiting' AND EXISTS (
      SELECT FROM qa.runs r JOIN qa.tasks t ON t.id = r.task_id
      WHERE r.id = NEW.run_id AND r.task_id = NEW.task_id AND r.source_run_id IS NULL AND t.kind = 'text'
    ) THEN
      RETURN NEW;
    END IF;
    RAISE EXCEPTION 'explanation % is allowed only for the first run of a text task', NEW.run_id
      USING ERRCODE = 'check_violation';
  END IF;
  IF (NEW.run_id, NEW.task_id, NEW.created_at) = (OLD.run_id, OLD.task_id, OLD.created_at) AND (
    OLD.status = 'waiting' AND NEW.status IN ('requested', 'skipped')
    OR OLD.status = 'requested' AND NEW.status = 'failed'
    OR OLD.status = 'requested' AND NEW.status = 'accepted' AND EXISTS (
      SELECT FROM qa.model_calls c
      WHERE c.id = NEW.call_id AND c.task_id = NEW.task_id AND c.purpose = 'explain' AND c.state = 'ok'
    )
  ) THEN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
  END IF;
  RAISE insufficient_privilege USING MESSAGE = 'Изменение пояснения запрещено.';
END
$$;
REVOKE ALL ON FUNCTION qa.check_explanation() FROM PUBLIC;
CREATE TRIGGER check_explanation BEFORE INSERT OR UPDATE ON qa.explanations
  FOR EACH ROW EXECUTE FUNCTION qa.check_explanation();

GRANT SELECT, INSERT (run_id, task_id), UPDATE (status, reason, text, call_id) ON qa.explanations TO qa_runner;
GRANT SELECT ON qa.explanations TO qa_api;
