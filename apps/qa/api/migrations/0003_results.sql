ALTER TABLE qa.attempts
  ADD COLUMN duration_ms bigint GENERATED ALWAYS AS
    (round(extract(epoch FROM finished_at - started_at) * 1000)) STORED,
  ADD COLUMN category text CHECK (category IN ('assertion', 'environment', 'test', 'unknown')),
  ADD COLUMN assertion_id text,
  ADD COLUMN expected text,
  ADD COLUMN actual text,
  ADD COLUMN steps text[] NOT NULL DEFAULT '{}',
  ADD COLUMN omission text CHECK (omission IN ('missing', 'skipped'));

GRANT UPDATE (category, assertion_id, expected, actual, steps, omission) ON qa.attempts TO qa_runner;
GRANT SELECT (id, run_id, scenario_id, number, status, result, started_at, finished_at, duration_ms,
              category, assertion_id, expected, actual, steps, reasons, omission) ON qa.attempts TO qa_api;

CREATE INDEX attempt_users_attempt ON qa.attempt_users (attempt_id);

CREATE TABLE qa.evidence (
  id text PRIMARY KEY CHECK (id ~ '^fil_[A-Za-z0-9_-]{1,64}$'),
  attempt_id text NOT NULL REFERENCES qa.attempts,
  kind text NOT NULL CHECK (kind IN ('attempt', 'report', 'screenshot', 'trace')),
  artifact text,
  size_bytes bigint CHECK (size_bytes >= 0),
  sha256 text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  source_sha256 text CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
  created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  expires_at timestamptz NOT NULL DEFAULT (statement_timestamp() + interval '336 hours'),
  is_sample boolean NOT NULL DEFAULT false,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'available', 'withheld', 'expired')),
  reason text CHECK (reason IN ('missing', 'corrupt', 'unsafe', 'too_large', 'expired')),
  deleted_at timestamptz,
  UNIQUE NULLS NOT DISTINCT (attempt_id, kind, artifact),
  CHECK ((status IN ('withheld', 'expired')) = (reason IS NOT NULL)),
  CHECK ((status = 'expired') = (reason IS NOT DISTINCT FROM 'expired')),
  CHECK (status IN ('withheld', 'expired') OR num_nulls(size_bytes, sha256, source_sha256) = 0),
  CHECK (deleted_at IS NULL OR status = 'expired'),
  CHECK (NOT is_sample OR status <> 'expired')
);

CREATE VIEW qa.evidence_access AS
SELECT e.id, a.run_id, e.attempt_id, e.kind, e.artifact, e.size_bytes, e.sha256, e.source_sha256, e.created_at,
       CASE WHEN u.last_end IS NULL THEN a.finished_at + interval '10 seconds'
            WHEN u.last_end <= statement_timestamp() THEN u.last_end + interval '10 seconds' END AS available_at,
       CASE WHEN NOT e.is_sample THEN e.expires_at END AS expires_at, e.status, e.reason
FROM qa.evidence e JOIN qa.attempts a ON a.id = e.attempt_id
CROSS JOIN LATERAL (
  SELECT max(least(revoked_at, expires_at)) AS last_end FROM qa.attempt_users WHERE attempt_id = a.id
) u;

GRANT SELECT ON qa.evidence_access TO qa_runner, qa_api;
GRANT SELECT, INSERT, UPDATE (status, reason, deleted_at) ON qa.evidence TO qa_runner;

CREATE FUNCTION qa.hide_evidence(p_id text, p_reason text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  UPDATE qa.evidence
  SET status = CASE WHEN p_reason = 'expired' THEN 'expired' ELSE 'withheld' END, reason = p_reason
  WHERE id = p_id AND (
    (p_reason = 'expired' AND NOT is_sample AND expires_at <= statement_timestamp() AND status <> 'expired')
    OR (p_reason IN ('missing', 'corrupt', 'unsafe', 'too_large') AND status IN ('pending', 'available'))
  )
$$;
REVOKE ALL ON FUNCTION qa.hide_evidence(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION qa.hide_evidence(text, text) TO qa_api;

CREATE FUNCTION qa.evidence_event() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM qa.append_event(r.task_id, 'file_changed', NEW.id, NEW.status, NULL,
    CASE NEW.status WHEN 'pending' THEN 'Файл зарегистрирован.'
                    WHEN 'available' THEN 'Файл доступен.'
                    WHEN 'withheld' THEN 'Выдача файла запрещена.'
                    ELSE 'Срок хранения файла истёк.' END)
  FROM qa.attempts a JOIN qa.runs r ON r.id = a.run_id WHERE a.id = NEW.attempt_id;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.evidence_event() FROM PUBLIC;
CREATE TRIGGER evidence_event AFTER INSERT OR UPDATE OF status ON qa.evidence
  FOR EACH ROW EXECUTE FUNCTION qa.evidence_event();
