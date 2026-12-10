"""Coarse dataset ownership; per-domain records are written only on result arrival.

The existing result projection and retry policy remain shared with legacy runs.
A task lease exists only inside the result transaction, never in worker heartbeats.
"""
import json
from uuid import UUID,uuid4
from . import store,pipeline

DEFAULT_SIZE=50000
MAX_SIZE=100000


def create_run(db,name,datasets,worker_ids=None,ranges=None,size=DEFAULT_SIZE,plugin_slugs=None):
    if type(size) is not int or not 1<=size<=MAX_SIZE:raise ValueError('Invalid block size')
    with db.transaction():
        ident=store.create_run(db,name,datasets,worker_ids,ranges,plugin_slugs=plugin_slugs)
        db.execute("UPDATE get_runs SET policy=policy || %s::jsonb WHERE id=%s",(json.dumps({'dispatch':'dataset_blocks','block_size':size}),ident))
    return ident


def targets(db,block):
    ident,run,dataset,after,through,generation=block
    rows=db.execute('''SELECT m.id,d.host,coalesce(p.attempts,t.attempts,0)+1,extract(epoch from coalesce(p.due_at,t.due_at))
        FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id
        LEFT JOIN LATERAL (SELECT state,attempts,due_at,id FROM get_tasks WHERE run_id=%s AND dataset_id=m.dataset_id AND domain_id=m.domain_id LIMIT 1) t ON true
        LEFT JOIN get_pipeline_members p ON p.run_id=%s AND p.member_id=m.id
        WHERE m.dataset_id=%s AND m.id>%s AND m.id<=%s AND (coalesce(p.state,t.state,'new') NOT IN ('done','failed','cancelled')) ORDER BY m.id''',(run,run,dataset,after,through)).fetchall()
    state,policy=db.execute('SELECT state,policy FROM get_runs WHERE id=%s',(run,)).fetchone()
    return {'id':str(ident),'run_id':str(run),'dataset_id':str(dataset),'generation':generation,'state':state,
            'profile':'plugins' if policy.get('plugin_slugs') else 'wordpress','plugin_slugs':policy.get('plugin_slugs',[]),'targets':[{'id':r[0],'host':r[1],'attempt':r[2],'due_at':float(r[3] or 0)} for r in rows]}


def claim(db,owner,known=None):
    known=[str(UUID(x)) for x in (known or [])]
    if len(known)>2:raise ValueError('At most two active blocks')
    with db.transaction():
        # Serialize allocation per worker, including concurrent/replayed claims.
        db.execute('SELECT id FROM get_workers WHERE id=%s FOR UPDATE',(owner,))
        active=db.execute("SELECT b.id,b.run_id,b.dataset_id,b.after_cursor,b.through_cursor,b.generation FROM get_blocks b LEFT JOIN get_block_leases l ON l.block_id=b.id WHERE b.owner=%s AND b.state='leased' AND coalesce(l.expires_at,b.expires_at)>now() ORDER BY b.id",(owner,)).fetchall()
        for row in active:
            if str(row[0]) not in known:return targets(db,row)
        if len(active)>=2:return None
        row=db.execute('''SELECT b.id,b.run_id,b.dataset_id,b.after_cursor,b.through_cursor,b.generation
            FROM get_blocks b JOIN get_runs r ON r.id=b.run_id LEFT JOIN get_block_leases l ON l.block_id=b.id
            WHERE b.state='leased' AND coalesce(l.expires_at,b.expires_at)<=now() AND r.state='running'
            AND (r.policy->'worker_ids' IS NULL OR r.policy->'worker_ids' ? %s)
            ORDER BY b.expires_at,b.id FOR UPDATE OF b SKIP LOCKED LIMIT 1''',(owner,)).fetchone()
        if row:
            generation=row[5]+1
            db.execute("UPDATE get_blocks SET owner=%s,generation=%s,expires_at=now()+interval '120 seconds' WHERE id=%s",(owner,generation,row[0]))
            if pipeline.enabled(db,owner):db.execute("INSERT INTO get_block_leases(block_id,owner,generation,expires_at) VALUES(%s,%s,%s,now()+interval '120 seconds') ON CONFLICT(block_id) DO UPDATE SET owner=excluded.owner,generation=excluded.generation,expires_at=excluded.expires_at",(row[0],owner,generation))
            else:db.execute('DELETE FROM get_block_leases WHERE block_id=%s',(row[0],))
            return targets(db,(*row[:5],generation))
        selected=db.execute('''SELECT rd.run_id,rd.dataset_id,rd.cursor,rd.upper_cursor,r.policy
            FROM get_run_datasets rd JOIN get_runs r ON r.id=rd.run_id
            WHERE r.state='running' AND r.policy->>'dispatch'='dataset_blocks' AND NOT rd.exhausted
            AND (r.policy->'worker_ids' IS NULL OR r.policy->'worker_ids' ? %s)
            ORDER BY rd.last_produced_at,rd.dataset_id FOR UPDATE OF rd SKIP LOCKED LIMIT 1''',(owner,)).fetchone()
        if not selected:return None
        run,dataset,after,upper,policy=selected
        count,through=db.execute('''SELECT count(*),max(id) FROM (SELECT id FROM get_dataset_domains
            WHERE dataset_id=%s AND id>%s AND id<=%s ORDER BY id LIMIT %s) x''',(dataset,after,upper,policy['block_size'])).fetchone()
        db.execute('UPDATE get_run_datasets SET cursor=%s,exhausted=%s,last_produced_at=now() WHERE run_id=%s AND dataset_id=%s',(through or after,not count or through==upper,run,dataset))
        if not count:return None
        ident=uuid4()
        db.execute("INSERT INTO get_blocks(id,run_id,dataset_id,after_cursor,through_cursor,target_count,owner,generation,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,1,now()+interval '120 seconds')",(ident,run,dataset,after,through,count,owner))
        db.execute('UPDATE get_run_commits SET produced=produced+%s,first_claimed=first_claimed+%s WHERE run_id=%s',(count,count,run))
        if pipeline.enabled(db,owner):db.execute("INSERT INTO get_block_leases(block_id,owner,generation,expires_at) VALUES(%s,%s,1,now()+interval '120 seconds')",(ident,owner))
        return targets(db,(ident,run,dataset,after,through,1))


