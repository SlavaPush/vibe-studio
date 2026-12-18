CREATE TABLE environments.stage_requests (
  request_no bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind text NOT NULL CHECK (kind IN ('research', 'run', 'release', 'rollback')),
  object_id text NOT NULL CHECK (object_id <> ''),
  initiator text NOT NULL CHECK (length(initiator) BETWEEN 1 AND 64),
  requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  state text NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'held', 'released')),
  lease_until timestamptz,
  CHECK ((state = 'held' AND kind IN ('run', 'research')) = (lease_until IS NOT NULL))
);

CREATE UNIQUE INDEX stage_holder ON environments.stage_requests (state) WHERE state = 'held';
CREATE UNIQUE INDEX stage_pending ON environments.stage_requests (kind, object_id) WHERE state <> 'released';

CREATE FUNCTION environments.stage_queue()
RETURNS TABLE (request_no bigint, kind text, object_id text, initiator text, requested_at timestamptz, state text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa', 'qa_runner']);
  RETURN QUERY
    SELECT r.request_no, r.kind, r.object_id, r.initiator, r.requested_at, r.state
    FROM environments.stage_requests r WHERE r.state <> 'released' ORDER BY r.request_no;
END
$$;
REVOKE ALL ON FUNCTION environments.stage_queue() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.stage_queue() TO qa_api, qa_runner;

CREATE FUNCTION environments.take_stage(p_run text, p_initiator text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa_runner']);
  IF p_run IS NULL OR p_run !~ '\Arun_[A-Za-z0-9_-]{1,64}\Z' OR p_initiator IS NULL
     OR length(p_initiator) NOT BETWEEN 1 AND 64 THEN
    RAISE EXCEPTION 'неверное обращение к stage' USING ERRCODE = '22023';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('environments.stage'));
  INSERT INTO environments.stage_requests (kind, object_id, initiator)
    VALUES ('run', p_run, p_initiator) ON CONFLICT DO NOTHING;
  UPDATE environments.stage_requests
    SET state = 'held', lease_until = clock_timestamp() + interval '15 seconds'
    WHERE kind = 'run' AND object_id = p_run AND state = 'waiting'
      AND request_no = (SELECT min(request_no) FROM environments.stage_requests WHERE state = 'waiting')
      AND NOT EXISTS (SELECT FROM environments.stage_requests WHERE state = 'held');
  RETURN FOUND;
END
$$;
REVOKE ALL ON FUNCTION environments.take_stage(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.take_stage(text, text) TO qa_runner;

CREATE FUNCTION environments.renew_stage(p_run text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa_runner']);
  UPDATE environments.stage_requests SET lease_until = clock_timestamp() + interval '15 seconds'
    WHERE kind = 'run' AND object_id = p_run AND state = 'held' AND lease_until > clock_timestamp();
  RETURN FOUND;
END
$$;
REVOKE ALL ON FUNCTION environments.renew_stage(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.renew_stage(text) TO qa_runner;

CREATE FUNCTION environments.release_stage(p_run text)
RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa_runner']);
  UPDATE environments.stage_requests SET state = 'released', lease_until = NULL
    WHERE kind = 'run' AND object_id = p_run AND state <> 'released';
END
$$;
REVOKE ALL ON FUNCTION environments.release_stage(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.release_stage(text) TO qa_runner;
