package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	bolt "go.etcd.io/bbolt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

type rpcStats struct {
	Calls       atomic.Int64
	Nanoseconds atomic.Int64
}

type Target struct {
	ID         int64  `json:"id"`
	Generation int64  `json:"generation"`
	Host       string `json:"host"`
	Attempt    int    `json:"attempt"`
}
type Result struct {
	FetchResult
	TaskID     int64     `json:"task_id"`
	Generation int64     `json:"generation"`
	AttemptID  string    `json:"attempt_id"`
	ObservedAt time.Time `json:"observed_at"`
}

func uuid() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		panic(err)
	}
	b[6] = (b[6] & 15) | 64
	b[8] = (b[8] & 63) | 128
	s := hex.EncodeToString(b[:])
	return s[:8] + "-" + s[8:12] + "-" + s[12:16] + "-" + s[16:20] + "-" + s[20:]
}

type Agent struct {
	Protocol          atomic.Int64
	Ceiling           atomic.Int64
	Origin, Token     string
	Client            *http.Client
	Fetcher           *Fetcher
	DB                *bolt.DB
	Prefetch, Maximum int
	UploadBatch       int
	UploadWorkers     int
	Adaptive          bool
	Limit             atomic.Int64
	Active            atomic.Int64
	Completed         atomic.Int64
	FirstCompleted    atomic.Int64
	FirstTemporary    atomic.Int64
	Responses         atomic.Int64
	Temporary         atomic.Int64
	pendingCount      atomic.Int64
	CPUPaused         atomic.Bool
	cpuCoolWindows    int
	leases            sync.Map
	uploading         sync.Map
	UploadReserved    atomic.Int64
	DesiredPrefetch   atomic.Int64
	BytesRead         atomic.Int64
	rpc               sync.Map
	slotSignal        chan struct{}
}

func (a *Agent) notifySlot() {
	if a.slotSignal != nil {
		select {
		case a.slotSignal <- struct{}{}:
		default:
		}
	}
}

func OpenSpool(path string) (*bolt.DB, error) {
	db, err := bolt.Open(path, 0600, &bolt.Options{Timeout: time.Second})
	if err != nil {
		return nil, err
	}
	err = db.Update(func(tx *bolt.Tx) error { _, e := tx.CreateBucketIfNotExists([]byte("pending")); return e })
	if err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}
func (a *Agent) post(ctx context.Context, action string, payload, out any) error {
	started := time.Now()
	value, _ := a.rpc.LoadOrStore(action, &rpcStats{})
	stats := value.(*rpcStats)
	defer func() { stats.Calls.Add(1); stats.Nanoseconds.Add(time.Since(started).Nanoseconds()) }()
	data, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	version := "v2"
	if a.Protocol.Load() >= 3 && (action == "blocks-submit" || action == "submit") {
		version = "v3"
	}
	req, err := http.NewRequestWithContext(ctx, "POST", a.Origin+"/api/"+version+"/agent/"+action, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+a.Token)
	req.Header.Set("Content-Type", "application/json")
	response, err := a.Client.Do(req)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if response.StatusCode != 200 {
		var failure struct {
			Error string `json:"error"`
		}
		_ = json.NewDecoder(io.LimitReader(response.Body, 2048)).Decode(&failure)
		return fmt.Errorf("controller status %d: %s", response.StatusCode, failure.Error)
	}
	limit := int64(8 << 20)
	if action == "blocks-claim" {
		limit = 40 << 20
	}
	return json.NewDecoder(io.LimitReader(response.Body, limit)).Decode(out)
}
func (a *Agent) pending() int { return int(a.pendingCount.Load()) }

