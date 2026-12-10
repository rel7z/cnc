package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	bolt "go.etcd.io/bbolt"
	"log"
	"path/filepath"
	"runtime"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

type BlockTarget struct {
	ID         int64   `json:"id"`
	Host       string  `json:"host"`
	Attempt    int     `json:"attempt"`
	DueAt      float64 `json:"due_at"`
	BlockID    string  `json:"block_id"`
	Generation int64   `json:"generation"`
}
type DatasetBlock struct {
	Profile     string        `json:"profile,omitempty"`
	PluginSlugs []string      `json:"plugin_slugs,omitempty"`
	ID          string        `json:"id"`
	Generation  int64         `json:"generation"`
	Targets     []BlockTarget `json:"targets,omitempty"`
	Count       int           `json:"count"`
	State       string        `json:"state"`
}
type BlockResult struct {
	Result
	BlockID string `json:"block_id"`
	Attempt int    `json:"attempt"`
}
type blockPermission struct {
	generation int64
	until      time.Time
	paused     bool
}
type blockEngine struct {
	uploading         sync.Map
	fetchers          sync.Map
	credit            atomic.Int64
	hasCredit         atomic.Bool
	previousPending   int
	pressureWindows   int
	a                 *Agent
	mu                sync.Mutex
	permissions       map[string]blockPermission
	flying            sync.Map
	fetches           sync.WaitGroup
	nextClaim         time.Time
	waited            atomic.Int64
	persisted         atomic.Int64
	started           time.Time
	previousTime      time.Time
	previousCompleted int64
	previousResponses int64
	previousTemporary int64
	baseline          errorBaseline
	saturated         int
}