def heartbeat(db,owner,leases,resources):
    if not isinstance(leases,list) or len(leases)>2:raise ValueError('At most two active blocks')
    with db.transaction():
        renewed=[]
        for lease in sorted(leases,key=lambda x:x['id']):
            if pipeline.enabled(db,owner):
                db.execute('''INSERT INTO get_block_leases(block_id,owner,generation,expires_at)
                    SELECT id,owner,generation,expires_at FROM get_blocks WHERE id=%s AND owner=%s AND generation=%s AND state='leased'
                    ON CONFLICT DO NOTHING''',(UUID(lease['id']),owner,int(lease['generation'])))
                row=db.execute('''UPDATE get_block_leases l SET expires_at=now()+interval '120 seconds' FROM get_blocks b,get_runs r
                    WHERE l.block_id=b.id AND b.run_id=r.id AND l.block_id=%s AND l.owner=%s AND l.generation=%s
                    AND b.owner=l.owner AND b.generation=l.generation AND b.state='leased' AND l.expires_at>now()
                    AND r.state IN ('running','paused') RETURNING l.block_id,r.state''',(UUID(lease['id']),owner,int(lease['generation']))).fetchone()
            else:
                row=db.execute('''UPDATE get_blocks b SET expires_at=now()+interval '120 seconds' FROM get_runs r
                    WHERE b.id=%s AND b.run_id=r.id AND b.owner=%s AND b.generation=%s AND b.state='leased'
                    AND b.expires_at>now() AND r.state IN ('running','paused') RETURNING b.id,r.state''',(UUID(lease['id']),owner,int(lease['generation']))).fetchone()
            if row:renewed.append({'id':str(row[0]),'state':row[1]})
        resources=dict(resources,protocol='dataset_blocks_v1',active_blocks=len(renewed))
        db.execute('UPDATE get_workers SET heartbeat_at=now(),resources=%s::jsonb WHERE id=%s',(json.dumps(resources),owner))
        return renewed


