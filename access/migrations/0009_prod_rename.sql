DO $$
DECLARE
  r record;
  restore text[] := '{}';
  statement text;
BEGIN
  IF NOT EXISTS (
    SELECT FROM pg_constraint
    WHERE conrelid = 'access.applications'::regclass AND pg_get_constraintdef(oid) LIKE '%''demo-a''%'
  ) THEN
    RETURN;
  END IF;

  FOR r IN
    SELECT conrelid::regclass AS tbl, conname, pg_get_constraintdef(oid) AS def
    FROM pg_constraint
    WHERE contype = 'c'
      AND connamespace IN ('access'::regnamespace, 'environments'::regnamespace)
      AND pg_get_constraintdef(oid) LIKE '%''demo-a''%'
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
    IF r.def NOT LIKE '%base_sha IS NOT NULL%' THEN
      restore := restore || format(
        'ALTER TABLE %s ADD CONSTRAINT %I %s', r.tbl, r.conname, replace(r.def, '''demo-a''', '''prod''')
      );
    END IF;
  END LOOP;

  UPDATE access.accounts SET environment = 'prod' WHERE environment = 'demo-a';
  UPDATE access.applications SET role_name = 'chat_prod', environment = 'prod' WHERE role_name = 'chat_demo_a';
  UPDATE access.events SET environment = 'prod' WHERE environment = 'demo-a';
  UPDATE environments.versions SET environment = 'prod' WHERE environment = 'demo-a';

  FOREACH statement IN ARRAY restore LOOP
    EXECUTE statement;
  END LOOP;

  statement := replace(
    replace(pg_get_functiondef('access.admin_list()'::regprocedure), 'demo_a', 'prod'), 'demo-a', 'prod'
  );
  DROP FUNCTION access.admin_list();
  EXECUTE statement;
  REVOKE ALL ON FUNCTION access.admin_list() FROM PUBLIC;
  GRANT EXECUTE ON FUNCTION access.admin_list() TO registry_admin;

  FOR r IN
    SELECT pg_get_functiondef(p.oid) AS def
    FROM pg_proc p
    WHERE p.pronamespace IN ('access'::regnamespace, 'environments'::regnamespace) AND p.prosrc LIKE '%demo-a%'
  LOOP
    EXECUTE replace(
      replace(r.def, E'\n      OR p_environment = ''demo-a'' AND p_base_sha IS NULL', ''), 'demo-a', 'prod'
    );
  END LOOP;
END
$$;
