package main

import (
	"context"
	"encoding/json"
	"flag"
	"log"
	"net"
	"net/http"
	"net/http/pprof"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

func main() {
	origin := flag.String("controller", "http://127.0.0.1:3510", "Private GET controller origin")
	spool := flag.String("spool", "data/get-agent.bolt", "Durable result spool")
	concurrency := flag.Int("concurrency", 256, "Initial concurrent GETs")
	maximum := flag.Int("max-concurrency", 2048, "Adaptive concurrency ceiling")
	dispatch := flag.String("dispatch", "blocks", "Work protocol: blocks or tasks")
	prefetch := flag.Int("prefetch", 4096, "Buffered target capacity")
	adaptive := flag.Bool("adaptive", true, "Adapt stage concurrency from observed health")
	timeout := flag.Duration("timeout", 5*time.Second, "Total per-domain request budget")
	check := flag.String("check", "", "Fetch one canonical hostname and print metadata")
	benchmark := flag.String("benchmark", "", "Benchmark a canonical hostname file once, without storing response bodies")
	flag.Parse()
	if *dispatch != "blocks" && *dispatch != "tasks" {
		log.Fatal("invalid dispatch protocol")
	}
	if *concurrency < 1 || *maximum < *concurrency || *maximum > 8192 || *prefetch < 1 || *prefetch > 8192 {
		log.Fatal("invalid resource limits")
	}
	if *check != "" {
		result := NewFetcher(*concurrency, *timeout).Fetch(context.Background(), *check)
		if err := json.NewEncoder(os.Stdout).Encode(result); err != nil {
			log.Fatal(err)
		}
		return
	}
	if *benchmark != "" {
		if err := Benchmark(context.Background(), *benchmark, *concurrency, *timeout); err != nil {
			log.Fatal(err)
		}
		return
	}
	var descriptors syscall.Rlimit
	if syscall.Getrlimit(syscall.RLIMIT_NOFILE, &descriptors) == nil {
		budget := int(descriptors.Cur*7/10)/3 - 64
		if budget < 1 {
			log.Fatal("insufficient file descriptors")
		}
		if *maximum > budget {
			*maximum = budget
		}
		if *concurrency > *maximum {
			*concurrency = *maximum
		}
	}
	u, err := url.Parse(*origin)
	if err != nil || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Path != "" && u.Path != "/" {
		log.Fatal("invalid controller origin")
	}
	ip := net.ParseIP(u.Hostname())
	local := u.Hostname() == "localhost" || ip != nil && (ip.IsPrivate() || ip.IsLoopback())
	if u.Scheme != "https" && !(u.Scheme == "http" && local) {
		log.Fatal("use HTTPS or a private controller address")
	}
	if address := os.Getenv("GET_PROFILE_ADDR"); address != "" {
		host, _, e := net.SplitHostPort(address)
		if e != nil || net.ParseIP(host) == nil || !net.ParseIP(host).IsLoopback() {
			log.Fatal("profiling requires a loopback IP")
		}
		listener, e := net.Listen("tcp", address)
		if e != nil {
			log.Fatal(e)
		}
		mux := http.NewServeMux()
		mux.HandleFunc("/debug/pprof/", pprof.Index)
		mux.HandleFunc("/debug/pprof/profile", pprof.Profile)
		mux.Handle("/debug/pprof/heap", pprof.Handler("heap"))
		mux.Handle("/debug/pprof/goroutine", pprof.Handler("goroutine"))
		server := &http.Server{Handler: mux, ReadHeaderTimeout: 2 * time.Second, WriteTimeout: 65 * time.Second}
		go func() {
			if e := server.Serve(listener); e != nil && e != http.ErrServerClosed {
				log.Printf("diagnostics: %v", e)
			}
		}()
	}
	token := os.Getenv("GET_WORKER_TOKEN")
	if len(token) < 32 {
		log.Fatal("set GET_WORKER_TOKEN")
	}
	if err = os.MkdirAll(filepath.Dir(*spool), 0700); err != nil {
		log.Fatal(err)
	}
	db, err := OpenSpool(*spool)
	if err != nil {
		log.Fatal(err)
	}
	defer db.Close()
	a := &Agent{Origin: strings.TrimRight(*origin, "/"), Token: token, DB: db, Fetcher: NewFetcher(*maximum, *timeout), Prefetch: *prefetch, Maximum: *maximum, Adaptive: *adaptive,
		Client: &http.Client{Timeout: 30 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}
	a.Limit.Store(int64(*concurrency))
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()
	run := a.RunBlocks
	if *dispatch == "tasks" {
		run = a.Run
	}
	if err = run(ctx); err != nil {
		log.Fatal(err)
	}
}