func pause(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
func (a *Agent) acquire(ctx context.Context, targets chan<- Target) error {
	nextMemory := time.Time{}
	available := uint64(0)
	for ctx.Err() == nil {
		if time.Now().After(nextMemory) {
			available = hostAvailableMemory()
			nextMemory = time.Now().Add(time.Second)
		}
		if a.CPUPaused.Load() || (available > 0 && available < 224<<20) {
			if !pause(ctx, 250*time.Millisecond) {
				break
			}
			continue
		}
		wanted := int(a.DesiredPrefetch.Load())
		if wanted <= 0 {
			wanted = cap(targets)
		}
		room := min(cap(targets), wanted) - len(targets)
		if len(targets) >= max(1, wanted*3/4) {
			if !pause(ctx, 5*time.Millisecond) {
				break
			}
			continue
		}
		if room <= 0 || a.pending() >= 100000 {
			if !pause(ctx, 25*time.Millisecond) {
				break
			}
			continue
		}
		claimCap := min(4096, room)
		var response struct {
			Targets []Target `json:"targets"`
		}
		if err := a.post(ctx, "claim", map[string]int{"capacity": claimCap, "retry_capacity": claimCap / 10}, &response); err != nil {
			log.Printf("claim: %v", err)
			if !pause(ctx, time.Second) {
				break
			}
			continue
		}
		if len(response.Targets) == 0 {
			continue
		}
		for _, target := range response.Targets {
			a.leases.Store(target.ID, target.Generation)
			select {
			case targets <- target:
			case <-ctx.Done():
				return nil
			}
		}
	}
	return nil
}
func (a *Agent) execute(ctx context.Context, targets <-chan Target, results chan<- Result) error {
	var wg sync.WaitGroup
	defer wg.Wait()
	for ctx.Err() == nil {
		var target Target
		select {
		case target = <-targets:
		case <-ctx.Done():
			return nil
		}
		for a.Active.Load() >= a.Limit.Load() || a.CPUPaused.Load() {
			if a.slotSignal != nil {
				select {
				case <-a.slotSignal:
				case <-ctx.Done():
					return nil
				}
			} else if !pause(ctx, time.Millisecond) {
				return nil
			}
		}
		if generation, ok := a.leases.Load(target.ID); !ok || generation.(int64) != target.Generation {
			continue
		}
		a.Active.Add(1)
		wg.Add(1)
		go func(target Target) {
			defer wg.Done()
			defer func() {
				a.Active.Add(-1)
				a.notifySlot()
			}()
			fetched := a.Fetcher.Fetch(ctx, target.Host)
			a.Completed.Add(1)
			if target.Attempt <= 1 {
				a.FirstCompleted.Add(1)
			}
			a.BytesRead.Add(fetched.Bytes)
			if fetched.Status > 0 {
				a.Responses.Add(1)
			}
			if fetched.Outcome == "timeout" || fetched.Outcome == "dns_temporary" || fetched.Outcome == "transport" || fetched.Outcome == "rate_limited" {
				a.Temporary.Add(1)
				if target.Attempt <= 1 {
					a.FirstTemporary.Add(1)
				}
			}
			result := Result{FetchResult: fetched, TaskID: target.ID, Generation: target.Generation, AttemptID: uuid(), ObservedAt: time.Now().UTC()}
			select {
			case results <- result:
			case <-ctx.Done():
			}
		}(target)
	}
	return nil
}
func (a *Agent) persist(ctx context.Context, results <-chan Result) error {
	timer := time.NewTicker(40 * time.Millisecond)
	defer timer.Stop()
	flushThreshold := a.UploadBatch
	if flushThreshold <= 0 {
		flushThreshold = 1024
	}
	batch := make([]Result, 0, flushThreshold)
	flush := func() error {
		if len(batch) == 0 {
			return nil
		}
		inserted := int64(0)
		err := a.DB.Update(func(tx *bolt.Tx) error {
			bucket := tx.Bucket([]byte("pending"))
			for _, result := range batch {
				raw, e := json.Marshal(result)
				if e != nil {
					return e
				}
				if bucket.Get([]byte(result.AttemptID)) == nil {
					inserted++
				}
				if e = bucket.Put([]byte(result.AttemptID), raw); e != nil {
					return e
				}
			}
			return nil
		})
		if err == nil {
			a.pendingCount.Add(inserted)
		}
		batch = batch[:0]
		return err
	}
	for {
		select {
		case result, ok := <-results:
			if !ok {
				return flush()
			}
			batch = append(batch, result)
			if len(batch) >= flushThreshold {
				if err := flush(); err != nil {
					return err
				}
			}
		case <-timer.C:
			if err := flush(); err != nil {
				return err
			}
		case <-ctx.Done():
			return flush()
		}
	}
}

type resultLeaseMeta struct {
	TaskID     int64 `json:"task_id"`
	Generation int64 `json:"generation"`
}

func (a *Agent) uploadBatchSize() int {
	if a.UploadBatch > 0 {
		return min(1024, a.UploadBatch)
	}
	return 256
}

func (a *Agent) uploadOnce(ctx context.Context) (bool, error) {
	maxItems := a.uploadBatchSize()
	batch := make([]json.RawMessage, 0, min(maxItems, 256))
	batchBytes := 0
	ids := make(map[string]resultLeaseMeta, min(maxItems, 256))
	defer func() {
		for id := range ids {
			a.uploading.Delete(id)
		}
		a.UploadReserved.Add(-int64(len(ids)))
	}()
	err := a.DB.View(func(tx *bolt.Tx) error {
		cursor := tx.Bucket([]byte("pending")).Cursor()
		for key, value := cursor.First(); key != nil && len(batch) < maxItems; key, value = cursor.Next() {
			if len(batch) > 0 && batchBytes+len(value) > 6<<20 {
				break
			}
			id := string(key)
			if _, busy := a.uploading.LoadOrStore(id, true); busy {
				continue
			}
			raw := append([]byte(nil), value...)
			var meta resultLeaseMeta
			if e := json.Unmarshal(raw, &meta); e != nil {
				a.uploading.Delete(id)
				return e
			}
			ids[id] = meta
			a.UploadReserved.Add(1)
			batch = append(batch, raw)
			batchBytes += len(raw)
		}
		return nil
	})
	if err != nil {
		return false, err
	}
	if len(batch) == 0 {
		return false, nil
	}
	var response struct {
		Persisted []string `json:"persisted"`
	}
	if err = a.post(ctx, "submit", map[string]any{"results": batch}, &response); err != nil {
		return true, err
	}
	removed := int64(0)
	err = a.DB.Update(func(tx *bolt.Tx) error {
		bucket := tx.Bucket([]byte("pending"))
		for _, id := range response.Persisted {
			meta, ok := ids[id]
			if !ok {
				return errors.New("invalid result acknowledgement")
			}
			if bucket.Get([]byte(id)) != nil {
				removed++
			}
			if e := bucket.Delete([]byte(id)); e != nil {
				return e
			}
			a.leases.CompareAndDelete(meta.TaskID, meta.Generation)
		}
		return nil
	})
	if err != nil {
		return true, err
	}
	a.pendingCount.Add(-removed)
	return true, nil
}
func (a *Agent) upload(ctx context.Context) error {
	trigger := max(128, a.uploadBatchSize()/2)
	nextFlush := time.Now().Add(200 * time.Millisecond)
	for ctx.Err() == nil {
		available := a.pending() - int(a.UploadReserved.Load())
		if available < trigger && time.Now().Before(nextFlush) {
			if !pause(ctx, 10*time.Millisecond) {
				break
			}
			continue
		}
		had, err := a.uploadOnce(ctx)
		nextFlush = time.Now().Add(200 * time.Millisecond)
		if err != nil {
			log.Printf("submit retained locally: %v", err)
			if !pause(ctx, time.Second) {
				break
			}
		} else if !had && !pause(ctx, 10*time.Millisecond) {
			break
		}
	}
	return nil
}

// CPU spikes on a shared host hold concurrency; sustained saturation and
// memory/spool pressure reduce it. Nice/CPUWeight remain the scheduling boundary.
func nextConcurrency(limit, ceiling int64, responses int64, cpu float64, saturatedWindows, degradedWindows int, hardPressure bool) int64 {
	if hardPressure || degradedWindows >= 2 || saturatedWindows >= 3 {
		limit = limit * 3 / 4
	} else if responses > 0 && cpu <= 85 {
		limit += max(64, limit/4)
	}
	return min(ceiling, max(int64(32), limit))
}

// Relearn a changed corpus only after sustained, low-load observations. Keeping
// the original baseline forever can otherwise pin a healthy worker at the floor.
type errorBaseline struct {
	value                           float64
	windows, degraded, floorWindows int
	floorDone, floorBad             int64
}

func (e *errorBaseline) observe(done, bad int64, limit int64, pressure bool) {
	if done <= 0 {
		e.degraded = 0
		e.floorWindows, e.floorDone, e.floorBad = 0, 0, 0
		return
	}
	fraction := float64(bad) / float64(done)
	if e.windows < 6 {
		e.value = (e.value*float64(e.windows) + fraction) / float64(e.windows+1)
		e.windows++
	} else if fraction > e.value+.05 && bad >= 8 {
		e.degraded++
	} else {
		e.degraded = 0
		e.value = e.value*.95 + fraction*.05
	}
	if limit > 32 || pressure || e.degraded < 2 {
		e.floorWindows, e.floorDone, e.floorBad = 0, 0, 0
		return
	}
	e.floorWindows++
	e.floorDone += done
	e.floorBad += bad
	if e.floorWindows >= 6 && e.floorDone >= 256 && float64(e.floorBad)/float64(e.floorDone) <= .60 {
		e.value = float64(e.floorBad) / float64(e.floorDone)
		e.degraded = 0
		e.floorWindows, e.floorDone, e.floorBad = 0, 0, 0
	}
}

func (a *Agent) heartbeat(ctx context.Context) error {
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	previousCompleted, previousResponses, previousTemporary := int64(0), int64(0), int64(0)
	previousPending := 0
	previousTime := time.Now()
	previousFirst, previousFirstBad := int64(0), int64(0)
	errors := errorBaseline{}
	saturatedWindows := 0
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
			completed, responses, temporary := a.Completed.Load(), a.Responses.Load(), a.Temporary.Load()
			var mem runtime.MemStats
			runtime.ReadMemStats(&mem)
			hostCPU, available := resources()
			a.updateCPUGate(hostCPU)
			procCPU := processCPUPercent()
			// Separate co-tenant CPU noise from agent saturation: if get-agent uses <35% of CPU
			// while a co-tenant spikes host CPU, allow scaling up until genuine saturation.
			cpu := hostCPU
			if procCPU >= 0 && procCPU < 35 && hostCPU > 80 && hostCPU < 98 {
				cpu = min(hostCPU, max(procCPU*2.0, 75.0))
			}
			elapsed := time.Since(previousTime).Seconds()
			previousTime = time.Now()
			delta := completed - previousCompleted
			cgroupUsed, cgroupLimit := cgroupMemory()
			pending := a.pending()
			hardPressure := (available > 0 && available < 320<<20) || (cgroupLimit > 0 && cgroupUsed > cgroupLimit*85/100) || (pending > 16384 && pending > previousPending)
			pressured := cpu > 85 || hardPressure
			if hostCPU > 96 && (procCPU < 0 || procCPU > 40) {
				saturatedWindows++
			} else {
				saturatedWindows = 0
			}
			previousPending = pending
			a.DesiredPrefetch.Store(int64(min(a.Prefetch, max(512, min(8192, int(float64(delta)*3/elapsed))))))
			bad := temporary - previousTemporary
			firstDone, firstBad := a.FirstCompleted.Load(), a.FirstTemporary.Load()
			firstDelta, firstErrors := firstDone-previousFirst, firstBad-previousFirstBad
			previousFirst, previousFirstBad = firstDone, firstBad
			errors.observe(firstDelta, firstErrors, a.Limit.Load(), hardPressure)
			if a.Adaptive && (delta > 0 || pressured) {
				limit := a.Limit.Load()

				ceiling := a.Ceiling.Load()
				if ceiling <= 0 {
					ceiling = int64(a.Maximum)
				}
				limit = nextConcurrency(limit, ceiling, responses-previousResponses, cpu, saturatedWindows, errors.degraded, hardPressure)
				a.Limit.Store(limit)
				a.notifySlot()
			}
			metrics := map[string]any{"version": "go-wordpress-plugins-v10", "concurrency": a.Limit.Load(), "active": a.Active.Load(), "buffered_leases": 0, "spool_pending": a.pending(), "completed_per_second": float64(delta) / elapsed, "http_responses_per_second": float64(responses-previousResponses) / elapsed, "temporary_errors_per_second": float64(bad) / elapsed, "heap_bytes": mem.Alloc, "cpu_percent": hostCPU, "cpu_dispatch_paused": a.CPUPaused.Load(), "agent_cpu_percent": procCPU, "available_memory_bytes": available}
			metrics["first_pass_per_second"] = float64(firstDelta) / elapsed
			metrics["first_pass_temporary_per_second"] = float64(firstErrors) / elapsed
			metrics["baseline_temporary_error_ratio"] = errors.value
			metrics["degraded_error_windows"] = errors.degraded
			metrics["heap_sys_bytes"] = mem.HeapSys
			metrics["heap_objects"] = mem.HeapObjects
			metrics["gc_cycles"] = mem.NumGC
			metrics["gc_pause_ns"] = mem.PauseTotalNs
			metrics["total_alloc_bytes"] = mem.TotalAlloc
			metrics["goroutines"] = runtime.NumGoroutine()
			metrics["cgroup_memory_bytes"] = cgroupUsed
			metrics["cgroup_limit_bytes"] = cgroupLimit
			metrics["resource_pressure"] = pressured
			metrics["hard_resource_pressure"] = hardPressure
			metrics["cpu_saturated_windows"] = saturatedWindows
			if raw, e := os.ReadFile("/sys/fs/cgroup/system.slice/cnc-worker.service/cgroup.procs"); e == nil {
				first := int64(0)
				for _, field := range strings.Fields(string(raw)) {
					pid, _ := strconv.ParseInt(field, 10, 64)
					if pid > 0 && (first == 0 || pid < first) {
						first = pid
					}
				}
				metrics["cnc_unit_pid"] = first
			}
			metrics["upload_reserved"] = a.UploadReserved.Load()
			metrics["prefetch_target"] = a.DesiredPrefetch.Load()
			metrics["body_bytes_read"] = a.BytesRead.Load()
			rpc := map[string]any{}
			a.rpc.Range(func(key, value any) bool {
				v := value.(*rpcStats)
				rpc[key.(string)] = map[string]any{"calls": v.Calls.Load(), "total_ms": float64(v.Nanoseconds.Load()) / 1e6}
				return true
			})
			metrics["rpc"] = rpc
			if dns := a.Fetcher.DNS; dns != nil {
				metrics["dns"] = map[string]any{"calls": dns.Calls.Load(), "cache_hits": dns.CacheHits.Load(), "queries": dns.Queries.Load(), "in_flight": len(dns.slots), "servers": dns.Servers}
			}
			if fds, e := os.ReadDir("/proc/self/fd"); e == nil {
				metrics["open_fds"] = len(fds)
			}
			previousCompleted, previousResponses, previousTemporary = completed, responses, temporary
			leases := []map[string]int64{}
			a.leases.Range(func(key, value any) bool {
				leases = append(leases, map[string]int64{"id": key.(int64), "generation": value.(int64)})
				return true
			})
			metrics["buffered_leases"] = len(leases)
			for start := 0; start < len(leases) || start == 0; start += 4096 {
				end := min(start+4096, len(leases))
				var response struct {
					Renewed []int64 `json:"renewed"`
					Tuning  struct {
						Maximum int64 `json:"max_concurrency"`
					} `json:"tuning"`
				}
				if err := a.post(ctx, "heartbeat", map[string]any{"leases": leases[start:end], "resources": metrics}, &response); err != nil {
					log.Printf("heartbeat: %v", err)
					break
				}
				if response.Tuning.Maximum > 0 {
					ceiling := min(int64(a.Maximum), response.Tuning.Maximum)
					a.Ceiling.Store(ceiling)
					if a.Limit.Load() > ceiling {
						a.Limit.Store(ceiling)
					}
				}
				renewed := map[int64]bool{}
				for _, id := range response.Renewed {
					renewed[id] = true
				}
				for _, lease := range leases[start:end] {
					if !renewed[lease["id"]] {
						a.leases.CompareAndDelete(lease["id"], lease["generation"])
					}
				}
				if end == len(leases) {
					break
				}
			}
		}
	}
}
func (a *Agent) Run(ctx context.Context) error {
	if err := a.DB.View(func(tx *bolt.Tx) error {
		a.pendingCount.Store(int64(tx.Bucket([]byte("pending")).Stats().KeyN))
		return nil
	}); err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	a.slotSignal = make(chan struct{}, 1)
	if a.UploadBatch <= 0 && a.Maximum >= 64 {
		a.UploadBatch = 1024
	}
	uploadWorkers := a.UploadWorkers
	if uploadWorkers <= 0 {
		if a.Maximum >= 64 {
			uploadWorkers = 4
		} else {
			uploadWorkers = 2
		}
	}
	a.Ceiling.Store(int64(a.Maximum))
	a.DesiredPrefetch.Store(int64(min(a.Prefetch, 1024)))
	targets := make(chan Target, a.Prefetch)
	results := make(chan Result, 4096)
	functions := []func() error{
		func() error { return a.acquire(ctx, targets) },
		func() error { defer close(results); return a.execute(ctx, targets, results) },
		func() error { return a.persist(context.Background(), results) },
		func() error { return a.heartbeat(ctx) },
	}
	for i := 0; i < uploadWorkers; i++ {
		functions = append(functions, func() error { return a.upload(ctx) })
	}
	errorsCh := make(chan error, len(functions))
	for _, fn := range functions {
		go func(fn func() error) { errorsCh <- fn() }(fn)
	}
	var first error
	received := 0
	select {
	case <-ctx.Done():
	case first = <-errorsCh:
		received = 1
	}
	cancel()
	for received < len(functions) {
		err := <-errorsCh
		received++
		if first == nil && err != nil {
			first = err
		}
	}
	return first
}

