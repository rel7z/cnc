package main

import (
	"golang.org/x/net/html"
	"strings"
	"testing"
)

type fixtureAnalyzer struct {
	tags  int
	state AnalysisState
}

func (a *fixtureAnalyzer) Observe(token html.Token) { a.tags++ }
func (a *fixtureAnalyzer) Finish(state AnalysisState) AnalyzerFinding {
	a.state = state
	return AnalyzerFinding{}
}
func TestAnalysisFanoutAndIsolation(t *testing.T) {
	var instances []*fixtureAnalyzer
	factory := func(AnalysisContext) HTMLAnalyzer {
		a := &fixtureAnalyzer{}
		instances = append(instances, a)
		return a
	}
	page := `<meta name="generator" content="WordPress"><script src="/wp-content/plugins/demo/app.js"></script>`
	for i := 0; i < 2; i++ {
		result, n, err := analyzeResponse(strings.NewReader(page), AnalysisContext{ContentType: "text/html", Target: "example.org", FinalURL: "https://example.org/"}, 65536, []AnalyzerFactory{newWordPressAnalyzer, factory})
		if err != nil || n != int64(len(page)) || len(result.Findings) != 2 {
			t.Fatalf("analysis: %+v %d %v", result, n, err)
		}
		wp := result.Findings[0]
		if wp.CMS.Verdict != "verified" || len(wp.PluginScan.Plugins) != 1 {
			t.Fatalf("WordPress branch: %+v", wp)
		}
	}
	if len(instances) != 2 || instances[0] == instances[1] {
		t.Fatal("shared analyzer state")
	}
	for _, a := range instances {
		if a.tags != 2 || !a.state.Complete || !a.state.HTML {
			t.Fatalf("fanout: %+v", a)
		}
	}
}
func TestGenericAnalysisBoundsAndTransportOnly(t *testing.T) {
	for _, kind := range []string{"text/html", "application/json"} {
		a := &fixtureAnalyzer{}
		_, n, err := analyzeResponse(strings.NewReader(strings.Repeat("x", 100)), AnalysisContext{ContentType: kind}, 16, []AnalyzerFactory{func(AnalysisContext) HTMLAnalyzer { return a }})
		if err != nil || n > 17 || a.state.Complete {
			t.Fatalf("budget: %d %v %+v", n, err, a)
		}
	}
	result, n, err := analyzeResponse(strings.NewReader("hello"), AnalysisContext{ContentType: "text/html"}, 16, []AnalyzerFactory{})
	if err != nil || n != 5 || len(result.Findings) != 0 {
		t.Fatal("transport-only mode invoked analyzers")
	}
}
