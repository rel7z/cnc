package main

import (
	"bufio"
	"context"
	"encoding/json"
	"os"
	"sort"
	"sync"
	"time"
)

// Benchmark fetches every supplied canonical hostname once; it never loops a corpus.
func Benchmark(ctx context.Context, path string, concurrency int, timeout time.Duration) error {
	file := os.Stdin
	if path != "-" {
		var err error
		file, err = os.Open(path)
		if err != nil {
			return err
		}
		defer file.Close()
	}
	fetcher := NewFetcher(concurrency, timeout)
	targets := make(chan string, concurrency*2)
	var mu sync.Mutex
	outcomes := map[string]int{}
	cmsCounts := map[string]int{}
	findings := []map[string]any{}
	timings := []float64{}
	completed, responses := 0, 0
	started := time.Now()
	var workers sync.WaitGroup
	for i := 0; i < concurrency; i++ {
		workers.Add(1)
		go func() {
			defer workers.Done()
			for host := range targets {
				if ctx.Err() != nil {
					return
				}
				r := fetcher.Fetch(ctx, host)
				mu.Lock()
				completed++
				if r.Status > 0 {
					responses++
				}
				outcomes[r.Outcome]++
				cmsCounts[r.CMS.Verdict]++
				if r.CMS.Verdict == "verified" || r.CMS.Verdict == "probable" {
					findings = append(findings, map[string]any{"host": host, "cms": r.CMS})
				}
				timings = append(timings, r.Timing.Total)
				mu.Unlock()
			}
		}()
	}
	scanner := bufio.NewScanner(file)
	for scanner.Scan() {
		host := scanner.Text()
		if host == "" {
			continue
		}
		select {
		case targets <- host:
		case <-ctx.Done():
			break
		}
	}
	close(targets)
	workers.Wait()
	if err := scanner.Err(); err != nil {
		return err
	}
	elapsed := time.Since(started).Seconds()
	sort.Float64s(timings)
	p95 := 0.0
	if len(timings) > 0 {
		p95 = timings[(len(timings)-1)*95/100]
	}
	return json.NewEncoder(os.Stdout).Encode(map[string]any{"scope": "supplied_corpus_once", "scanner_version": "go-wordpress-v1", "cms_counts": cmsCounts, "findings": findings, "elapsed_seconds": elapsed, "completed": completed, "http_responses": responses, "completed_per_second": float64(completed) / elapsed, "http_responses_per_second": float64(responses) / elapsed, "p95_total_ms": p95, "outcomes": outcomes})
}
