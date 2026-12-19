CREATE TABLE qa.proposals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  task_id text NOT NULL,
  plan_version integer NOT NULL,
  call_id bigint UNIQUE REFERENCES qa.model_calls,
  source_id bigint REFERENCES qa.proposals,
  operations jsonb NOT NULL CHECK (jsonb_typeof(operations) = 'array'
                                   AND jsonb_array_length(operations) BETWEEN 1 AND 20),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (task_id, plan_version) REFERENCES qa.plans,
  CHECK (num_nonnulls(call_id, source_id) = 1)
);
CREATE INDEX proposals_by_task ON qa.proposals (task_id, plan_version);

ALTER TABLE qa.researches
  ADD COLUMN proposal_id bigint REFERENCES qa.proposals,
  ADD COLUMN handled_at timestamptz,
  ADD CHECK (handled_at IS NULL OR status = 'finished');

CREATE TABLE qa.clarifications (
  research_id text NOT NULL REFERENCES qa.researches,
  number integer NOT NULL CHECK (number IN (1, 2)),
  request jsonb NOT NULL CHECK (jsonb_typeof(request) = 'object'),
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'answered', 'closed')),
  operations jsonb CHECK (jsonb_typeof(operations) = 'array' AND jsonb_array_length(operations) BETWEEN 1 AND 20),
  call_id bigint REFERENCES qa.model_calls,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  answered_at timestamptz,
  source_research text,
  source_number integer,
  PRIMARY KEY (research_id, number),
  FOREIGN KEY (source_research, source_number) REFERENCES qa.clarifications (research_id, number),
  CHECK ((status = 'answered') = (operations IS NOT NULL AND call_id IS NOT NULL AND answered_at IS NOT NULL)),
  CHECK ((source_research IS NULL) = (source_number IS NULL)),
  CHECK (source_research IS NULL OR status = 'answered')
);
CREATE UNIQUE INDEX pending_clarification ON qa.clarifications (research_id) WHERE status = 'pending';
CREATE UNIQUE INDEX clarification_call ON qa.clarifications (call_id) WHERE source_research IS NULL;

CREATE FUNCTION qa.check_reused_clarification() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.source_research IS NOT NULL AND NOT EXISTS (
    SELECT FROM qa.clarifications s
    JOIN qa.researches sr ON sr.id = s.research_id JOIN qa.proposals sp ON sp.id = sr.proposal_id
    JOIN qa.researches nr ON nr.id = NEW.research_id JOIN qa.proposals np ON np.id = nr.proposal_id
    WHERE s.research_id = NEW.source_research AND s.number = NEW.source_number AND s.status = 'answered'
      AND s.source_research IS NULL AND s.request = NEW.request AND s.operations = NEW.operations
      AND s.call_id = NEW.call_id AND sr.task_id = nr.task_id AND sr.plan_version = nr.plan_version
      AND coalesce(sp.source_id, sp.id) = coalesce(np.source_id, np.id)
  ) THEN
    RAISE EXCEPTION 'reused clarification does not match its source' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.check_reused_clarification() FROM PUBLIC;
CREATE TRIGGER check_reused_clarification BEFORE INSERT OR UPDATE ON qa.clarifications
  FOR EACH ROW EXECUTE FUNCTION qa.check_reused_clarification();

CREATE FUNCTION qa.close_clarifications() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  UPDATE qa.clarifications SET status = 'closed' WHERE research_id = NEW.id AND status = 'pending';
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.close_clarifications() FROM PUBLIC;
CREATE TRIGGER close_clarifications AFTER UPDATE OF status ON qa.researches
  FOR EACH ROW WHEN (NEW.status IN ('finished', 'cancelled')) EXECUTE FUNCTION qa.close_clarifications();

GRANT SELECT, INSERT (task_id, plan_version, call_id, source_id, operations) ON qa.proposals TO qa_runner;
GRANT INSERT (proposal_id), UPDATE (handled_at) ON qa.researches TO qa_runner;
GRANT SELECT, INSERT (research_id, number, request, status, operations, call_id, answered_at, source_research,
                      source_number),
  UPDATE (status, operations, call_id, answered_at) ON qa.clarifications TO qa_runner;
