package main

import (
	"context"
	"crypto/tls"
	"errors"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"strings"
	"sync"
	"time"
)

type Timings struct {
	DNS          float64 `json:"dns_ms"`
	Connect      float64 `json:"connect_ms"`
	TLS          float64 `json:"tls_ms"`
	TTFB         float64 `json:"ttfb_ms"`
	Total        float64 `json:"total_ms"`
	BodyAnalysis float64 `json:"body_analysis_ms"`
}
type FetchResult struct {
	Analysis   ResponseAnalysis  `json:"-"`
	PluginScan *PluginScan       `json:"plugin_scan,omitempty"`
	CMS        CMS               `json:"cms"`
	Outcome    string            `json:"outcome"`
	Status     int               `json:"status_code"`
	URL        string            `json:"final_url"`
	IP         string            `json:"connected_ip"`
	Headers    map[string]string `json:"headers"`
	Redirects  []string          `json:"redirects"`
	Bytes      int64             `json:"bytes_read"`
	Truncated  bool              `json:"body_truncated"`
	Fallback   bool              `json:"http_fallback"`
	TLSFailure string            `json:"tls_failure,omitempty"`
	Timing     Timings           `json:"timings"`
}
type transportGeneration struct {
	client       *http.Client
	started      time.Time
	used, active int
	retired      bool
}

const transportDomainBudget = 4096

type Fetcher struct {
	transportMu sync.Mutex
	generation  *transportGeneration
	client      *http.Client
	Timeout     time.Duration
	MaxBytes    int64
	Analyzers   []AnalyzerFactory
	DNS         *dnsCache
}

// A crawler visits an unbounded number of origins. Retire transport bookkeeping
// in bounded generations while preserving one client throughout each domain's
// redirects/fallback and allowing all active requests to finish.
func (f *Fetcher) acquireClient() (*http.Client, func()) {
	f.transportMu.Lock()
	if _, ok := f.client.Transport.(*http.Transport); !ok {
		client := f.client
		f.transportMu.Unlock()
		return client, func() {}
	}
	if f.generation == nil {
		f.generation = &transportGeneration{client: f.client, started: time.Now()}
	}
	g := f.generation
	var retired *http.Client
	if g.used >= transportDomainBudget || time.Since(g.started) >= 30*time.Second {
		g.retired = true
		retired = g.client
		next := *g.client
		next.Transport = g.client.Transport.(*http.Transport).Clone()
		g = &transportGeneration{client: &next, started: time.Now()}
		f.generation = g
		f.client = g.client
	}
	g.used++
	g.active++
	f.transportMu.Unlock()
	if retired != nil {
		retired.CloseIdleConnections()
	}
	return g.client, func() {
		f.transportMu.Lock()
		g.active--
		closeIdle := g.retired && g.active == 0
		f.transportMu.Unlock()
		if closeIdle {
			g.client.CloseIdleConnections()
		}
	}
}

