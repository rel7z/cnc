package main

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (fn roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return fn(r) }
func fixture(fn roundTripFunc) *Fetcher {
	return &Fetcher{client: &http.Client{Transport: fn, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}, Timeout: time.Second, MaxBytes: 32}
}
func response(code int, headers http.Header, body string) *http.Response {
	return &http.Response{StatusCode: code, Header: headers, Body: io.NopCloser(strings.NewReader(body))}
}
func TestMetadataOnlyBoundedBody(t *testing.T) {
	f := fixture(func(*http.Request) (*http.Response, error) {
		return response(200, http.Header{"Server": {"fixture"}, "Set-Cookie": {"secret"}}, strings.Repeat("x", 100)), nil
	})
	r := f.Fetch(context.Background(), "example.org")
	if r.Outcome != "http_response" || !r.Truncated || r.Bytes != 33 || r.Headers["Server"] != "fixture" || r.Headers["Set-Cookie"] != "" {
		t.Fatalf("%+v", r)
	}
}
func TestNoFallbackForNXDomain(t *testing.T) {
	calls := 0
	f := fixture(func(*http.Request) (*http.Response, error) {
		calls++
		return nil, &net.DNSError{Err: "missing", IsNotFound: true}
	})
	r := f.Fetch(context.Background(), "example.org")
	if calls != 1 || r.Outcome != "nxdomain" {
		t.Fatalf("%+v calls %d", r, calls)
	}
}
func TestTransportFallbackAndRedirect(t *testing.T) {
	calls := 0
	f := fixture(func(req *http.Request) (*http.Response, error) {
		calls++
		if req.URL.Scheme == "https" {
			return nil, io.ErrUnexpectedEOF
		}
		return response(200, http.Header{}, "ok"), nil
	})
	r := f.Fetch(context.Background(), "example.org")
	if calls != 2 || !r.Fallback || r.URL != "http://example.org/" {
		t.Fatalf("%+v", r)
	}
}
func TestRedirectLimit(t *testing.T) {
	f := fixture(func(req *http.Request) (*http.Response, error) {
		return response(302, http.Header{"Location": {"https://example.org/next"}}, ""), nil
	})
	r := f.Fetch(context.Background(), "example.org")
	if r.Outcome != "redirect_limit" || len(r.Redirects) != 3 {
		t.Fatalf("%+v", r)
	}
}
func TestAddressPolicy(t *testing.T) {
	for _, ip := range []string{"127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.1.1", "::1", "2001:db8::1"} {
		if publicIP(net.ParseIP(ip)) {
			t.Fatal(ip)
		}
	}
	if !publicIP(net.ParseIP("1.1.1.1")) {
		t.Fatal("public address rejected")
	}
}

func TestOversizedRedirectCannotPoisonResultBatch(t *testing.T) {
	f := fixture(func(*http.Request) (*http.Response, error) {
		return response(302, http.Header{"Location": {"https://example.org/" + strings.Repeat("a", 5000)}}, ""), nil
	})
	r := f.Fetch(context.Background(), "example.org")
	if r.Outcome != "blocked" || len(r.Redirects) != 0 || len(r.Headers["Location"]) > 2048 {
		t.Fatalf("%+v", r)
	}
}

func TestTransportRotationPreservesInFlightDomain(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(200) }))
	defer server.Close()
	f := &Fetcher{client: &http.Client{Transport: &http.Transport{MaxIdleConns: 2}}}
	old, releaseOld := f.acquireClient()
	f.transportMu.Lock()
	retired := f.generation
	retired.used = transportDomainBudget
	f.transportMu.Unlock()
	next, releaseNext := f.acquireClient()
	defer releaseNext()
	if old == next {
		t.Fatal("origin budget did not retire transport")
	}
	// The domain that acquired the previous client still completes after rotation.
	response, err := old.Get(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	releaseOld()
	f.transportMu.Lock()
	remaining := retired.active
	f.transportMu.Unlock()
	if remaining != 0 {
		t.Fatalf("retired generation retained active domain: %d", remaining)
	}
	response, err = next.Get(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	next.CloseIdleConnections()
}

func TestUniqueOriginFailureMemoryBound(t *testing.T) {
	if testing.Short() {
		t.Skip("100k-origin retained-memory regression")
	}
	for _, rotate := range []bool{false, true} {
		name := "single-transport"
		if rotate {
			name = "bounded-transports"
		}
		t.Run(name, func(t *testing.T) {
			dialError := errors.New("fixture dial failure; no network")
			f := &Fetcher{client: &http.Client{Transport: &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) { return nil, dialError }}}}
			runtime.GC()
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			for i := 0; i < 100000; i++ {
				client, release := f.client, func() {}
				if rotate {
					client, release = f.acquireClient()
				}
				response, err := client.Get("http://host" + strconv.Itoa(i) + ".invalid/")
				release()
				if err == nil {
					response.Body.Close()
					t.Fatal("failure fixture unexpectedly succeeded")
				}
			}
			runtime.GC()
			runtime.ReadMemStats(&after)
			runtime.KeepAlive(f)
			retained := int64(after.HeapAlloc) - int64(before.HeapAlloc)
			t.Logf("100k unique failed origins retain %.2f MiB", float64(retained)/(1<<20))
			if rotate && retained > 32<<20 {
				t.Fatalf("transport history retained %d bytes", retained)
			}
			f.client.CloseIdleConnections()
		})
	}
}
