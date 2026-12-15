-- DTS/逻辑复制迁移后重置所有序列，避免主键冲突
-- 用法：psql -U sub2api -d <dbname> -f reset-sequences.sql
-- 注意：DTS 重建的表往往丢失序列 OWNED BY 关联，pg_get_serial_sequence 会返回 NULL，
-- 因此这里直接从 pg_attrdef 的列默认值 nextval(...) 中解析序列名。
DO $$
DECLARE
  r record;
  maxval bigint;
  seqname text;
BEGIN
  FOR r IN
    SELECT n.nspname AS sch,
           c.relname AS tbl,
           a.attname AS col,
           pg_get_expr(d.adbin, d.adrelid) AS def
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
    WHERE c.relkind = 'r'
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND pg_get_expr(d.adbin, d.adrelid) LIKE 'nextval(%'
  LOOP
    seqname := substring(r.def from 'nextval\(''([^'']+)''');
    EXECUTE format('SELECT max(%I) FROM %I.%I', r.col, r.sch, r.tbl) INTO maxval;
    IF maxval IS NOT NULL THEN
      EXECUTE format('SELECT setval(%L, %s, true)', seqname, maxval);
      RAISE NOTICE 'setval % (%) -> %', r.tbl, seqname, maxval;
    END IF;
  END LOOP;
END $$;
