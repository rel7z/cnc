"""Offline reconciliation for a controller upgrade; agents retain their spools."""
import os
from pathlib import Path
import pwd
import sys

for line in Path('/etc/internet-map/control.env').read_text().splitlines():
    if '=' in line:
        key,value=line.split('=',1);os.environ[key]=value.strip('"')
user=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
import psycopg
with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True) as db:
    db.execute(Path('/opt/internet-map/get_control/schema.sql').read_text())
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext('get-metric-reconcile'))")
        db.execute("""WITH counts AS (
            SELECT run.id AS run_id,count(t.id) AS produced,count(t.id) FILTER(WHERE t.attempts>0) AS first_claimed,
                count(t.id) FILTER(WHERE t.state IN ('done','failed')) AS terminals,
                count(t.id) FILTER(WHERE t.state IN ('done','failed') AND r.status_code BETWEEN 100 AND 599) AS responses,
                count(t.id) FILTER(WHERE t.state IN ('done','failed') AND r.cms->>'verdict'='verified') AS verified,
                count(t.id) FILTER(WHERE t.state IN ('done','failed') AND r.cms->>'verdict'='probable') AS probable
            FROM get_runs run LEFT JOIN get_tasks t ON t.run_id=run.id LEFT JOIN get_results r ON r.task_id=t.id GROUP BY run.id
        ), attempts AS (
            SELECT t.run_id,count(*) AS attempts,
                count(*) FILTER(WHERE a.outcome IN ('dns_temporary','timeout','transport','rate_limited')) AS temporary
            FROM get_attempt_receipts a JOIN get_tasks t ON t.id=a.task_id WHERE a.authoritative GROUP BY t.run_id
        ) INSERT INTO get_run_commits(run_id,produced,first_claimed,persisted_terminal,http_responses,wordpress_verified,wordpress_probable,attempts,temporary_attempts)
            SELECT c.run_id,c.produced,c.first_claimed,c.terminals,c.responses,c.verified,c.probable,coalesce(a.attempts,0),coalesce(a.temporary,0)
            FROM counts c LEFT JOIN attempts a ON a.run_id=c.run_id ORDER BY c.run_id
            ON CONFLICT(run_id) DO UPDATE SET produced=excluded.produced,first_claimed=excluded.first_claimed,persisted_terminal=excluded.persisted_terminal,
                http_responses=excluded.http_responses,wordpress_verified=excluded.wordpress_verified,
                wordpress_probable=excluded.wordpress_probable,attempts=excluded.attempts,temporary_attempts=excluded.temporary_attempts""")
print('Reconciled production task/result counters')