def submit(db,owner,ident,generation,results,deferred=False,protocol=2):
    if not isinstance(results,list) or not 1<=len(results)<=1024:raise ValueError('Expected 1..1024 results')
    if len({int(x['task_id']) for x in results})!=len(results):raise ValueError('Duplicate member')
    with db.transaction():
        block=db.execute('''SELECT b.run_id,b.dataset_id,b.after_cursor,b.through_cursor,b.owner,b.generation,
            coalesce(l.expires_at,b.expires_at)>now(),b.state,r.state FROM get_blocks b JOIN get_runs r ON r.id=b.run_id LEFT JOIN get_block_leases l ON l.block_id=b.id
            WHERE b.id=%s FOR UPDATE OF b''',(UUID(ident),)).fetchone()
        if not block:raise ValueError('Unknown block')
        # Stale generations are explicitly discarded, allowing old local spool cleanup.
        if block[4]!=owner or block[5]!=generation or not block[6] or block[7]!='leased' or block[8] not in ('running','paused'):
            return {'persisted':[],'discarded':[r['attempt_id'] for r in results],'retry':[]}
        run,dataset,after,through=block[:4]
        if deferred or db.execute('SELECT 1 FROM (SELECT attempt_id FROM get_pipeline_receipts WHERE run_id=%s AND origin_pipeline UNION ALL SELECT attempt_id FROM get_receipt_ledger WHERE run_id=%s AND (flags & 4)=4) a WHERE attempt_id=ANY(%s::uuid[]) LIMIT 1',(run,run,[r['attempt_id'] for r in results])).fetchone():
            return pipeline.admit_block(db,owner,ident,run,dataset,after,through,generation,results,protocol)
        if any(type(r.get('attempt',1)) is not int or not 1<=r.get('attempt',1)<=3 for r in results):raise ValueError('Invalid attempt')
        db.execute('CREATE TEMP TABLE IF NOT EXISTS block_incoming(member bigint PRIMARY KEY,attempt integer,attempt_id uuid,taskid bigint,domainid bigint) ON COMMIT DELETE ROWS')
        with db.cursor() as cursor:
            with cursor.copy('COPY block_incoming(member,attempt,attempt_id) FROM STDIN') as copy:
                for r in results:copy.write_row((int(r['task_id']),r.get('attempt',1),UUID(r['attempt_id'])))
        db.execute('ANALYZE block_incoming')
        db.execute('UPDATE block_incoming i SET domainid=(SELECT domain_id FROM get_dataset_domains WHERE id=i.member AND dataset_id=%s AND id>%s AND id<=%s)',(dataset,after,through))
        if db.execute('SELECT 1 FROM block_incoming WHERE domainid IS NULL LIMIT 1').fetchone():raise ValueError('Member outside block')
        db.execute('''WITH created AS (INSERT INTO get_tasks(run_id,dataset_id,domain_id,state,owner,generation,attempts,expires_at)
            SELECT %s,%s,i.domainid,'leased',%s,%s*4+i.attempt,i.attempt,now()+interval '120 seconds'
            FROM block_incoming i WHERE i.attempt=1
            ORDER BY i.domainid ON CONFLICT DO NOTHING RETURNING id,domain_id)
            UPDATE block_incoming i SET taskid=c.id FROM created c WHERE c.domain_id=i.domainid''',(run,dataset,owner,generation))
        if db.execute('SELECT 1 FROM block_incoming WHERE taskid IS NULL LIMIT 1').fetchone():
            db.execute('''UPDATE block_incoming i SET taskid=t.id FROM get_tasks t WHERE i.taskid IS NULL AND t.run_id=%s AND t.dataset_id=%s AND t.domain_id=i.domainid''',(run,dataset))
        rows=db.execute('''SELECT i.member,t.id,t.state,t.attempts,i.attempt,coalesce(a.attempt_id,p.attempt_id,c.attempt_id),t.due_at<=now(),t.owner,t.generation
            FROM block_incoming i JOIN get_tasks t ON t.id=i.taskid
            LEFT JOIN get_attempt_receipts a ON a.attempt_id=i.attempt_id LEFT JOIN get_pipeline_receipts p ON p.run_id=t.run_id AND p.attempt_id=i.attempt_id LEFT JOIN get_receipt_ledger c ON c.run_id=t.run_id AND c.attempt_id=i.attempt_id ORDER BY t.id FOR UPDATE OF t''').fetchall()
        if len(rows)!=len(results):raise ValueError('Attempt sequence mismatch: missing member task')
        # A recovered worker can have a new attempt UUID for a member that
        # already reached a final result. Discard that redundant attempt without
        # poisoning unrelated results in the same upload batch.
        redundant={r[0] for r in rows if not r[5] and r[2] in ('done','failed','cancelled')}
        discarded=[r['attempt_id'] for r in results if int(r['task_id']) in redundant]
        if redundant:
            db.execute('DELETE FROM block_incoming WHERE member=ANY(%s)',(list(redundant),))
            rows=[r for r in rows if r[0] not in redundant]
            results=[r for r in results if int(r['task_id']) not in redundant]
        if not results:return {'persisted':[],'discarded':discarded,'retry':[]}
        bad=next((r for r in rows if not r[5] and not ((r[2]=='leased' and r[3]==r[4] and r[7]==owner and r[8]==generation*4+r[4]) or (r[2]=='ready' and r[4]==r[3]+1 and r[6]))),None)
        if bad:raise ValueError('Attempt sequence mismatch: member='+str(bad[0])+' state='+bad[2]+' previous='+str(bad[3])+' incoming='+str(bad[4]))
        if not deferred and db.execute('SELECT 1 FROM (SELECT attempt_id FROM get_pipeline_receipts WHERE run_id=%s AND origin_pipeline UNION ALL SELECT attempt_id FROM get_receipt_ledger WHERE run_id=%s AND (flags & 4)=4) a WHERE attempt_id=ANY(%s::uuid[]) LIMIT 1',(run,run,[r['attempt_id'] for r in results])).fetchone():deferred=True
        db.execute('''UPDATE get_tasks t SET state='leased',owner=%s,generation=%s*4+i.attempt,
            attempts=i.attempt,expires_at=now()+interval '120 seconds'
            FROM block_incoming i WHERE t.id=i.taskid AND t.state='ready'
            AND NOT EXISTS(SELECT 1 FROM get_attempt_receipts a WHERE a.attempt_id=i.attempt_id)
            AND NOT EXISTS(SELECT 1 FROM get_pipeline_receipts p WHERE p.run_id=t.run_id AND p.attempt_id=i.attempt_id)
            AND NOT EXISTS(SELECT 1 FROM get_receipt_ledger c WHERE c.run_id=t.run_id AND c.attempt_id=i.attempt_id)''',(owner,generation))
        mapping={r[0]:r[1] for r in rows}
        incoming={int(r['task_id']):r for r in results}
        terminals=sum(1 for row in rows if not row[5] and row[2] not in ('done','failed','cancelled') and (incoming[row[0]]['outcome'] not in ('dns_temporary','timeout','transport','rate_limited') or row[4]>=3))
        mapped=[dict(r,task_id=mapping[int(r['task_id'])],generation=generation*4+r.get('attempt',1)) for r in results]
        persisted=pipeline.admit(db,owner,mapped,protocol) if deferred else store.submit(db,owner,mapped,protocol,run)
        db.execute('UPDATE get_blocks SET completed_count=completed_count+%s WHERE id=%s',(terminals,ident))
        retry=db.execute('''SELECT i.member,t.attempts+1,extract(epoch from t.due_at),d.host
            FROM block_incoming i JOIN get_tasks t ON t.id=i.taskid JOIN get_domains d ON d.id=t.domain_id
            WHERE t.state='ready' ''').fetchall()
        return {'ack_stage':'durable' if deferred else 'projected','persisted':persisted,'discarded':discarded,'retry':[{'id':r[0],'attempt':r[1],'due_at':float(r[2]),'host':r[3]} for r in retry]}



