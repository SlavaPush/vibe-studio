ALTER TABLE qa.tests
  DROP CONSTRAINT tests_check1,
  ADD CONSTRAINT tests_research_check CHECK (research_id IS NULL OR content IS NOT NULL);

ALTER TABLE qa.verifications
  DROP CONSTRAINT verifications_check,
  ADD CONSTRAINT verifications_check CHECK (
    (structure_ok AND review_ok IS NOT NULL AND (call_id IS NOT NULL OR (review_ok AND reason = 'agent_check')))
    OR (NOT structure_ok AND review_ok IS NULL AND call_id IS NULL)
  );

ALTER TABLE qa.events
  DROP CONSTRAINT events_type_check,
  ADD CONSTRAINT events_type_check CHECK (type IN (
    'task_created','task_changed','plan_changed','test_changed','run_created','run_changed','cancel_requested',
    'attempt_changed','file_changed','report_updated','preview_changed','publication_changed','agent_changed'
  ));
