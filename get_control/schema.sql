CREATE TABLE IF NOT EXISTS get_datasets (
 id uuid PRIMARY KEY, name text NOT NULL, source_type text NOT NULL CHECK(source_type IN ('txt','csv','commoncrawl','crtsh','ctlog','s3','legacy')),
 state text NOT NULL CHECK(state IN ('uploading','importing','ready','failed','archived')),
 source_uri text, source_sha256 text, source_config jsonb NOT NULL DEFAULT '{}',
 valid_rows bigint NOT NULL DEFAULT 0, invalid_rows bigint NOT NULL DEFAULT 0,
 unique_domains bigint NOT NULL DEFAULT 0, error text,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_domains (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, host text NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS get_dataset_domains (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 dataset_id uuid NOT NULL REFERENCES get_datasets(id), domain_id bigint NOT NULL REFERENCES get_domains(id),
 UNIQUE(dataset_id,domain_id)
);
CREATE INDEX IF NOT EXISTS get_membership_cursor ON get_dataset_domains(dataset_id,id);
CREATE TABLE IF NOT EXISTS get_runs (
 id uuid PRIMARY KEY,name text NOT NULL,
 state text NOT NULL CHECK(state IN ('running','paused','stopping','stopped','completed')),
 created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
 policy jsonb NOT NULL DEFAULT '{"timeout_seconds":8,"body_limit_bytes":65536,"max_attempts":3}'
);
CREATE TABLE IF NOT EXISTS get_run_datasets (
 run_id uuid NOT NULL REFERENCES get_runs(id), dataset_id uuid NOT NULL REFERENCES get_datasets(id),
 cursor bigint NOT NULL DEFAULT 0, upper_cursor bigint NOT NULL,
 exhausted boolean NOT NULL DEFAULT false,
 last_produced_at timestamptz NOT NULL DEFAULT 'epoch',
 PRIMARY KEY(run_id,dataset_id)
);
CREATE TABLE IF NOT EXISTS get_workers (
 id text PRIMARY KEY, token_hash text NOT NULL UNIQUE, revoked boolean NOT NULL DEFAULT false,
 hostname text NOT NULL DEFAULT '', version text NOT NULL DEFAULT '',
 heartbeat_at timestamptz, resources jsonb NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS get_tasks (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 run_id uuid NOT NULL REFERENCES get_runs(id), dataset_id uuid NOT NULL REFERENCES get_datasets(id),
 domain_id bigint NOT NULL REFERENCES get_domains(id),
 state text NOT NULL DEFAULT 'ready' CHECK(state IN ('ready','leased','done','failed','cancelled')),
 due_at timestamptz NOT NULL DEFAULT now(),owner text REFERENCES get_workers(id),
 generation bigint NOT NULL DEFAULT 0,expires_at timestamptz,attempts integer NOT NULL DEFAULT 0,
 UNIQUE(run_id,dataset_id,domain_id),
 CHECK ((state='leased')=(owner IS NOT NULL AND expires_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS get_ready ON get_tasks(due_at,id) WHERE state='ready';
CREATE INDEX IF NOT EXISTS get_run_pending ON get_tasks(run_id,state,id);
CREATE INDEX IF NOT EXISTS get_expired ON get_tasks(expires_at,id) WHERE state='leased';
CREATE TABLE IF NOT EXISTS get_results (
 task_id bigint PRIMARY KEY REFERENCES get_tasks(id),attempt_id uuid NOT NULL UNIQUE,
 generation bigint NOT NULL,outcome text NOT NULL,status_code integer,
 final_url text,connected_ip text,headers jsonb NOT NULL DEFAULT '{}',redirects jsonb NOT NULL DEFAULT '[]',
 timings jsonb NOT NULL DEFAULT '{}',bytes_read bigint NOT NULL DEFAULT 0,
 body_truncated boolean NOT NULL DEFAULT false,http_fallback boolean NOT NULL DEFAULT false,
 tls_failure text,observed_at timestamptz NOT NULL,received_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_attempt_receipts (
 attempt_id uuid PRIMARY KEY,task_id bigint NOT NULL REFERENCES get_tasks(id),
 owner text NOT NULL,generation bigint NOT NULL,authoritative boolean NOT NULL,
 outcome text NOT NULL,payload_sha256 text NOT NULL,received_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS get_receipt_retention ON get_attempt_receipts(received_at);
CREATE TABLE IF NOT EXISTS get_import_progress (
 dataset_id uuid PRIMARY KEY REFERENCES get_datasets(id), byte_offset bigint NOT NULL DEFAULT 0,
 record_offset bigint NOT NULL DEFAULT 0,config jsonb NOT NULL DEFAULT '{}'
);

-- Additive migration: legacy metadata remains readable.
ALTER TABLE get_results ADD COLUMN IF NOT EXISTS cms jsonb NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS get_result_cms ON get_results ((cms->>'verdict'));

CREATE INDEX IF NOT EXISTS get_result_received ON get_results(received_at,task_id);

CREATE TABLE IF NOT EXISTS get_run_commits (
 run_id uuid PRIMARY KEY REFERENCES get_runs(id),
 persisted_terminal bigint NOT NULL DEFAULT 0,http_responses bigint NOT NULL DEFAULT 0,
 wordpress_verified bigint NOT NULL DEFAULT 0,wordpress_probable bigint NOT NULL DEFAULT 0,
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_commit_seconds (
 run_id uuid NOT NULL REFERENCES get_runs(id),second timestamptz NOT NULL,
 persisted_terminal bigint NOT NULL,http_responses bigint NOT NULL,
 PRIMARY KEY(run_id,second)
);

ALTER TABLE get_workers ADD COLUMN IF NOT EXISTS tuning jsonb NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS get_commit_second ON get_commit_seconds(second);
ALTER TABLE get_run_commits ADD COLUMN IF NOT EXISTS attempts bigint NOT NULL DEFAULT 0;
ALTER TABLE get_run_commits ADD COLUMN IF NOT EXISTS temporary_attempts bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS get_pending_state ON get_tasks(state,id) WHERE state IN ('ready','leased');
ALTER TABLE get_run_commits ADD COLUMN IF NOT EXISTS produced bigint NOT NULL DEFAULT 0;
ALTER TABLE get_commit_seconds ADD COLUMN IF NOT EXISTS attempts bigint NOT NULL DEFAULT 0;
ALTER TABLE get_commit_seconds ADD COLUMN IF NOT EXISTS temporary_attempts bigint NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS get_wordpress_origins (
 origin text PRIMARY KEY,first_seen timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_wordpress_origins(origin)
 SELECT DISTINCT lower(substring(final_url from '^https?://[^/?#]+'))||'/'
 FROM get_results WHERE cms->>'verdict'='verified' AND outcome='http_response' AND final_url~'^https?://'
 AND NOT EXISTS(SELECT 1 FROM get_wordpress_origins LIMIT 1)
 ON CONFLICT DO NOTHING;
ALTER TABLE get_run_commits ADD COLUMN IF NOT EXISTS first_claimed bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS get_fresh_ready ON get_tasks(due_at,id) WHERE state='ready' AND attempts=0;
CREATE INDEX IF NOT EXISTS get_retry_ready ON get_tasks(due_at,id) WHERE state='ready' AND attempts>0;

CREATE TABLE IF NOT EXISTS get_artifacts (
 sha256 text PRIMARY KEY CHECK(sha256 ~ '^[0-9a-f]{64}$'),size_bytes bigint NOT NULL CHECK(size_bytes BETWEEN 20 AND 33554432),created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_deploy_hosts (
 worker_id text PRIMARY KEY REFERENCES get_workers(id),private_ip inet NOT NULL,enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE IF NOT EXISTS get_deployments (
 id uuid PRIMARY KEY,artifact_sha256 text NOT NULL REFERENCES get_artifacts(sha256),parallelism int NOT NULL CHECK(parallelism BETWEEN 1 AND 2),
 state text NOT NULL CHECK(state IN ('queued','running','completed','failed')),error text,
 created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_deployment_targets (
 deployment_id uuid NOT NULL REFERENCES get_deployments(id),worker_id text NOT NULL REFERENCES get_workers(id),
 state text NOT NULL CHECK(state IN ('pending','running','completed','failed')),report jsonb,error text,
 updated_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(deployment_id,worker_id)
);

CREATE TABLE IF NOT EXISTS get_acquisitions (
 id uuid PRIMARY KEY,count_requested bigint NOT NULL CHECK(count_requested BETWEEN 10000000 AND 20000000),
 benchmark boolean NOT NULL DEFAULT true,state text NOT NULL CHECK(state IN ('queued','running','ready','failed')),
 unit_name text,directory text,progress jsonb NOT NULL DEFAULT '{}',error text,
 created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE get_run_datasets ADD COLUMN IF NOT EXISTS follow_import boolean NOT NULL DEFAULT false;
ALTER TABLE get_acquisitions ADD COLUMN IF NOT EXISTS run_id uuid REFERENCES get_runs(id);
ALTER TABLE get_acquisitions ADD COLUMN IF NOT EXISTS benchmark_unit text;

ALTER TABLE get_datasets DROP CONSTRAINT IF EXISTS get_datasets_source_type_check;
ALTER TABLE get_datasets ADD CONSTRAINT get_datasets_source_type_check
 CHECK(source_type IN ('txt','csv','commoncrawl','crtsh','ctlog','s3','legacy'));
CREATE TABLE IF NOT EXISTS get_ct_cache (
 seed text PRIMARY KEY,queried_at timestamptz NOT NULL DEFAULT now(),
 response_sha256 text NOT NULL,domains jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS get_source_rate (
 source text PRIMARY KEY,next_at timestamptz NOT NULL DEFAULT now()
);

-- Dataset blocks allocate immutable membership cursor ranges, not per-host leases.
CREATE TABLE IF NOT EXISTS get_blocks (
 id uuid PRIMARY KEY, run_id uuid NOT NULL REFERENCES get_runs(id),
 dataset_id uuid NOT NULL REFERENCES get_datasets(id),
 after_cursor bigint NOT NULL, through_cursor bigint NOT NULL,
 target_count integer NOT NULL CHECK(target_count BETWEEN 1 AND 100000),
 owner text REFERENCES get_workers(id), generation bigint NOT NULL DEFAULT 0,
 expires_at timestamptz, state text NOT NULL DEFAULT 'leased'
 CHECK(state IN ('leased','done','cancelled')),
 CHECK(through_cursor>after_cursor)
);
CREATE INDEX IF NOT EXISTS get_blocks_owner ON get_blocks(owner,state);
CREATE INDEX IF NOT EXISTS get_blocks_recovery ON get_blocks(expires_at) WHERE state='leased';
CREATE INDEX IF NOT EXISTS get_blocks_run ON get_blocks(run_id,state);

ALTER TABLE get_blocks ADD COLUMN IF NOT EXISTS completed_count integer NOT NULL DEFAULT 0;

-- Plugin catalog and bounded homepage observations.


ALTER TABLE get_results ADD COLUMN IF NOT EXISTS plugin_scan jsonb;
CREATE TABLE IF NOT EXISTS get_plugin_catalog (
 slug text PRIMARY KEY,name text NOT NULL,popular_rank integer,latest_version text NOT NULL DEFAULT '',
 active_installs bigint NOT NULL DEFAULT 0,downloaded bigint NOT NULL DEFAULT 0,
 last_updated text NOT NULL DEFAULT '',rating integer NOT NULL DEFAULT 0,synced_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS get_plugin_popular ON get_plugin_catalog(popular_rank) WHERE popular_rank IS NOT NULL;
CREATE TABLE IF NOT EXISTS get_site_plugins (
 domain_id bigint NOT NULL REFERENCES get_domains(id),slug text NOT NULL,
 first_seen timestamptz NOT NULL,last_seen timestamptz NOT NULL,
 asset_paths jsonb NOT NULL,version_hints jsonb NOT NULL,coverage_state text NOT NULL,
 PRIMARY KEY(domain_id,slug)
);
ALTER TABLE get_site_plugins ADD COLUMN IF NOT EXISTS birth_batch uuid;
CREATE INDEX IF NOT EXISTS get_site_plugins_slug ON get_site_plugins(slug,domain_id);
CREATE TABLE IF NOT EXISTS get_plugin_counts (slug text PRIMARY KEY,sites_observed bigint NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS get_plugin_sync (
 id integer PRIMARY KEY CHECK(id=1),target integer NOT NULL DEFAULT 1000,state text NOT NULL DEFAULT 'idle',
 processed integer NOT NULL DEFAULT 0,error text,last_success_at timestamptz,updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_plugin_sync(id) VALUES (1) ON CONFLICT DO NOTHING;


-- All-time WordPress dataset and selected-plugin searches.

INSERT INTO get_datasets(id,name,source_type,state,source_config)
 VALUES ('9b920962-1457-4c85-8a1f-f6568d04b114','WordPress — All-time','legacy','ready','{"system":"wordpress_all_time"}') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_wordpress_dataset_sync (
 id integer PRIMARY KEY CHECK(id=1),phase text NOT NULL DEFAULT 'results',result_cursor bigint NOT NULL DEFAULT 0,
 origin_cursor text NOT NULL DEFAULT '',processed bigint NOT NULL DEFAULT 0,error text,updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_wordpress_dataset_sync(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_wordpress_dataset_pending(host text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS get_plugin_search_results (
 run_id uuid NOT NULL REFERENCES get_runs(id),domain_id bigint NOT NULL REFERENCES get_domains(id),
 state text NOT NULL CHECK(state IN ('detected','not_detected','inconclusive')),
 matches jsonb NOT NULL,observed_at timestamptz NOT NULL,PRIMARY KEY(run_id,domain_id)
);
CREATE INDEX IF NOT EXISTS get_plugin_search_state ON get_plugin_search_results(run_id,state,domain_id);
CREATE TABLE IF NOT EXISTS get_plugin_search_progress (
 run_id uuid PRIMARY KEY REFERENCES get_runs(id),completed bigint NOT NULL DEFAULT 0,detected bigint NOT NULL DEFAULT 0,
 not_detected bigint NOT NULL DEFAULT 0,inconclusive bigint NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS get_plugin_search_counts (
 run_id uuid NOT NULL REFERENCES get_runs(id),slug text NOT NULL,domains bigint NOT NULL DEFAULT 0,PRIMARY KEY(run_id,slug)
);

-- Strict successful-homepage WordPress host inventory (separate from legacy origins).

CREATE TABLE IF NOT EXISTS get_wordpress_live (
 host text PRIMARY KEY,first_seen timestamptz NOT NULL,last_seen timestamptz NOT NULL,
 status_code integer NOT NULL CHECK(status_code BETWEEN 200 AND 299),origin text NOT NULL,birth_batch uuid NOT NULL
);
ALTER TABLE get_wordpress_live ADD COLUMN IF NOT EXISTS origin text;
CREATE TABLE IF NOT EXISTS get_wordpress_live_progress (
 id integer PRIMARY KEY CHECK(id=1),unique_hosts bigint NOT NULL DEFAULT 0,
 backfill_cursor bigint NOT NULL DEFAULT 0,backfill_complete boolean NOT NULL DEFAULT false,
 updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_wordpress_live_progress(id) VALUES (1) ON CONFLICT DO NOTHING;

-- Durable standalone WordPress campaign scheduler.

CREATE TABLE IF NOT EXISTS get_wp_campaign (
 id integer PRIMARY KEY CHECK(id=1),target bigint NOT NULL,state text NOT NULL DEFAULT 'running',
 worker text NOT NULL,canary_size integer NOT NULL DEFAULT 1000,batch_size integer NOT NULL DEFAULT 50000,
 error text,next_discovery timestamptz NOT NULL DEFAULT 'epoch',updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE get_wp_campaign ADD COLUMN IF NOT EXISTS collect_before_scan bigint NOT NULL DEFAULT 0;
ALTER TABLE get_wp_campaign ADD COLUMN IF NOT EXISTS collected_hosts bigint NOT NULL DEFAULT 0;
ALTER TABLE get_wp_campaign ADD COLUMN IF NOT EXISTS collected_initialized boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS get_wp_campaign_sources (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,url text NOT NULL UNIQUE,kind text NOT NULL,
 cursor bigint NOT NULL DEFAULT 0,exhausted boolean NOT NULL DEFAULT false,retry_at timestamptz NOT NULL DEFAULT 'epoch',
 error text,sha256 text,created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_wp_campaign_batches (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,kind text NOT NULL,source_id bigint REFERENCES get_wp_campaign_sources(id),
 dataset_id uuid NOT NULL UNIQUE REFERENCES get_datasets(id),run_id uuid UNIQUE REFERENCES get_runs(id),
 parent_dataset uuid REFERENCES get_datasets(id),seed_after bigint,seed_through bigint,has_more boolean,
 error text,retry_at timestamptz NOT NULL DEFAULT 'epoch',created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE get_wp_campaign_batches ADD COLUMN IF NOT EXISTS prepared boolean NOT NULL DEFAULT false;
UPDATE get_wp_campaign_batches SET prepared=true WHERE NOT prepared AND (kind='cc' OR run_id IS NOT NULL);
CREATE INDEX IF NOT EXISTS get_wp_campaign_source_history ON get_wp_campaign_batches(source_id,id DESC);
CREATE TABLE IF NOT EXISTS get_wp_campaign_claims (
 domain_id bigint PRIMARY KEY REFERENCES get_domains(id),dataset_id uuid NOT NULL REFERENCES get_datasets(id)
);
CREATE INDEX IF NOT EXISTS get_wp_campaign_claim_owner ON get_wp_campaign_claims(dataset_id,domain_id);
CREATE TABLE IF NOT EXISTS get_wp_campaign_ct (
 dataset_id uuid PRIMARY KEY REFERENCES get_datasets(id),cursor bigint NOT NULL DEFAULT 0,exhausted boolean NOT NULL DEFAULT false,
 active_dataset uuid REFERENCES get_datasets(id)
);
CREATE TABLE IF NOT EXISTS get_wp_campaign_corpora (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,dataset_id uuid NOT NULL UNIQUE REFERENCES get_datasets(id),
 run_id uuid UNIQUE REFERENCES get_runs(id),target bigint NOT NULL,hosts bigint NOT NULL DEFAULT 0,
 state text NOT NULL DEFAULT 'collecting',created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE get_wp_campaign_claims ADD COLUMN IF NOT EXISTS corpus_id bigint REFERENCES get_wp_campaign_corpora(id);
CREATE INDEX IF NOT EXISTS get_wp_campaign_unassigned ON get_wp_campaign_claims(dataset_id,domain_id) WHERE corpus_id IS NULL;
ALTER TABLE get_wp_campaign_batches ADD COLUMN IF NOT EXISTS corpus_merged boolean NOT NULL DEFAULT false;

-- Default asynchronous S3 backup of strict deduplicated WordPress results.

CREATE TABLE IF NOT EXISTS get_wordpress_backup (
 id integer PRIMARY KEY CHECK(id=1),source_id uuid NOT NULL DEFAULT gen_random_uuid(),
 mode text NOT NULL DEFAULT 's3',state text NOT NULL DEFAULT 'waiting',domains bigint NOT NULL DEFAULT 0,
 bytes bigint NOT NULL DEFAULT 0,sha256 text,receipt jsonb NOT NULL DEFAULT '{}',pending jsonb,
 error text,last_success_at timestamptz,updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_wordpress_backup(id) VALUES (1) ON CONFLICT DO NOTHING;


CREATE TABLE IF NOT EXISTS get_collection_config (
 id integer PRIMARY KEY CHECK(id=1),enabled boolean NOT NULL DEFAULT false
);
INSERT INTO get_collection_config(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_collection_jobs (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,kind text NOT NULL CHECK(kind IN ('parquet','crtsh')),
 source_id bigint UNIQUE REFERENCES get_wp_campaign_sources(id),seed text,
 state text NOT NULL DEFAULT 'ready',owner text REFERENCES get_workers(id),generation bigint NOT NULL DEFAULT 0,
 expires_at timestamptz NOT NULL DEFAULT 'epoch',retry_at timestamptz NOT NULL DEFAULT 'epoch',
 result jsonb,error text,updated_at timestamptz NOT NULL DEFAULT now(),
 CHECK((kind='parquet' AND source_id IS NOT NULL AND seed IS NULL) OR (kind='crtsh' AND source_id IS NULL AND seed IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS get_collection_ct_seed ON get_collection_jobs(seed) WHERE kind='crtsh';
CREATE INDEX IF NOT EXISTS get_collection_pending ON get_collection_jobs(state,retry_at,id);











CREATE TABLE IF NOT EXISTS get_pipeline_config (
 id integer PRIMARY KEY CHECK(id=1),enabled boolean NOT NULL DEFAULT false,worker_ids jsonb,
 soft_free_gib integer NOT NULL DEFAULT 35,hard_free_gib integer NOT NULL DEFAULT 25,
 hot_seconds integer NOT NULL DEFAULT 1800,hot_bytes bigint NOT NULL DEFAULT 8589934592
);
INSERT INTO get_pipeline_config(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_pipeline_health(id integer PRIMARY KEY CHECK(id=1),projection_lag_seconds double precision NOT NULL DEFAULT 0,quarantined bigint NOT NULL DEFAULT 0,archive_lag_seconds double precision NOT NULL DEFAULT 0,observed_at timestamptz NOT NULL DEFAULT now());
INSERT INTO get_pipeline_health(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_block_leases (
 block_id uuid PRIMARY KEY REFERENCES get_blocks(id),owner text NOT NULL,generation bigint NOT NULL,expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS get_pipeline_members (
 run_id uuid NOT NULL,member_id bigint NOT NULL,dataset_id uuid NOT NULL,domain_id bigint NOT NULL,
 task_id bigint NOT NULL,state text NOT NULL DEFAULT 'new',attempts integer NOT NULL DEFAULT 0,
 generation bigint NOT NULL DEFAULT 0,due_at timestamptz NOT NULL DEFAULT 'epoch',
 PRIMARY KEY(run_id,member_id)
);
CREATE INDEX IF NOT EXISTS get_pipeline_member_task ON get_pipeline_members(task_id);
CREATE TABLE IF NOT EXISTS get_pipeline_receipts (
 run_id uuid NOT NULL,attempt_id uuid NOT NULL,task_id bigint NOT NULL,domain_id bigint NOT NULL,
 owner text NOT NULL,generation bigint NOT NULL,payload_sha256 text NOT NULL,outcome text NOT NULL,
 authoritative boolean NOT NULL,terminal boolean NOT NULL,received_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(run_id,attempt_id)
);
CREATE INDEX IF NOT EXISTS get_pipeline_receipt_identity ON get_pipeline_receipts(attempt_id);
CREATE INDEX IF NOT EXISTS get_pipeline_receipt_received ON get_pipeline_receipts(received_at) INCLUDE(authoritative,terminal);
CREATE INDEX IF NOT EXISTS get_pipeline_receipt_task ON get_pipeline_receipts(task_id,attempt_id);
CREATE TABLE IF NOT EXISTS get_pipeline_run_profiles(run_id uuid PRIMARY KEY,policy jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS get_pipeline_inbox (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,partition integer NOT NULL CHECK(partition BETWEEN 0 AND 63),
 run_id uuid NOT NULL,attempt_id uuid NOT NULL,task_id bigint NOT NULL,domain_id bigint NOT NULL,
 host text NOT NULL,owner text NOT NULL,generation bigint NOT NULL,outcome text NOT NULL,terminal boolean NOT NULL,block_id uuid,
 payload bytea,dataset_id uuid NOT NULL,protocol integer NOT NULL DEFAULT 2,received_at timestamptz NOT NULL DEFAULT now(),
 state text NOT NULL DEFAULT 'ready',failures integer NOT NULL DEFAULT 0,error text,projected_at timestamptz,archive_id uuid,
 UNIQUE(run_id,attempt_id)
);
ALTER TABLE get_pipeline_inbox SET (autovacuum_vacuum_scale_factor=0.02,autovacuum_analyze_scale_factor=0.02);
CREATE INDEX IF NOT EXISTS get_pipeline_ready ON get_pipeline_inbox(partition,id) WHERE state='ready';
CREATE INDEX IF NOT EXISTS get_pipeline_pending_archive ON get_pipeline_inbox(id) WHERE archive_id IS NULL AND payload IS NOT NULL;
CREATE INDEX IF NOT EXISTS get_pipeline_quarantine ON get_pipeline_inbox(id) WHERE state='quarantined';
CREATE INDEX IF NOT EXISTS get_pipeline_ready_age ON get_pipeline_inbox(received_at) WHERE state='ready';
CREATE INDEX IF NOT EXISTS get_pipeline_received ON get_pipeline_inbox(received_at);
CREATE INDEX IF NOT EXISTS get_pipeline_inbox_block ON get_pipeline_inbox(block_id,id);
CREATE INDEX IF NOT EXISTS get_pipeline_inbox_run ON get_pipeline_inbox(run_id,id);
CREATE INDEX IF NOT EXISTS get_pipeline_archive_rows ON get_pipeline_inbox(archive_id,id);
CREATE TABLE IF NOT EXISTS get_pipeline_counts (
 run_id uuid NOT NULL,partition integer NOT NULL,terminal bigint NOT NULL DEFAULT 0,responses bigint NOT NULL DEFAULT 0,
 attempts bigint NOT NULL DEFAULT 0,temporary bigint NOT NULL DEFAULT 0,wp_added bigint NOT NULL DEFAULT 0,
 verified bigint NOT NULL DEFAULT 0,probable bigint NOT NULL DEFAULT 0,
 applied_terminal bigint NOT NULL DEFAULT 0,applied_responses bigint NOT NULL DEFAULT 0,applied_attempts bigint NOT NULL DEFAULT 0,
 applied_temporary bigint NOT NULL DEFAULT 0,applied_wp bigint NOT NULL DEFAULT 0,applied_verified bigint NOT NULL DEFAULT 0,applied_probable bigint NOT NULL DEFAULT 0,
 PRIMARY KEY(run_id,partition)
);
CREATE TABLE IF NOT EXISTS get_pipeline_plugin_counts (
 run_id uuid NOT NULL,partition integer NOT NULL,slug text NOT NULL,sites bigint NOT NULL DEFAULT 0,matches bigint NOT NULL DEFAULT 0,
 applied_sites bigint NOT NULL DEFAULT 0,applied_matches bigint NOT NULL DEFAULT 0,PRIMARY KEY(run_id,partition,slug)
);
CREATE TABLE IF NOT EXISTS get_pipeline_search_counts (
 run_id uuid NOT NULL,partition integer NOT NULL,completed bigint NOT NULL DEFAULT 0,detected bigint NOT NULL DEFAULT 0,
 not_detected bigint NOT NULL DEFAULT 0,inconclusive bigint NOT NULL DEFAULT 0,
 applied_completed bigint NOT NULL DEFAULT 0,applied_detected bigint NOT NULL DEFAULT 0,applied_not_detected bigint NOT NULL DEFAULT 0,applied_inconclusive bigint NOT NULL DEFAULT 0,
 PRIMARY KEY(run_id,partition)
);
CREATE TABLE IF NOT EXISTS get_pipeline_archives (
 id uuid PRIMARY KEY,state text NOT NULL DEFAULT 'pending',receipt jsonb,metadata jsonb NOT NULL DEFAULT '{}',
 error text,created_at timestamptz NOT NULL DEFAULT now(),verified_at timestamptz
);
CREATE INDEX IF NOT EXISTS get_pipeline_archive_verified ON get_pipeline_archives(verified_at DESC);
CREATE TABLE IF NOT EXISTS get_pipeline_closed_blocks (
 block_id uuid PRIMARY KEY,run_id uuid NOT NULL,dataset_id uuid NOT NULL,after_cursor bigint NOT NULL,through_cursor bigint NOT NULL,
 owner text NOT NULL,generation bigint NOT NULL,closed_at timestamptz NOT NULL DEFAULT now(),compacted_at timestamptz
);

-- Independent verified cold storage and bounded cleanup

CREATE TABLE IF NOT EXISTS get_storage_archives (
 id uuid PRIMARY KEY,kind text NOT NULL CHECK(kind IN ('results','membership')),
 dataset_id uuid,after_key bigint NOT NULL DEFAULT 0,through_key bigint NOT NULL DEFAULT 0,
 cutoff timestamptz NOT NULL DEFAULT now(),state text NOT NULL DEFAULT 'pending',
 receipt jsonb,metadata jsonb NOT NULL DEFAULT '{}',cleanup_offset bigint NOT NULL DEFAULT 0,
 archived_rows bigint NOT NULL DEFAULT 0,cleaned_rows bigint NOT NULL DEFAULT 0,
 created_at timestamptz NOT NULL DEFAULT now(),verified_at timestamptz,cleaned_at timestamptz,error text
);
CREATE INDEX IF NOT EXISTS get_storage_pending ON get_storage_archives(kind,created_at) WHERE state='pending';
CREATE INDEX IF NOT EXISTS get_storage_gc ON get_storage_archives(created_at) WHERE state='verified';
CREATE INDEX IF NOT EXISTS get_storage_dataset ON get_storage_archives(dataset_id,after_key);
CREATE TABLE IF NOT EXISTS get_storage_progress (
 name text PRIMARY KEY,cursor bigint NOT NULL DEFAULT 0,updated_at timestamptz NOT NULL DEFAULT now(),
 detail jsonb NOT NULL DEFAULT '{}'
);
ALTER TABLE get_pipeline_config ADD COLUMN IF NOT EXISTS resume_free_gib integer NOT NULL DEFAULT 40;
ALTER TABLE get_pipeline_config ADD COLUMN IF NOT EXISTS disk_paused boolean NOT NULL DEFAULT false;

CREATE INDEX IF NOT EXISTS get_receipt_task ON get_attempt_receipts(task_id);
CREATE INDEX IF NOT EXISTS get_gc_empty ON get_pipeline_inbox(id) WHERE state='projected' AND payload IS NULL;
CREATE INDEX IF NOT EXISTS get_gc_payload ON get_pipeline_inbox(id) WHERE state='projected' AND payload IS NOT NULL;

-- Compact receipt compatibility schema; writer remains legacy.

CREATE TABLE IF NOT EXISTS get_receipt_control (
 id integer PRIMARY KEY CHECK(id=1), writer text NOT NULL DEFAULT 'legacy'
 CHECK(writer IN ('legacy','compact')), minimum_reader integer NOT NULL DEFAULT 0
);
INSERT INTO get_receipt_control(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_receipt_ledger (
 run_id uuid NOT NULL, attempt_id uuid NOT NULL,
 identity_hash bytea NOT NULL CHECK(octet_length(identity_hash)=32),
 flags smallint NOT NULL CHECK(flags BETWEEN 0 AND 7),
 PRIMARY KEY(attempt_id,run_id)
) PARTITION BY LIST(run_id);



CREATE TABLE IF NOT EXISTS get_block_lifecycle (
 block_id uuid PRIMARY KEY,run_id uuid NOT NULL,dataset_id uuid NOT NULL,
 after_cursor bigint NOT NULL,through_cursor bigint NOT NULL,generation bigint NOT NULL,
 member_count bigint NOT NULL,event_count bigint NOT NULL,
 checkpoint_hash bytea NOT NULL CHECK(octet_length(checkpoint_hash)=32),
 archive_receipts jsonb NOT NULL,sealed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_block_proof_scan (
 block_id uuid PRIMARY KEY,stage text NOT NULL DEFAULT 'events',
 event_cursor bigint NOT NULL DEFAULT 0,member_cursor bigint NOT NULL DEFAULT 0,
 event_count bigint NOT NULL DEFAULT 0,member_count bigint NOT NULL DEFAULT 0,
 checkpoint_hash bytea NOT NULL DEFAULT decode(repeat('00',32),'hex'),
 archive_receipts jsonb NOT NULL DEFAULT '{}',blocked boolean NOT NULL DEFAULT false
);


CREATE TABLE IF NOT EXISTS get_admission_seconds (
 run_id uuid NOT NULL,owner text NOT NULL,second timestamptz NOT NULL,
 attempts bigint NOT NULL,terminal bigint NOT NULL,PRIMARY KEY(run_id,owner,second)
);
CREATE INDEX IF NOT EXISTS get_admission_expiry ON get_admission_seconds(second);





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
 SELECT id,partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,block_id,payload,dataset_id,protocol,received_at,state,failures,error,projected_at,archive_id,'legacy'::text AS storage FROM get_pipeline_inbox UNION ALL
 SELECT id,partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,block_id,payload,dataset_id,protocol,received_at,state,failures,error,projected_at,archive_id,'hot'::text FROM get_journal_hot UNION ALL
 SELECT id,partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,block_id,payload,dataset_id,protocol,received_at,state,failures,error,projected_at,archive_id,'quarantine'::text FROM get_journal_quarantine;
CREATE OR REPLACE FUNCTION get_journal_write() RETURNS trigger LANGUAGE plpgsql AS $function$
DECLARE source_table text;target_table text;current_row get_pipeline_inbox%ROWTYPE;hot boolean;
BEGIN
 SELECT enabled INTO hot FROM get_journal_config WHERE id=1;
 IF TG_OP='INSERT' THEN
  target_table=CASE WHEN hot THEN 'get_journal_hot' ELSE 'get_pipeline_inbox' END;
  EXECUTE format('INSERT INTO %I (id,partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,block_id,payload,dataset_id,protocol,received_at,state,failures,error,projected_at,archive_id) OVERRIDING SYSTEM VALUE VALUES (' || 'coalesce(($1).id,nextval(pg_get_serial_sequence(''get_pipeline_inbox'',''id''))),($1).partition,($1).run_id,($1).attempt_id,($1).task_id,($1).domain_id,($1).host,($1).owner,($1).generation,($1).outcome,($1).terminal,($1).block_id,($1).payload,($1).dataset_id,coalesce(($1).protocol,2),coalesce(($1).received_at,now()),coalesce(($1).state,''ready''),coalesce(($1).failures,0),($1).error,($1).projected_at,($1).archive_id' || ') RETURNING id,partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,block_id,payload,dataset_id,protocol,received_at,state,failures,error,projected_at,archive_id',target_table)
   INTO current_row USING NEW;
  NEW.id=current_row.id;
NEW.partition=current_row.partition;
NEW.run_id=current_row.run_id;
NEW.attempt_id=current_row.attempt_id;
NEW.task_id=current_row.task_id;
NEW.domain_id=current_row.domain_id;
NEW.host=current_row.host;
NEW.owner=current_row.owner;
NEW.generation=current_row.generation;
NEW.outcome=current_row.outcome;
NEW.terminal=current_row.terminal;
NEW.block_id=current_row.block_id;
NEW.payload=current_row.payload;
NEW.dataset_id=current_row.dataset_id;
NEW.protocol=current_row.protocol;
NEW.received_at=current_row.received_at;
NEW.state=current_row.state;
NEW.failures=current_row.failures;
NEW.error=current_row.error;
NEW.projected_at=current_row.projected_at;
NEW.archive_id=current_row.archive_id;
  NEW.storage=CASE WHEN hot THEN 'hot' ELSE 'legacy' END;
  RETURN NEW;
 END IF;
 source_table=CASE OLD.storage WHEN 'legacy' THEN 'get_pipeline_inbox' WHEN 'hot' THEN 'get_journal_hot' WHEN 'quarantine' THEN 'get_journal_quarantine' ELSE NULL END;
 IF source_table IS NULL THEN RAISE EXCEPTION 'Invalid journal storage'; END IF;
 EXECUTE format('SELECT id,partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,block_id,payload,dataset_id,protocol,received_at,state,failures,error,projected_at,archive_id FROM %I WHERE id=$1 AND received_at=$2 FOR UPDATE',source_table) INTO current_row USING OLD.id,OLD.received_at;
 IF current_row.id IS NULL THEN RETURN NULL; END IF;
 IF TG_OP='DELETE' THEN
  IF current_row.state IS DISTINCT FROM OLD.state OR current_row.archive_id IS DISTINCT FROM OLD.archive_id OR current_row.payload IS DISTINCT FROM OLD.payload THEN RETURN NULL; END IF;
  EXECUTE format('DELETE FROM %I WHERE id=$1 AND received_at=$2',source_table) USING OLD.id,OLD.received_at;
  RETURN OLD;
 END IF;
 IF NEW.attempt_id IS DISTINCT FROM OLD.attempt_id OR NEW.block_id IS DISTINCT FROM OLD.block_id OR NEW.dataset_id IS DISTINCT FROM OLD.dataset_id OR NEW.domain_id IS DISTINCT FROM OLD.domain_id OR NEW.generation IS DISTINCT FROM OLD.generation OR NEW.host IS DISTINCT FROM OLD.host OR NEW.id IS DISTINCT FROM OLD.id OR NEW.outcome IS DISTINCT FROM OLD.outcome OR NEW.owner IS DISTINCT FROM OLD.owner OR NEW.partition IS DISTINCT FROM OLD.partition OR NEW.protocol IS DISTINCT FROM OLD.protocol OR NEW.run_id IS DISTINCT FROM OLD.run_id OR NEW.task_id IS DISTINCT FROM OLD.task_id OR NEW.terminal IS DISTINCT FROM OLD.terminal OR NEW.received_at IS DISTINCT FROM OLD.received_at THEN RAISE EXCEPTION 'Journal identity is immutable'; END IF;
 IF NEW.payload IS DISTINCT FROM OLD.payload THEN current_row.payload=NEW.payload; END IF;
IF NEW.received_at IS DISTINCT FROM OLD.received_at THEN current_row.received_at=NEW.received_at; END IF;
IF NEW.state IS DISTINCT FROM OLD.state THEN current_row.state=NEW.state; END IF;
IF NEW.failures IS DISTINCT FROM OLD.failures THEN current_row.failures=NEW.failures; END IF;
IF NEW.error IS DISTINCT FROM OLD.error THEN current_row.error=NEW.error; END IF;
IF NEW.projected_at IS DISTINCT FROM OLD.projected_at THEN current_row.projected_at=NEW.projected_at; END IF;
IF NEW.archive_id IS DISTINCT FROM OLD.archive_id THEN current_row.archive_id=NEW.archive_id; END IF;
 target_table=source_table;
 IF current_row.state='quarantined' THEN target_table='get_journal_quarantine'; END IF;
 IF OLD.storage='quarantine' AND current_row.state='ready' THEN
  target_table=CASE WHEN hot THEN 'get_journal_hot' ELSE 'get_pipeline_inbox' END;
  current_row.received_at=now();current_row.archive_id=NULL;current_row.failures=0;current_row.error=NULL;current_row.projected_at=NULL;
 END IF;
 IF target_table!=source_table THEN
  EXECUTE format('INSERT INTO %I (id,partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,block_id,payload,dataset_id,protocol,received_at,state,failures,error,projected_at,archive_id) OVERRIDING SYSTEM VALUE SELECT ($1).*',target_table) USING current_row;
  EXECUTE format('DELETE FROM %I WHERE id=$1 AND received_at=$2',source_table) USING OLD.id,OLD.received_at;
 ELSE
  EXECUTE format('UPDATE %I SET payload=($1).payload,received_at=($1).received_at,state=($1).state,failures=($1).failures,error=($1).error,projected_at=($1).projected_at,archive_id=($1).archive_id WHERE id=$2 AND received_at=$3',source_table) USING current_row,OLD.id,OLD.received_at;
 END IF;
 NEW.id=current_row.id;
NEW.partition=current_row.partition;
NEW.run_id=current_row.run_id;
NEW.attempt_id=current_row.attempt_id;
NEW.task_id=current_row.task_id;
NEW.domain_id=current_row.domain_id;
NEW.host=current_row.host;
NEW.owner=current_row.owner;
NEW.generation=current_row.generation;
NEW.outcome=current_row.outcome;
NEW.terminal=current_row.terminal;
NEW.block_id=current_row.block_id;
NEW.payload=current_row.payload;
NEW.dataset_id=current_row.dataset_id;
NEW.protocol=current_row.protocol;
NEW.received_at=current_row.received_at;
NEW.state=current_row.state;
NEW.failures=current_row.failures;
NEW.error=current_row.error;
NEW.projected_at=current_row.projected_at;
NEW.archive_id=current_row.archive_id;
 NEW.storage=CASE target_table WHEN 'get_journal_hot' THEN 'hot' WHEN 'get_journal_quarantine' THEN 'quarantine' ELSE 'legacy' END;
 RETURN NEW;
END
$function$;
DROP TRIGGER IF EXISTS journal_write ON get_journal_rows;
CREATE TRIGGER journal_write INSTEAD OF INSERT OR UPDATE OR DELETE ON get_journal_rows FOR EACH ROW EXECUTE FUNCTION get_journal_write();

CREATE TABLE IF NOT EXISTS get_receipt_archives (
 id uuid PRIMARY KEY,source text NOT NULL CHECK(source IN ('legacy','pipeline')),
 state text NOT NULL DEFAULT 'pending',keys jsonb NOT NULL DEFAULT '[]',
 receipt jsonb,rows bigint NOT NULL DEFAULT 0,error text,
 created_at timestamptz NOT NULL DEFAULT now(),verified_at timestamptz,committed_at timestamptz
);
CREATE INDEX IF NOT EXISTS get_receipt_archive_pending ON get_receipt_archives(created_at) WHERE state='pending';


CREATE TABLE IF NOT EXISTS get_capacity_policy(id integer PRIMARY KEY CHECK(id=1),enabled boolean NOT NULL DEFAULT false,sample jsonb,updated_at timestamptz NOT NULL DEFAULT now());
INSERT INTO get_capacity_policy(id) VALUES(1) ON CONFLICT DO NOTHING;

ALTER TABLE get_pipeline_receipts ADD COLUMN IF NOT EXISTS origin_pipeline boolean NOT NULL DEFAULT true;

-- Continuous dispatcher owns run release; discovery only commits prepared inputs.
ALTER TABLE get_wp_campaign ADD COLUMN IF NOT EXISTS managed_dispatch boolean NOT NULL DEFAULT false;
