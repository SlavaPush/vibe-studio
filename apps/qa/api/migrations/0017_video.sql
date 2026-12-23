ALTER TABLE qa.evidence
  DROP CONSTRAINT evidence_kind_check,
  ADD CONSTRAINT evidence_kind_check CHECK (kind IN ('attempt', 'report', 'screenshot', 'trace', 'video')),
  ADD COLUMN title text;

CREATE OR REPLACE VIEW qa.evidence_access AS
SELECT e.id, a.run_id, e.attempt_id, e.kind, e.artifact, e.size_bytes, e.sha256, e.source_sha256, e.created_at,
       CASE WHEN u.last_end IS NULL THEN a.finished_at + interval '10 seconds'
            WHEN u.last_end <= statement_timestamp() THEN u.last_end + interval '10 seconds' END AS available_at,
       CASE WHEN NOT e.is_sample THEN e.expires_at END AS expires_at, e.status, e.reason, e.title
FROM qa.evidence e JOIN qa.attempts a ON a.id = e.attempt_id
CROSS JOIN LATERAL (
  SELECT max(least(revoked_at, expires_at)) AS last_end FROM qa.attempt_users WHERE attempt_id = a.id
) u;
