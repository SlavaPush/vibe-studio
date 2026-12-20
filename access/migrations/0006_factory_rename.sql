DO $$
DECLARE
  r record;
  restore text[] := '{}';
  statement text;
BEGIN
  IF NOT EXISTS (
    SELECT FROM pg_constraint
    WHERE conrelid = 'access.applications'::regclass AND pg_get_constraintdef(oid) LIKE '%''office''%'
  ) THEN
    RETURN;
  END IF;

  FOR r IN
    SELECT conrelid::regclass AS tbl, conname, pg_get_constraintdef(oid) AS def
    FROM pg_constraint
    WHERE contype = 'c'
      AND conrelid IN ('access.applications'::regclass, 'access.events'::regclass, 'environments.versions'::regclass)
      AND pg_get_constraintdef(oid) LIKE '%''office''%'
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
    restore := restore || format(
      'ALTER TABLE %s ADD CONSTRAINT %I %s', r.tbl, r.conname, replace(r.def, '''office''', '''factory''')
    );
  END LOOP;

  UPDATE access.applications SET role_name = 'factory' WHERE role_name = 'office';
  UPDATE access.applications SET app = 'factory' WHERE app = 'office';
  UPDATE access.events SET app = 'factory' WHERE app = 'office';
  UPDATE environments.versions SET source = 'factory' WHERE source = 'office';

  FOREACH statement IN ARRAY restore LOOP
    EXECUTE statement;
  END LOOP;

  statement := replace(pg_get_functiondef('access.admin_list()'::regprocedure), 'office', 'factory');
  DROP FUNCTION access.admin_list();
  EXECUTE statement;
  REVOKE ALL ON FUNCTION access.admin_list() FROM PUBLIC;
  GRANT EXECUTE ON FUNCTION access.admin_list() TO registry_admin;

  FOR r IN
    SELECT pg_get_functiondef(p.oid) AS def
    FROM pg_proc p
    WHERE p.pronamespace IN ('access'::regnamespace, 'environments'::regnamespace) AND p.prosrc LIKE '%office%'
  LOOP
    EXECUTE replace(r.def, 'office', 'factory');
  END LOOP;
END
$$;