func targetKey(t BlockTarget) []byte { return []byte(fmt.Sprintf("%s/%020d", t.BlockID, t.ID)) }
func (b *blockEngine) allowed(t BlockTarget) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	p, ok := b.permissions[t.BlockID]
	return ok && p.generation == t.Generation && !p.paused && time.Now().Before(p.until)
}
func (b *blockEngine) snapshot() ([]DatasetBlock, int, int, error) {
	blocks := []DatasetBlock{}
	queued, pending := 0, 0
	err := b.a.DB.View(func(tx *bolt.Tx) error {
		queued = tx.Bucket([]byte("block_queue")).Stats().KeyN
		pending = tx.Bucket([]byte("block_pending")).Stats().KeyN
		return tx.Bucket([]byte("blocks")).ForEach(func(k, v []byte) error {
			var item DatasetBlock
			if err := json.Unmarshal(v, &item); err != nil {
				return err
			}
			blocks = append(blocks, item)
			return nil
		})
	})
	return blocks, queued, pending, err
}
func (b *blockEngine) save(block DatasetBlock, started time.Time) error {
	old, _, _, err := b.snapshot()
	if err != nil {
		return err
	}
	for _, previous := range old {
		if previous.ID == block.ID && previous.Generation != block.Generation {
			if err := b.drop(previous.ID, previous.Generation); err != nil {
				return err
			}
		}
	}
	count := len(block.Targets)
	block.Count = count
	err = b.a.DB.Update(func(tx *bolt.Tx) error {
		q := tx.Bucket([]byte("block_queue"))
		for _, t := range block.Targets {
			t.BlockID = block.ID
			t.Generation = block.Generation
			raw, e := json.Marshal(t)
			if e != nil {
				return e
			}
			if e = q.Put(targetKey(t), raw); e != nil {
				return e
			}
		}
		block.Targets = nil
		raw, e := json.Marshal(block)
		if e != nil {
			return e
		}
		return tx.Bucket([]byte("blocks")).Put([]byte(block.ID), raw)
	})
	if err == nil {
		b.mu.Lock()
		b.permissions[block.ID] = blockPermission{generation: block.Generation, until: started.Add(110 * time.Second), paused: block.State != "" && block.State != "running"}
		b.mu.Unlock()
	}
	return err
}
func (b *blockEngine) drop(id string, generation int64) error {
	b.mu.Lock()
	if p, ok := b.permissions[id]; ok && p.generation == generation {
		delete(b.permissions, id)
	}
	b.mu.Unlock()
	return b.a.DB.Update(func(tx *bolt.Tx) error {
		raw := tx.Bucket([]byte("blocks")).Get([]byte(id))
		if raw == nil {
			return nil
		}
		var current DatasetBlock
		if err := json.Unmarshal(raw, &current); err != nil {
			return err
		}
		if current.Generation != generation {
			return nil
		}
		for _, name := range []string{"block_queue", "block_pending"} {
			bucket := tx.Bucket([]byte(name))
			keys := [][]byte{}
			err := bucket.ForEach(func(k, v []byte) error {
				var item struct {
					BlockID string `json:"block_id"`
				}
				if e := json.Unmarshal(v, &item); e != nil {
					return e
				}
				if item.BlockID == id {
					keys = append(keys, append([]byte(nil), k...))
				}
				return nil
			})
			if err != nil {
				return err
			}
			for _, k := range keys {
				if err := bucket.Delete(k); err != nil {
					return err
				}
			}
		}
		index := tx.Bucket([]byte("block_pending_index"))
		if index != nil {
			c := index.Cursor()
			prefix := []byte(id + "/")
			for k, _ := c.Seek(prefix); k != nil && bytes.HasPrefix(k, prefix); k, _ = c.Next() {
				if e := c.Delete(); e != nil {
					return e
				}
			}
		}
		b.fetchers.Delete(id)
		return tx.Bucket([]byte("blocks")).Delete([]byte(id))
	})
}
func (b *blockEngine) renew(ctx context.Context) error {
	blocks, queued, pending, err := b.snapshot()
	if err != nil {
		return err
	}
	leases := []map[string]any{}
	for _, item := range blocks {
		leases = append(leases, map[string]any{"id": item.ID, "generation": item.Generation})
	}
	var mem runtime.MemStats
	runtime.ReadMemStats(&mem)
	now := time.Now()
	elapsed := max(1, now.Sub(b.previousTime).Seconds())
	completed := b.a.Completed.Load()
	responses := b.a.Responses.Load()
	temporary := b.a.Temporary.Load()
	cpu, available := resources()
	b.a.updateCPUGate(cpu)
	used, limit := cgroupMemory()
	growing := pending > 16384 && pending > b.previousPending
	if growing {
		b.pressureWindows++
	} else {
		b.pressureWindows = 0
	}
	pressure := (available > 0 && available < 320<<20) || (limit > 0 && used > limit*85/100) || pending >= 100000 || b.pressureWindows >= 3
	b.previousPending = pending
	if cpu > 96 {
		b.saturated++
	} else {
		b.saturated = 0
	}
	b.baseline.observe(completed-b.previousCompleted, temporary-b.previousTemporary, b.a.Limit.Load(), pressure)
	if b.a.Adaptive && (!b.previousTime.IsZero()) {
		b.a.Limit.Store(nextConcurrency(b.a.Limit.Load(), b.effectiveCeiling(), max(responses-b.previousResponses, completed-b.previousCompleted), cpu, b.saturated, b.baseline.degraded, pressure))
	}

	metrics := map[string]any{"version": "go-durable-pipeline-v3", "capabilities": []string{"dataset_blocks_v1", "durable_results_v3"}, "local_queue_depth": queued, "spool_pending": pending, "active": b.a.Active.Load(), "concurrency": b.a.Limit.Load(), "completed_total": b.a.Completed.Load(), "completed_per_second": float64(b.a.Completed.Load()) / max(1, time.Since(b.started).Seconds()), "persisted_per_second": float64(b.persisted.Load()) / max(1, time.Since(b.started).Seconds()), "target_wait_seconds": float64(b.waited.Load()) / 1e9, "heap_bytes": mem.Alloc, "cpu_percent": cpu, "cpu_dispatch_paused": b.a.CPUPaused.Load(), "available_memory_bytes": available, "resource_pressure": pressure, "http_responses_per_second": float64(responses-b.previousResponses) / elapsed}
	var response struct {
		Renewed []struct {
			ID    string `json:"id"`
			State string `json:"state"`
		} `json:"renewed"`
		PipelineVersion int64 `json:"pipeline_version"`
		Admission       *struct {
			Credit int64  `json:"credit"`
			Reason string `json:"reason"`
		} `json:"admission"`
		Tuning struct {
			Maximum int64 `json:"max_concurrency"`
		} `json:"tuning"`
	}
	if !b.previousTime.IsZero() {
		metrics["completed_per_second"] = float64(completed-b.previousCompleted) / elapsed
	}
	b.previousTime = now
	b.previousCompleted = completed
	b.previousResponses = responses
	b.previousTemporary = temporary
	started := time.Now()
	if err = b.a.post(ctx, "blocks-heartbeat", map[string]any{"leases": leases, "resources": metrics}, &response); err != nil {
		return err
	}
	valid := map[string]string{}
	for _, r := range response.Renewed {
		valid[r.ID] = r.State
	}
	for _, block := range blocks {
		state, ok := valid[block.ID]
		if !ok {
			if err := b.drop(block.ID, block.Generation); err != nil {
				return err
			}
			continue
		}
		b.mu.Lock()
		b.permissions[block.ID] = blockPermission{generation: block.Generation, until: started.Add(110 * time.Second), paused: state != "running"}
		b.mu.Unlock()
	}
	if response.PipelineVersion > 0 {
		b.a.Protocol.Store(response.PipelineVersion)
	}
	if response.Admission != nil {
		b.credit.Store(response.Admission.Credit)
		b.hasCredit.Store(true)
	}
	if response.Tuning.Maximum > 0 {
		ceiling := min(int64(b.a.Maximum), response.Tuning.Maximum)
		b.a.Ceiling.Store(ceiling)
		if b.a.Limit.Load() > ceiling {
			b.a.Limit.Store(ceiling)
		}
	}
	return nil
}
func (b *blockEngine) dispatch(ctx context.Context) error {
	blocks, queued, pending, err := b.snapshot()
	if err != nil {
		return err
	}
	// Leave the disk spool bounded if the controller cannot accept results.
	if b.a.CPUPaused.Load() || pending >= 100000 {
		return nil
	}
	var disk syscall.Statfs_t
	if err := syscall.Statfs(filepath.Dir(b.a.DB.Path()), &disk); err != nil {
		return err
	}
	if disk.Bavail*uint64(disk.Bsize) < 512<<20 {
		return nil
	}
	if free := hostAvailableMemory(); free > 0 && free < 320<<20 {
		return nil
	}
	ceiling := b.a.Limit.Load()
	if b.hasCredit.Load() {
		ceiling = min(ceiling, b.credit.Load())
	}
	slots := min(256, int(ceiling-b.a.Active.Load()))
	if slots > 0 {
		if queued == 0 {
			b.waited.Add(int64(20 * time.Millisecond))
		}
		selected := []BlockTarget{}
		// Reserve against the latest queue under the writer barrier. A read
		// snapshot can retain a target after a concurrent result commit removes
		// it and clears flying, causing the same attempt to execute twice.
		err = b.a.DB.Update(func(tx *bolt.Tx) error {
			cursor := tx.Bucket([]byte("block_queue")).Cursor()
			for k, v := cursor.First(); k != nil && len(selected) < slots; k, v = cursor.Next() {
				var t BlockTarget
				if e := json.Unmarshal(v, &t); e != nil {
					return e
				}
				if t.DueAt > float64(time.Now().Unix()) || !b.allowed(t) {
					continue
				}
				key := string(k)
				if _, busy := b.flying.LoadOrStore(key, true); busy {
					continue
				}
				selected = append(selected, t)
			}
			return nil
		})
		if err != nil {
			return err
		}
		for _, t := range selected {
			b.a.Active.Add(1)
			b.fetches.Add(1)
			go func(t BlockTarget) {
				defer b.fetches.Done()
				defer b.a.Active.Add(-1)
				defer b.flying.Delete(string(targetKey(t)))
				if !b.allowed(t) {
					return
				}
				result := BlockResult{Result: Result{FetchResult: b.a.Fetcher.Fetch(ctx, t.Host, b.factories(t.BlockID)), TaskID: t.ID, Generation: t.Generation, AttemptID: uuid(), ObservedAt: time.Now().UTC()}, BlockID: t.BlockID, Attempt: t.Attempt}
				err := b.a.DB.Batch(func(tx *bolt.Tx) error {
					// Stale in-flight work must not resurrect a dropped block.
					rawBlock := tx.Bucket([]byte("blocks")).Get([]byte(t.BlockID))
					if rawBlock == nil {
						return nil
					}
					var block DatasetBlock
					if e := json.Unmarshal(rawBlock, &block); e != nil {
						return e
					}
					if block.Generation != t.Generation {
						return nil
					}
					raw, e := json.Marshal(result)
					if e != nil {
						return e
					}
					if e = tx.Bucket([]byte("block_pending")).Put([]byte(result.AttemptID), raw); e != nil {
						return e
					}
					if e = tx.Bucket([]byte("block_pending_index")).Put([]byte(t.BlockID+"/"+result.AttemptID), []byte(result.AttemptID)); e != nil {
						return e
					}
					return tx.Bucket([]byte("block_queue")).Delete(targetKey(t))
				})
				if err != nil {
					log.Printf("block spool write: %v", err)
					return
				}
				b.a.Completed.Add(1)
				if result.Status > 0 {
					b.a.Responses.Add(1)
				}
				if result.Outcome == "timeout" || result.Outcome == "dns_temporary" || result.Outcome == "transport" || result.Outcome == "rate_limited" {
					b.a.Temporary.Add(1)
				}
			}(t)
		}
	}
	total := 0
	known := []string{}
	for _, item := range blocks {
		total += item.Count
		known = append(known, item.ID)
	}
	if len(blocks) < 2 && (len(blocks) == 0 || queued <= max(1, total*30/100)) && time.Now().After(b.nextClaim) {
		b.nextClaim = time.Now().Add(time.Second)
		var response struct {
			Block *DatasetBlock `json:"block"`
		}
		started := time.Now()
		if err = b.a.post(ctx, "blocks-claim", map[string]any{"known": known, "capabilities": []string{"dataset_blocks_v1", "durable_results_v3"}}, &response); err != nil {
			return err
		}
		if response.Block != nil {
			b.nextClaim = time.Now()
			return b.save(*response.Block, started)
		}
	}
	return nil
}
func (b *blockEngine) upload(ctx context.Context) error {
	batch := []BlockResult{}
	blockID := ""
	generation := int64(0)
	size := 0
	reservation := ""
	defer func() {
		if reservation != "" {
			b.uploading.Delete(reservation)
		}
	}()
	err := b.a.DB.View(func(tx *bolt.Tx) error {
		index := tx.Bucket([]byte("block_pending_index"))
		if index == nil {
			return fmt.Errorf("missing pending spool index")
		}
		cursor := index.Cursor()
		for k, id := cursor.First(); k != nil; {
			split := bytes.IndexByte(k, '/')
			if split < 0 {
				return fmt.Errorf("invalid pending spool index")
			}
			candidate := string(k[:split])
			if _, busy := b.uploading.LoadOrStore(candidate, true); busy {
				k, id = cursor.Seek([]byte(candidate + "0"))
				continue
			}
			reservation = candidate
			prefix := []byte(candidate + "/")
			for ; k != nil && bytes.HasPrefix(k, prefix) && len(batch) < 1024; k, id = cursor.Next() {
				raw := tx.Bucket([]byte("block_pending")).Get(id)
				if raw == nil {
					return fmt.Errorf("pending spool index refers to missing event")
				}
				var r BlockResult
				if e := json.Unmarshal(raw, &r); e != nil {
					return e
				}
				if blockID == "" {
					blockID = r.BlockID
					generation = r.Generation
				}
				if r.Generation != generation {
					return fmt.Errorf("mixed spool generations")
				}
				if size+len(raw) > 6<<20 {
					break
				}
				size += len(raw)
				batch = append(batch, r)
			}
			break
		}
		return nil
	})
	if err != nil {
		return err
	}
	if len(batch) > 0 {
		var response struct {
			Persisted []string      `json:"persisted"`
			Discarded []string      `json:"discarded"`
			Retry     []BlockTarget `json:"retry"`
		}
		if err = b.a.post(ctx, "blocks-submit", map[string]any{"block_id": blockID, "generation": generation, "results": batch}, &response); err != nil {
			return err
		}
		sent := map[string]bool{}
		for _, r := range batch {
			sent[r.AttemptID] = true
		}
		for _, id := range append(response.Persisted, response.Discarded...) {
			if !sent[id] {
				return fmt.Errorf("invalid block result acknowledgement")
			}
		}
		err = b.a.DB.Update(func(tx *bolt.Tx) error {
			for _, id := range append(response.Persisted, response.Discarded...) {
				if err := tx.Bucket([]byte("block_pending")).Delete([]byte(id)); err != nil {
					return err
				}
				if err := tx.Bucket([]byte("block_pending_index")).Delete([]byte(blockID + "/" + id)); err != nil {
					return err
				}
			}
			raw := tx.Bucket([]byte("blocks")).Get([]byte(blockID))
			if raw == nil {
				return nil
			}
			var current DatasetBlock
			if err := json.Unmarshal(raw, &current); err != nil {
				return err
			}
			if current.Generation != generation {
				return nil
			}
			for _, t := range response.Retry {
				t.BlockID = blockID
				t.Generation = generation
				raw, e := json.Marshal(t)
				if e != nil {
					return e
				}
				if e = tx.Bucket([]byte("block_queue")).Put(targetKey(t), raw); e != nil {
					return e
				}
			}
			return nil
		})
		if err == nil {
			b.persisted.Add(int64(len(response.Persisted)))
		}
		return err
	}
	blocks, _, _, err := b.snapshot()
	if err != nil {
		return err
	}
	for _, block := range blocks {
		empty := true
		err = b.a.DB.View(func(tx *bolt.Tx) error {
			prefix := []byte(block.ID + "/")
			for _, name := range []string{"block_queue", "block_pending_index"} {
				k, _ := tx.Bucket([]byte(name)).Cursor().Seek(prefix)
				if k != nil && bytes.HasPrefix(k, prefix) {
					empty = false
				}
			}
			return nil
		})
		if err != nil {
			return err
		}
		if !empty {
			continue
		}
		var response struct {
			Complete bool `json:"complete"`
			Stale    bool `json:"stale"`
		}
		if err = b.a.post(ctx, "blocks-complete", map[string]any{"block_id": block.ID, "generation": block.Generation}, &response); err != nil {
			return err
		}
		if response.Complete || response.Stale {
			if err = b.drop(block.ID, block.Generation); err != nil {
				return err
			}
		}
	}
	return nil
}
func (a *Agent) RunBlocks(ctx context.Context) error {
	if err := a.DB.View(func(tx *bolt.Tx) error {
		if tx.Bucket([]byte("pending")).Stats().KeyN > 0 {
			return fmt.Errorf("legacy result spool is not empty; drain with -dispatch tasks before switching")
		}
		return nil
	}); err != nil {
		return err
	}
	if err := a.DB.Update(func(tx *bolt.Tx) error {
		for _, name := range []string{"blocks", "block_queue", "block_pending", "block_pending_index"} {
			if _, e := tx.CreateBucketIfNotExists([]byte(name)); e != nil {
				return e
			}
		}
		return nil
	}); err != nil {
		return err
	}
	if err := a.DB.Update(func(tx *bolt.Tx) error {
		if err := tx.DeleteBucket([]byte("block_pending_index")); err != nil {
			return err
		}
		index, err := tx.CreateBucket([]byte("block_pending_index"))
		if err != nil {
			return err
		}
		return tx.Bucket([]byte("block_pending")).ForEach(func(k, v []byte) error {
			var r BlockResult
			if err := json.Unmarshal(v, &r); err != nil {
				return err
			}
			return index.Put([]byte(r.BlockID+"/"+r.AttemptID), k)
		})
	}); err != nil {
		return err
	}
	b := &blockEngine{a: a, permissions: map[string]blockPermission{}, started: time.Now()}
	// No work can execute after restart until the controller validates ownership.
	if err := b.renew(ctx); err != nil {
		log.Printf("block startup validation: %v", err)
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	var loops sync.WaitGroup
	for _, loop := range []struct {
		period time.Duration
		fn     func(context.Context) error
	}{{10 * time.Second, b.renew}, {10 * time.Millisecond, b.upload}, {10 * time.Millisecond, b.upload}, {10 * time.Millisecond, b.upload}, {10 * time.Millisecond, b.upload}, {20 * time.Millisecond, b.dispatch}} {
		loops.Add(1)
		go func(period time.Duration, fn func(context.Context) error) {
			defer loops.Done()
			timer := time.NewTimer(0)
			defer timer.Stop()
			for {
				select {
				case <-ctx.Done():
					return
				case <-timer.C:
					err := fn(ctx)
					if err != nil {
						log.Printf("block engine: %v", err)
						timer.Reset(time.Second)
					} else {
						timer.Reset(period)
					}
				}
			}
		}(loop.period, loop.fn)
	}
	<-ctx.Done()
	loops.Wait()
	b.fetches.Wait()
	return nil
}

func (b *blockEngine) factories(id string) []AnalyzerFactory {
	if cached, ok := b.fetchers.Load(id); ok {
		return cached.([]AnalyzerFactory)
	}
	var block DatasetBlock
	_ = b.a.DB.View(func(tx *bolt.Tx) error {
		raw := tx.Bucket([]byte("blocks")).Get([]byte(id))
		if raw != nil {
			return json.Unmarshal(raw, &block)
		}
		return nil
	})
	selected := []AnalyzerFactory{newWordPressOnlyAnalyzer}
	if block.Profile == "plugins" && len(block.PluginSlugs) > 0 {
		selected = []AnalyzerFactory{selectedWordPressPlugins(block.PluginSlugs)}
	}
	value, _ := b.fetchers.LoadOrStore(id, selected)
	return value.([]AnalyzerFactory)
}

func (b *blockEngine) effectiveCeiling() int64 {
	ceiling := int64(b.a.Maximum)
	if tuned := b.a.Ceiling.Load(); tuned > 0 {
		ceiling = min(ceiling, tuned)
	}
	return ceiling
}
