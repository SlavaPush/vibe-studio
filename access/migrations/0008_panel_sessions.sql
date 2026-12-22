CREATE TABLE access.sessions (
  token_hash bytea PRIMARY KEY CHECK (octet_length(token_hash) = 32),
  account_id uuid NOT NULL REFERENCES access.accounts (id),
  access_version integer NOT NULL,
  expires_at timestamptz NOT NULL DEFAULT now() + interval '7 days'
);

CREATE INDEX sessions_account_id_idx ON access.sessions (account_id);

CREATE FUNCTION access.session_open(
  p_token_hash bytea,
  p_account_id uuid,
  p_access_version integer,
  p_previous_hash bytea
)
RETURNS timestamptz
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  c access.applications := access.caller(ARRAY['factory', 'qa']);
  v_expires_at timestamptz;
BEGIN
  IF p_token_hash IS NULL OR p_account_id IS NULL OR p_access_version IS NULL THEN
    RAISE EXCEPTION 'неверные аргументы' USING ERRCODE = '22023';
  END IF;
  INSERT INTO access.sessions AS s (token_hash, account_id, access_version)
  SELECT p_token_hash, a.id, a.access_version
  FROM access.accounts AS a
  WHERE a.id = p_account_id AND a.access_version = p_access_version
    AND access.visible(a, c) AND access.state_of(a) = 'active'
  RETURNING s.expires_at INTO v_expires_at;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  DELETE FROM access.sessions AS s
  WHERE s.token_hash = p_previous_hash OR s.account_id = p_account_id AND s.expires_at <= now();
  RETURN v_expires_at;
END
$$;
REVOKE ALL ON FUNCTION access.session_open(bytea, uuid, integer, bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.session_open(bytea, uuid, integer, bytea) TO factory, qa_api;

CREATE FUNCTION access.session_status(p_token_hash bytea)
RETURNS TABLE (
  account_id uuid,
  display_name text,
  expires_at timestamptz,
  session_version integer,
  state text,
  access_version integer,
  suspension_seq integer,
  is_test boolean
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  c access.applications := access.caller(ARRAY['factory', 'qa']);
BEGIN
  IF p_token_hash IS NULL THEN
    RAISE EXCEPTION 'p_token_hash не задан' USING ERRCODE = '22023';
  END IF;
  RETURN QUERY
    SELECT a.id, a.display_name, s.expires_at, s.access_version, access.state_of(a), a.access_version,
      a.suspension_seq, a.kind = 'test'
    FROM access.sessions AS s
    JOIN access.accounts AS a ON a.id = s.account_id
    WHERE s.token_hash = p_token_hash AND s.expires_at > now() AND access.visible(a, c);
END
$$;
REVOKE ALL ON FUNCTION access.session_status(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.session_status(bytea) TO factory, qa_api;

CREATE FUNCTION access.session_close(p_token_hash bytea)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_account_id uuid;
BEGIN
  PERFORM access.caller(ARRAY['factory', 'qa']);
  IF p_token_hash IS NULL THEN
    RAISE EXCEPTION 'p_token_hash не задан' USING ERRCODE = '22023';
  END IF;
  DELETE FROM access.sessions AS s WHERE s.token_hash = p_token_hash RETURNING s.account_id INTO v_account_id;
  RETURN v_account_id;
END
$$;
REVOKE ALL ON FUNCTION access.session_close(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.session_close(bytea) TO factory, qa_api;
