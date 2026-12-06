package main

import (
	"context"
	"encoding/json"
	"fmt"
	bolt "go.etcd.io/bbolt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// Opt-in test executable only. HTTP/TLS is real; every synthetic hostname is
// pinned to the fixture's explicit loopback listener. Production fetch policy
// and the shipped worker binary are not modified by this harness.
func TestRealServerWorker(t *testing.T) {
	if os.Getenv("GET_REAL_SERVER_TEST") != "1" {
		t.Skip("requires explicitly configured real-server validation")
	}
	origin := os.Getenv("GET_LIVE_CONTROLLER")
	token := os.Getenv("GET_WORKER_TOKEN")
	mode := os.Getenv("GET_LIVE_MODE")
	count, _ := strconv.Atoi(os.Getenv("GET_LIVE_COUNT"))
	concurrency, _ := strconv.Atoi(os.Getenv("GET_LIVE_CONCURRENCY"))
	if origin == "" || len(token) < 32 || count < 1 || concurrency < 1 || concurrency > 2048 || (mode != "blocks" && mode != "tasks") {
		t.Fatal("invalid real-server test configuration")
	}
	var served atomic.Int64
	var first atomic.Int64
	fixtureServer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		first.CompareAndSwap(0, time.Now().UnixNano())
		served.Add(1)
		w.Header().Set("Content-Type", "text/html")
		w.Header().Set("Server", "InternetMap-owned-loopback-fixture")
		fmt.Fprint(w, "<!doctype html><html><head><meta name=\"generator\" content=\"WordPress 6.8\"></head><body>owned validation fixture</body></html>")
	}))
	defer fixtureServer.Close()
	transport := fixtureServer.Client().Transport.(*http.Transport).Clone()
	transport.TLSClientConfig = transport.TLSClientConfig.Clone()
	transport.TLSClientConfig.ServerName = "example.com"
	transport.MaxIdleConns = 256
	transport.MaxIdleConnsPerHost = 2
	transport.IdleConnTimeout = time.Second
	dialer := net.Dialer{Timeout: time.Second}
	endpoint := fixtureServer.Listener.Addr().String()
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(address)
		if err != nil {
			return nil, err
		}
		if !strings.HasSuffix(host, ".bench.invalid") || port != "443" {
			return nil, fmt.Errorf("fixture destination refused")
		}
		return dialer.DialContext(ctx, "tcp", endpoint)
	}
	defer transport.CloseIdleConnections()
	directory := os.Getenv("GET_LIVE_DIRECTORY")
	if directory == "" {
		t.Fatal("set GET_LIVE_DIRECTORY")
	}
	if err := os.MkdirAll(directory, 0700); err != nil {
		t.Fatal(err)
	}
	db, err := OpenSpool(filepath.Join(directory, mode+".bolt"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	a := &Agent{Origin: origin, Token: token, DB: db, Maximum: concurrency, Prefetch: 4096, UploadBatch: 1024, UploadWorkers: 2, Client: &http.Client{Timeout: 30 * time.Second}, Fetcher: &Fetcher{client: &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}, Timeout: 5 * time.Second, MaxBytes: 64 << 10}}
	a.Limit.Store(int64(concurrency))
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Minute)
	defer cancel()
	done := make(chan error, 1)
	go func() {
		if mode == "blocks" {
			done <- a.RunBlocks(ctx)
		} else {
			done <- a.Run(ctx)
		}
	}()
	ticker := time.NewTicker(200 * time.Millisecond)
	defer ticker.Stop()
	nextProgress := time.Now()
	for {
		select {
		case err := <-done:
			t.Fatalf("engine exited before completion: %v", err)
		case <-ctx.Done():
			cancel()
			<-done
			t.Fatalf("real-server test timed out: fetched=%d served=%d", a.Completed.Load(), served.Load())
		case <-ticker.C:
			if time.Now().After(nextProgress) {
				pending := 0
				db.View(func(tx *bolt.Tx) error {
					for _, name := range []string{"pending", "block_pending"} {
						if bucket := tx.Bucket([]byte(name)); bucket != nil {
							pending += bucket.Stats().KeyN
						}
					}
					return nil
				})
				t.Logf("progress fetched=%d served=%d pending=%d", a.Completed.Load(), served.Load(), pending)
				nextProgress = time.Now().Add(5 * time.Second)
			}
			if a.Completed.Load() < int64(count) {
				continue
			}
			empty := true
			db.View(func(tx *bolt.Tx) error {
				names := []string{"pending"}
				if mode == "blocks" {
					names = []string{"blocks", "block_queue", "block_pending"}
				}
				for _, name := range names {
					bucket := tx.Bucket([]byte(name))
					if bucket != nil && bucket.Stats().KeyN > 0 {
						empty = false
					}
				}
				return nil
			})
			if !empty {
				continue
			}
			cancel()
			if err := <-done; err != nil {
				t.Fatal(err)
			}
			report := map[string]any{"mode": mode, "fetched": a.Completed.Load(), "http_responses": a.Responses.Load(), "fixture_requests": served.Load(), "seconds_from_first_http": time.Since(time.Unix(0, first.Load())).Seconds(), "target": "explicit worker loopback TLS endpoint", "controller_transport": "real REST API between servers", "dns_included": false}
			rpc := map[string]any{}
			a.rpc.Range(func(k, v any) bool {
				stats := v.(*rpcStats)
				rpc[k.(string)] = map[string]any{"calls": stats.Calls.Load(), "total_ms": float64(stats.Nanoseconds.Load()) / 1e6}
				return true
			})
			report["rpc"] = rpc
			raw, _ := json.MarshalIndent(report, "", "  ")
			if err := os.WriteFile(filepath.Join(directory, mode+"-report.json"), raw, 0600); err != nil {
				t.Fatal(err)
			}
			t.Log(string(raw))
			return
		}
	}
}

func TestInspectBlockSnapshot(t *testing.T) {
	path := os.Getenv("GET_BLOCK_SNAPSHOT")
	if path == "" {
		t.Skip("snapshot inspection only")
	}
	db, err := bolt.Open(path, 0600, &bolt.Options{ReadOnly: true, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	seen := map[int64]int{}
	rows := []map[string]any{}
	db.View(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte("block_pending")).ForEach(func(k, v []byte) error {
			var r BlockResult
			if err := json.Unmarshal(v, &r); err != nil {
				return err
			}
			seen[r.TaskID]++
			if r.TaskID == 10019 || r.TaskID == 26115 {
				rows = append(rows, map[string]any{"member": r.TaskID, "attempt_id": r.AttemptID, "generation": r.Generation, "block_id": r.BlockID})
			}
			return nil
		})
	})
	duplicates := 0
	for _, n := range seen {
		if n > 1 {
			duplicates += n - 1
		}
	}
	t.Logf("pending_unique=%d duplicate_members=%d selected=%v", len(seen), duplicates, rows)
}
