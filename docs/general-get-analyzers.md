# General GET engine and analyzer branches

Dataset → worker queue → GET transport → bounded response analysis → CMS analyzers → backend results.

The GET transport owns DNS, TLS, redirects, timeout, headers and timing. It calls `analyzeResponse`, with no WordPress detection rules. One tokenizer reads at most the body budget plus one byte (to detect truncation). Read-only start-tag events fan out to request-local analyzers; bodies are never retained or fetched again per analyzer.

`AnalyzerFactory` creates an `HTMLAnalyzer` per response. `Observe` inspects shared tokens without modifying them; `Finish` receives HTML support and completion state. The WordPress branch owns CMS evidence, origin checks and its plugin collector. Additional CMS branches can register factories in `analyzers.go`; no transport rewrite is needed. A non-nil empty factory list permits transport-only use internally.

Compatibility boundary: the controller currently persists the WordPress `cms` and optional `plugin_scan` fields. Generic findings remain internal; additional CMS persistence and UI selection require a future API/schema change. The UI does not offer unsupported CMS choices.

The Plugins UI calls authenticated `/api/v2/plugins/status`, `/catalog`, `/observations` and `/refresh` through the Next server proxy. Catalog latest versions remain separate from observed asset version hints. The GET engine navigation identifies the general transport; WordPress/plugin views show its current analyzer outputs.

This change is prepared source only. Validation uses isolated server staging; no production service or worker rollout is part of this change.
