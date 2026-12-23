CREATE OR REPLACE VIEW qa.model_limits AS
SELECT 8 AS calls_per_task, 20 AS participant_tasks, 20 AS total_tasks,
       128000 AS task_tokens, 1280000 AS participant_tokens, 1280000 AS total_tokens;
