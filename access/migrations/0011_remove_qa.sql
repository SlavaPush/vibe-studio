SELECT pg_advisory_xact_lock(hashtext('environments.stage'));
LOCK TABLE access.applications, access.accounts, access.events IN ACCESS EXCLUSIVE MODE;

DELETE FROM environments.stage_requests WHERE kind IN ('run', 'research');
ALTER TABLE environments.stage_requests
  DROP CONSTRAINT stage_requests_kind_check,
  ADD CONSTRAINT stage_requests_kind_check CHECK (kind IN ('release', 'rollback'));

DROP FUNCTION
  environments.take_stage(text, text),
  environments.renew_stage(text),
  environments.release_stage(text),
  environments.request_research(text, text),
  environments.take_research(bigint),
  environments.renew_research(bigint),
  environments.release_research(bigint),
  access.create_test_user(text, integer, text),
  access.revoke_test_user(uuid),
  access.admin_list();

CREATE FUNCTION access.admin_list()
RETURNS TABLE (
  login text,
  display_name text,
  state text,
  created_at timestamptz,
  last_login_chat_stage timestamptz,
  last_login_chat_prod timestamptz,
  last_login_factory timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM access.caller(ARRAY['admin']);
  RETURN QUERY
    SELECT a.login, a.display_name, a.state, a.created_at,
      max(e.at) FILTER (WHERE e.app = 'chat' AND e.environment = 'stage'),
      max(e.at) FILTER (WHERE e.app = 'chat' AND e.environment = 'prod'),
      max(e.at) FILTER (WHERE e.app = 'factory')
    FROM access.accounts AS a
    LEFT JOIN access.events AS e ON e.account_id = a.id AND e.event = 'login'
    WHERE a.kind = 'participant'
    GROUP BY a.id
    ORDER BY a.login COLLATE "C";
END
$$;
REVOKE ALL ON FUNCTION access.admin_list() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.admin_list() TO registry_admin;

CREATE OR REPLACE FUNCTION access.visible(a access.accounts, c access.applications)
RETURNS boolean
LANGUAGE sql
STABLE
SET search_path = pg_catalog, pg_temp
AS $$
  SELECT a.kind = 'participant' AND c.app IN ('chat', 'factory')
    OR a.kind = 'test' AND c.app = 'chat' AND c.environment = a.environment
$$;

DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT pg_get_functiondef(p.oid) AS def
    FROM pg_proc p
    WHERE p.pronamespace IN ('access'::regnamespace, 'environments'::regnamespace) AND p.prosrc LIKE '%''qa%'
  LOOP
    EXECUTE replace(replace(replace(r.def, ', ''qa_runner''', ''), ', ''qa''', ''), '''qa'', ', '');
  END LOOP;
  IF EXISTS (
    SELECT FROM pg_proc p
    WHERE p.pronamespace IN ('access'::regnamespace, 'environments'::regnamespace) AND p.prosrc LIKE '%''qa%'
  ) THEN
    RAISE EXCEPTION 'в функциях реестра осталось приложение qa';
  END IF;
END
$$;

DELETE FROM access.events
WHERE app IN ('qa', 'qa_runner') OR account_id IN (SELECT id FROM access.accounts WHERE kind = 'test');
DELETE FROM access.sessions WHERE account_id IN (SELECT id FROM access.accounts WHERE kind = 'test');
DELETE FROM access.accounts WHERE kind = 'test';
DELETE FROM access.applications WHERE app IN ('qa', 'qa_runner');

ALTER TABLE access.applications
  DROP CONSTRAINT applications_app_check,
  ADD CONSTRAINT applications_app_check CHECK (app IN ('chat', 'factory', 'admin'));

ALTER TABLE access.events
  DROP CONSTRAINT events_app_check,
  ADD CONSTRAINT events_app_check CHECK (app IN ('chat', 'factory', 'admin')),
  DROP CONSTRAINT events_check,
  ADD CONSTRAINT events_check CHECK (
    (environment IS NOT NULL) = (app = 'chat')
    AND (
      event IN ('login', 'logout') AND app IN ('chat', 'factory')
        AND account_id IS NOT NULL AND result = 'ok' AND reason IS NULL
      OR event = 'login_denied' AND app IN ('chat', 'factory')
        AND result = 'denied' AND reason IS NOT NULL AND (account_id IS NULL) = (reason = 'unknown_login')
      OR event IN ('create', 'reset', 'suspend', 'resume', 'revoke') AND app = 'admin'
        AND account_id IS NOT NULL AND result = 'ok' AND reason IS NULL
      OR event IN ('paid_stop', 'paid_allow') AND app = 'admin'
        AND account_id IS NULL AND result = 'ok' AND reason IS NULL
    )
  );

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA access, environments FROM qa_api, qa_runner;
REVOKE ALL ON ALL TABLES IN SCHEMA access, environments FROM qa_api, qa_runner;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA access, environments FROM qa_api, qa_runner;
REVOKE ALL ON SCHEMA access, environments FROM qa_api, qa_runner;
