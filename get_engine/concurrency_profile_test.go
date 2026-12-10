package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"runtime"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// Opt-in synthetic transport profile, with no DNS or external traffic.
// These numbers compare scheduler/parser overhead, not Internet throughput.
func TestFixtureConcurrencyProfile(t *testing.T) {
	if os.Getenv("GET_CONCURRENCY_PROFILE") != "1" {
		t.Skip("opt-in isolated profile")
	}
	for _, limit := range []int{64, 256, 1024, 8192} {
		t.Run(fmt.Sprint(limit), func(t *testing.T) {
			var complete atomic.Int64
			f := fixture(func(r *http.Request) (*http.Response, error) {
				select {
				case <-time.After(2 * time.Millisecond):
				case <-r.Context().Done():
					return nil, r.Context().Err()
				}
				return response(200, http.Header{"Content-Type": {"text/html"}}, "<meta name='generator' content='WordPress'>"), nil
			})
			f.MaxBytes = 65536
			const count = 16384
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			started := time.Now()
			jobs := make(chan int)
			var wg sync.WaitGroup
			for n := 0; n < limit; n++ {
				wg.Add(1)
				go func() {
					defer wg.Done()
					for range jobs {
						r := f.Fetch(context.Background(), "fixture.example.org")
						if r.CMS.Verdict == "verified" {
							complete.Add(1)
						}
					}
				}()
			}
			for n := 0; n < count; n++ {
				jobs <- n
			}
			close(jobs)
			wg.Wait()
			elapsed := time.Since(started)
			runtime.ReadMemStats(&after)
			if complete.Load() != count {
				t.Fatalf("verified=%d expected=%d", complete.Load(), count)
			}
			t.Logf("synthetic concurrency=%d verified=%d seconds=%.3f verified/s=%.1f allocated_MiB=%.2f heap_MiB=%.2f", limit, count, elapsed.Seconds(), float64(count)/elapsed.Seconds(), float64(after.TotalAlloc-before.TotalAlloc)/(1<<20), float64(after.HeapAlloc)/(1<<20))
		})
	}
}
