"""A stable journal interface over legacy rows, 15-minute hot buckets and quarantine.

The legacy table is never rewritten or attached while serving traffic. A logical
view keeps archives and projection compatible during bounded online cleanup.
"""
from datetime import datetime,timedelta,timezone

COLUMNS='id partition run_id attempt_id task_id domain_id host owner generation outcome terminal block_id payload dataset_id protocol received_at state failures error projected_at archive_id'.split()
DEFAULTS={'id':"nextval(pg_get_serial_sequence('get_pipeline_inbox','id'))",'protocol':'2','received_at':'now()','state':"'ready'",'failures':'0'}
IMMUTABLE=set(COLUMNS)-{'payload','state','failures','error','projected_at','archive_id','received_at'}
columns=','.join(COLUMNS)
values=','.join('coalesce(NEW.'+c+','+DEFAULTS[c]+')' if c in DEFAULTS else 'NEW.'+c for c in COLUMNS)
returned='\n'.join('NEW.'+c+'=current_row.'+c+';' for c in COLUMNS)
merge='\n'.join('IF NEW.'+c+' IS DISTINCT FROM OLD.'+c+' THEN current_row.'+c+'=NEW.'+c+'; END IF;' for c in COLUMNS if c not in IMMUTABLE)
immutable=' OR '.join('NEW.'+c+' IS DISTINCT FROM OLD.'+c for c in sorted(IMMUTABLE))
assignments=','.join(c+'=($1).'+c for c in COLUMNS if c not in IMMUTABLE)
SCHEMA=f'''
CREATE TABLE IF NOT EXISTS get_journal_config(id integer PRIMARY KEY CHECK(id=1),enabled boolean NOT NULL DEFAULT false);
INSERT INTO get_journal_config(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_journal_hot (LIKE get_pipeline_inbox INCLUDING DEFAULTS) PARTITION BY RANGE(received_at);
CREATE TABLE IF NOT EXISTS get_journal_quarantine (LIKE get_pipeline_inbox INCLUDING DEFAULTS);
DO $journal_default$ BEGIN
 EXECUTE format('ALTER TABLE get_journal_hot ALTER COLUMN id SET DEFAULT nextval(%L::regclass)',pg_get_serial_sequence('get_pipeline_inbox','id'));
END $journal_default$;
CREATE UNIQUE INDEX IF NOT EXISTS get_journal_quarantine_id ON get_journal_quarantine(id);
CREATE INDEX IF NOT EXISTS get_journal_hot_run ON get_journal_hot(run_id,id);
CREATE INDEX IF NOT EXISTS get_journal_hot_ready_age ON get_journal_hot(received_at) WHERE state='ready';
CREATE INDEX IF NOT EXISTS get_journal_hot_id ON get_journal_hot(id);
CREATE INDEX IF NOT EXISTS get_journal_hot_ready ON get_journal_hot(partition,id) WHERE state='ready';
CREATE INDEX IF NOT EXISTS get_journal_hot_archive ON get_journal_hot(id) WHERE archive_id IS NULL AND payload IS NOT NULL;
CREATE INDEX IF NOT EXISTS get_journal_hot_block ON get_journal_hot(block_id,id);
CREATE INDEX IF NOT EXISTS get_journal_hot_archive_rows ON get_journal_hot(archive_id,id);
CREATE INDEX IF NOT EXISTS get_journal_quarantine_archive ON get_journal_quarantine(archive_id,id);
CREATE OR REPLACE VIEW get_journal_rows AS
 SELECT {columns},'legacy'::text AS storage FROM get_pipeline_inbox UNION ALL
 SELECT {columns},'hot'::text FROM get_journal_hot UNION ALL
 SELECT {columns},'quarantine'::text FROM get_journal_quarantine;
CREATE OR REPLACE FUNCTION get_journal_write() RETURNS trigger LANGUAGE plpgsql AS $function$
DECLARE source_table text;target_table text;current_row get_pipeline_inbox%ROWTYPE;hot boolean;
BEGIN
 SELECT enabled INTO hot FROM get_journal_config WHERE id=1;
 IF TG_OP='INSERT' THEN
  target_table=CASE WHEN hot THEN 'get_journal_hot' ELSE 'get_pipeline_inbox' END;
  EXECUTE format('INSERT INTO %I ({columns}) OVERRIDING SYSTEM VALUE VALUES (' || {repr(values).replace(chr(34),chr(34))} || ') RETURNING {columns}',target_table)
   INTO current_row USING NEW;
  {returned}
  NEW.storage=CASE WHEN hot THEN 'hot' ELSE 'legacy' END;
  RETURN NEW;
 END IF;
 source_table=CASE OLD.storage WHEN 'legacy' THEN 'get_pipeline_inbox' WHEN 'hot' THEN 'get_journal_hot' WHEN 'quarantine' THEN 'get_journal_quarantine' ELSE NULL END;
 IF source_table IS NULL THEN RAISE EXCEPTION 'Invalid journal storage'; END IF;
 EXECUTE format('SELECT {columns} FROM %I WHERE id=$1 AND received_at=$2 FOR UPDATE',source_table) INTO current_row USING OLD.id,OLD.received_at;
 IF current_row.id IS NULL THEN RETURN NULL; END IF;
 IF TG_OP='DELETE' THEN
  IF current_row.state IS DISTINCT FROM OLD.state OR current_row.archive_id IS DISTINCT FROM OLD.archive_id OR current_row.payload IS DISTINCT FROM OLD.payload THEN RETURN NULL; END IF;
  EXECUTE format('DELETE FROM %I WHERE id=$1 AND received_at=$2',source_table) USING OLD.id,OLD.received_at;
  RETURN OLD;
 END IF;
 IF {immutable} OR NEW.received_at IS DISTINCT FROM OLD.received_at THEN RAISE EXCEPTION 'Journal identity is immutable'; END IF;
 {merge}
 target_table=source_table;
 IF current_row.state='quarantined' THEN target_table='get_journal_quarantine'; END IF;
 IF OLD.storage='quarantine' AND current_row.state='ready' THEN
  target_table=CASE WHEN hot THEN 'get_journal_hot' ELSE 'get_pipeline_inbox' END;
  current_row.received_at=now();current_row.archive_id=NULL;current_row.failures=0;current_row.error=NULL;current_row.projected_at=NULL;
 END IF;
 IF target_table!=source_table THEN
  EXECUTE format('INSERT INTO %I ({columns}) OVERRIDING SYSTEM VALUE SELECT ($1).*',target_table) USING current_row;
  EXECUTE format('DELETE FROM %I WHERE id=$1 AND received_at=$2',source_table) USING OLD.id,OLD.received_at;
 ELSE
  EXECUTE format('UPDATE %I SET {assignments} WHERE id=$2 AND received_at=$3',source_table) USING current_row,OLD.id,OLD.received_at;
 END IF;
 {returned}
 NEW.storage=CASE target_table WHEN 'get_journal_hot' THEN 'hot' WHEN 'get_journal_quarantine' THEN 'quarantine' ELSE 'legacy' END;
 RETURN NEW;
END
$function$;
DROP TRIGGER IF EXISTS journal_write ON get_journal_rows;
CREATE TRIGGER journal_write INSTEAD OF INSERT OR UPDATE OR DELETE ON get_journal_rows FOR EACH ROW EXECUTE FUNCTION get_journal_write();
'''
# PL/pgSQL dynamic SQL uses positional parameters, never references NEW inside EXECUTE.
insert_values=','.join('coalesce(($1).'+c+','+DEFAULTS[c]+')' if c in DEFAULTS else '($1).'+c for c in COLUMNS)
quoted="'"+insert_values.replace("'","''")+"'"
start=SCHEMA.index("VALUES (' || ")+len("VALUES (' || ")
end=SCHEMA.index(" || ') RETURNING",start)
SCHEMA=SCHEMA[:start]+quoted+SCHEMA[end:]


