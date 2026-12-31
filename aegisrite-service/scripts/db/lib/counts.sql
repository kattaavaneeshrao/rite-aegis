-- Exact row count of every table in the database psql is connected to: "schema.table<TAB>rows", sorted.
-- Used by dump-builtin.sh (at the source) and verify.sh / restore-external.sh (at the target), so the two lists compare.
SELECT t.table_schema || '.' || t.table_name,
       (xpath('/row/c/text()',
              query_to_xml(format('select count(*) as c from %I.%I', t.table_schema, t.table_name), false, true, '')))[1]::text
FROM information_schema.tables t
WHERE t.table_type = 'BASE TABLE'
  AND t.table_schema NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1;
