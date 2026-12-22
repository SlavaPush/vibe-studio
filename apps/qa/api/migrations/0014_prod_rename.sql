DO $$
DECLARE
  r record;
  restore text[] := '{}';
  statement text;
BEGIN
  FOR r IN
    SELECT conrelid::regclass AS tbl, conname, pg_get_constraintdef(oid) AS def
    FROM pg_constraint
    WHERE contype = 'c' AND connamespace = 'qa'::regnamespace AND pg_get_constraintdef(oid) LIKE '%''demo-a''%'
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
    restore := restore || format(
      'ALTER TABLE %s ADD CONSTRAINT %I %s', r.tbl, r.conname, replace(r.def, '''demo-a''', '''prod''')
    );
  END LOOP;

  UPDATE qa.measurements SET environment = 'prod' WHERE environment = 'demo-a';
  UPDATE qa.attempt_users SET environment = 'prod' WHERE environment = 'demo-a';
  UPDATE qa.researches SET environment = 'prod' WHERE environment = 'demo-a';
  UPDATE qa.tasks SET target = jsonb_set(target, '{environment}', '"prod"') WHERE target->>'environment' = 'demo-a';
  UPDATE qa.plans SET target = jsonb_set(target, '{environment}', '"prod"') WHERE target->>'environment' = 'demo-a';
  UPDATE qa.runs SET target = jsonb_set(target, '{environment}', '"prod"') WHERE target->>'environment' = 'demo-a';
  UPDATE qa.researches SET target = jsonb_set(target, '{environment}', '"prod"') WHERE target->>'environment' = 'demo-a';

  FOREACH statement IN ARRAY restore LOOP
    EXECUTE statement;
  END LOOP;
END
$$;
