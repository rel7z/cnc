import os
from pathlib import Path
import unittest
from uuid import uuid4
from unittest.mock import patch
from get_control import campaign,store,blocks,crtsh,wordpress_live
import test_get_v2 as base

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class CampaignTests(unittest.TestCase):
 def setUp(self):
  base.GetIntegrationTests.setUp(self)
  store.register_worker(self.db,'get-internet-map-local');campaign.configure(self.db,'get-internet-map-local',target=10,canary=2,batch=4)
 tearDown=base.GetIntegrationTests.tearDown
 result=base.GetIntegrationTests.result
 def source(self):return self.db.execute('SELECT id FROM get_wp_campaign_sources ORDER BY id LIMIT 1').fetchone()[0]
 def finish_canary(self):
  self.db.execute("UPDATE get_runs SET state='completed' WHERE id=(SELECT run_id FROM get_wp_campaign_batches WHERE kind='cc' ORDER BY id LIMIT 1)")
  self.db.execute("UPDATE get_run_commits SET http_responses=1 WHERE run_id=(SELECT run_id FROM get_wp_campaign_batches WHERE kind='cc' ORDER BY id LIMIT 1)")
 def test_transactional_checkpoint_and_no_duplicate_run(self):
  ident=self.source();run=campaign.add_batch(self.db,ident,0,['example.org','www.example.org','other.org'],3)
  self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=(SELECT dataset_id FROM get_wp_campaign_batches WHERE run_id=%s)',(run,)).fetchone()[0],2)
  with self.assertRaises(ValueError):campaign.add_batch(self.db,ident,0,['bad.org'],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  run2=campaign.add_batch(self.db,ident,3,['example.org','new.org'],2)
  self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=(SELECT dataset_id FROM get_wp_campaign_batches WHERE run_id=%s)',(run2,)).fetchone()[0],1)
 def test_crash_rollback_keeps_cursor_and_memberships_atomic(self):
  ident=self.source()
  with patch('get_control.campaign.blocks.create_run',side_effect=RuntimeError('crash')):
   with self.assertRaises(RuntimeError):campaign.add_batch(self.db,ident,0,['example.org'],1)
  self.assertEqual(self.db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s',(ident,)).fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_domains').fetchone()[0],0)
  campaign.add_batch(self.db,ident,0,['example.org'],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_batches').fetchone()[0],1)
 def test_target_pauses_only_campaign_runs_and_prevents_new_batches(self):
  run=campaign.add_batch(self.db,self.source(),0,['example.org'],1)
  self.db.execute('UPDATE get_wordpress_live_progress SET unique_hosts=10')
  self.assertTrue(campaign.target_gate(self.db));self.assertEqual(self.db.execute('SELECT state FROM get_runs WHERE id=%s',(run,)).fetchone()[0],'paused')
  self.assertIsNone(campaign.add_batch(self.db,self.source(),1,['later.org'],1))
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_batches').fetchone()[0],1)
 def test_canary_and_source_failure_hold_checkpoint(self):
  run=campaign.add_batch(self.db,self.source(),0,['example.org'],1)
  self.assertFalse(campaign.canary_ready(self.db));self.db.execute("UPDATE get_runs SET state='completed' WHERE id=%s",(run,))
  self.db.execute('UPDATE get_run_commits SET http_responses=1 WHERE run_id=%s',(run,));self.assertTrue(campaign.canary_ready(self.db))
  class Broken:
   def read(self,*args):raise OSError('offline')
   def close(self):pass
  with patch('get_control.campaign.discover') as discover:campaign.cc_tick(self.db,Broken());discover.assert_called_once()
  self.assertEqual(self.db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s',(self.source(),)).fetchone()[0],1)
 def test_ct_failure_resumes_same_dataset_then_scans_without_duplicates(self):
  campaign.add_batch(self.db,self.source(),0,['example.org'],1)
  self.finish_canary()
  class Client:
   calls=0
   def fetch(self,seed):
    self.calls+=1
    if self.calls==1:raise OSError('temporary')
    return ['new.example.org'],'a'*64,{}
  client=Client();campaign.ct_tick(self.db,self.root,client)
  active=self.db.execute('SELECT active_dataset FROM get_wp_campaign_ct').fetchone()[0];self.assertIsNotNone(active)
  self.db.execute("UPDATE get_wp_campaign_batches SET retry_at='epoch'")
  campaign.ct_tick(self.db,self.root,client)
  self.assertEqual(self.db.execute("SELECT count(*) FROM get_wp_campaign_batches WHERE kind='ct'").fetchone()[0],1)
  self.assertIsNotNone(self.db.execute("SELECT run_id FROM get_wp_campaign_batches WHERE kind='ct'").fetchone()[0])
  self.assertEqual(self.db.execute('SELECT cursor,exhausted,active_dataset FROM get_wp_campaign_ct').fetchone()[1:],(True,None))
  campaign.ct_tick(self.db,self.root,client);self.assertEqual(client.calls,2)
 def test_ct_oversized_seed_is_audited_and_does_not_block_other_seeds(self):
  campaign.add_batch(self.db,self.source(),0,['example.org','other.org'],2)
  self.finish_canary()
  class Client:
   def fetch(self,seed):raise ValueError('crt.sh response exceeds 8 MiB')
  campaign.ct_tick(self.db,self.root,Client())
  self.assertIsNone(self.db.execute('SELECT active_dataset FROM get_wp_campaign_ct').fetchone()[0])
  self.assertIsNotNone(self.db.execute("SELECT error FROM get_wp_campaign_batches WHERE kind='ct'").fetchone()[0])
  self.assertFalse(self.db.execute('SELECT exhausted FROM get_wp_campaign_ct').fetchone()[0])
 def test_existing_known_domain_not_lost_and_ct_overlap_not_scanned_twice(self):
  self.db.execute("INSERT INTO get_domains(host) VALUES ('example.org')")
  run=campaign.add_batch(self.db,self.source(),0,['example.org'],1)
  self.assertIsNotNone(run)
  self.finish_canary()
  class Client:
   def fetch(self,seed):return ['example.org','new.example.org'],'b'*64,{}
  campaign.ct_tick(self.db,self.root,Client())
  ct_dataset=self.db.execute("SELECT dataset_id FROM get_wp_campaign_batches WHERE kind='ct'").fetchone()[0]
  self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(ct_dataset,)).fetchone()[0],1)
 def test_adopt_ready_dataset_in_chunks_and_dedup_with_vertices(self):
  dataset=base.GetIntegrationTests.dataset(self,'already-imported',['example.org','other.org','third.org'])
  self.db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES (%s,'dataset')",('dataset:'+str(dataset),))
  class NoDownload:
   def read(self,*args):raise AssertionError('Adopted local dataset must not redownload')
  campaign.cc_tick(self.db,NoDownload())
  first=self.db.execute('SELECT run_id FROM get_wp_campaign_batches').fetchone()[0]
  self.assertIsNotNone(first)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_claims').fetchone()[0],2)
  self.db.execute("UPDATE get_runs SET state='completed' WHERE id=%s",(first,));self.db.execute('UPDATE get_run_commits SET http_responses=1 WHERE run_id=%s',(first,))
  self.db.execute("UPDATE get_wp_campaign_sources SET retry_at=now()+interval '1 hour' WHERE kind='vertices'")
  campaign.cc_tick(self.db,NoDownload())
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_claims').fetchone()[0],3)
  self.assertIsNone(campaign.add_batch(self.db,self.source(),0,['example.org','other.org'],2))
 def test_vertices_reader_chunking_and_restart_checkpoint(self):
  import gzip
  path=self.root/'source.gz'
  with gzip.open(path,'wt') as stream:stream.write('0\torg.example\t1\n1\tcom.example\t2\n2\tnet.example\t1\n')
  reader=campaign.Reader(self.root)
  with patch.object(reader,'download',return_value=path):
   rows,eof=reader.read(campaign.SOURCE,'vertices',0,2);self.assertEqual(rows,['example.org','example.com']);self.assertFalse(eof)
   rows,eof=reader.read(campaign.SOURCE,'vertices',2,2);self.assertEqual(rows,['example.net']);self.assertTrue(eof)
  reader.close();resumed=campaign.Reader(self.root)
  with patch.object(resumed,'download',return_value=path):self.assertEqual(resumed.read(campaign.SOURCE,'vertices',2,2),(['example.net'],True))
  resumed.close()

 def test_ct_cannot_widen_before_canary_completes(self):
  campaign.add_batch(self.db,self.source(),0,['example.org'],1)
  class Client:
   def fetch(self,seed):raise AssertionError('No CT request before canary is healthy')
  campaign.ct_tick(self.db,self.root,Client())
  self.assertEqual(self.db.execute("SELECT count(*) FROM get_wp_campaign_batches WHERE kind='ct'").fetchone()[0],0)

 def test_ct_importer_lock_contention_does_not_advance_or_skip_batch(self):
  campaign.add_batch(self.db,self.source(),0,['example.org'],1);self.finish_canary()
  with patch('get_control.campaign.crtsh.finish',return_value=None):campaign.ct_tick(self.db,self.root)
  cursor,active=self.db.execute('SELECT cursor,active_dataset FROM get_wp_campaign_ct').fetchone()
  self.assertEqual(cursor,0);self.assertIsNotNone(active)
  self.assertIsNone(self.db.execute("SELECT run_id FROM get_wp_campaign_batches WHERE kind='ct'").fetchone()[0])
 def test_sources_rotate_after_canary(self):
  dataset=base.GetIntegrationTests.dataset(self,'initial-blogspot',['a.blogspot.com','b.blogspot.com','c.blogspot.com'])
  adopted=self.db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES (%s,'dataset') RETURNING id",('dataset:'+str(dataset),)).fetchone()[0]
  # Reproduce production history: adopted source already supplied its canary.
  campaign.add_batch(self.db,adopted,0,['a.blogspot.com'],1);self.finish_canary()
  class Diverse:
   requested=[]
   def read(self,url,kind,cursor,count):self.requested.append(url);return ['fresh-wp.example.org'],False
   def close(self):pass
  reader=Diverse();campaign.cc_tick(self.db,reader)
  self.assertEqual(reader.requested,[campaign.SOURCE])
  # The next source is the adopted one, now least recently served.
  campaign.cc_tick(self.db,reader)
  self.assertEqual(len(reader.requested),1)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class CampaignScaleTests(unittest.TestCase):
 setUp=CampaignTests.setUp
 tearDown=CampaignTests.tearDown
 def test_50k_claims_with_stale_1k_statistics_hash_prune(self):
  import time,json
  parent,target=uuid4(),uuid4()
  with self.db.transaction():
   self.db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES (%s,'parent','legacy','ready'),(%s,'batch50k','legacy','ready')",(parent,target))
   self.db.execute("INSERT INTO get_domains(host) SELECT 'site'||n||'.example.org' FROM generate_series(1,89970) n")
   self.db.execute('INSERT INTO get_dataset_domains(dataset_id,domain_id) SELECT %s,id FROM get_domains',(parent,))
   self.db.execute('INSERT INTO get_dataset_domains(dataset_id,domain_id) SELECT %s,id FROM get_domains ORDER BY id LIMIT 50000',(target,))
   self.db.execute('INSERT INTO get_wp_campaign_claims(domain_id,dataset_id) SELECT id,%s FROM get_domains ORDER BY id LIMIT 1000',(parent,))
  # Exactly the production hazard: only1k old claims described by ANALYZE;
  # the next call inserts49k into this same transaction before its DELETE.
  self.db.execute('ANALYZE get_wp_campaign_claims');self.db.execute('ANALYZE get_dataset_domains')
  started=time.monotonic()
  with self.db.transaction():
   self.db.execute("SET LOCAL statement_timeout='20s'")
   count=campaign.claim_members(self.db,target)
  elapsed=time.monotonic()-started
  self.assertEqual(count,49000);self.assertLess(elapsed,20)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_dataset_domains WHERE dataset_id=%s',(target,)).fetchone()[0],49000)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_claims').fetchone()[0],50000)
  self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(target,)).fetchone()[0],49000)
  with self.db.transaction():
   self.db.execute("SET LOCAL work_mem='32MB'")
   plan=self.db.execute('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) '+campaign.PRUNE_CLAIMS_SQL,(target,target,target)).fetchone()[0]
  self.assertIn('hashed SubPlan',json.dumps(plan))
  print(json.dumps({'fixture':'89970parent+50000batch+1000staleclaims','claim_seconds':elapsed,'prune_execution_ms':plan[0]['Execution Time'],'plan':plan}),flush=True)

 def test_50k_corpus_preparation_and_one_run_under_bounded_time(self):
  import time,json
  campaign.configure(self.db,'all',10,2,4,allow_worker_change=True,collect_before_scan=50000)
  source=self.db.execute('SELECT id FROM get_wp_campaign_sources ORDER BY id LIMIT 1').fetchone()[0]
  started=time.monotonic()
  with self.db.transaction():
   self.db.execute("SET LOCAL statement_timeout='20s'")
   campaign.add_batch(self.db,source,0,[f'corpus{i}.example.org' for i in range(50000)],50000)
  elapsed=time.monotonic()-started
  self.assertLess(elapsed,20)
  self.assertEqual(self.db.execute('SELECT hosts,state FROM get_wp_campaign_corpora').fetchone(),(50000,'ready'))
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  self.db.execute("UPDATE get_workers SET heartbeat_at=now(),resources='{\"protocol\":\"dataset_blocks_v1\"}'")
  campaign.release_staged(self.db)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  self.assertNotIn('worker_ids',self.db.execute('SELECT policy FROM get_runs').fetchone()[0])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],0)
  print(json.dumps({'fixture':'50000 candidates -> one corpus -> one all-worker run','prepare_seconds':elapsed}),flush=True)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class CampaignWorkerPoolTests(unittest.TestCase):
 setUp=CampaignTests.setUp
 tearDown=CampaignTests.tearDown
 source=CampaignTests.source
 def test_explicit_pool_migration_preserves_progress_and_completed_canary(self):
  source=self.source();first=campaign.add_batch(self.db,source,0,['first.org'],1)
  self.db.execute("UPDATE get_runs SET state='completed' WHERE id=%s",(first,))
  pending=campaign.add_batch(self.db,source,1,['second.org'],1)
  with self.assertRaises(ValueError):campaign.configure(self.db,'all',10,2,4)
  campaign.configure(self.db,'all',10,2,4,allow_worker_change=True)
  self.assertEqual(self.db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s',(source,)).fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT target,worker FROM get_wp_campaign').fetchone(),(10,'all'))
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_claims').fetchone()[0],2)
  self.assertIn('worker_ids',self.db.execute('SELECT policy FROM get_runs WHERE id=%s',(first,)).fetchone()[0])
  self.assertNotIn('worker_ids',self.db.execute('SELECT policy FROM get_runs WHERE id=%s',(pending,)).fetchone()[0])
  new=campaign.add_batch(self.db,source,2,['third.org'],1)
  self.assertNotIn('worker_ids',self.db.execute('SELECT policy FROM get_runs WHERE id=%s',(new,)).fetchone()[0])
 def test_pool_workers_claim_different_blocks_from_same_run(self):
  campaign.configure(self.db,'all',10,2,4,allow_worker_change=True)
  run=campaign.add_batch(self.db,self.source(),0,[f'site{i}.org' for i in range(10001)],10001)
  store.register_worker(self.db,'remote-1');store.register_worker(self.db,'remote-2')
  a=blocks.claim(self.db,'remote-1');b=blocks.claim(self.db,'remote-2')
  self.assertEqual(a['run_id'],run);self.assertEqual(b['run_id'],run)
  self.assertNotEqual(a['id'],b['id']);self.assertEqual(len(a['targets']),5000);self.assertEqual(len(b['targets']),5000)
  self.assertFalse({x['host'] for x in a['targets']} & {x['host'] for x in b['targets']})

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class CampaignStagingGateTests(unittest.TestCase):
 setUp=CampaignTests.setUp
 tearDown=CampaignTests.tearDown
 source=CampaignTests.source
 def test_collect_unique_candidates_before_any_get_and_release_once(self):
  campaign.configure(self.db,'all',10,2,4,allow_worker_change=True,collect_before_scan=5)
  for i in range(2):
   self.assertIsNone(campaign.add_batch(self.db,self.source(),i*2,[f'new{i}.org','repeated.org'],2))
  self.assertEqual(self.db.execute('SELECT collected_hosts FROM get_wp_campaign').fetchone()[0],3)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  campaign.release_staged(self.db,min_workers=8)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  campaign.add_batch(self.db,self.source(),4,['four.org','five.org'],2)
  self.assertEqual(self.db.execute('SELECT collected_hosts FROM get_wp_campaign').fetchone()[0],5)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  for i in range(8):
   name='pool-'+str(i);store.register_worker(self.db,name)
   self.db.execute("UPDATE get_workers SET heartbeat_at=now(),resources='{\"protocol\":\"dataset_blocks_v1\"}' WHERE id=%s",(name,))
  campaign.release_staged(self.db,min_workers=8)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  campaign.release_staged(self.db,min_workers=8)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  policy=self.db.execute('SELECT policy FROM get_runs').fetchone()[0];self.assertNotIn('worker_ids',policy)
  campaign.configure(self.db,'all',10,2,4)
  self.assertEqual(self.db.execute('SELECT collect_before_scan,collected_hosts FROM get_wp_campaign').fetchone(),(5,5))
 def test_enabling_gate_pauses_pending_runs_without_losing_completed_history(self):
  first=campaign.add_batch(self.db,self.source(),0,['a.org'],1)
  self.db.execute("UPDATE get_runs SET state='completed' WHERE id=%s",(first,))
  second=campaign.add_batch(self.db,self.source(),1,['b.org'],1)
  campaign.configure(self.db,'all',10,2,4,allow_worker_change=True,collect_before_scan=50000000)
  self.assertEqual(self.db.execute('SELECT state FROM get_runs WHERE id=%s',(first,)).fetchone()[0],'completed')
  self.assertEqual(self.db.execute('SELECT state FROM get_runs WHERE id=%s',(second,)).fetchone()[0],'paused')
  self.assertEqual(self.db.execute('SELECT collect_before_scan,collected_hosts FROM get_wp_campaign').fetchone(),(50000000,2))
  self.assertTrue(campaign.canary_ready(self.db))
  self.assertIsNone(campaign.add_batch(self.db,self.source(),2,['c.org'],1))
  self.assertEqual(self.db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s',(self.source(),)).fetchone()[0],3)
 def test_unprepared_ct_dataset_cannot_be_released(self):
  # A different importer can mark CT source ready before ownership-finalization.
  # Readiness alone must not release an unfiltered dataset into the pool.
  campaign.configure(self.db,'get-internet-map-local',10,2,4,collect_before_scan=1)
  campaign.add_batch(self.db,self.source(),0,['cc.org'],1)
  self.db.execute("INSERT INTO get_runs(id,name,state) VALUES (%s,'history','completed')",(uuid4(),))
  dataset=base.GetIntegrationTests.dataset(self,'ct-importer-ready',['unclaimed.org'])
  self.db.execute("INSERT INTO get_wp_campaign_batches(kind,dataset_id,prepared) VALUES ('ct',%s,false)",(dataset,))
  campaign.release_staged(self.db)
  self.assertIsNone(self.db.execute("SELECT run_id FROM get_wp_campaign_batches WHERE kind='ct'").fetchone()[0])
 def test_concurrent_batch_counters_do_not_upgrade_shared_locks(self):
  import threading,psycopg
  campaign.configure(self.db,'get-internet-map-local',10,2,4,collect_before_scan=100)
  other=self.db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES ('https://data.commoncrawl.org/second','vertices') RETURNING id").fetchone()[0]
  barrier=threading.Barrier(2);errors=[]
  def submit(source,host):
   try:
    with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as db:
     db.execute('SET search_path TO '+self.schema);db.execute("SET statement_timeout='5s'");barrier.wait(5)
     campaign.add_batch(db,source,0,['shared.org',host],2)
   except Exception as e:errors.append(str(e))
  a=threading.Thread(target=submit,args=(self.source(),'a.org'));b=threading.Thread(target=submit,args=(other,'b.org'));a.start();b.start();a.join(10);b.join(10)
  self.assertFalse(a.is_alive() or b.is_alive());self.assertEqual(errors,[])
  self.assertEqual(self.db.execute('SELECT collected_hosts FROM get_wp_campaign').fetchone()[0],3)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class CampaignWholeCorpusTests(unittest.TestCase):
 setUp=CampaignTests.setUp
 tearDown=CampaignTests.tearDown
 source=CampaignTests.source
 def test_one_whole_corpus_get_job_not_one_job_per_ingestion_packet(self):
  campaign.configure(self.db,'get-internet-map-local',10,2,4,collect_before_scan=5)
  for offset,hosts in [(0,['a.org','b.org']),(2,['c.org','d.org']),(4,['e.org'])]:
   self.assertIsNone(campaign.add_batch(self.db,self.source(),offset,hosts,len(hosts)))
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  self.assertEqual(self.db.execute("SELECT hosts,state FROM get_wp_campaign_corpora").fetchone(),(5,'ready'))
  campaign.release_staged(self.db)
  run,dataset=self.db.execute('SELECT run_id,dataset_id FROM get_wp_campaign_corpora').fetchone()
  self.assertIsNotNone(run)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_dataset_domains WHERE dataset_id=%s',(dataset,)).fetchone()[0],5)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_batches WHERE run_id IS NOT NULL').fetchone()[0],0)
  campaign.release_staged(self.db)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
 def test_next_corpus_prepares_while_current_is_running_and_starts_after_completion(self):
  campaign.configure(self.db,'get-internet-map-local',10,2,4,collect_before_scan=3)
  campaign.add_batch(self.db,self.source(),0,['a.org','b.org','c.org'],3);campaign.release_staged(self.db)
  first=self.db.execute("SELECT run_id FROM get_wp_campaign_corpora WHERE state='running'").fetchone()[0]
  campaign.add_batch(self.db,self.source(),3,['d.org','e.org','f.org'],3)
  self.assertEqual(self.db.execute("SELECT count(*) FROM get_wp_campaign_corpora WHERE state='ready'").fetchone()[0],1)
  campaign.release_staged(self.db);self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  self.db.execute("UPDATE get_runs SET state='completed' WHERE id=%s",(first,))
  campaign.release_staged(self.db);self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],2)
  self.assertEqual(self.db.execute("SELECT count(*) FROM get_wp_campaign_corpora WHERE state='running'").fetchone()[0],1)
 def test_overflow_packet_is_split_between_exact_size_corpora_without_duplicate_scan(self):
  campaign.configure(self.db,'get-internet-map-local',10,2,4,collect_before_scan=3)
  campaign.add_batch(self.db,self.source(),0,['a.org','b.org','c.org','d.org','e.org'],5)
  self.assertEqual(self.db.execute('SELECT hosts,state FROM get_wp_campaign_corpora ORDER BY id').fetchall(),[(3,'ready'),(2,'collecting')])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_claims WHERE corpus_id IS NOT NULL').fetchone()[0],5)
 def test_completed_legacy_canary_claims_do_not_block_exact_corpus_target(self):
  legacy=campaign.add_batch(self.db,self.source(),0,['legacy.org'],1)
  self.db.execute("UPDATE get_runs SET state='completed' WHERE id=%s",(legacy,))
  campaign.configure(self.db,'get-internet-map-local',10,2,4,collect_before_scan=3)
  campaign.add_batch(self.db,self.source(),1,['legacy.org','a.org','b.org','c.org'],4)
  self.assertEqual(self.db.execute('SELECT collected_hosts FROM get_wp_campaign').fetchone()[0],4)
  self.assertEqual(self.db.execute('SELECT hosts,state FROM get_wp_campaign_corpora').fetchone(),(3,'ready'))
  self.assertTrue(campaign.collection_ready(self.db))
  campaign.release_staged(self.db)
  run,dataset=self.db.execute('SELECT run_id,dataset_id FROM get_wp_campaign_corpora').fetchone()
  self.assertIsNotNone(run)
  hosts=self.db.execute('SELECT d.host FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id WHERE m.dataset_id=%s ORDER BY d.host',(dataset,)).fetchall()
  self.assertEqual(hosts,[('a.org',),('b.org',),('c.org',)])
  self.assertEqual(self.db.execute('SELECT state FROM get_runs WHERE id=%s',(legacy,)).fetchone()[0],'completed')

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class CampaignFreshStatsCorpusTests(unittest.TestCase):
 setUp=CampaignTests.setUp
 tearDown=CampaignTests.tearDown
 source=CampaignTests.source
 def test_corpus_assignment_with_existing_1k_claims_and_fresh_50k_insert(self):
  import time,json
  legacy=campaign.add_batch(self.db,self.source(),0,[f'old{i}.org' for i in range(1000)],1000)
  self.db.execute("UPDATE get_runs SET state='completed' WHERE id=%s",(legacy,))
  campaign.configure(self.db,'all',10,2,4,allow_worker_change=True,collect_before_scan=50000)
  self.db.execute('ANALYZE get_wp_campaign_claims');self.db.execute('ANALYZE get_dataset_domains')
  started=time.monotonic()
  with self.db.transaction():
   self.db.execute("SET LOCAL statement_timeout='20s'")
   campaign.add_batch(self.db,self.source(),1000,[f'fresh{i}.example.org' for i in range(50000)],50000)
  elapsed=time.monotonic()-started
  self.assertLess(elapsed,20)
  self.assertEqual(self.db.execute('SELECT hosts,state FROM get_wp_campaign_corpora').fetchone(),(50000,'ready'))
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_claims WHERE corpus_id IS NOT NULL').fetchone()[0],50000)
  print(json.dumps({'fixture':'fresh50k corpus assignment with old1k analyzed claims','seconds':elapsed}),flush=True)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class CampaignDatasetViewTests(unittest.TestCase):
 setUp=CampaignTests.setUp
 tearDown=CampaignTests.tearDown
 source=CampaignTests.source
 def test_dataset_api_shows_corpus_not_ingestion_packets(self):
  import asyncio
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  from get_control.server import application
  from get_control.ingest import Storage
  campaign.configure(self.db,'get-internet-map-local',10,2,4,collect_before_scan=3)
  campaign.add_batch(self.db,self.source(),0,['a.org','b.org'],2)
  corpus=self.db.execute('SELECT dataset_id FROM get_wp_campaign_corpora').fetchone()[0]
  internal=self.db.execute('SELECT dataset_id FROM get_wp_campaign_batches').fetchone()[0]
  async def check():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=5,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
   try:
    async with TestClient(TestServer(application(pool,self.root,'admin-'+'x'*40,Storage('local')))) as http:
     h={'Authorization':'Bearer admin-'+'x'*40}
     r=await http.get('/api/v2/datasets',headers=h);items=(await r.json())['items'];ids={x['id'] for x in items}
     self.assertIn(str(corpus),ids);self.assertNotIn(str(internal),ids)
     r=await http.get('/api/v2/datasets?include_internal=1',headers=h);self.assertIn(str(internal),{x['id'] for x in (await r.json())['items']})
     r=await http.post('/api/v2/datasets/'+str(corpus)+'/import',headers=h,json={});self.assertEqual(r.status,400)
     r=await http.get('/api/v2/metrics',headers=h);data=await r.json();self.assertEqual(data['wordpress_corpora'][0]['hosts'],2);self.assertEqual(data['wordpress_backup']['state'],'waiting')
   finally:pool.close()
  asyncio.run(check())
