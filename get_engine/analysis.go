package main

import (
	"golang.org/x/net/html"
	"io"
	"strings"
)

// Factories create isolated analyzer state for each response. Observe must treat
// the shared token as read-only; analyzers never own or reread the response body.
type AnalysisContext struct{ ContentType, Target, FinalURL string }
type AnalysisState struct{ HTML, Complete bool }
type AnalyzerFinding struct {
	CMS        *CMS
	PluginScan *PluginScan
}
type HTMLAnalyzer interface {
	Observe(html.Token)
	Finish(AnalysisState) AnalyzerFinding
}
type AnalyzerFactory func(AnalysisContext) HTMLAnalyzer
type ResponseAnalysis struct{ Findings []AnalyzerFinding }

type countedReader struct {
	io.Reader
	n int64
}

func (r *countedReader) Read(p []byte) (int, error) {
	n, err := r.Reader.Read(p)
	r.n += int64(n)
	return n, err
}

// One bounded read and tokenization feeds every analyzer, regardless of CMS.
// A non-nil empty factory list deliberately selects transport-only operation.
func analyzeResponse(body io.Reader, ctx AnalysisContext, limit int64, factories []AnalyzerFactory) (ResponseAnalysis, int64, error) {
	if limit < 0 {
		limit = 0
	}
	analyzers := make([]HTMLAnalyzer, 0, len(factories))
	for _, factory := range factories {
		analyzers = append(analyzers, factory(ctx))
	}
	reader := &countedReader{Reader: io.LimitReader(body, limit+1)}
	kind := strings.ToLower(strings.TrimSpace(strings.Split(ctx.ContentType, ";")[0]))
	state := AnalysisState{HTML: kind == "" || kind == "text/html" || kind == "application/xhtml+xml"}
	finish := func(complete bool, err error) (ResponseAnalysis, int64, error) {
		state.Complete = complete && reader.n <= limit
		result := ResponseAnalysis{Findings: make([]AnalyzerFinding, 0, len(analyzers))}
		for _, analyzer := range analyzers {
			result.Findings = append(result.Findings, analyzer.Finish(state))
		}
		return result, reader.n, err
	}
	if !state.HTML || len(analyzers) == 0 {
		_, err := io.Copy(io.Discard, reader)
		return finish(err == nil, err)
	}
	tokenizer := html.NewTokenizer(reader)
	tokenizer.SetMaxBuf(int(limit + 1))
	for {
		tt := tokenizer.Next()
		if tt == html.ErrorToken {
			err := tokenizer.Err()
			if err == io.EOF {
				return finish(true, nil)
			}
			if err == html.ErrBufferExceeded {
				return finish(false, nil)
			}
			return finish(false, err)
		}
		if tt == html.StartTagToken || tt == html.SelfClosingTagToken {
			token := tokenizer.Token()
			for _, analyzer := range analyzers {
				analyzer.Observe(token)
			}
		}
	}
}
