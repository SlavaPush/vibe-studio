CREATE TABLE qa.previews (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id text NOT NULL,
  task_id text NOT NULL,
  test_id text NOT NULL,
  base_sha text NOT NULL CHECK (base_sha ~ '^[0-9a-f]{40}$'),
  file_sha256 text NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
  path text NOT NULL CHECK (path ~ '^tests/[A-Za-z0-9][A-Za-z0-9_-]{0,67}\.generated\.users\.ts$'),
  status text NOT NULL CHECK (status IN ('ready', 'exists', 'withheld')),
  reason text CHECK (reason IN ('unsafe', 'source_text', 'check_failed', 'composition')),
  diff text CHECK (octet_length(diff) BETWEEN 1 AND 262144),
  diff_sha256 text CHECK (diff_sha256 ~ '^[0-9a-f]{64}$'),
  commit_sha text CHECK (commit_sha ~ '^[0-9a-f]{40}$'),
  committed_at timestamptz CHECK (committed_at = date_trunc('second', committed_at)),
  commit_message text CHECK (octet_length(commit_message) BETWEEN 1 AND 4096),
  pr_title text CHECK (char_length(pr_title) BETWEEN 1 AND 256),
  pr_body text CHECK (octet_length(pr_body) BETWEEN 1 AND 8192),
  report_url text CHECK (report_url ~ '^https?://[^\s]+$'),
  existing_url text CHECK (existing_url ~ '^https://[^\s]+$'),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (run_id, base_sha),
  UNIQUE (id, run_id, task_id, file_sha256),
  FOREIGN KEY (task_id, test_id, run_id) REFERENCES qa.runs (task_id, test_id, id),
  CHECK (diff IS NULL OR diff_sha256 = encode(sha256(convert_to(diff, 'UTF8')), 'hex')),
  CHECK (CASE status
    WHEN 'ready' THEN reason IS NULL AND existing_url IS NULL AND num_nulls(
      diff, diff_sha256, commit_sha, committed_at, commit_message, pr_title, pr_body, report_url) = 0
    WHEN 'exists' THEN reason IS NULL AND existing_url IS NOT NULL AND num_nonnulls(
      diff, diff_sha256, commit_sha, committed_at, commit_message, pr_title, pr_body, report_url) = 0
    ELSE reason IS NOT NULL AND num_nonnulls(
      diff, diff_sha256, commit_sha, committed_at, commit_message, pr_title, pr_body, report_url, existing_url) = 0
  END)
);

CREATE FUNCTION qa.check_preview() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT EXISTS (
    SELECT FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id JOIN qa.tasks k ON k.id = r.task_id
    JOIN qa.plans p ON p.task_id = t.task_id AND p.version = t.plan_version
    JOIN qa.verifications v ON v.task_id = t.task_id AND v.plan_version = t.plan_version
                           AND v.file_sha256 = t.file_sha256
    WHERE r.id = NEW.run_id AND r.task_id = NEW.task_id AND r.test_id = NEW.test_id AND r.status = 'finished'
      AND r.file_sha256 = NEW.file_sha256 AND t.file_sha256 = NEW.file_sha256 AND t.path = NEW.path
      AND t.content IS NOT NULL AND t.status = 'verified' AND v.structure_ok AND v.review_ok
      AND p.status = 'approved' AND k.kind = 'text' AND k.status = 'ready' AND k.test_id = t.id
  ) THEN
    RAISE EXCEPTION 'preview % does not match a finished run of a verified generated test', NEW.run_id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION qa.check_preview() FROM PUBLIC;
CREATE TRIGGER check_preview BEFORE INSERT ON qa.previews
  FOR EACH ROW EXECUTE FUNCTION qa.check_preview();

CREATE TABLE qa.publications (
  id text PRIMARY KEY CHECK (id ~ '^pub_[A-Za-z0-9_-]{1,64}$'),
  version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  task_id text NOT NULL REFERENCES qa.tasks,
  run_id text NOT NULL,
  preview_id bigint NOT NULL,
  file_sha256 text NOT NULL,
  initiator_id text NOT NULL REFERENCES qa.profiles,
  initiator_name text NOT NULL,
  suspension_seq integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  status text NOT NULL DEFAULT 'requested'
    CHECK (status IN ('requested', 'opened', 'failed', 'unknown', 'cancelled')),
  branch text NOT NULL CHECK (branch = 'qa/' || id),
  pr_url text,
  pr_status text CHECK (pr_status IN ('draft', 'open', 'closed', 'merged')),
  ci_status text CHECK (ci_status IN ('pending', 'passed', 'failed')),
  reason text CHECK (reason ~ '^[a-z][a-z_]{0,63}$'),
  FOREIGN KEY (preview_id, run_id, task_id, file_sha256) REFERENCES qa.previews (id, run_id, task_id, file_sha256),
  CHECK ((status IN ('failed', 'cancelled')) = (reason IS NOT NULL)),
  CHECK (status = 'opened' OR num_nonnulls(pr_url, pr_status, ci_status) = 0)
);
CREATE UNIQUE INDEX active_publication ON qa.publications (file_sha256) WHERE status IN ('requested', 'unknown');
CREATE INDEX publications_by_task ON qa.publications (task_id, created_at);

CREATE FUNCTION qa.check_publication() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status = 'requested' AND NEW.version = 1 AND EXISTS (
      SELECT FROM qa.previews v JOIN qa.tasks k ON k.id = v.task_id
      WHERE v.id = NEW.preview_id AND v.status = 'ready' AND k.author_id = NEW.initiator_id
    ) THEN
      RETURN NEW;
    END IF;
    RAISE EXCEPTION 'publication % must be requested by the task author for a ready preview', NEW.id
      USING ERRCODE = 'check_violation';
  END IF;
  IF (NEW.id, NEW.task_id, NEW.run_id, NEW.preview_id, NEW.file_sha256, NEW.initiator_id, NEW.initiator_name,
      NEW.suspension_seq, NEW.created_at, NEW.branch)
     = (OLD.id, OLD.task_id, OLD.run_id, OLD.preview_id, OLD.file_sha256, OLD.initiator_id, OLD.initiator_name,
        OLD.suspension_seq, OLD.created_at, OLD.branch)
     AND NEW.version = OLD.version + 1 AND (
       OLD.status = 'requested' AND NEW.status IN ('opened', 'failed', 'unknown', 'cancelled')
       OR OLD.status = 'unknown' AND NEW.status IN ('opened', 'failed', 'cancelled')
       OR OLD.status = 'failed' AND NEW.status IN ('requested', 'cancelled')
       OR OLD.status = 'opened' AND NEW.status = 'opened'
     ) THEN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
  END IF;
  RAISE insufficient_privilege USING MESSAGE = 'Изменение публикации запрещено.';
END
$$;
REVOKE ALL ON FUNCTION qa.check_publication() FROM PUBLIC;
CREATE TRIGGER check_publication BEFORE INSERT OR UPDATE ON qa.publications
  FOR EACH ROW EXECUTE FUNCTION qa.check_publication();

GRANT SELECT ON qa.previews, qa.publications TO qa_api, qa_runner;
GRANT INSERT (run_id, task_id, test_id, base_sha, file_sha256, path, status, reason, diff, diff_sha256, commit_sha,
              committed_at, commit_message, pr_title, pr_body, report_url, existing_url) ON qa.previews TO qa_runner;
GRANT INSERT (id, task_id, run_id, preview_id, file_sha256, initiator_id, initiator_name, suspension_seq, branch)
  ON qa.publications TO qa_api;
GRANT UPDATE (version, status, reason) ON qa.publications TO qa_runner;
