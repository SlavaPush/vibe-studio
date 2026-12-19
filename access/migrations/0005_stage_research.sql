CREATE FUNCTION environments.request_research(p_task text, p_initiator text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_request bigint;
BEGIN
  PERFORM access.caller(ARRAY['qa_runner']);
  IF p_task IS NULL OR p_task !~ '\Atsk_[A-Za-z0-9_-]{1,64}\Z' OR p_initiator IS NULL
     OR length(p_initiator) NOT BETWEEN 1 AND 64 THEN
    RAISE EXCEPTION 'неверное обращение к stage' USING ERRCODE = '22023';
  END IF;
  INSERT INTO environments.stage_requests (kind, object_id, initiator)
    VALUES ('research', p_task, p_initiator) ON CONFLICT DO NOTHING
    RETURNING request_no INTO v_request;
  IF v_request IS NULL THEN
    RAISE EXCEPTION 'у задачи уже есть обращение к stage' USING ERRCODE = '55006';
  END IF;
  RETURN v_request;
END
$$;
REVOKE ALL ON FUNCTION environments.request_research(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.request_research(text, text) TO qa_runner;

CREATE FUNCTION environments.take_research(p_request bigint)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa_runner']);
  IF p_request IS NULL THEN
    RAISE EXCEPTION 'неверное обращение к stage' USING ERRCODE = '22023';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('environments.stage'));
  UPDATE environments.stage_requests
    SET state = 'held', lease_until = clock_timestamp() + interval '15 seconds'
    WHERE request_no = p_request AND kind = 'research' AND state = 'waiting'
      AND request_no = (SELECT min(request_no) FROM environments.stage_requests WHERE state = 'waiting')
      AND NOT EXISTS (SELECT FROM environments.stage_requests WHERE state = 'held');
  RETURN FOUND;
END
$$;
REVOKE ALL ON FUNCTION environments.take_research(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.take_research(bigint) TO qa_runner;

CREATE FUNCTION environments.renew_research(p_request bigint)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa_runner']);
  UPDATE environments.stage_requests SET lease_until = clock_timestamp() + interval '15 seconds'
    WHERE request_no = p_request AND kind = 'research' AND state = 'held' AND lease_until > clock_timestamp();
  RETURN FOUND;
END
$$;
REVOKE ALL ON FUNCTION environments.renew_research(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.renew_research(bigint) TO qa_runner;

CREATE FUNCTION environments.release_research(p_request bigint)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa_runner']);
  UPDATE environments.stage_requests SET state = 'released', lease_until = NULL
    WHERE request_no = p_request AND kind = 'research' AND state <> 'released';
  RETURN FOUND;
END
$$;
REVOKE ALL ON FUNCTION environments.release_research(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.release_research(bigint) TO qa_runner;
