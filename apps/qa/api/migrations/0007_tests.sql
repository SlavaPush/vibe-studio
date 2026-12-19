ALTER TABLE qa.tests
  ADD COLUMN content bytea CHECK (octet_length(content) BETWEEN 1 AND 65536),
  ADD COLUMN research_id text REFERENCES qa.researches,
  ADD COLUMN observations jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(observations) = 'array'),
  ADD CHECK (content IS NULL OR encode(sha256(content), 'hex') = file_sha256),
  ADD CHECK ((content IS NULL) = (research_id IS NULL)),
  ADD CHECK (content IS NULL OR CASE status
    WHEN 'generated' THEN structure_ok IS NULL AND review_ok IS NULL AND review_reason IS NULL AND checked_at IS NULL
    WHEN 'verified' THEN structure_ok IS TRUE AND review_ok IS TRUE AND review_reason IS NOT NULL
                         AND checked_at IS NOT NULL
    ELSE review_reason IS NOT NULL AND checked_at IS NOT NULL
         AND ((structure_ok IS FALSE AND review_ok IS NULL) OR (structure_ok IS TRUE AND review_ok IS FALSE))
  END),
  ADD CHECK (content IS NULL OR path ~ '^tests/[A-Za-z0-9][A-Za-z0-9_-]{0,67}\.generated\.users\.ts$');
CREATE UNIQUE INDEX test_research ON qa.tests (research_id) WHERE research_id IS NOT NULL;

CREATE TABLE qa.verifications (
  task_id text NOT NULL,
  plan_version integer NOT NULL,
  file_sha256 text NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
  structure_ok boolean NOT NULL,
  review_ok boolean,
  reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 2000),
  call_id bigint REFERENCES qa.model_calls,
  checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (task_id, plan_version, file_sha256),
  FOREIGN KEY (task_id, plan_version) REFERENCES qa.plans,
  CHECK ((structure_ok AND review_ok IS NOT NULL AND call_id IS NOT NULL)
         OR (NOT structure_ok AND review_ok IS NULL AND call_id IS NULL))
);

CREATE FUNCTION qa.test_transition() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.content IS NOT NULL AND NEW.status <> 'generated' THEN
      RAISE EXCEPTION 'generated test % must start as generated', NEW.id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF OLD.status <> 'generated' OR NEW.status NOT IN ('verified', 'rejected') THEN
    RAISE EXCEPTION 'test % is final', OLD.id USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.content IS NOT NULL AND NOT EXISTS (
    SELECT FROM qa.verifications v
    WHERE v.task_id = NEW.task_id AND v.plan_version = NEW.plan_version AND v.file_sha256 = NEW.file_sha256
      AND v.structure_ok = NEW.structure_ok AND v.review_ok IS NOT DISTINCT FROM NEW.review_ok
      AND v.reason = NEW.review_reason AND v.checked_at = NEW.checked_at
  ) THEN
    RAISE EXCEPTION 'test % has no matching verification', OLD.id USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.test_transition() FROM PUBLIC;
CREATE TRIGGER test_transition BEFORE INSERT OR UPDATE ON qa.tests
  FOR EACH ROW EXECUTE FUNCTION qa.test_transition();

REVOKE INSERT ON qa.tests FROM qa_api;
GRANT INSERT (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions, structure_ok,
              review_reason, checked_at) ON qa.tests TO qa_api;
GRANT SELECT, INSERT ON qa.verifications TO qa_runner;
GRANT SELECT ON qa.verifications TO qa_api;
