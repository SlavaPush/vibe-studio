REVOKE ALL ON SCHEMA qa FROM PUBLIC;
GRANT USAGE ON SCHEMA qa TO qa_api, qa_runner;

CREATE TABLE qa.profiles (
  id text PRIMARY KEY CHECK (id ~ '^prt_[A-Za-z0-9_-]{1,64}$'),
  account_id uuid NOT NULL UNIQUE,
  display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 64)
);

CREATE TABLE qa.sessions (
  token_hash bytea PRIMARY KEY CHECK (length(token_hash) = 32),
  account_id uuid NOT NULL REFERENCES qa.profiles(account_id),
  access_version integer NOT NULL,
  expires_at timestamptz NOT NULL DEFAULT (now() + interval '7 days')
);

CREATE TABLE qa.measurements (
  environment text PRIMARY KEY CHECK (environment IN ('stage', 'demo-a')),
  version_no integer NOT NULL CHECK (version_no >= 1),
  commit_sha text CHECK (commit_sha ~ '^[0-9a-f]{40}$'),
  instance text CHECK (instance <> ''),
  checked_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE qa.saved_scenarios (
  scenario_id text PRIMARY KEY CHECK (scenario_id ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'),
  title text NOT NULL,
  test_sha text NOT NULL CHECK (test_sha ~ '^[0-9a-f]{40}$'),
  file_sha256 text NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
  path text NOT NULL CHECK (path ~ '^([A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.ts$'),
  rules_sha text NOT NULL CHECK (rules_sha ~ '^[0-9a-f]{40}$'),
  diff_known boolean NOT NULL,
  criteria jsonb NOT NULL CHECK (jsonb_array_length(criteria) > 0),
  checks jsonb NOT NULL,
  data jsonb NOT NULL,
  assertions jsonb NOT NULL,
  CHECK (checks @> '[{"scenario_id":"smoke","selection":"required","has_test":true}]'),
  CHECK (checks @> jsonb_build_array(jsonb_build_object('scenario_id', scenario_id, 'selection', 'required', 'has_test', true))),
  CHECK (scenario_id = 'chat-reply' OR NOT checks @> '[{"scenario_id":"chat-reply","selection":"required"}]')
);

CREATE TABLE qa.tasks (
  id text PRIMARY KEY CHECK (id ~ '^tsk_[A-Za-z0-9_-]{1,64}$'),
  author_id text NOT NULL REFERENCES qa.profiles,
  author_name text NOT NULL,
  suspension_seq integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  kind text NOT NULL CHECK (kind IN ('saved', 'text')),
  text text,
  scenario_id text,
  target jsonb NOT NULL,
  mode text NOT NULL CHECK (mode IN ('none', 'live', 'mock')),
  status text NOT NULL CHECK (status IN ('planning','needs_input','awaiting_approval','generating','ready','failed','cancelled')),
  step text CHECK (step IN ('plan','research','generate','verify','start')),
  question text,
  reason text,
  plan_version integer,
  test_id text,
  first_run_id text,
  history jsonb NOT NULL DEFAULT '[]',
  CHECK ((kind = 'saved') = (scenario_id IS NOT NULL) AND (kind = 'text') = (text IS NOT NULL)),
  CHECK (kind <> 'saved' OR (status = 'ready' AND mode = 'none')),
  CHECK ((status = 'ready') = (first_run_id IS NOT NULL)),
  CHECK (status <> 'ready' OR (plan_version IS NOT NULL AND test_id IS NOT NULL))
);

CREATE TABLE qa.plans (
  task_id text NOT NULL REFERENCES qa.tasks,
  version integer NOT NULL CHECK (version >= 1),
  created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  status text NOT NULL CHECK (status IN ('proposed', 'approved', 'superseded')),
  approved_by jsonb,
  approved_at timestamptz,
  target jsonb NOT NULL,
  test_sha text NOT NULL CHECK (test_sha ~ '^[0-9a-f]{40}$'),
  rules_sha text NOT NULL CHECK (rules_sha ~ '^[0-9a-f]{40}$'),
  diff_known boolean NOT NULL,
  criteria jsonb NOT NULL CHECK (jsonb_array_length(criteria) > 0),
  checks jsonb NOT NULL,
  data jsonb NOT NULL,
  PRIMARY KEY (task_id, version)
);

CREATE TABLE qa.tests (
  id text PRIMARY KEY CHECK (id ~ '^tst_[A-Za-z0-9_-]{1,64}$'),
  task_id text NOT NULL,
  plan_version integer NOT NULL,
  scenario_id text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  status text NOT NULL CHECK (status IN ('generated', 'verified', 'rejected')),
  path text NOT NULL,
  file_sha256 text NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
  assertions jsonb NOT NULL,
  structure_ok boolean,
  review_ok boolean,
  review_reason text,
  checked_at timestamptz,
  FOREIGN KEY (task_id, plan_version) REFERENCES qa.plans,
  UNIQUE (task_id, plan_version, id)
);

CREATE TABLE qa.runs (
  id text PRIMARY KEY CHECK (id ~ '^run_[A-Za-z0-9_-]{1,64}$'),
  task_id text NOT NULL,
  test_id text NOT NULL,
  plan_version integer NOT NULL,
  source_run_id text,
  initiator_id text NOT NULL REFERENCES qa.profiles,
  initiator_name text NOT NULL,
  suspension_seq integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  started_at timestamptz,
  finished_at timestamptz,
  version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','waiting_environment','running','finished','cancelled')),
  target jsonb NOT NULL,
  test_sha text NOT NULL CHECK (test_sha ~ '^[0-9a-f]{40}$'),
  file_sha256 text NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
  image text,
  playwright text,
  chromium text,
  observations jsonb NOT NULL DEFAULT '[]',
  conclusion text CHECK (conclusion IN ('stale', 'blocked', 'fail', 'pass')),
  reasons text[] NOT NULL DEFAULT '{}',
  CHECK ((status = 'finished') = (conclusion IS NOT NULL)),
  FOREIGN KEY (task_id, plan_version, test_id) REFERENCES qa.tests(task_id, plan_version, id),
  UNIQUE (task_id, test_id, id),
  FOREIGN KEY (task_id, test_id, source_run_id) REFERENCES qa.runs(task_id, test_id, id)
);

CREATE UNIQUE INDEX first_run ON qa.runs (task_id) WHERE source_run_id IS NULL;
ALTER TABLE qa.tasks
  ADD FOREIGN KEY (id, plan_version) REFERENCES qa.plans DEFERRABLE INITIALLY DEFERRED,
  ADD FOREIGN KEY (id, plan_version, test_id) REFERENCES qa.tests(task_id, plan_version, id) DEFERRABLE INITIALLY DEFERRED,
  ADD FOREIGN KEY (id, test_id, first_run_id) REFERENCES qa.runs(task_id, test_id, id) DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE qa.cancellations (
  task_id text UNIQUE REFERENCES qa.tasks,
  run_id text UNIQUE REFERENCES qa.runs,
  actor jsonb,
  at timestamptz NOT NULL DEFAULT clock_timestamp(),
  reason text NOT NULL CHECK (reason IN ('user_cancelled', 'access_suspended', 'access_revoked')),
  CHECK (num_nonnulls(task_id, run_id) = 1),
  CHECK ((reason = 'user_cancelled') = (actor IS NOT NULL))
);

CREATE TABLE qa.events (
  event_id bigint PRIMARY KEY,
  seq bigint NOT NULL,
  task_id text NOT NULL REFERENCES qa.tasks,
  at timestamptz NOT NULL DEFAULT clock_timestamp(),
  type text NOT NULL CHECK (type IN (
    'task_created','task_changed','plan_changed','test_changed','run_created','run_changed',
    'cancel_requested','attempt_changed','file_changed','report_updated','preview_changed','publication_changed'
  )),
  object_id text NOT NULL,
  status text,
  actor jsonb,
  detail text NOT NULL,
  UNIQUE (task_id, seq)
);

CREATE FUNCTION qa.append_event(
  p_task text, p_type text, p_object text, p_status text, p_actor jsonb, p_detail text
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('qa.events'));
  INSERT INTO qa.events (event_id, seq, task_id, type, object_id, status, actor, detail)
  VALUES (
    (SELECT coalesce(max(event_id), 0) + 1 FROM qa.events),
    (SELECT coalesce(max(seq), 0) + 1 FROM qa.events WHERE task_id = p_task),
    p_task, p_type, p_object, p_status, p_actor, p_detail
  );
END
$$;
REVOKE ALL ON FUNCTION qa.append_event(text, text, text, text, jsonb, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION qa.append_event(text, text, text, text, jsonb, text) TO qa_api, qa_runner;

CREATE TABLE qa.accepted_actions (
  profile_id text NOT NULL REFERENCES qa.profiles,
  idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 8 AND 64),
  method text NOT NULL,
  path text NOT NULL,
  body jsonb NOT NULL,
  http_status integer NOT NULL,
  response text NOT NULL,
  PRIMARY KEY (profile_id, idempotency_key)
);

CREATE TABLE qa.action_log (
  operation_id text PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT clock_timestamp(),
  profile_id text NOT NULL REFERENCES qa.profiles,
  display_name text NOT NULL,
  action text NOT NULL,
  object_id text,
  result text NOT NULL CHECK (result IN ('accepted','denied')),
  reason text
);

GRANT SELECT, INSERT, UPDATE (display_name) ON qa.profiles TO qa_api;
GRANT SELECT, INSERT, DELETE ON qa.sessions TO qa_api;
GRANT SELECT, INSERT ON qa.accepted_actions TO qa_api;
GRANT INSERT ON qa.action_log TO qa_api;
GRANT SELECT (id, account_id) ON qa.profiles TO qa_runner;
GRANT SELECT, INSERT, UPDATE, DELETE ON qa.saved_scenarios, qa.measurements TO qa_runner;
GRANT SELECT ON qa.saved_scenarios, qa.measurements TO qa_api;
GRANT SELECT ON qa.events TO qa_api, qa_runner;
GRANT SELECT, INSERT ON qa.cancellations TO qa_api, qa_runner;
GRANT SELECT, INSERT ON qa.tasks, qa.plans, qa.tests, qa.runs TO qa_api;
GRANT UPDATE (version, status, updated_at, step, question, reason) ON qa.tasks TO qa_api;
GRANT UPDATE (status) ON qa.plans TO qa_api;
GRANT UPDATE (version, status, finished_at, reasons) ON qa.runs TO qa_api;
GRANT SELECT, UPDATE (updated_at, version, target, status, step, question, reason, plan_version, test_id, first_run_id)
  ON qa.tasks TO qa_runner;
GRANT SELECT, INSERT, UPDATE (status) ON qa.plans TO qa_runner;
GRANT SELECT, INSERT, UPDATE (status, structure_ok, review_ok, review_reason, checked_at) ON qa.tests TO qa_runner;
GRANT SELECT, INSERT, UPDATE (started_at, finished_at, version, status, image, playwright, chromium,
                              observations, conclusion, reasons) ON qa.runs TO qa_runner;
