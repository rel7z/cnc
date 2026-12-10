package main

import (
	"context"
	"encoding/json"
	bolt "go.etcd.io/bbolt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestBlockEngineDurableRetryAndIndependentUpload(t *testing.T) {
	var mu sync.Mutex
	claimed := false
	uploads := 0
	seen := map[int64]bool{}
	finished := make(chan struct{}, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Known  []string `json:"known"`
			Leases []struct {
				ID string `json:"id"`
			} `json:"leases"`
			Results []BlockResult `json:"results"`
		}
		json.NewDecoder(r.Body).Decode(&body)
		mu.Lock()
		defer mu.Unlock()
		switch r.URL.Path {
		case "/api/v2/agent/blocks-heartbeat":
			renewed := []map[string]string{}
			for _, l := range body.Leases {
				renewed = append(renewed, map[string]string{"id": l.ID, "state": "running"})
			}
			json.NewEncoder(w).Encode(map[string]any{"renewed": renewed})
		case "/api/v2/agent/blocks-claim":
			if claimed {
				json.NewEncoder(w).Encode(map[string]any{"block": nil})
				return
			}
			claimed = true
			targets := []BlockTarget{}
			for i := int64(1); i <= 6000; i++ {
				targets = append(targets, BlockTarget{ID: i, Host: "example.org", Attempt: 1})
			}
			json.NewEncoder(w).Encode(map[string]any{"block": DatasetBlock{ID: "fixture-block", Generation: 1, Targets: targets}})
		case "/api/v2/agent/blocks-submit":
			uploads++
			if uploads == 1 {
				http.Error(w, "temporary", 503)
				return
			}
			ids := []string{}
			retry := []BlockTarget{}
			for _, item := range body.Results {
				ids = append(ids, item.AttemptID)
				if item.TaskID == 1 && item.Attempt == 1 {
					retry = append(retry, BlockTarget{ID: 1, Host: "example.org", Attempt: 2})
				} else {
					seen[item.TaskID] = true
				}
			}
			json.NewEncoder(w).Encode(map[string]any{"persisted": ids, "retry": retry})
		case "/api/v2/agent/blocks-complete":
			done := len(seen) == 6000
			json.NewEncoder(w).Encode(map[string]bool{"complete": done})
			if done {
				select {
				case finished <- struct{}{}:
				default:
				}
			}
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	db, err := OpenSpool(filepath.Join(t.TempDir(), "blocks.bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	a := &Agent{Origin: server.URL, Token: "fixture", DB: db, Maximum: 64, Client: server.Client(), Fetcher: fixture(func(*http.Request) (*http.Response, error) { return response(200, http.Header{}, "ok"), nil })}
	a.Limit.Store(64)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- a.RunBlocks(ctx) }()
	select {
	case <-finished:
	case <-time.After(30 * time.Second):
		t.Fatal("block did not finish")
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if a.Completed.Load() != 6001 {
		t.Fatalf("expected one retry, got %d fetches", a.Completed.Load())
	}
	db.View(func(tx *bolt.Tx) error {
		if tx.Bucket([]byte("block_pending")).Stats().KeyN != 0 {
			t.Error("acknowledged results remained")
		}
		return nil
	})
}

func TestBlockRestartRequiresOwnershipAndStaleDrop(t *testing.T) {
	db, err := OpenSpool(filepath.Join(t.TempDir(), "restart.bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	db.Update(func(tx *bolt.Tx) error {
		for _, name := range []string{"blocks", "block_queue", "block_pending"} {
			tx.CreateBucketIfNotExists([]byte(name))
		}
		return nil
	})
	var calls atomic.Int64
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		json.NewEncoder(w).Encode(map[string]any{"renewed": []any{}})
	}))
	defer server.Close()
	a := &Agent{Origin: server.URL, Token: "fixture", DB: db, Maximum: 1, Client: server.Client()}
	a.Limit.Store(1)
	first := &blockEngine{a: a, permissions: map[string]blockPermission{}, started: time.Now()}
	target := BlockTarget{ID: 1, Host: "example.org", Attempt: 1, BlockID: "old", Generation: 1}
	if err := first.save(DatasetBlock{ID: "old", Generation: 1, Targets: []BlockTarget{target}}, time.Now()); err != nil {
		t.Fatal(err)
	}
	restarted := &blockEngine{a: a, permissions: map[string]blockPermission{}, started: time.Now()}
	if restarted.allowed(target) {
		t.Fatal("restart trusted stale local lease")
	}
	if err := restarted.renew(context.Background()); err != nil {
		t.Fatal(err)
	}
	blocks, queued, pending, err := restarted.snapshot()
	if err != nil || len(blocks) != 0 || queued != 0 || pending != 0 {
		t.Fatalf("stale block retained: %v %d %d", blocks, queued, pending)
	}
}

