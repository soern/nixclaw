# PLAN: web_search robustness (Tiers 1-4)

Status: implemented (amendments A–F from plan review applied)
Scope: `src/nixclaw_agent/tools/browse.py`, `src/nixclaw_agent/tools/browser_client.py`,
`src/nixclaw_agent/config.py`, `config/agent.yaml.example`,
`config/prompts/default/tool-descriptions.yaml`, tests.

## Orchestrator Amendments (applied)

- **A. Config placement:** `locale`/`accept_language`/`timezone` go in `browser:` (context-level,
  NOT hot-reloadable, applies to newly created contexts only). `engines`/
  `engine_cooldown_minutes`/`prefer_last_working`/`min_result_chars` go in `search:`
  (hot-reloadable, pure data read per call). All keys optional with in-code defaults.
  Unknown engine name raises a clear error naming the valid set.
- **B. Deadline budget:** Overall chain deadline **38 s** (margin under the 45 s tool
  budget). Per-engine deadline **min(12 s, remaining chain budget)**, enforced via
  `asyncio.wait_for`. Shortened navigation timeout (10 s, not the default 30 s).
  If the chain aborts on the overall deadline, the error names engines tried AND
  engines left untried.
- **C. Homepage priming lifecycle:** Priming state lives inside `BrowserManager`
  (`_primed: dict[scope, set[engine]]`), beside `_contexts`. Cleared in every
  place a context is dropped: `reset()`, `close_scope()`, the stale-context clear
  in `_ensure_connected()`, and the context-recreation path in `get_page()`.
  Exposed via `is_primed(scope, engine)` / `mark_primed(scope, engine)`.
- **D. innerText for the length guard:** The length guard runs on innerText (via
  `BrowserManager.page_inner_text()`), NOT the aria snapshot (which is padded
  with base64 redirect URLs). The round-trip counts within the per-engine deadline.
- **E. Sec-CH-UA fix is additive and conditional:** Only derived and sent when
  `browser.user_agent` is empty (automatic mode). If the operator pinned an
  explicit UA, no brands are fabricated. Added to the existing header set via
  `set_extra_http_headers`; the `quirk-ua` test (pinned HeadlessChrome UA → 403)
  still passes. The factually wrong comment at `browser_client.py:98-106` was
  corrected.
- **F. Known limitations recorded in `doc/ISSUES.md`:** (1) Playwright's `locale`
  overrides `Accept-Language` to the bare locale value; the configured q-value
  list is not sent verbatim. (2) `_last_working_engine` is process-global,
  shared across channels (acceptable for v1; cooldown is the primary protection).

## 1. Root cause (measured, 2026-12-01)

Probes run against the live `nixclaw-browser` container; scripts kept in `tmp/probe_*.py`.

1. **Silent false success (the actual user-visible bug).** Bing serves its block page
   with **HTTP 200** and German text (`"Noch ein letzter Schritt / Lösen Sie die
   folgende Herausforderung, um fortzufahren."`). `CAPTCHA_PATTERNS`
   (`tools/browse.py:19-27`) is English-only, so `_is_captcha_page()` returns False,
   the fallback never fires, and `web_search` returns `success=True` with a ~700-char
   useless snapshot. The model gets no results and no error → "technical issues".
   Measured: one context, 6 queries → `[1] text_len=3022`, `[2..6] text_len=137`.
2. **Session-scoped block, not IP-scoped.** Bing allows ~1 search per fresh context.
   Fresh context per query: 4/4 OK. Homepage-primed single context: 8/8 OK.
3. **The configured DDG fallback was failing** (see §2 for root cause — Sec-CH-UA mismatch, now fixed).
4. **Fingerprint leaks**: `Sec-Ch-Ua: "HeadlessChrome";v="149"` contradicting a
   `Chrome/149` User-Agent; **no `Accept-Language` header at all**;
   `window.chrome` undefined; `plugins: 0`; `pdfViewerEnabled: false`;
   `deviceMemory: undefined`; `tz: UTC`.
   The comment at `browser_client.py:98-106` claiming the UA "agrees with the
   UA-Client-Hints headers Playwright already normalizes" is **factually wrong**.
5. Egress IP is **residential** (a residential consumer connection, not a
   datacenter range) — IP reputation is not a contributing factor.

## 2. DuckDuckGo block — root cause identified and fixed