var denied = []string{"0.0.0.0/8", "100.64.0.0/10", "192.0.0.0/24", "192.0.2.0/24", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32"}

func publicIP(ip net.IP) bool {
	if !ip.IsGlobalUnicast() || ip.IsPrivate() || ip.IsLoopback() || ip.IsLinkLocalUnicast() {
		return false
	}
	for _, raw := range denied {
		_, block, _ := net.ParseCIDR(raw)
		if block.Contains(ip) {
			return false
		}
	}
	return true
}
func validURL(u *url.URL) bool {
	return (u.Scheme == "http" || u.Scheme == "https") && u.User == nil && u.Hostname() != "" && (u.Port() == "" || u.Port() == "80" || u.Port() == "443")
}

// selectDialCandidates bounds sequential dial stalls on hosts with many dead A/AAAA records,
// preferring one IPv4 and one IPv6 address (at most 2 dial attempts per host).
func selectDialCandidates(ips []net.IPAddr) []net.IPAddr {
	if len(ips) <= 2 {
		return ips
	}
	out := make([]net.IPAddr, 0, 2)
	var v4, v6 *net.IPAddr
	for i := range ips {
		if ips[i].IP.To4() != nil {
			if v4 == nil {
				v4 = &ips[i]
			}
		} else if v6 == nil {
			v6 = &ips[i]
		}
		if v4 != nil && v6 != nil {
			break
		}
	}
	if v4 != nil {
		out = append(out, *v4)
	}
	if v6 != nil {
		out = append(out, *v6)
	}
	for i := range ips {
		if len(out) >= 2 {
			break
		}
		if !ips[i].IP.Equal(out[0].IP) {
			out = append(out, ips[i])
		}
	}
	return out
}

func NewFetcher(concurrency int, timeout time.Duration) *Fetcher {
	resolver := newDNSCache(concurrency)
	dialer := &net.Dialer{Timeout: 2 * time.Second, KeepAlive: 15 * time.Second}
	transport := &http.Transport{
		MaxConnsPerHost:        2,
		MaxIdleConns:           min(max(concurrency, 256), 1024),
		MaxIdleConnsPerHost:    2,
		IdleConnTimeout:        5 * time.Second,
		TLSHandshakeTimeout:    2500 * time.Millisecond,
		ResponseHeaderTimeout:  timeout,
		ForceAttemptHTTP2:      true,
		MaxResponseHeaderBytes: 64 << 10,
		ReadBufferSize:         8 << 10,
		WriteBufferSize:        4 << 10,
		TLSClientConfig:        &tls.Config{MinVersion: tls.VersionTLS12},
	}
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(address)
		if err != nil {
			return nil, err
		}
		dnsCtx, cancel := context.WithTimeout(ctx, 1500*time.Millisecond)
		defer cancel()
		ips, err := resolver.lookup(dnsCtx, host)
		if err != nil {
			return nil, err
		}
		for _, ip := range ips {
			if !publicIP(ip.IP) {
				return nil, errors.New("non-public DNS answer")
			}
		}
		candidates := selectDialCandidates(ips)
		var last error
		for _, ip := range candidates {
			c, e := dialer.DialContext(ctx, network, net.JoinHostPort(ip.IP.String(), port))
			if e == nil {
				return c, nil
			}
			last = e
		}
		if last == nil {
			last = errors.New("empty DNS answer")
		}
		return nil, last
	}
	return &Fetcher{client: &http.Client{Transport: transport, CheckRedirect: func(r *http.Request, via []*http.Request) error { return http.ErrUseLastResponse }}, Timeout: timeout, MaxBytes: 64 << 10, DNS: resolver}
}
func classify(err error) string {
	var dns *net.DNSError
	if errors.As(err, &dns) {
		if dns.IsNotFound {
			return "nxdomain"
		}
		return "dns_temporary"
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return "timeout"
	}
	var e net.Error
	if errors.As(err, &e) && e.Timeout() {
		return "timeout"
	}
	if strings.Contains(err.Error(), "non-public") {
		return "blocked"
	}
	return "transport"
}
func (f *Fetcher) Fetch(parent context.Context, host string, selected ...[]AnalyzerFactory) FetchResult {
	factories := f.Analyzers
	if len(selected) > 0 {
		factories = selected[0]
	}
	client, releaseClient := f.acquireClient()
	defer releaseClient()

	start := time.Now()
	result := FetchResult{CMS: emptyAnalysisCMS(), Headers: map[string]string{}, Redirects: []string{}}
	ctx, cancel := context.WithTimeout(parent, f.Timeout)
	defer cancel()
	var dnsStart, connectStart, tlsStart time.Time
	var traceMu sync.Mutex
	var timing Timings
	var connectedIP string
	trace := &httptrace.ClientTrace{
		DNSStart: func(httptrace.DNSStartInfo) { traceMu.Lock(); defer traceMu.Unlock(); dnsStart = time.Now() },
		DNSDone: func(httptrace.DNSDoneInfo) {
			traceMu.Lock()
			defer traceMu.Unlock()
			if !dnsStart.IsZero() {
				timing.DNS += float64(time.Since(dnsStart).Microseconds()) / 1000
			}
		},
		ConnectStart: func(string, string) { traceMu.Lock(); defer traceMu.Unlock(); connectStart = time.Now() },
		ConnectDone: func(string, string, error) {
			traceMu.Lock()
			defer traceMu.Unlock()
			if !connectStart.IsZero() {
				timing.Connect += float64(time.Since(connectStart).Microseconds()) / 1000
			}
		},
		TLSHandshakeStart: func() { traceMu.Lock(); defer traceMu.Unlock(); tlsStart = time.Now() },
		TLSHandshakeDone: func(tls.ConnectionState, error) {
			traceMu.Lock()
			defer traceMu.Unlock()
			if !tlsStart.IsZero() {
				timing.TLS += float64(time.Since(tlsStart).Microseconds()) / 1000
			}
		},
		GotFirstResponseByte: func() {
			traceMu.Lock()
			defer traceMu.Unlock()
			timing.TTFB = float64(time.Since(start).Microseconds()) / 1000
		},
		GotConn: func(info httptrace.GotConnInfo) {
			traceMu.Lock()
			defer traceMu.Unlock()
			connectedIP, _, _ = net.SplitHostPort(info.Conn.RemoteAddr().String())
		},
	}
	ctx = httptrace.WithClientTrace(ctx, trace)
	current := "https://" + host + "/"
	for redirects := 0; redirects <= 3; {
		parsed, err := url.Parse(current)
		if err != nil || !validURL(parsed) {
			result.Outcome = "blocked"
			break
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, current, nil)
		if err != nil {
			result.Outcome = "invalid"
			break
		}
		req.Header.Set("User-Agent", "InternetMap/3.0 (public homepage index)")
		response, err := client.Do(req)
		if err != nil {
			result.Outcome = classify(err)
			dl, hasDeadline := ctx.Deadline()
			if !result.Fallback && redirects == 0 && result.Outcome == "transport" && (!hasDeadline || time.Until(dl) > 250*time.Millisecond) {
				result.TLSFailure = err.Error()
				result.Fallback = true
				current = "http://" + host + "/"
				continue
			}
			break
		}
		result.Status = response.StatusCode
		result.URL = current
		if response.StatusCode == 301 || response.StatusCode == 302 || response.StatusCode == 303 || response.StatusCode == 307 || response.StatusCode == 308 {
			location, e := response.Location()
			response.Body.Close()
			if e != nil || redirects == 3 {
				result.Outcome = "redirect_limit"
				break
			}
			if len(location.String()) > 4096 {
				result.Outcome = "blocked"
				result.Headers["Location"] = location.String()[:2048]
				break
			}
			result.Redirects = append(result.Redirects, location.String())
			current = location.String()
			redirects++
			continue
		}
		budget := 8192
		for _, name := range []string{"Server", "Content-Type", "Content-Length", "Location", "Link", "X-Powered-By", "Retry-After"} {
			value := response.Header.Get(name)
			if len(value) > 2048 {
				value = value[:2048]
			}
			if len(value) > budget {
				value = value[:budget]
			}
			if value != "" {
				result.Headers[name] = value
				budget -= len(value)
			}
		}
		analysisStart := time.Now()
		analysis, n, e := analyzeResponse(response.Body, AnalysisContext{ContentType: response.Header.Get("Content-Type"), Target: host, FinalURL: current}, f.MaxBytes, responseAnalyzers(factories))
		traceMu.Lock()
		timing.BodyAnalysis = float64(time.Since(analysisStart).Microseconds()) / 1000
		traceMu.Unlock()
		applyResponseAnalysis(&result, analysis)
		response.Body.Close()
		result.Bytes = n
		result.Truncated = n > f.MaxBytes
		if e != nil {
			result.Outcome = classify(e)
		} else if result.Status == 429 {
			result.Outcome = "rate_limited"
		} else {
			result.Outcome = "http_response"
		}
		break
	}
	traceMu.Lock()
	result.Timing = timing
	result.IP = connectedIP
	traceMu.Unlock()
	result.Timing.Total = float64(time.Since(start).Microseconds()) / 1000
	return result
}