func TestBlockLeasePauseAndExpiry(t *testing.T) {
	engine := &blockEngine{permissions: map[string]blockPermission{"x": {generation: 1, until: time.Now().Add(time.Minute), paused: true}}}
	target := BlockTarget{BlockID: "x", Generation: 1}
	if engine.allowed(target) {
		t.Fatal("paused lease executed")
	}
	engine.permissions["x"] = blockPermission{generation: 1, until: time.Now().Add(-time.Second)}
	if engine.allowed(target) {
		t.Fatal("expired lease executed")
	}
	engine.permissions["x"] = blockPermission{generation: 2, until: time.Now().Add(time.Minute)}
	if engine.allowed(target) {
		t.Fatal("old generation executed")
	}
}

func TestStaleHeartbeatCannotDropNewGeneration(t *testing.T) {
	db, err := OpenSpool(filepath.Join(t.TempDir(), "generation.bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	db.Update(func(tx *bolt.Tx) error {
		for _, name := range []string{"blocks", "block_queue", "block_pending"} {
			tx.CreateBucketIfNotExists([]byte(name))
		}
		return nil
	})
	b := &blockEngine{a: &Agent{DB: db}, permissions: map[string]blockPermission{}, started: time.Now()}
	for generation := int64(1); generation <= 2; generation++ {
		if err := b.save(DatasetBlock{ID: "same", Generation: generation, Targets: []BlockTarget{{ID: 1, Attempt: 1, Host: "example.org"}}}, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	if err := b.drop("same", 1); err != nil {
		t.Fatal(err)
	}
	blocks, queued, _, err := b.snapshot()
	if err != nil || len(blocks) != 1 || blocks[0].Generation != 2 || queued != 1 {
		t.Fatalf("new generation lost: %+v %d %v", blocks, queued, err)
	}
}

func TestWordPressProfileOmitsPluginBranchAndSelectionIsExplicit(t *testing.T) {
	ctx := AnalysisContext{ContentType: "text/html", Target: "example.org", FinalURL: "https://example.org/"}
	htmlBody := `<meta name="generator" content="WordPress"><script src="/wp-content/plugins/akismet/a.js"></script><script src="/wp-content/plugins/other/a.js"></script>`
	finding, _, err := analyzeResponse(strings.NewReader(htmlBody), ctx, 65536, []AnalyzerFactory{newWordPressOnlyAnalyzer})
	if err != nil || finding.Findings[0].CMS.Verdict != "verified" || finding.Findings[0].PluginScan != nil {
		t.Fatalf("WordPress-only profile: %+v %v", finding, err)
	}
	selected, _, err := analyzeResponse(strings.NewReader(htmlBody), ctx, 65536, []AnalyzerFactory{selectedWordPressPlugins([]string{"akismet"})})
	if err != nil || len(selected.Findings[0].PluginScan.Plugins) != 1 || selected.Findings[0].PluginScan.Plugins[0].Slug != "akismet" {
		t.Fatalf("selection not applied: %+v %v", selected, err)
	}
}

func TestIdleBlockWorkerRefillsWithinTwoSeconds(t *testing.T) {
	var ready atomic.Bool
	var supplied atomic.Bool
	initialClaim := make(chan struct{}, 1)
	fetched := make(chan struct{}, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/v2/agent/blocks-claim":
			select {
			case initialClaim <- struct{}{}:
			default:
			}
			if ready.Load() && supplied.CompareAndSwap(false, true) {
				json.NewEncoder(w).Encode(map[string]any{"block": DatasetBlock{ID: "late-block", Generation: 1, Targets: []BlockTarget{{ID: 1, Host: "fixture.example.org", Attempt: 1}}}})
			} else {
				json.NewEncoder(w).Encode(map[string]any{"block": nil})
			}
		case "/api/v2/agent/blocks-heartbeat":
			json.NewEncoder(w).Encode(map[string]any{"renewed": []any{}})
		case "/api/v2/agent/blocks-submit":
			var body struct {
				Results []BlockResult `json:"results"`
			}
			json.NewDecoder(r.Body).Decode(&body)
			ids := []string{}
			for _, value := range body.Results {
				ids = append(ids, value.AttemptID)
			}
			json.NewEncoder(w).Encode(map[string]any{"persisted": ids})
		case "/api/v2/agent/blocks-complete":
			json.NewEncoder(w).Encode(map[string]bool{"complete": true})
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	db, err := OpenSpool(filepath.Join(t.TempDir(), "refill.bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	a := &Agent{Origin: server.URL, Token: "fixture", DB: db, Maximum: 2, Client: server.Client(), Fetcher: fixture(func(*http.Request) (*http.Response, error) {
		select {
		case fetched <- struct{}{}:
		default:
		}
		return response(200, http.Header{}, "ok"), nil
	})}
	a.Limit.Store(2)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- a.RunBlocks(ctx) }()
	select {
	case <-initialClaim:
	case <-time.After(2 * time.Second):
		t.Fatal("worker did not poll empty queue")
	}
	started := time.Now()
	ready.Store(true)
	select {
	case <-fetched:
		t.Logf("idle block refill %.3fs", time.Since(started).Seconds())
	case <-time.After(2 * time.Second):
		t.Fatal("ready work did not refill within two seconds")
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}
