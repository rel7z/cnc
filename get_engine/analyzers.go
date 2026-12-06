package main

// Composition and legacy wire adaptation live outside the GET transport.
// Add future CMS factories here, without changing Fetch or reading HTML again.
func responseAnalyzers(configured []AnalyzerFactory) []AnalyzerFactory {
	if configured != nil {
		return configured
	}
	return []AnalyzerFactory{newWordPressAnalyzer}
}

// Until the controller accepts multiple CMS findings, its mandatory legacy CMS
// slot remains unknown on transport failures, even in transport-only mode.
func emptyAnalysisCMS() CMS { return unknownCMS() }
func applyResponseAnalysis(result *FetchResult, analysis ResponseAnalysis) {
	result.Analysis = analysis
	for _, finding := range analysis.Findings {
		// Preserve the current controller contract until multi-CMS persistence is added.
		if finding.CMS != nil && finding.CMS.Name == "wordpress" {
			result.CMS = *finding.CMS
			result.PluginScan = finding.PluginScan
		}
	}
}