var previousCPU struct {
	sync.Mutex
	idle, total uint64
	sampled     time.Time
	usage       float64
	available   uint64
}

func resources() (float64, uint64) {
	previousCPU.Lock()
	defer previousCPU.Unlock()
	if time.Since(previousCPU.sampled) < time.Second {
		return previousCPU.usage, previousCPU.available
	}
	available := hostAvailableMemory()
	raw, _ := os.ReadFile("/proc/stat")
	var user, nice, system, idle, iowait, irq, softirq, steal uint64
	fmt.Sscanf(string(raw), "cpu %d %d %d %d %d %d %d %d", &user, &nice, &system, &idle, &iowait, &irq, &softirq, &steal)
	total := user + nice + system + idle + iowait + irq + softirq + steal
	idle += iowait
	usage := float64(0)
	if total > previousCPU.total {
		usage = 100 * (1 - float64(idle-previousCPU.idle)/float64(total-previousCPU.total))
	}
	previousCPU.total, previousCPU.idle = total, idle
	previousCPU.sampled = time.Now()
	previousCPU.usage = usage
	previousCPU.available = available
	return usage, available
}

func cgroupMemory() (uint64, uint64) {
	data, _ := os.ReadFile("/proc/self/cgroup")
	base := "/sys/fs/cgroup"
	for _, line := range strings.Split(string(data), "\n") {
		if strings.HasPrefix(line, "0::") {
			base = filepath.Join(base, strings.TrimPrefix(line, "0::"))
			break
		}
	}
	parse := func(name string) uint64 {
		raw, _ := os.ReadFile(filepath.Join(base, name))
		n, _ := strconv.ParseUint(strings.TrimSpace(string(raw)), 10, 64)
		return n
	}
	return parse("memory.current"), parse("memory.max")
}

