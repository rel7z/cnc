package main

import (
	"context"
	"encoding/json"
	bolt "go.etcd.io/bbolt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestAgentKeepsRunningAndAcceptsLaterSupply(t *testing.T) {
	var mu sync.Mutex
	pending := []Target{{ID: 1, Generation: 1, Host: "a.example"}, {ID: 2, Generation: 1, Host: "b.example"}}
	persisted := map[string]bool{}
	seen := map[int64]bool{}
	var failOnce atomic.Bool
	failOnce.Store(true)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer fixture-token" {
			w.WriteHeader(401)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/v2/agent/claim":
			mu.Lock()
			rows := pending
			pending = nil
			mu.Unlock()
			if rows == nil {
				rows = []Target{}
			}
			json.NewEncoder(w).Encode(map[string]any{"targets": rows})
			if len(rows) == 0 {
				time.Sleep(20 * time.Millisecond)
			}
		case "/api/v2/agent/submit":
			if failOnce.Swap(false) {
				w.WriteHeader(503)
				return
			}
			var body struct {
				Results []Result `json:"results"`
			}
			json.NewDecoder(r.Body).Decode(&body)
			ids := []string{}
			mu.Lock()
			for _, result := range body.Results {
				persisted[result.AttemptID] = true
				seen[result.TaskID] = true
				ids = append(ids, result.AttemptID)
			}
			mu.Unlock()
			json.NewEncoder(w).Encode(map[string]any{"persisted": ids})
		default:
			json.NewEncoder(w).Encode(map[string]any{"renewed": []int64{}})
		}
	}))
	defer server.Close()
	db, err := OpenSpool(filepath.Join(t.TempDir(), "spool.bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	agent := &Agent{Origin: server.URL, Token: "fixture-token", Client: server.Client(), Fetcher: fixture(func(*http.Request) (*http.Response, error) { return response(200, http.Header{}, "ok"), nil }), DB: db, Prefetch: 4, Maximum: 4}
	agent.Limit.Store(2)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- agent.Run(ctx) }()
	wait := func(id int64) {
		t.Helper()
		deadline := time.Now().Add(4 * time.Second)
		for time.Now().Before(deadline) {
			mu.Lock()
			ok := seen[id]
			mu.Unlock()
			if ok {
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		t.Fatalf("target %d did not complete", id)
	}
	wait(2)
	mu.Lock()
	pending = append(pending, Target{ID: 3, Generation: 1, Host: "late.example"})
	mu.Unlock()
	wait(3)
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("agent did not shut down")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(persisted) != 3 {
		t.Fatalf("persisted attempts %d", len(persisted))
	}
}

func TestParallelUploadsReserveDisjointAttempts(t *testing.T) {
	db, err := OpenSpool(filepath.Join(t.TempDir(), "parallel.bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	now := time.Now().UTC()
	if err := db.Update(func(tx *bolt.Tx) error {
		for i := int64(1); i <= 512; i++ {
			r := Result{TaskID: i, Generation: 1, AttemptID: uuid(), ObservedAt: now, FetchResult: FetchResult{Outcome: "http_response", Status: 200, CMS: unknownCMS()}}
			raw, e := json.Marshal(r)
			if e != nil {
				return e
			}
			if e = tx.Bucket([]byte("pending")).Put([]byte(r.AttemptID), raw); e != nil {
				return e
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	seen := map[string]bool{}
	overlap := false
	arrived := make(chan struct{}, 2)
	release := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Results []Result `json:"results"`
		}
		json.NewDecoder(r.Body).Decode(&body)
		ids := []string{}
		mu.Lock()
		for _, item := range body.Results {
			if seen[item.AttemptID] {
				overlap = true
			}
			seen[item.AttemptID] = true
			ids = append(ids, item.AttemptID)
		}
		mu.Unlock()
		arrived <- struct{}{}
		<-release
		json.NewEncoder(w).Encode(map[string]any{"persisted": ids})
	}))
	defer server.Close()
	a := &Agent{Origin: server.URL, Client: server.Client(), DB: db}
	a.pendingCount.Store(512)
	results := make(chan error, 2)
	for i := 0; i < 2; i++ {
		go func() { _, e := a.uploadOnce(context.Background()); results <- e }()
	}
	for i := 0; i < 2; i++ {
		select {
		case <-arrived:
		case <-time.After(3 * time.Second):
			close(release)
			t.Fatal("uploads did not run concurrently")
		}
	}
	close(release)
	for i := 0; i < 2; i++ {
		if e := <-results; e != nil {
			t.Fatal(e)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if overlap || len(seen) != 512 || a.pending() != 0 {
		t.Fatalf("overlap=%v seen=%d pending=%d", overlap, len(seen), a.pending())
	}
}

func TestConcurrencySharedHostPressure(t *testing.T) {
	// A brief busy sample must not collapse a working fleet or grow its load.
	if got := nextConcurrency(512, 2048, 100, 89, 0, 0, false); got != 512 {
		t.Fatalf("CPU spike: %d", got)
	}
	if got := nextConcurrency(512, 2048, 100, 98, 2, 0, false); got != 512 {
		t.Fatalf("brief saturation: %d", got)
	}
	if got := nextConcurrency(512, 2048, 100, 98, 3, 0, false); got != 384 {
		t.Fatalf("sustained saturation: %d", got)
	}
	// Memory/spool pressure and degraded first-pass results still reduce immediately.
	if got := nextConcurrency(512, 2048, 100, 50, 0, 0, true); got != 384 {
		t.Fatalf("hard pressure: %d", got)
	}
	if got := nextConcurrency(512, 2048, 100, 50, 0, 2, false); got != 384 {
		t.Fatalf("error pressure: %d", got)
	}
	if got := nextConcurrency(512, 512, 100, 50, 0, 0, false); got != 512 {
		t.Fatalf("ceiling: %d", got)
	}
	if got := nextConcurrency(32, 2048, 100, 99, 3, 0, false); got != 32 {
		t.Fatalf("floor: %d", got)
	}
}

func TestErrorBaselineRecoversAfterSustainedFloorObservations(t *testing.T) {
	e := errorBaseline{}
	for i := 0; i < 6; i++ {
		e.observe(100, 10, 256, false)
	}
	for i := 0; i < 6; i++ {
		e.observe(100, 40, 512, false)
	}
	if nextConcurrency(512, 2048, 50, 50, 0, e.degraded, false) >= 512 {
		t.Fatal("degradation at high concurrency did not back off")
	}
	for i := 0; i < 5; i++ {
		e.observe(100, 40, 32, false)
	}
	if e.degraded == 0 {
		t.Fatal("relearned before six low-load windows")
	}
	e.observe(100, 40, 32, false)
	if e.degraded != 0 || e.value != .4 || nextConcurrency(32, 2048, 50, 50, 0, e.degraded, false) <= 32 {
		t.Fatal("healthy floor observations did not permit a bounded recovery probe")
	}
	e.observe(100, 60, 96, false)
	e.observe(100, 60, 96, false)
	if e.degraded < 2 {
		t.Fatal("error increase during recovery did not restore backoff")
	}
}

func TestErrorBaselineDoesNotRelearnUnderPressureOrSevereFailure(t *testing.T) {
	for _, scenario := range []struct {
		name     string
		bad      int64
		pressure bool
	}{
		{"resource pressure", 40, true}, {"severe failures", 90, false},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			e := errorBaseline{}
			for i := 0; i < 6; i++ {
				e.observe(100, 10, 256, false)
			}
			for i := 0; i < 20; i++ {
				e.observe(100, scenario.bad, 32, scenario.pressure)
			}
			if e.degraded < 2 || e.value > .11 {
				t.Fatal("unsafe baseline recovery")
			}
		})
	}
}

func TestDNSCacheBoundsAndExpiry(t *testing.T) {
	d := &dnsCache{entries: map[string]dnsEntry{}}
	now := time.Now()
	for i := 0; i < maxDNSCacheEntries*2; i++ {
		d.rememberLocked(time.Unix(int64(i), 0).String(), dnsEntry{expires: now.Add(time.Second)}, now)
	}
	if len(d.entries) != maxDNSCacheEntries {
		t.Fatalf("unbounded cache: %d", len(d.entries))
	}
	d.rememberLocked("fresh", dnsEntry{expires: now.Add(time.Minute)}, now.Add(2*time.Second))
	if len(d.entries) != 1 {
		t.Fatalf("expired entries retained: %d", len(d.entries))
	}
}

func TestHighThroughputUploadBatch1024(t *testing.T) {
	db, err := OpenSpool(filepath.Join(t.TempDir(), "batch1024.bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	now := time.Now().UTC()
	if err := db.Update(func(tx *bolt.Tx) error {
		b := tx.Bucket([]byte("pending"))
		for i := int64(1); i <= 1024; i++ {
			r := Result{TaskID: i, Generation: 1, AttemptID: uuid(), ObservedAt: now, FetchResult: FetchResult{Outcome: "http_response", Status: 200, CMS: unknownCMS()}}
			raw, e := json.Marshal(r)
			if e != nil {
				return e
			}
			if e = b.Put([]byte(r.AttemptID), raw); e != nil {
				return e
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	batches := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		batches++
		var body struct {
			Results []Result `json:"results"`
		}
		json.NewDecoder(r.Body).Decode(&body)
		ids := make([]string, 0, len(body.Results))
		for _, item := range body.Results {
			ids = append(ids, item.AttemptID)
		}
		json.NewEncoder(w).Encode(map[string]any{"persisted": ids})
	}))
	defer server.Close()
	a := &Agent{Origin: server.URL, Client: server.Client(), DB: db, UploadBatch: 1024}
	a.pendingCount.Store(1024)
	if had, err := a.uploadOnce(context.Background()); err != nil || !had {
		t.Fatalf("had=%v err=%v", had, err)
	}
	if batches != 1 || a.pending() != 0 {
		t.Fatalf("expected 1 batch of 1024 and 0 pending, got batches=%d pending=%d", batches, a.pending())
	}
}
