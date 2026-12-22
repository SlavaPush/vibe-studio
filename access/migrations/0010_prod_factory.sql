DO $$
DECLARE
  v_name text;
  v_check text;
  v_function text := pg_get_functiondef('environments.register(text,text,text,text,text,text)'::regprocedure);
BEGIN
  SELECT conname, pg_get_constraintdef(oid) INTO STRICT v_name, v_check
  FROM pg_constraint
  WHERE conrelid = 'environments.versions'::regclass AND contype = 'c'
    AND pg_get_constraintdef(oid) LIKE '%(environment = ''stage''::text) AND %';
  EXECUTE format('ALTER TABLE environments.versions DROP CONSTRAINT %I', v_name);
  EXECUTE format(
    'ALTER TABLE environments.versions ADD CONSTRAINT %I %s',
    v_name, replace(v_check, '(environment = ''stage''::text) AND ', '')
  );

  IF position('p_environment <> ''stage'' OR p_change IS NULL' IN v_function) = 0 THEN
    RAISE EXCEPTION 'в environments.register не найдено ограничение фабрики';
  END IF;
  EXECUTE replace(v_function, 'p_environment <> ''stage'' OR p_change IS NULL', 'p_change IS NULL');
END
$$;