var previousProcCPU struct {
	sync.Mutex
	cpuNs   int64
	sampled time.Time
	percent float64
}

func processCPUPercent() float64 {
	previousProcCPU.Lock()
	defer previousProcCPU.Unlock()
	now := time.Now()
	if !previousProcCPU.sampled.IsZero() && now.Sub(previousProcCPU.sampled) < time.Second {
		return previousProcCPU.percent
	}
	var ru syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &ru); err != nil {
		return -1
	}
	totalNs := time.Duration(ru.Utime.Sec)*time.Second + time.Duration(ru.Utime.Usec)*time.Microsecond +
		time.Duration(ru.Stime.Sec)*time.Second + time.Duration(ru.Stime.Usec)*time.Microsecond
	pct := 0.0
	if !previousProcCPU.sampled.IsZero() {
		wall := now.Sub(previousProcCPU.sampled)
		cores := max(1, runtime.NumCPU())
		if wall > 0 {
			pct = 100.0 * float64(int64(totalNs)-previousProcCPU.cpuNs) / float64(wall.Nanoseconds()*int64(cores))
		}
	}
	previousProcCPU.cpuNs = int64(totalNs)
	previousProcCPU.sampled = now
	previousProcCPU.percent = max(0, pct)
	return previousProcCPU.percent
}

func hostAvailableMemory() uint64 {
	raw, _ := os.ReadFile("/proc/meminfo")
	for _, line := range bytes.Split(raw, []byte("\n")) {
		var kb uint64
		if _, e := fmt.Sscanf(string(line), "MemAvailable: %d kB", &kb); e == nil {
			return kb * 1024
		}
	}
	return 0
}