Requirement: "ddg shall still be the default, because it delivers best results."

**Initial finding (2026-12-01):** DDG returned 403 on every entry point from this host.

| Endpoint | Without Sec-CH-UA fix | With Sec-CH-UA fix |
|---|---|---|
| `html.duckduckgo.com/html/` | 403 (0/4) | **200 (4/4, real results)** |
| `lite.duckduckgo.com/lite/` | 403 | — |
| `duckduckgo.com/?q=&ia=web` | SPA shell / error | — |
| `noai.duckduckgo.com` | 406 | — |

**Root cause (A/B probe, same host & session, single variable = Sec-CH-UA header):**
Playwright's `new_context(user_agent=...)` override does NOT update the `Sec-CH-UA`
header. The browser advertised `Chrome/149` in User-Agent while sending
`Sec-Ch-Ua: "HeadlessChrome";v="149"`. DDG's bot detection caught this contradiction
and returned 403. Fixing the contradiction (sending a consistent `Sec-CH-UA` matching
the auto-derived Chrome UA, amendment E) unblocked DDG entirely.

**DDG now works as the configured default engine.** The fallback chain
(Startpage → Bing → Ecosia) is defence-in-depth against transient blocks, not a
required workaround.

Working engines, same host/session, en-US locale (all with Sec-CH-UA fix):

| Engine | Result |
|---|---|
| DuckDuckGo | **4/4** |
| Startpage | **4/4** single context, no priming needed (Google index) |
| Bing | **8/8** with homepage priming |
| Ecosia | 3/3 |
| Mojeek | 0/3 (ALTCHA "Verification required") |

> Note: Mojeek's block page is 187 chars and contains none of the current English
> markers — direct evidence that marker matching alone is insufficient and the
> length guard (§3.3) is required.

## 3. Design

### 3.1 New `search:` config section (`config.py`) — amended per A

**Amendment A (orchestrator, overrides this section):** the config keys are split:

- **`browser:` section (context-level, affects ALL browsing, NOT hot-reloadable,
  applies to newly created contexts only):** `locale` (default `"en-US"`),
  `accept_language` (default `"en-US,en;q=0.9"`), `timezone` (default
  `"Europe/London"`) — added to `BrowserConfig`.
- **`search:` section (hot-reloadable, pure data read per call):**

```yaml
search:
  # Ordered fallback chain. First engine that returns usable results wins.
  # Known: duckduckgo, startpage, bing, ecosia, mojeek, yahoo
  engines: ["duckduckgo", "startpage", "bing", "ecosia"]
  # Skip an engine for this long after it blocks us (0 = never skip).
  engine_cooldown_minutes: 15
  # Start the chain at the engine that worked last, then resume normal order.
  prefer_last_working: true
  # A results page shorter than this is treated as a block regardless of wording.
  min_result_chars: 800
```

All keys optional; every field has an in-code default (project convention).
Unknown engine names → startup/reload error naming the valid set (enforced in
`SearchConfig.__post_init__` against `VALID_SEARCH_ENGINES`).

`search` is in `HOT_SECTIONS`; `browser` stays restart-only (the new keys are
read when a context is created, i.e. by `get_page`).

### 3.2 Engine registry (`browse.py`) — amended per C

A module-level table — data, not branches, so adding an engine is one row:

```python
@dataclass(frozen=True)
class SearchEngine:
    name: str
    search_url: str          # template with {q}
    homepage: str = ""       # primed once per scope before first search
    extra_markers: tuple = ()
```

- `ENGINES: dict[str, SearchEngine]` holds duckduckgo, startpage, bing,
  ecosia, mojeek, yahoo. (Plan originally also listed `result_selector` —
  dropped for simplicity; not needed for v1.)
- **Tier 1 session hygiene**: if `homepage` is set and this scope has not yet
  primed that engine, navigate to the homepage first (cookie establishment),
  then search. Only Bing ships a `homepage` (measured benefit: 8/8 OK vs
  blocked otherwise). Primed state lives **inside `BrowserManager`
  (`_primed: dict[scope, set[engine]]`, beside `_contexts`)** and is cleared
  in every place a context is dropped: `reset()`, `close_scope()`, the
  stale-context clear in `_ensure_connected()`, and the context-recreation
  path in `get_page()`. Exposed via `is_primed(scope, engine)` /
  `mark_primed(scope, engine)` (unit-testable). Background runs prime their
  own ephemeral scope automatically.
