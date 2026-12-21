CREATE OR REPLACE FUNCTION environments.request_research(p_task text, p_initiator text)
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
  PERFORM pg_advisory_xact_lock(hashtext('environments.stage'));
  INSERT INTO environments.stage_requests (kind, object_id, initiator)
    VALUES ('research', p_task, p_initiator) ON CONFLICT DO NOTHING
    RETURNING request_no INTO v_request;
  IF v_request IS NULL THEN
    RAISE EXCEPTION 'у задачи уже есть обращение к stage' USING ERRCODE = '55006';
  END IF;
  RETURN v_request;
END
$$;

CREATE OR REPLACE FUNCTION environments.stage_queue()
RETURNS TABLE (request_no bigint, kind text, object_id text, initiator text, requested_at timestamptz, state text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['qa', 'qa_runner', 'factory']);
  RETURN QUERY
    SELECT r.request_no, r.kind, r.object_id, r.initiator, r.requested_at, r.state
    FROM environments.stage_requests r WHERE r.state <> 'released' ORDER BY r.request_no;
END
$$;
GRANT EXECUTE ON FUNCTION environments.stage_queue() TO factory;

CREATE FUNCTION environments.request_factory_stage(p_kind text, p_release text, p_initiator text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_request environments.stage_requests;
BEGIN
  PERFORM access.caller(ARRAY['factory']);
  IF p_kind IS NULL OR p_kind NOT IN ('release', 'rollback')
    OR p_release IS NULL OR p_release !~ '\Arel_[A-Za-z0-9]{1,60}\Z'
    OR p_initiator IS NULL OR length(p_initiator) NOT BETWEEN 1 AND 64 THEN
    RAISE EXCEPTION 'неверное обращение к stage' USING ERRCODE = '22023';
  END IF;
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'очередь stage требует read committed' USING ERRCODE = '25000';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('environments.stage'));
  SELECT * INTO v_request FROM environments.stage_requests
    WHERE kind IN ('release', 'rollback') AND object_id = p_release AND state <> 'released';
  IF FOUND THEN
    IF v_request.kind <> p_kind OR v_request.initiator <> p_initiator THEN
      RAISE EXCEPTION 'параметры обращения изменились' USING ERRCODE = '22023';
    END IF;
    RETURN v_request.request_no;
  END IF;
  IF EXISTS (SELECT FROM environments.versions WHERE environment = 'stage' AND release_ref = p_release) THEN
    RAISE EXCEPTION 'результат выпуска уже зарегистрирован' USING ERRCODE = '55006';
  END IF;
  INSERT INTO environments.stage_requests (kind, object_id, initiator)
    VALUES (p_kind, p_release, p_initiator) RETURNING request_no INTO v_request.request_no;
  RETURN v_request.request_no;
END
$$;
REVOKE ALL ON FUNCTION environments.request_factory_stage(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.request_factory_stage(text, text, text) TO factory;

CREATE FUNCTION environments.take_factory_stage(p_request bigint)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['factory']);
  IF p_request IS NULL THEN
    RAISE EXCEPTION 'неверное обращение к stage' USING ERRCODE = '22023';
  END IF;
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'очередь stage требует read committed' USING ERRCODE = '25000';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('environments.stage'));
  UPDATE environments.stage_requests SET state = 'held'
    WHERE request_no = p_request AND kind IN ('release', 'rollback') AND state = 'waiting'
      AND request_no = (SELECT min(request_no) FROM environments.stage_requests WHERE state = 'waiting')
      AND NOT EXISTS (SELECT FROM environments.stage_requests WHERE state = 'held');
  RETURN FOUND OR EXISTS (
    SELECT FROM environments.stage_requests
    WHERE request_no = p_request AND kind IN ('release', 'rollback') AND state = 'held'
  );
END
$$;
REVOKE ALL ON FUNCTION environments.take_factory_stage(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.take_factory_stage(bigint) TO factory;

CREATE FUNCTION environments.release_factory_stage(p_request bigint)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['factory']);
  IF p_request IS NULL THEN
    RAISE EXCEPTION 'неверное обращение к stage' USING ERRCODE = '22023';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('environments.stage'));
  UPDATE environments.stage_requests SET state = 'released'
    WHERE request_no = p_request AND kind IN ('release', 'rollback') AND state <> 'released';
  RETURN FOUND;
END
$$;
REVOKE ALL ON FUNCTION environments.release_factory_stage(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION environments.release_factory_stage(bigint) TO factory;

CREATE FUNCTION environments.check_stage_registration()
RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'регистрация stage требует read committed' USING ERRCODE = '25000';
  END IF;
  IF NEW.source = 'admin' AND EXISTS (
    SELECT FROM environments.stage_requests WHERE kind IN ('release', 'rollback') AND state <> 'released'
  ) THEN
    RAISE EXCEPTION 'фабрика ожидает или удерживает доступ к stage' USING ERRCODE = '55006';
  END IF;
  IF NEW.source = 'factory' AND NOT EXISTS (
    SELECT FROM environments.stage_requests WHERE state = 'held' AND object_id = NEW.release_ref
      AND (kind = 'release' OR kind = 'rollback' AND NEW.change = 'rollback')
  ) THEN
    RAISE EXCEPTION 'у выпуска нет доступа к stage' USING ERRCODE = '55006';
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION environments.check_stage_registration() FROM PUBLIC;
CREATE TRIGGER check_stage_registration BEFORE INSERT ON environments.versions
  FOR EACH ROW WHEN (NEW.environment = 'stage') EXECUTE FUNCTION environments.check_stage_registration();
