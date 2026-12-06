package main

import (
	"context"
	"errors"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const maxDNSCacheEntries = 8192

type dnsEntry struct {
	ips     []net.IPAddr
	err     error
	expires time.Time
}
type dnsCache struct {
	mu        sync.RWMutex
	lastSweep time.Time
	entries   map[string]dnsEntry
	flights   map[string]chan struct{}
	slots     chan struct{}
	timeout   time.Duration
	resolver  *net.Resolver
	Servers   []string
	Calls     atomic.Int64
	CacheHits atomic.Int64
	Queries   atomic.Int64
}

func dnsServers() []string {
	raw := os.Getenv("GET_DNS_SERVERS")
	servers := []string{}
	seen := map[string]bool{}
	add := func(value string) {
		if value == "127.0.0.53" || value == "127.0.0.54" {
			return
		}
		if net.ParseIP(value) == nil {
			return
		}
		address := net.JoinHostPort(value, "53")
		if !seen[address] {
			servers = append(servers, address)
			seen[address] = true
		}
	}
	if raw != "" {
		for _, value := range strings.Split(raw, ",") {
			add(strings.TrimSpace(value))
		}
	}
	if len(servers) == 0 {
		for _, path := range []string{"/run/systemd/resolve/resolv.conf", "/etc/resolv.conf"} {
			data, _ := os.ReadFile(path)
			for _, line := range strings.Split(string(data), "\n") {
				fields := strings.Fields(line)
				if len(fields) >= 2 && fields[0] == "nameserver" {
					add(fields[1])
				}
			}
		}
	}
	if len(servers) == 0 {
		servers = []string{"1.1.1.1:53", "8.8.8.8:53", "9.9.9.9:53", "1.0.0.1:53"}
	}
	return servers
}
func dnsQueryTimeout() time.Duration {
	if raw := os.Getenv("GET_DNS_TIMEOUT_MS"); raw != "" {
		if ms, err := strconv.Atoi(strings.TrimSpace(raw)); err == nil && ms >= 250 && ms <= 5000 {
			return time.Duration(ms) * time.Millisecond
		}
	}
	return 1500 * time.Millisecond
}
func newDNSCache(concurrency ...int) *dnsCache {
	gate := 1536
	if len(concurrency) > 0 && concurrency[0] > 0 {
		gate = max(1024, min(4096, concurrency[0]))
	}
	if raw := os.Getenv("GET_DNS_CONCURRENCY"); raw != "" {
		if n, err := strconv.Atoi(strings.TrimSpace(raw)); err == nil && n >= 64 && n <= 8192 {
			gate = n
		}
	}
	servers := dnsServers()
	queryTimeout := dnsQueryTimeout()
	var next atomic.Uint64
	resolver := &net.Resolver{PreferGo: true, Dial: func(ctx context.Context, network, _ string) (net.Conn, error) {
		d := net.Dialer{Timeout: queryTimeout}
		index := (next.Add(1) - 1) % uint64(len(servers))
		return d.DialContext(ctx, network, servers[index])
	}}
	return &dnsCache{entries: map[string]dnsEntry{}, flights: map[string]chan struct{}{}, slots: make(chan struct{}, gate), timeout: queryTimeout, resolver: resolver, Servers: servers}
}
func (d *dnsCache) lookup(ctx context.Context, host string) ([]net.IPAddr, error) {
	d.Calls.Add(1)
	queryTimeout := d.timeout
	if queryTimeout <= 0 {
		queryTimeout = 1500 * time.Millisecond
	}
	for {
		now := time.Now()
		d.mu.RLock()
		if entry, ok := d.entries[host]; ok && now.Before(entry.expires) {
			d.CacheHits.Add(1)
			d.mu.RUnlock()
			return entry.ips, entry.err
		}
		d.mu.RUnlock()

		d.mu.Lock()
		if entry, ok := d.entries[host]; ok && time.Now().Before(entry.expires) {
			d.CacheHits.Add(1)
			d.mu.Unlock()
			return entry.ips, entry.err
		}
		if flight, ok := d.flights[host]; ok {
			d.mu.Unlock()
			select {
			case <-flight:
				continue
			case <-ctx.Done():
				return nil, ctx.Err()
			}
		}
		flight := make(chan struct{})
		d.flights[host] = flight
		d.mu.Unlock()
		var ips []net.IPAddr
		var err error
		select {
		case d.slots <- struct{}{}:
			lookupCtx, cancel := context.WithTimeout(ctx, queryTimeout)
			d.Queries.Add(1)
			ips, err = d.resolver.LookupIPAddr(lookupCtx, host)
			cancel()
			<-d.slots
		case <-ctx.Done():
			err = ctx.Err()
		}
		if err == nil {
			for _, ip := range ips {
				if !publicIP(ip.IP) {
					err = errors.New("non-public DNS answer")
					break
				}
			}
		}
		ttl := time.Duration(0)
		if err == nil {
			ttl = 30 * time.Second
		} else {
			var dns *net.DNSError
			if errors.As(err, &dns) && dns.IsNotFound {
				ttl = 60 * time.Second
			}
		}
		d.mu.Lock()
		delete(d.flights, host)
		if ttl > 0 {
			d.rememberLocked(host, dnsEntry{ips: ips, err: err, expires: time.Now().Add(ttl)}, time.Now())
		}
		close(flight)
		d.mu.Unlock()
		return ips, err
	}
}

// Caller holds mu. Bound retained DNS objects and periodically release expired
// entries without scanning the entire map on every lookup.
func (d *dnsCache) rememberLocked(host string, entry dnsEntry, now time.Time) {
	if len(d.entries) >= maxDNSCacheEntries && now.Sub(d.lastSweep) >= time.Second {
		for key, old := range d.entries {
			if !now.Before(old.expires) {
				delete(d.entries, key)
			}
		}
		d.lastSweep = now
	}
	if _, exists := d.entries[host]; !exists && len(d.entries) >= maxDNSCacheEntries {
		for key := range d.entries {
			delete(d.entries, key)
			break
		}
	}
	d.entries[host] = entry
}
