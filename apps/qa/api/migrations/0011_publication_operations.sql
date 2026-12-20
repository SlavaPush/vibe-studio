DROP INDEX qa.active_publication;
CREATE UNIQUE INDEX active_publication ON qa.publications (file_sha256)
  WHERE status IN ('requested', 'unknown', 'opened');

ALTER TABLE qa.publications
  ADD CONSTRAINT publication_pr_url
    CHECK (pr_url ~ '^https://[^\s/?#@]+/[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*/pull/[1-9][0-9]{0,9}$'),
  ADD CONSTRAINT publication_opened
    CHECK (status <> 'opened' OR pr_url IS NOT NULL AND pr_status IS NOT NULL);

CREATE OR REPLACE FUNCTION qa.check_publication() RETURNS trigger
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
       current_user <> 'qa_api' AND (
         OLD.status = 'requested' AND NEW.status IN ('opened', 'failed', 'unknown', 'cancelled')
         OR OLD.status = 'unknown' AND NEW.status IN ('opened', 'failed', 'cancelled')
         OR OLD.status = 'failed' AND NEW.status = 'cancelled'
         OR OLD.status = 'opened' AND NEW.status = 'opened' AND NEW.pr_url = OLD.pr_url
       )
       OR current_user <> 'qa_runner' AND OLD.status = 'failed' AND NEW.status = 'requested'
          AND OLD.reason IN ('github_rejected', 'not_created', 'branch_conflict')
     ) THEN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
  END IF;
  RAISE insufficient_privilege USING MESSAGE = 'Изменение публикации запрещено.';
END
$$;

CREATE TABLE qa.publication_operations (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  publication_id text NOT NULL REFERENCES qa.publications,
  attempt integer NOT NULL CHECK (attempt >= 1),
  key text NOT NULL GENERATED ALWAYS AS (publication_id || '/' || attempt::text) STORED UNIQUE,
  branch text NOT NULL,
  commit_sha text NOT NULL CHECK (commit_sha ~ '^[0-9a-f]{40}$'),
  step text NOT NULL DEFAULT 'intent' CHECK (step IN ('intent', 'push', 'pull', 'done')),
  outcome text CHECK (outcome IN ('opened', 'failed', 'cancelled')),
  reason text CHECK (reason ~ '^[a-z][a-z_]{0,63}$'),
  pr_number integer CHECK (pr_number > 0),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (publication_id, attempt),
  CHECK ((step = 'done') = (outcome IS NOT NULL)),
  CHECK (CASE
    WHEN outcome = 'opened' THEN pr_number IS NOT NULL AND reason IS NULL
    WHEN outcome IS NOT NULL THEN pr_number IS NULL AND reason IS NOT NULL
    ELSE pr_number IS NULL AND (reason IS NULL OR step = 'pull' AND reason = 'ambiguous')
  END)
);
CREATE UNIQUE INDEX open_publication_operation ON qa.publication_operations (publication_id) WHERE step <> 'done';

CREATE FUNCTION qa.check_publication_operation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.step = 'intent' AND NEW.outcome IS NULL AND NEW.reason IS NULL AND NEW.pr_number IS NULL
       AND NEW.attempt = 1 + (SELECT count(*) FROM qa.publication_operations WHERE publication_id = NEW.publication_id)
       AND EXISTS (
         SELECT FROM qa.publications b JOIN qa.previews v ON v.id = b.preview_id
         WHERE b.id = NEW.publication_id AND b.status = 'requested' AND b.branch = NEW.branch
           AND v.status = 'ready' AND v.commit_sha = NEW.commit_sha
       ) THEN
      NEW.created_at := clock_timestamp();
      NEW.updated_at := NEW.created_at;
      RETURN NEW;
    END IF;
    RAISE EXCEPTION 'operation for % must start a requested publication with its commit', NEW.publication_id
      USING ERRCODE = 'check_violation';
  END IF;
  IF (NEW.id, NEW.publication_id, NEW.attempt, NEW.branch, NEW.commit_sha, NEW.created_at)
     = (OLD.id, OLD.publication_id, OLD.attempt, OLD.branch, OLD.commit_sha, OLD.created_at)
     AND (
       OLD.step = 'intent' AND NEW.step IN ('intent', 'push', 'pull', 'done')
       OR OLD.step = 'push' AND NEW.step IN ('push', 'pull', 'done')
       OR OLD.step = 'pull' AND NEW.step IN ('pull', 'done')
     ) THEN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
  END IF;
  RAISE insufficient_privilege USING MESSAGE = 'Изменение операции публикации запрещено.';
END
$$;
REVOKE ALL ON FUNCTION qa.check_publication_operation() FROM PUBLIC;
CREATE TRIGGER check_publication_operation BEFORE INSERT OR UPDATE ON qa.publication_operations
  FOR EACH ROW EXECUTE FUNCTION qa.check_publication_operation();

GRANT UPDATE (pr_url, pr_status, ci_status) ON qa.publications TO qa_runner;
GRANT UPDATE (version, status, reason) ON qa.publications TO qa_api;
GRANT SELECT, INSERT (publication_id, attempt, branch, commit_sha), UPDATE (step, outcome, reason, pr_number)
  ON qa.publication_operations TO qa_runner;