def ensure_windows(db,now=None,hours=4):
    from psycopg import sql
    now=now or datetime.now(timezone.utc)
    start=now.replace(minute=now.minute//15*15,second=0,microsecond=0)
    for n in range(hours*4+1):
        lower=start+timedelta(minutes=15*n);upper=lower+timedelta(minutes=15)
        name='get_journal_'+lower.strftime('%Y%m%d_%H%M')
        if db.execute('SELECT to_regclass(%s)',(name,)).fetchone()[0]:continue
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(hashtext('journal-partitions'))")
            db.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {} PARTITION OF get_journal_hot FOR VALUES FROM ({}) TO ({})').format(sql.Identifier(name),sql.Literal(lower),sql.Literal(upper)))


def reclaim(db,now=None):
    """Drop at most one aged, fully archived/projected and checkpointed bucket."""
    from psycopg import sql
    now=now or datetime.now(timezone.utc)
    rows=db.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid WHERE i.inhparent='get_journal_hot'::regclass ORDER BY c.relname").fetchall()
    for (name,) in rows:
        try:start=datetime.strptime(name,'get_journal_%Y%m%d_%H%M').replace(tzinfo=timezone.utc)
        except ValueError:continue
        if now-start<timedelta(minutes=45):continue
        with db.transaction():
            db.execute("SET LOCAL lock_timeout='1s'");db.execute("SET LOCAL statement_timeout='5s'")
            # The bucket can receive no new events after its time boundary.
            db.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(sql.Identifier(name)))
            unsafe=db.execute(sql.SQL("""SELECT 1 FROM {} e LEFT JOIN get_pipeline_archives a ON a.id=e.archive_id
                WHERE e.state!='projected' OR a.state IS DISTINCT FROM 'verified'
                OR e.received_at>now()-interval '30 minutes'
                OR (e.block_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM get_block_lifecycle p WHERE p.block_id=e.block_id)) LIMIT 1""").format(sql.Identifier(name))).fetchone()
            if unsafe:continue
            db.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(name)));return name
    return None


