# Expanded sources for a shadow rehearsal

Run `python -m pytest tests/test_expanded_registry.py` for a self-contained replay. It uses synthetic listings, a fake primary source reader and an in-memory store. No credentials are needed.

For an isolated shadow harness, create one registry with `sources = src.fetchers.expanded_registry.expanded_adapters()`. Pass `adapters=sources` to `collect_digest`, `shadow_live_review._collect_pool` and `phase4_prepare.prepare` for every slot including retries. Use the existing shadow store binding and the same namespace throughout. The registry does not isolate storage itself. Outside the fixtures its adapters fetch public URLs. No scheduled workflow opts in.

The registry adds two official changelogs, Hugging Face Daily Papers and one source per configured GitHub repository. Changelog bodies come directly from the official page, using an entry identity instead of the shared URL. Paper evidence comes from arXiv using the original publication timestamp. Each daily paper listing requests the API maximum of 100 entries; a full page is treated as incomplete and left for retry. Hugging Face opens each day's list some time after midnight UTC and refuses the date until then. The newest day counts as empty only when the refusal names the day before as the latest one accepted; its servers can disagree on that day, so any other refusal of a date is asked again up to four times, and a day that stays refused fails the source. GitHub releases are read by tag. Neither discussion links nor popularity are evidence.

An article that cannot be read marks its source `degraded`. The readable articles are stored and can be selected, the checkpoint does not move, and the next sweep tries the missing article again. Retries within a sweep add to what earlier attempts read. Each article keeps the time it was first read, so a retry after the cutoff does not withdraw it. A degraded source counts as incomplete coverage, so it can never support a quiet day. An unsafe address or a missing publication date still rejects the whole listing.

The existing 72-hour lookback and run IDs remain in force. Start a new rehearsal with a consistent registry. An existing slot rejects a different source set. GitHub's public release API is scanned page by page; filtering uses each release's `published_at`. The collector does not assume pages are ordered by publication date. A workflow must provide its built-in read-only token as `DIGEST_GITHUB_RELEASES_TOKEN`. The shadow workflows still use the older name, `SHADOW_GITHUB_RELEASES_TOKEN`. Requests go only to `api.github.com` for configured repositories, and redirects are rejected.

The release scan is bounded to 100 pages of 100 entries and 32 MB per page. A listing longer than 10 pages is read only until a whole page was created more than 90 days before the window, and only if every release read came in order, newest creation first. The public listing describes every file attached to every release, so a repository such as `ggml-org/llama.cpp`, which attaches dozens of files several times a day, is too large to read that way. After 24 MB the collector starts over with GitHub's GraphQL listing, which leaves the files out and can be asked for the newest creation first. It checks that order and stops 90 days before the window. In both cases, a release created earlier than that and published inside the window would be missed. Any API error, malformed continuation, missing credential or exceeded bound marks that source incomplete for retry; it never confirms partial coverage. Changelog dates retain the existing parsers' UTC midnight convention. Verify live markup and release-page capacity before considering activation.

## Morning roster

`src.fetchers.expanded_registry.morning_adapters()` returns the 19 expanded sources plus Hacker News, Anthropic and Anthropic Engineering. `expanded_adapters()` keeps its fixed roster. A run rejects a changed source set, so change rosters only between days.

**Anthropic and Anthropic Engineering** use the same listing reader as the live digest. Each address comes from the post's own data. A listing that was not read completely fails its source. Bare dates count as UTC midnight.

**Hacker News** only discovers links. One request to the public [Hacker News Search API](https://hn.algolia.com/api) covers the 72-hour window, with no key and a stated limit of 10,000 requests an hour per address. Stories need at least `HN_MIN_SCORE` points and a topic keyword in the title. Titles, points and comments are never stored. The linked page, reached through the guarded reader, supplies the address, publication date and text. The date comes from the page metadata or, failing that, a full date in the page address. arXiv and Hugging Face paper links become the arXiv abstract address, so they match the paper source.

Each story that supplies nothing is skipped with a reason and does not degrade the source. The collection manifest keeps a count per reason and up to 20 of the links under `skipped`, for the life of the run record:

- a post without a link, or a link to a discussion site such as X or Reddit
- a refused, unreadable or non-HTML page
- a page without one clear publication date, or published before the window
- a page marked as a news report by its own metadata

The source fails, and so cannot support a quiet day, when the search request fails, is truncated, returns nothing or shows no story from the last day of the window, or when two or more links were tried and no server answered.

Evidence found this way is stored with `discovered_via`. When it matches an approved source, the approved source is kept.

Limits: undated pages, including most GitHub repositories and model cards, are skipped because the sharing time is not a publication date. Press reports without news metadata are not recognized. A story reaching the score floor after its page leaves the window is missed.
