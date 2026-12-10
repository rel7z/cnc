import os,unittest
from dataclasses import replace
from uuid import uuid4
from get_control import receipt_ledger as ledger

class FingerprintTests(unittest.TestCase):
 def test_exact_tuple_and_unambiguous_encoding(self):
  baseline=ledger.fingerprint(12,'a|b',3,'timeout','a'*64)
  self.assertEqual(len(baseline),32)
  for fields in [(13,'a|b',3,'timeout','a'*64),(12,'a|c',3,'timeout','a'*64),
                 (12,'a|b',4,'timeout','a'*64),(12,'a|b',3,'transport','a'*64),
                 (12,'a|b',3,'timeout','b'*64)]:
   self.assertNotEqual(baseline,ledger.fingerprint(*fields))
  self.assertNotEqual(ledger.fingerprint(1,'ab',23,'timeout','a'*64),ledger.fingerprint(1,'ab2',3,'timeout','a'*64))
 def test_invalid_digest_is_rejected(self):
  for digest in ['a','g'*64,None]:
   with self.assertRaises(ValueError):ledger.fingerprint(1,'worker',1,'timeout',digest)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class LedgerTests(unittest.TestCase):
 def setUp(self):
  import psycopg
  self.db=psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True)
  self.schema='ledger_test_'+uuid4().hex
  self.db.execute('CREATE SCHEMA '+self.schema);self.db.execute('SET search_path TO '+self.schema)
  self.db.execute(ledger.SCHEMA)
  self.run=uuid4();self.other=uuid4()
  with self.db.transaction():
   ledger.ensure_partition(self.db,self.run);ledger.ensure_partition(self.db,self.other)
  self.receipt=ledger.Receipt.from_legacy(self.run,uuid4(),123,'w1',5,'http_response','a'*64,True,True,True)
 def tearDown(self):
  self.db.execute('DROP SCHEMA '+self.schema+' CASCADE');self.db.close()
 def insert(self,*records,protocol=2):
  with self.db.transaction():return ledger.insert(self.db,records or [self.receipt],protocol)
 def test_rollback_before_commit_and_replay_after_commit(self):
  with self.assertRaises(RuntimeError):
   with self.db.transaction():
    ledger.insert(self.db,[self.receipt]);raise RuntimeError('crash')
  self.assertFalse(ledger.find(self.db,[self.receipt.attempt_id]))
  self.assertEqual(self.insert(),[self.receipt]);self.assertEqual(self.insert(),[])
  self.assertEqual(ledger.find(self.db,[self.receipt.attempt_id])[str(self.receipt.attempt_id)],[self.receipt])
 def test_no_task_fk_and_one_index(self):
  self.insert()
  self.assertEqual(self.db.execute("SELECT count(*) FROM pg_constraint WHERE conrelid='get_receipt_ledger'::regclass AND contype='f'").fetchone()[0],0)
  child='get_receipt_run_'+self.run.hex
  self.assertEqual(self.db.execute('SELECT count(*) FROM pg_indexes WHERE schemaname=%s AND tablename=%s',(self.schema,child)).fetchone()[0],1)
 def test_collision_every_identity_field(self):
  self.insert()
  for field in [ledger.fingerprint(124,'w1',5,'http_response','a'*64),ledger.fingerprint(123,'w2',5,'http_response','a'*64),
                ledger.fingerprint(123,'w1',6,'http_response','a'*64),ledger.fingerprint(123,'w1',5,'timeout','a'*64),
                ledger.fingerprint(123,'w1',5,'http_response','b'*64)]:
   with self.assertRaisesRegex(ValueError,'identity'):self.insert(replace(self.receipt,identity_hash=field))
 def test_v2_global_and_v3_scoped_uuid(self):
  self.insert()
  other=replace(self.receipt,run_id=self.other)
  with self.assertRaisesRegex(ValueError,'identity'):self.insert(other)
  self.assertEqual(self.insert(other,protocol=3),[other])
  self.assertEqual(len(ledger.find(self.db,[other.attempt_id])[str(other.attempt_id)]),2)
  self.assertEqual(ledger.find(self.db,[other.attempt_id],3,self.other)[str(other.attempt_id)],[other])
 def test_transaction_required_and_reader_floor(self):
  with self.assertRaisesRegex(RuntimeError,'transaction'):ledger.insert(self.db,[self.receipt])
  self.db.execute('UPDATE get_receipt_control SET minimum_reader=%s',(ledger.READER_VERSION+1,))
  with self.assertRaisesRegex(RuntimeError,'newer reader'):ledger.reader_guard(self.db)
 def test_mixed_replay_and_new_is_atomic(self):
  self.insert();fresh=replace(self.receipt,attempt_id=uuid4())
  with self.assertRaisesRegex(ValueError,'identity'):
   self.insert(fresh,replace(self.receipt,identity_hash=b'x'*32))
  self.assertFalse(ledger.find(self.db,[fresh.attempt_id]))
 def test_concurrent_v2_cross_run_collision_is_serialized(self):
  import psycopg,threading
  start=threading.Barrier(2);answers=[]
  def submit(record):
   try:
    with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+self.schema+' -c statement_timeout=5000') as db:
     start.wait(timeout=5)
     with db.transaction():ledger.insert(db,[record])
     answers.append('accepted')
   except ValueError:answers.append('collision')
   except Exception as error:answers.append(type(error).__name__)
  threads=[threading.Thread(target=submit,args=(record,)) for record in [self.receipt,replace(self.receipt,run_id=self.other)]]
  for thread in threads:thread.start()
  for thread in threads:thread.join(timeout=10)
  self.assertEqual(sorted(answers),['accepted','collision'])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_receipt_ledger').fetchone()[0],1)
 def test_random_uuid_storage_budget(self):
  # Physical heap + the only index, with random insertion order and run UUIDs.
  count=100000
  with self.db.cursor() as cursor:
   with cursor.copy('COPY get_receipt_ledger(run_id,attempt_id,identity_hash,flags) FROM STDIN') as stream:
    for _ in range(count):stream.write_row((self.run,uuid4(),os.urandom(32),7))
  name='get_receipt_run_'+self.run.hex
  size=self.db.execute('SELECT pg_total_relation_size(%s::regclass)',(name,)).fetchone()[0]
  self.assertLessEqual(size/count,180,{'bytes_per_attempt':size/count})
  print('compact_receipt_bytes_per_attempt='+str(round(size/count,2)),flush=True)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class CompatibilityTests(unittest.TestCase):
 def setUp(self):
  import test_blocks
  test_blocks.BlockTests.setUp(self)
 def tearDown(self):
  import test_blocks
  test_blocks.BlockTests.tearDown(self)
 def result(self,*args):
  import test_blocks
  return test_blocks.BlockTests.result(self,*args)
 def compact_legacy(self):
  from get_control import blocks
  block=blocks.claim(self.db,'w1');values=[self.result(t) for t in block['targets']]
  blocks.submit(self.db,'w1',block['id'],1,values)
  rows=self.db.execute('SELECT attempt_id,task_id,owner,generation,outcome,payload_sha256,authoritative FROM get_attempt_receipts').fetchall()
  original={v['attempt_id']:v for v in values}
  mapped=[dict(original[str(r[0])],task_id=r[1],generation=r[3]) for r in rows]
  with self.db.transaction():
   ledger.ensure_partition(self.db,self.run)
   ledger.insert(self.db,[ledger.Receipt.from_legacy(self.run,*r[:2],r[2],r[3],r[4],r[5],r[6],True,False) for r in rows])
  return mapped
 def test_generic_replay_after_task_gc_does_not_recreate_rows(self):
  from get_control import store,pipeline
  mapped=self.compact_legacy()
  self.db.execute('DELETE FROM get_attempt_receipts');self.db.execute('DELETE FROM get_results');self.db.execute('DELETE FROM get_tasks')
  before=self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0]
  for admit in (store.submit,pipeline.admit):
   self.assertEqual(set(admit(self.db,'w1',mapped)),{v['attempt_id'] for v in mapped})
   with self.assertRaisesRegex(ValueError,'identity'):admit(self.db,'w1',[dict(mapped[0],status_code=201)])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],before)
 def test_block_replay_from_compact_legacy_only(self):
  from get_control import blocks
  mapped=self.compact_legacy()
  self.db.execute('DELETE FROM get_attempt_receipts')
  block=self.db.execute('SELECT id,after_cursor,through_cursor FROM get_blocks').fetchone()
  members={r[1]:r[0] for r in self.db.execute('SELECT m.id,t.id FROM get_dataset_domains m JOIN get_tasks t ON t.domain_id=m.domain_id WHERE m.dataset_id=%s',(self.dataset,)).fetchall()}
  wire=[dict(r,task_id=members[r['task_id']],generation=1) for r in mapped]
  answer=blocks.submit(self.db,'w1',str(block[0]),1,wire)
  self.assertEqual(set(answer['persisted']),{r['attempt_id'] for r in mapped})
  self.assertEqual(self.db.execute('SELECT completed_count FROM get_blocks WHERE id=%s',(block[0],)).fetchone()[0],2)