def complete(db,owner,ident,generation):
    with db.transaction():
        row=db.execute('''SELECT b.run_id,b.dataset_id,b.after_cursor,b.through_cursor,b.completed_count,b.target_count FROM get_blocks b LEFT JOIN get_block_leases l ON l.block_id=b.id WHERE b.id=%s
            AND b.owner=%s AND b.generation=%s AND b.state='leased' AND coalesce(l.expires_at,b.expires_at)>now() FOR UPDATE OF b''',(UUID(ident),owner,generation)).fetchone()
        if not row:return {'complete':False,'stale':True}
        run,dataset,after,through=row[:4]
        missing=db.execute('''SELECT 1 FROM get_dataset_domains m LEFT JOIN LATERAL (SELECT state,id FROM get_tasks WHERE run_id=%s AND dataset_id=m.dataset_id AND domain_id=m.domain_id LIMIT 1) t ON true
            LEFT JOIN get_pipeline_members p ON p.run_id=%s AND p.member_id=m.id
            WHERE m.dataset_id=%s AND m.id>%s AND m.id<=%s AND coalesce(p.state,t.state,'new') NOT IN ('done','failed') LIMIT 1''',(run,run,dataset,after,through)).fetchone() if row[4]!=row[5] else None
        if missing:return {'complete':False,'stale':False}
        db.execute("UPDATE get_blocks SET state='done',expires_at=NULL WHERE id=%s",(ident,))
        if pipeline.enabled(db,owner):db.execute('INSERT INTO get_pipeline_closed_blocks(block_id,run_id,dataset_id,after_cursor,through_cursor,owner,generation) VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',(ident,run,dataset,after,through,owner,generation))
        return {'complete':True,'stale':False}
