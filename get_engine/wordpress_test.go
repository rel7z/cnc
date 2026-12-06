package main

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
)

type byteReader struct{ io.Reader }

func (r byteReader) Read(p []byte) (int, error) { return r.Reader.Read(p[:1]) }
func TestWordPressEvidence(t *testing.T) {
	cases := []struct{ name, body, final, want string }{
		{"split tag", "<meta content='WordPress 6.8' name='generator'>", "https://example.org/", "verified"},
		{"two assets", "<script src='/wp-includes/js/a.js'></script><link href='/wp-content/a.css'>", "https://example.org/", "verified"},
		{"one asset", "<script src='/wp-content/a.js'></script>", "https://example.org/", "probable"},
		{"external assets", "<script src='https://other.org/wp-includes/a.js'></script><link href='https://other.org/wp-content/a.css'>", "https://example.org/", "no_evidence"},
		{"external base", "<base href='https://other.org/'><script src='/wp-includes/a.js'></script><link href='/wp-content/a.css'>", "https://example.org/", "no_evidence"},
		{"external redirect", "<meta name='generator' content='WordPress'>", "https://other.org/", "probable"},
		{"www redirect", "<meta name='generator' content='WordPress'>", "https://www.example.org/", "verified"},
		{"text not markup", "<!-- <meta name='generator' content='WordPress'> --><script>var s='wp-content';</script>", "https://example.org/", "no_evidence"},
		{"ordinary page", "<title>Home</title>", "https://example.org/", "no_evidence"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			r, n, e := analyzeWordPress(byteReader{strings.NewReader(c.body)}, "text/html", "example.org", c.final, 65536)
			if e != nil || r.Verdict != c.want || n > 65537 {
				t.Fatalf("%+v %d %v", r, n, e)
			}
		})
	}
}
func TestWordPressBudgetAndNonHTML(t *testing.T) {
	body := strings.Repeat("x", 100) + "<meta name='generator' content='WordPress'>"
	for _, kind := range []string{"text/html", "application/json"} {
		r, n, e := analyzeWordPress(strings.NewReader(body), kind, "example.org", "https://example.org/", 32)
		if e != nil || r.Verdict != "no_evidence" || r.Complete || n > 33 {
			t.Fatalf("%+v %d %v", r, n, e)
		}
	}
}
func TestWordPressInFetchResult(t *testing.T) {
	f := fixture(func(*http.Request) (*http.Response, error) {
		return response(200, http.Header{"Content-Type": {"text/html"}}, "<meta name='generator' content='WordPress'>"), nil
	})
	f.MaxBytes = 65536
	r := f.Fetch(context.Background(), "example.org")
	if r.CMS.Verdict != "verified" || r.Outcome != "http_response" {
		t.Fatalf("%+v", r)
	}
}

func BenchmarkAnalyzeWordPressStreaming(b *testing.B) {
	filler := strings.Repeat("<div><span>Ordinary markup block</span><p>Text paragraph</p></div>", 250)
	page := "<!doctype html><html><head><title>Site</title></head><body>" + filler +
		"<link rel='stylesheet' href='/wp-content/themes/flavor/style.css'>" +
		"<script src='/wp-includes/js/wp-embed.min.js'></script></body></html>"
	b.ReportAllocs()
	b.SetBytes(int64(len(page)))
	for i := 0; i < b.N; i++ {
		cms, _, err := analyzeWordPress(strings.NewReader(page), "text/html; charset=utf-8", "example.org", "https://example.org/", 65536)
		if err != nil || cms.Verdict != "verified" {
			b.Fatalf("%+v %v", cms, err)
		}
	}
}
