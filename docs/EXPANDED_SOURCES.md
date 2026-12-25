# Expanded sources for a shadow rehearsal

Run `python -m pytest tests/test_expanded_registry.py` for a self-contained replay. It uses synthetic listings, a fake primary source reader and an in-memory store. No credentials are needed.

For an isolated shadow harness, create one registry with `sources = src.fetchers.expanded_registry.expanded_adapters()`. Pass `adapters=sources` to `collect_digest`, `shadow_live_review._collect_pool` and `phase4_prepare.prepare` for every slot including retries. Use the existing shadow store binding and the same namespace throughout. The registry does not isolate storage itself. Outside the fixtures its adapters fetch public URLs. No scheduled workflow opts in.

The registry adds two official changelogs, Hugging Face Daily Papers and one source per configured GitHub repository. Changelog bodies come directly from the official page, using an entry identity instead of the shared URL. Paper evidence comes from arXiv using the original publication timestamp. GitHub releases are read by tag. Neither discussion links nor popularity are evidence.

The existing 72-hour lookback and run IDs remain in force. Start a new rehearsal with a consistent registry. An existing slot rejects a different source set. Unavailable listings, oversized responses and exhausted release pagination leave that source retryable. GitHub scanning stops at an entirely older page and assumes newest-first ordering. Changelog dates retain the existing parsers' UTC midnight convention. Verify live markup, redirects and publication chronology before considering activation.
