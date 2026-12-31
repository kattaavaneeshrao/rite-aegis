-- The roles of the cluster (no passwords): "name<TAB>can_login<TAB>member_of_pg_monitor<TAB>superuser". Written by
-- dump-builtin.sh as roles.tsv; restore-external.sh creates the ones the target lacks.
SELECT r.rolname,
       r.rolcanlogin,
       pg_has_role(r.oid, 'pg_monitor', 'member'),
       r.rolsuper
FROM pg_roles r
WHERE r.rolname NOT LIKE 'pg\_%'
ORDER BY 1;