- Health memory: `_engine_blocked_until: dict[str, float]` and
  `_last_working_engine`, both module-level in `browse.py`, keyed by engine
  name; consulted and updated by the chain. (Amendment F: process-global,
  shared across channels — acceptable for v1, documented in ISSUES.md.)

### 3.3 Block detection (`browse.py`) — the core fix — amended per D

Replace `_is_captcha_page()` with `_classify_result(inner_text, status, engine, min_result_chars) -> str | None`:

1. `status >= 400` → blocked.
2. Marker match, extended beyond English:
   `herausforderung`, `noch ein letzter schritt`, `verification required`,
   `checking your browser`, `unexpected error. please try again`,
   `if this persists, please email us`, `automated verification failed`,
   plus the existing English set and per-engine `extra_markers`.
3. **Length guard**: usable text below `min_result_chars` → blocked.
   Language-independent; catches future block-page wordings (and Mojeek today).

**Amendment D:** Applied to the **innerText** (via `BrowserManager.page_inner_text()`),
not the aria snapshot: the aria tree is padded with base64 `/ck/a?` redirect
URLs (measured 21,377 aria chars for 3,022 text chars), which would defeat a
length threshold. The round-trip counts within the per-engine deadline.

### 3.4 `web_search` chain — amended per B (deadline budget)

The plan's original claim that the chain stays inside 45 s was unenforceable:
worst case was 4 × (30 s nav + 4 s networkidle + 15 s aria settle) ≈ 196 s.
Now, hard budgets:

- **Overall chain deadline: 38 s** (margin under the 45 s tool budget).
- **Per-engine deadline: min(12 s, remaining chain budget)**, enforced with
  `asyncio.wait_for`. Exceeded ⇒ engine treated as blocked (cooldown recorded)
  and the chain moves on.
- Search navigations use a shortened timeout
  (`SEARCH_NAVIGATE_TIMEOUT_MS = 10 s`), not the default 30 s
  `NAVIGATE_TIMEOUT_MS`.
- When the chain aborts on the overall deadline, the error names the engines
  tried **and** the engines left untried.

```python
for name in ordered engines (cooldown-filtered, last-working first):
    remaining = deadline - elapsed;  if remaining <= 0: abort, name untried
    per_engine = min(12 s, remaining)
    try: status, snapshot, inner_text = wait_for(_run(_search_engine), per_engine)
      except timeout: cooldown + continue
      except exception (site-level or other): cooldown + continue
    reason = _classify_result(inner_text, status, engine, min_result_chars)
    if reason is None: mark last_working; return success with snapshot
    else: cooldown + continue
return ToolResult(success=False, error=<engines tried + untried + guidance>)
```

- **Never returns `success=True` on a block page again.** Exhausted chain
  returns `success=False` naming engines tried, engines left untried, the last
  failure, and the existing guidance (solve captcha via
  screenshot→analyze_image→click, or `browser_navigate` directly).
- If every configured engine is in cooldown, the full order is tried anyway
  (a mass block must not make `web_search` refuse to try).
- Existing `_run()` reconnect/retry and `_is_site_level_error()` unchanged;
  the whole per-engine work (prime + navigate + snapshot + innerText) runs
  inside `_run` so reconnect-retry still applies.

### 3.5 Tier 4 — context consistency (`browser_client.py`) — amended per E

In `get_page()`'s `new_context(...)`: add `locale`, `timezone_id` from config;
additive `set_extra_http_headers` for `Accept-Language` (configured value).

Extended `_HIDE_AUTOMATION_SCRIPT` (still gated by `browser.hide_automation`):
```js
window.chrome = window.chrome || {runtime:{}, loadTimes:function(){}, csi:function(){}};
Object.defineProperty(Navigator.prototype,'pdfViewerEnabled',{get:()=>true});
Object.defineProperty(Navigator.prototype,'deviceMemory',{get:()=>8});
```

**Amendment E (additive + conditional `Sec-CH-UA`):**
- Derive `Sec-CH-UA` from the connected browser's major version and send it
  via `set_extra_http_headers` **only when `browser.user_agent` is empty**
  (automatic mode). If the operator pinned an explicit UA, no brands are
  fabricated. It is added to the existing header set, not replacing it — so
  the `quirk-ua` test (pinned HeadlessChrome UA must still 403) keeps passing.
