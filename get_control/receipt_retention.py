"""Single finished-run retention policy; active receipts never expire."""
from .storage_retention import ownership


def expire(db):
    from psycopg import sql
    row=db.execute("""SELECT r.id FROM get_runs r WHERE r.state IN ('completed','stopped')
        AND r.finished_at<now()-interval '7 days'
        AND (EXISTS(SELECT 1 FROM get_tasks t WHERE t.run_id=r.id)
          OR EXISTS(SELECT 1 FROM get_pipeline_members m WHERE m.run_id=r.id)
          OR to_regclass('get_receipt_run_'||replace(r.id::text,'-','')) IS NOT NULL)
        AND NOT EXISTS(SELECT 1 FROM get_journal_rows e WHERE e.run_id=r.id AND e.state!='projected')
        ORDER BY r.finished_at LIMIT 1""").fetchone()
    if not row:return 0
    run=row[0]
    # Preserve any result still awaiting verified cold archival, and any old
    # metadata not yet committed by the S3 backfill process.
    ids=[r[0] for r in db.execute('''SELECT t.id FROM get_tasks t WHERE t.run_id=%s
        AND NOT EXISTS(SELECT 1 FROM get_results r WHERE r.task_id=t.id)
        AND NOT EXISTS(SELECT 1 FROM get_attempt_receipts a WHERE a.task_id=t.id)
        ORDER BY t.id LIMIT 1000''',(run,)).fetchall()]
    if ids:db.execute('DELETE FROM get_tasks WHERE id=ANY(%s)',(ids,));return len(ids)
    if db.execute('SELECT 1 FROM get_tasks WHERE run_id=%s LIMIT 1',(run,)).fetchone():return 0
    if db.execute('SELECT 1 FROM get_pipeline_receipts WHERE run_id=%s LIMIT 1',(run,)).fetchone():return 0
    name='get_receipt_run_'+run.hex
    exists=db.execute('SELECT to_regclass(%s)',(name,)).fetchone()[0]
    if exists:
        db.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(name)))
    db.execute('DELETE FROM get_pipeline_members WHERE run_id=%s',(run,))
    return int(bool(exists))
