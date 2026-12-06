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
