CREATE FUNCTION qa.required_checks(p_checks jsonb) RETURNS text[]
LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog, pg_temp
AS $$
  SELECT coalesce(array_agg(c->>'scenario_id' ORDER BY n), '{}')
  FROM jsonb_array_elements(p_checks) WITH ORDINALITY AS e(c, n) WHERE c->>'selection' = 'required'
$$;

ALTER TABLE qa.plans
  ADD COLUMN blocks_if_missing text[],
  ADD COLUMN answer_quality_caveat text CHECK (answer_quality_caveat <> '');
UPDATE qa.plans SET blocks_if_missing = qa.required_checks(checks);
ALTER TABLE qa.plans
  ALTER COLUMN blocks_if_missing SET NOT NULL,
  ADD CHECK (blocks_if_missing <@ qa.required_checks(checks));

CREATE FUNCTION qa.default_blocks() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  NEW.blocks_if_missing := coalesce(NEW.blocks_if_missing, qa.required_checks(NEW.checks));
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.default_blocks() FROM PUBLIC;
CREATE TRIGGER default_blocks BEFORE INSERT ON qa.plans
  FOR EACH ROW WHEN (NEW.blocks_if_missing IS NULL) EXECUTE FUNCTION qa.default_blocks();

CREATE SEQUENCE qa.task_leases;
ALTER TABLE qa.tasks
  ADD COLUMN lease_no bigint,
  ADD COLUMN lease_until timestamptz,
  ADD CHECK (lease_until IS NULL OR lease_no IS NOT NULL);

CREATE FUNCTION qa.revoke_planning() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  UPDATE qa.tasks SET lease_until = NULL WHERE id = NEW.task_id AND lease_until IS NOT NULL;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.revoke_planning() FROM PUBLIC;
CREATE TRIGGER revoke_planning AFTER INSERT ON qa.cancellations
  FOR EACH ROW WHEN (NEW.task_id IS NOT NULL) EXECUTE FUNCTION qa.revoke_planning();

CREATE TABLE qa.catalog (
  id boolean PRIMARY KEY DEFAULT true CHECK (id),
  catalog_sha text NOT NULL CHECK (catalog_sha ~ '^[0-9a-f]{40}$'),
  scenario_ids text[] NOT NULL CHECK (cardinality(scenario_ids) > 0),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

GRANT SELECT, INSERT, UPDATE, DELETE ON qa.catalog TO qa_runner;
GRANT SELECT ON qa.catalog TO qa_api;
GRANT USAGE ON SEQUENCE qa.task_leases TO qa_runner;
GRANT UPDATE (lease_no, lease_until) ON qa.tasks TO qa_runner;
GRANT UPDATE (history, plan_version, test_id) ON qa.tasks TO qa_api;
GRANT UPDATE (approved_by, approved_at) ON qa.plans TO qa_api;
GRANT SELECT (reconciled_at) ON qa.model_calls TO qa_api;
