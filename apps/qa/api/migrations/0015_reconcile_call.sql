CREATE FUNCTION qa.reconcile_call(p_task text) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  call record;
BEGIN
  SELECT id, ceil(extract(epoch FROM created_at + interval '180 seconds' - clock_timestamp()))::integer AS wait
    INTO call FROM qa.model_calls
    WHERE task_id = p_task AND state = 'unknown' AND reconciled_at IS NULL FOR UPDATE;
  IF NOT FOUND OR call.wait > 0 THEN
    RETURN call.wait;
  END IF;
  UPDATE qa.model_calls SET reconciled_at = clock_timestamp() WHERE id = call.id;
  RETURN 0;
END
$$;
REVOKE ALL ON FUNCTION qa.reconcile_call(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION qa.reconcile_call(text) TO qa_api;