- The old comment at `browser_client.py` (~line 98) claiming the UA "agrees
  with the UA-Client-Hints headers Playwright already normalizes" was
  factually wrong (measured `Sec-Ch-Ua: "HeadlessChrome";v="149"` against a
  `Chrome/149` UA) and was corrected: Playwright does NOT normalize its
  client hints; we now send a consistent `Sec-CH-UA` ourselves.

> Known limitation (documented in `doc/ISSUES.md`, amendment F): Playwright's
> `locale` overrides `Accept-Language` to the bare locale (`en-US`), so the
> configured q-value list is not sent verbatim. Real Chrome sends
> `en-US,en;q=0.9`. Minor residual leak.
> Also documented: `_last_working_engine` is process-global, shared across
> channels (acceptable for v1; cooldown is the primary protection).

### 3.6 Prompt / docs

- `tool-descriptions.yaml` (web_search entry, ~line 54): rewritten to be
  engine-agnostic — "tries a chain of search engines automatically
  (DuckDuckGo, Startpage, Bing, Ecosia by default)", no more "via Bing with
  automatic fallback to DuckDuckGo". (Only the web_search entry was touched;
  the generate_image entry belongs to another agent's work and was left
  alone.)
- `config/agent.yaml.example`: commented `search:` block + new `browser:`
  keys (`locale`, `accept_language`, `timezone`).
- `doc/ARCHITECTURE.md`: web_search chain + engine health memory (pending).
- `doc/ISSUES.md`: residual fingerprint leaks (locale/Accept-Language,
  Sec-CH-UA auto-mode-only) and process-global engine memory (amendment F).
- `AGENTS.md`: one line on `search:` under Configuration (pending).

## 4. Out of scope

Tier 5 (Brave/Tavily search API) — the durable fix, separate plan. This plan keeps
scraping but makes failures loud, recoverable and configurable.

## 5. Test plan

Unit (`tests/test_web_search_chain.py`, new; no Docker, fake navigate callable):
- German Bing block page → classified blocked, chain advances.
- 187-char Mojeek page with no known marker → caught by length guard.
- 403 → blocked.
- Genuine results → `success=True`, `last_working` recorded.
- All engines blocked → `success=False`, error names engines tried.
- Cooldown: blocked engine skipped until expiry, then retried.
- `prefer_last_working` reorders without dropping entries.
- Unknown engine name in config → config error.
- Homepage primed once per scope; priming reset on `close_browser_scope`.

Config (`tests/test_config.py`): defaults, partial override, invalid engine.

Existing suites that must stay green: `tests/test_browser_tools_mock_sites.py`,
anything referencing `_is_captcha_page`.

Live (manual, documented not automated — depends on third-party blocking):
re-run `tmp/probe_fixes.py` / `tmp/probe_final.py`.

Acceptance (mock Signal, per `process/DEVELOPMENT_PROCESS.md`):
```bash
API_URL=http://localhost:8081 ./send_mock_message.sh +000000 "search the web for the Fairphone 7 release date"
docker logs nixclaw --since 2m | grep -i "web_search\|engine"
```
Expect: a real answer, and a log line naming the engine that served it.

Gate: `mypy src/ --ignore-missing-imports --explicit-package-bases && python3 -m pytest tests/ -q`

## 6. Sequencing

1. `SearchConfig` + example + config tests.
2. `_classify_result` + markers + length guard (fixes the silent failure alone).
3. Engine registry + chain + cooldown/last-working.
4. `browser_client.py` context consistency (Tier 4).
5. Tool description, docs, acceptance test.

Steps 1-2 are independently shippable and fix the reported symptom on their own.

## 7. Worktree note

The branch carries unrelated uncommitted work from another agent (imagegen/alpha:
`llm.py`, `imagegen_ops.py`, `signal.py`, `paths.py`, `registry.py`, `prompts.py`,
tool-descriptions/system-prompts yaml, `image_alpha.py`). That agent may still be
live — its files were NOT touched; in `tool-descriptions.yaml` only the
`web_search` entry was edited (the `generate_image` entry is theirs).
`browse.py`, `browser_client.py` and `config.py` are untouched by their work.
Confirm `git status` before starting and avoid committing their files.