def target(db):
    return 'get_journal_hot' if db.execute('SELECT enabled FROM get_journal_config WHERE id=1').fetchone()[0] else 'get_pipeline_inbox'


def mark(db,ids,state=None,error=None):
    from psycopg import sql
    if state not in (None,'projected','quarantined'):raise ValueError('Unsupported journal transition')
    for table in ('get_pipeline_inbox','get_journal_hot'):
        if state=='quarantined':
            expressions=','.join("'quarantined'" if c=='state' else 'failures+1' if c=='failures' else '%s::text' if c=='error' else c for c in COLUMNS)
            db.execute(sql.SQL('WITH moved AS (DELETE FROM {} WHERE id=ANY(%s) AND state=\'ready\' RETURNING *) INSERT INTO get_journal_quarantine ('+columns+') SELECT '+expressions+' FROM moved').format(sql.Identifier(table)),(ids,error))
        elif state=='projected':
            db.execute(sql.SQL("UPDATE {} SET state='projected',projected_at=now(),error=NULL WHERE id=ANY(%s) AND state='ready'").format(sql.Identifier(table)),(ids,))
        else:db.execute(sql.SQL('UPDATE {} SET failures=failures+1,error=%s WHERE id=ANY(%s)').format(sql.Identifier(table)),(error,ids))


def set_archive(db,ids,archive,previous=None):
    from psycopg import sql
    total=0
    for table in ('get_pipeline_inbox','get_journal_hot','get_journal_quarantine'):
        total+=db.execute(sql.SQL('UPDATE {} SET archive_id=%s WHERE id=ANY(%s) AND archive_id IS NOT DISTINCT FROM %s').format(sql.Identifier(table)),(archive,ids,previous)).rowcount
    return total


def replay(db,ids):
    from psycopg import sql
    with db.transaction():
        expressions=','.join("'ready'" if c=='state' else '0' if c=='failures' else 'NULL' if c in ('archive_id','error','projected_at') else 'now()' if c=='received_at' else c for c in COLUMNS)
        rows=db.execute(sql.SQL('WITH moved AS (DELETE FROM get_journal_quarantine WHERE id=ANY(%s) AND payload IS NOT NULL RETURNING *) INSERT INTO {} ('+columns+') SELECT '+expressions+' FROM moved RETURNING id').format(sql.Identifier(target(db))),(ids,)).fetchall()
        return [{'id':r[0]} for r in rows]
