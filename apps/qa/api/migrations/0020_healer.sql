ALTER TABLE qa.runs
  ADD CONSTRAINT runs_task_run_key UNIQUE (task_id, id),
  DROP CONSTRAINT runs_task_id_test_id_source_run_id_fkey,
  ADD CONSTRAINT runs_source_run_fkey FOREIGN KEY (task_id, source_run_id) REFERENCES qa.runs (task_id, id);

ALTER TABLE qa.tasks
  DROP CONSTRAINT tasks_id_test_id_first_run_id_fkey,
  ADD CONSTRAINT tasks_first_run_fkey FOREIGN KEY (id, first_run_id) REFERENCES qa.runs (task_id, id)
    DEFERRABLE INITIALLY DEFERRED;

CREATE UNIQUE INDEX one_healer ON qa.agent_runs (task_id) WHERE kind = 'healer' AND fallback_of IS NULL;
