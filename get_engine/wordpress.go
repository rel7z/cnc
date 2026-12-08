package main

import (
	"golang.org/x/net/html"
	"io"
	"net/url"
	"sort"
	"strings"
)

// CMS is evidence from this homepage response, never a claim of absence.
type CMS struct {
	PluginScan *PluginScan `json:"-"`
	Name       string      `json:"name"`
	Verdict    string      `json:"verdict"`
	Version    string      `json:"version"`
	Evidence   []string    `json:"evidence"`
	Complete   bool        `json:"complete"`
}

func unknownCMS() CMS {
	return CMS{Name: "wordpress", Verdict: "unknown", Version: "wordpress-homepage-v1", Evidence: []string{}}
}
func originHost(host string) string { return strings.TrimPrefix(strings.ToLower(host), "www.") }

// WordPress owns its evidence rules and plugin branch; it never makes requests.
type wordpressAnalyzer struct {
	target         string
	base, finalURL *url.URL
	finalOrigin    string
	evidence       map[string]bool
	strong         bool
	collector      *pluginCollector
}

func newWordPressAnalyzer(ctx AnalysisContext) HTMLAnalyzer {
	u, _ := url.Parse(ctx.FinalURL)
	host := ""
	if u != nil {
		host = originHost(u.Hostname())
	}
	return &wordpressAnalyzer{target: ctx.Target, base: u, finalURL: u, finalOrigin: host, evidence: map[string]bool{}, collector: &pluginCollector{items: map[string]*PluginObservation{}}}
}

// Inventory campaigns explicitly omit the optional plugin branch.
func newWordPressOnlyAnalyzer(ctx AnalysisContext) HTMLAnalyzer {
	analyzer := newWordPressAnalyzer(ctx).(*wordpressAnalyzer)
	analyzer.collector = nil
	return analyzer
}

type selectedPluginAnalyzer struct {
	HTMLAnalyzer
	selected map[string]bool
}

func (s *selectedPluginAnalyzer) Finish(state AnalysisState) AnalyzerFinding {
	finding := s.HTMLAnalyzer.Finish(state)
	if finding.PluginScan != nil {
		matches := []PluginObservation{}
		for _, p := range finding.PluginScan.Plugins {
			if s.selected[p.Slug] {
				matches = append(matches, p)
			}
		}
		finding.PluginScan.Plugins = matches
	}
	return finding
}
func selectedWordPressPlugins(slugs []string) AnalyzerFactory {
	selected := map[string]bool{}
	for _, slug := range slugs {
		selected[slug] = true
	}
	return func(ctx AnalysisContext) HTMLAnalyzer {
		return &selectedPluginAnalyzer{HTMLAnalyzer: newWordPressAnalyzer(ctx), selected: selected}
	}
}

func (w *wordpressAnalyzer) Observe(token html.Token) {
	isMeta := token.Data == "meta"
	isLink := token.Data == "link"
	isScriptOrImg := token.Data == "script" || token.Data == "img"
	isBase := token.Data == "base"
	if !isMeta && !isLink && !isScriptOrImg && !isBase {
		return
	}
	var nameVal, contentVal, value, relVal string
	for _, attr := range token.Attr {
		k, v := attr.Key, attr.Val
		if isMeta {
			if k == "name" {
				nameVal = string(v)
			} else if k == "content" {
				contentVal = string(v)
			}
		} else if isLink {
			if k == "href" {
				value = string(v)
			} else if k == "rel" {
				relVal = string(v)
			}
		} else if isScriptOrImg {
			if k == "src" {
				value = string(v)
			}
		} else if isBase && k == "href" {
			value = string(v)
		}
	}
	if isBase && value != "" && w.base != nil {
		if u, e := url.Parse(value); e == nil {
			w.base = w.base.ResolveReference(u)
		}
		return
	}
	if isMeta && strings.EqualFold(nameVal, "generator") {
		generator := strings.TrimSpace(strings.ToLower(contentVal))
		if generator == "wordpress" || strings.HasPrefix(generator, "wordpress ") {
			w.evidence["WordPress generator metadata"] = true
			w.strong = true
		}
	}
	if (isLink || isScriptOrImg) && value != "" && w.base != nil && w.finalOrigin != "" {
		if u, e := url.Parse(value); e == nil {
			u = w.base.ResolveReference(u)
			if originHost(u.Hostname()) == w.finalOrigin {
				if w.finalOrigin == originHost(w.target) && samePluginOrigin(u, w.finalURL) {
					if w.collector != nil {
						w.collector.observe(u)
					}
				}
				path := strings.ToLower(u.Path)
				if strings.Contains(path, "/wp-content/") {
					w.evidence["wp-content resource"] = true
				}
				if strings.Contains(path, "/wp-includes/") {
					w.evidence["wp-includes resource"] = true
				}
				if isLink && relVal != "" {
					for _, rel := range strings.Fields(relVal) {
						if rel == "https://api.w.org/" && (strings.HasPrefix(path, "/wp-json/") || u.Query().Has("rest_route")) {
							w.evidence["WordPress REST discovery"] = true
						}
					}
				}
			}
		}
	}

}
func (w *wordpressAnalyzer) Finish(state AnalysisState) AnalyzerFinding {
	result := unknownCMS()
	result.Verdict = "no_evidence"
	result.Complete = state.Complete
	scan := &PluginScan{Version: "wp-plugins-homepage-v1", Mode: "homepage_assets", State: "partial", Plugins: []PluginObservation{}}
	if !state.HTML {
		scan.State = "unsupported"
	} else {
		if state.Complete {
			scan.State = "complete"
		}
		if w.finalOrigin != originHost(w.target) {
			scan.State = "cross_host"
		}
	}
	if w.collector != nil {
		w.collector.finish(scan)
	} else {
		scan = nil
	}
	for item := range w.evidence {
		result.Evidence = append(result.Evidence, item)
	}
	sort.Strings(result.Evidence)
	if w.strong || (w.evidence["wp-content resource"] && w.evidence["wp-includes resource"]) {
		result.Verdict = "verified"
		if w.finalOrigin == "" || w.finalOrigin != originHost(w.target) {
			result.Verdict = "probable"
			result.Evidence = append(result.Evidence, "cross-host redirect")
		}
	} else if len(w.evidence) > 0 {
		result.Verdict = "probable"
	}
	return AnalyzerFinding{CMS: &result, PluginScan: scan}
}

// Compatibility adapter for existing callers; transport uses analyzeResponse.
func analyzeWordPress(body io.Reader, contentType, target, final string, limit int64) (CMS, int64, error) {
	result, n, err := analyzeResponse(body, AnalysisContext{ContentType: contentType, Target: target, FinalURL: final}, limit, []AnalyzerFactory{newWordPressAnalyzer})
	cms := *result.Findings[0].CMS
	cms.PluginScan = result.Findings[0].PluginScan
	return cms, n, err
}
