# browser-agent

> **Hands & eyes on a real browser for AI agents — a perception-first local Playwright microservice.**

[中文](README.md)

[![CI](https://github.com/Howie-Hoo/browser-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Howie-Hoo/browser-agent/actions/workflows/ci.yml)

One codebase for Windows / macOS / Linux — CI runs the unit tests and E2E suites on all three.

## Why

- **Works without vision or computer-use.** The perception layer turns pages into structured text (accessibility tree, page summaries, form analysis) — no screenshot vision, no proprietary computer-use capability. Any model that can make an HTTP request or run a shell command can operate a real browser.
- **Even with computer-use, often you shouldn't.** Screenshot-plus-coordinate loops push a full-page image into context every step — slow and expensive. Text-based perception carries far more information per token, and semantic targets survive UI refactors that break pixel coordinates; form, navigation and validation tasks are steadier and cheaper as structured operations.
- **Terminal coding agents have no browser.** After changing frontend code, agents like Claude Code can only verify indirectly through test assertions. This service lets them open the real page and check SPA rendering, cookies, auth state and JS errors.
- **Selectors are brittle.** Semantic `find_and_act` (describe the target in natural language, no selector) plus automatic fuzzy-text self-healing on click timeouts survives UI refactors.
- **Cold-starting a browser per test is slow.** The service stays resident: one Chromium instance shared end-to-end, each task in an isolated context, command batches from different sessions running in parallel (serialized within a session), memory reclaimed automatically when idle.
- **Login state is a hassle.** Two ways out: named profiles persist auth (cookies + localStorage + validity rules) to disk — reused across restarts, isolated across accounts; or **attach mode** connects straight to your daily browser (Chrome / Edge / Brave / Arc — any Chromium), where login state is free and the fingerprint is real.
- **Every site starts from scratch.** Site experience is recorded per domain (URL patterns, platform traits, known pitfalls — written with `write_site` after a successful task, read back with `read_site` next time) and reused across sessions.

Design philosophy: **the tool perceives, the AI decides.** (Operating philosophy / tradeoffs in [SKILL.md](SKILL.md), in Chinese.)

## How it works

```
AI agent (Claude Code / Cursor / any program)
   │  JSON command batches (HTTP)
   ▼
BrowserAgentClient (CLI / Python API; auto-starts & health-checks the service)
   ▼
browser-agent service (resident aiohttp: resource preflight / per-session parallel scheduling / idle reclaim)
   │
   ├─ managed mode: single Chromium instance, reused
   │    ├─ session A — isolated context (cookies / localStorage separated)
   │    ├─ session B — isolated context + auth profile (login state across restarts)
   │    └─ always-available primitives: click / fill / eval_js / screenshot
   └─ attach mode: CDP-attached to the user's daily browser
        ├─ context=user sessions — real profile, login state for free
        ├─ context=isolated sessions — incognito isolation
        └─ minimal intrusion: connecting opens no tab; user tabs stay untouched
           unless the user asks for one (adopt_tab); closes only its own
```

**Three-tier degradation** — fall back level by level, never a dead end:

```
Semantic (preferred): get_a11y_tree / find_and_act / form_analyze / detect_captcha
     ↓ on failure → ai_hint suggests the fallback
Structural (backup): get_interactive_elements / get_page_summary / extract
     ↓ on failure → ai_hint suggests the fallback
Precise primitives (last resort): click / fill / eval_js / screenshot (always available)
```

## Quick start

```bash
pip install git+https://github.com/Howie-Hoo/browser-agent   # or clone the repo, then: pip install .
playwright install chromium

# start the service (client-managed, recommended) — success means the browser is really usable
browser-agent-client start --url=http://localhost:3000 --port=7788   # headed by default; headless automatically on Linux without a display
```

Port, base URL and mode can all live in the config file alone (`~/.browser-agent/browser_agent.yaml`,
see [Configuration](#configuration)): anything not passed explicitly is resolved from it.

**Python API:**

```python
from browser_agent.client import BrowserAgentClient

with BrowserAgentClient(base_url="http://localhost:3000") as client:
    report = client.run([
        {"action": "navigate", "url": "http://localhost:3000"},
        {"action": "detect_captcha"},                      # probe for captchas before login/submit
        {"action": "form_analyze"},                        # inspect form structure before filling
        {"action": "find_and_act", "description": "Sign in", "act": "click"},   # semantic click
        {"action": "watch_for_change", "timeout": 10000,   # server-side condition watch, no polling
         "conditions": [{"type": "url_contains", "value": "/console"}]},
        {"action": "get_a11y_tree"},                       # accessibility tree (best for SPAs)
    ])
    print(report["summary"])
```

**CLI:** `status | start | run '<command-array JSON or file>' | check <type> | reset | stop-session | sites [domain] | find-url [keywords…] | attach <dir|--discover|--probe folder|--forget> | shutdown`; plus `browser-agent-cleanup [--port PORT] [--orphans-only]` (precise cleanup of the instances and process trees this service has on record — never a pattern kill by name)

```bash
browser-agent-client run '[{"action":"get_title"},{"action":"find_and_act","description":"Sign in","act":"click"}]' --port=7788
# stdout = the POST /run response (one JSON document: every step's data / error / hint), the same shape the
# Python API returns (except the failure screenshot, saved to a file: hint.screenshot_path); progress lines
# (service start, summary, report path) go to stderr. Same for check
```

All 92 commands (plus the two batch-level macros `loop` / `multi_page_batch`) and the HTTP endpoints: [docs/command-reference.md](docs/command-reference.md) (in Chinese). More install options (plugin channel, one line to your AI) under [Install](#install).

**Attach your daily browser (attach mode):**

```bash
playwright install chromium   # only needed for managed mode; attach reuses an existing browser
browser-agent-client attach --discover                 # list local browsers + remote-debugging status
browser-agent-client attach "$HOME/Library/Application Support/Google/Chrome"
```

Prerequisite: open `chrome://inspect/#remote-debugging` in the target browser and tick
"Allow remote debugging for this browser instance" (a browser restart may be required).

**Search local browser resources** (bookmarks/history; intranet systems, pages you visited
before — no running service required):

```bash
browser-agent-client find-url finance portal           # multi-word AND over title+URL
browser-agent-client find-url --since 7d --sort visits # most-visited sites this week
```

## Core capabilities

| Capability | Notes |
| --- | --- |
| Three-tier perception | Semantic → structural → precise primitives, with suggested fallbacks on failure |
| One browser, many sessions | Single Chromium, N isolated contexts; **command batches from different sessions run in parallel** (a contextvar routes each batch to its own page), serialized within a session (`BROWSER_AGENT_QUEUE_TIMEOUT` caps waiting); reclaimed automatically once every session is idle |
| Attach to the daily browser | CDP-attach the user's daily browser (any Chromium-based browser): login state for free, real fingerprint, stealth auto-disabled; minimal-intrusion contract (connecting opens no tab; user tabs stay untouched unless the user asks for one — `adopt_tab`; user storage is never cleared; no focus stealing from its own tabs); no fixed-port scanning, hard errors instead of silently switching browsers, never switches target mid-run (process-level pin, case-insensitive volume normalisation); failures sorted into four classes (switch off / port not listening / unreadable / corrupt file), each with its remedy — when the browser is not running, the agent opens it first and retries; a visible hint while waiting for authorization; off-list browsers via `attach --probe` (scoped discovery) |
| Auth profiles | Named login state on disk (Playwright storageState + rule: `url_pattern` / `js` / `cookie_exists`); `ensure_auth` reuses when valid, re-runs your login commands when stale; isolated per account; credentials never leave files/logs |
| Site experience | Per-domain operating knowledge (platform traits / proven patterns / known pitfalls, date-stamped); navigations hint at existing entries; `read_site` / `write_site` close the loop in-band; reused across sessions |
| Local browser search | `find-url` / `search_local`: search local browser **bookmarks + history** (intranet systems, pages you visited before); multi-browser multi-profile, time windows / visit-count sorting; purely local and read-only |
| User data out of the package | Profiles / site experience / state / downloads all live in `~/.browser-agent` — pip upgrades never wipe them; data still in the legacy locations is copied over automatically the first time the service touches the data directory (copy-only, never overwrites) |
| One config, strictly checked | client and server share a single resolver: explicit values > environment variables > config file > the last choice `attach` remembered > defaults. Keys and types are validated strictly — a typo'd key, wrong type or out-of-range value fails at startup with the offending item named instead of silently falling back to defaults. Port / base URL / mode set in the config file take effect even when started through the client |
| `start` success criteria | `start` succeeds only once the browser is really usable, in both modes: a managed Chromium that fails to launch fails the start, and the reason is reported immediately (also exposed as `browser_error` in `/status`); when the server process exits right away (port taken, invalid config) the client reports the exit code and the tail of the server log at once instead of waiting out the start window |
| Chromium sandbox | On by default in managed mode; switched off automatically when running as root, degraded with a record in `/status` (`sandbox`) when the environment cannot support it |
| Resource preflight | Memory check (min of host and cgroup v2) before launch; refuses below `BROWSER_AGENT_MIN_FREE_MB` to protect low-spec machines (skipped in attach mode); available memory is read natively per platform — Linux `/proc/meminfo`, macOS `vm_stat`, Windows `GlobalMemoryStatusEx`, no extra dependencies |
| AI-friendly details | Always HTTP 200 with an `ok` field (protocol-level rejections 400/403/415/409 aside), automatic failure screenshots + possible_cause, page summary + site-experience hints attached to navigations, clip screenshots to save tokens, stealth fingerprint evasion, CLI exit codes 0/1/2 (1 = hard failure or a command-line usage error, 2 = user action needed or invalid config), UTF-8 on both stdout and stderr |
| Request validation at the entry point | Beyond binding 127.0.0.1: loopback Host allowlist, reject any request carrying a browser Origin, require application/json for bodies, and validate body fields per route (unknown field / wrong type / missing required → 400 naming the field) — no web page can cross-site drive the local service (CSRF / DNS-rebinding defense), and a malformed body never reaches the business logic |
| Safe download paths | Filenames suggested by pages are untrusted: sanitised and saved inside `~/.browser-agent/downloads/`, never overwriting an existing file, and the path can never escape that directory |
| Full lifecycle logging | `~/.browser-agent/logs/server-<PORT>.log` (one per instance, 2MB×7 rotating): startup, browser connection, sessions, command batches, idle recycling, shutdown and guard rejections all land here; `/status` reports the path as `log_file` |
| Instance records and process cleanup | Every service instance records its pid, port, instance id and the identity of the browser tree it launched (driver pid / browser pid / the user-data-dir unique to that launch) in `~/.browser-agent/run/<PORT>.json` — one file per instance, so several instances on one machine never overwrite each other; a busy port is refused outright. **Whoever launches it, cleans it up**: the tree is registered as soon as it launches and reaped by that record whenever a close fails, the service exits, or a new instance starts on the same port; closing the browser is time-bounded, so a hung driver cannot wedge the service in maintenance mode. `browser-agent-cleanup [--port PORT]` trusts only these records: triple identity check (instance record → HTTP identity → cmdline), then graceful shutdown → tree termination → force-kill (`taskkill /T` on Windows). Without `--port` it looks at every record: the configured port's instance is the target, and leftovers of other dead instances are reaped too; with `--port N` it looks at that one record only and touches no other port; `--orphans-only` never shuts down a live service. Another project's leftover Playwright is never touched — no pattern kills by name |

Profile format and the two-step integration are documented in [SKILL.md](SKILL.md) (in Chinese).

## Install

Works with **any** AI agent that can run commands or make HTTP requests — Claude Code, Cursor, Codex, custom agents alike. Pick whichever suits you:

### Option 1: one line to your AI (recommended)

Copy this verbatim to your agent — it follows this repo's docs to install the runtime and wire up SKILL.md:

```text
Install this skill: https://github.com/Howie-Hoo/browser-agent
```

### Option 2: Claude Code plugin

Claude Code users who prefer an exact command can use the official plugin channel:

```text
/plugin install browser-agent --marketplace Howie-Hoo/browser-agent
```

### Option 3: manual install (all agents, no clone needed)

```bash
pip install git+https://github.com/Howie-Hoo/browser-agent && playwright install chromium
```

After a manual install, point your agent's project rules file (CLAUDE.md / AGENTS.md / system prompt) at the repo-root [SKILL.md](SKILL.md) — the operator manual for AI agents (degradation tiers, standard flows, session model, constraints).

However you installed, `browser-agent-client status` confirms the service is in place.

## Configuration

Copy `config.example.yaml` to `browser_agent.yaml` in `~/.browser-agent/` (the global location once installed: read no matter which directory the service starts from; the repo root also works when running from source), or point `BROWSER_AGENT_CONFIG` at any path.

- **Precedence** (high → low): values passed explicitly on the CLI / Python API > environment variables (`BROWSER_AGENT_MODE` / `BROWSER_AGENT_ATTACH_DIR` / `BROWSER_AGENT_CDP_ENDPOINT`) > config file > the last choice `attach` remembered > defaults. The client forwards only the values you passed explicitly; everything else is resolved by these rules — port, base URL and mode can all live in the config file.
- **Example = defaults**: every value in `config.example.yaml` is the code default (a guard test keeps the two in sync) — copying it verbatim changes nothing.
- **Strict validation**: only the keys listed in `config.example.yaml` are accepted; `base_url` must be an absolute URL with a scheme; a mistyped key, wrong type or out-of-range value makes the server and the client exit with code 2 at startup, naming the offending item instead of silently falling back to defaults.
- **Runtime knobs are environment variables only** (table below): queue and idle timeouts, log level, report directory and resource thresholds change per deployment and do not belong in the config file.

| Env var | Default | Meaning |
| --- | --- | --- |
| `BROWSER_AGENT_MIN_FREE_MB` | 768 | Minimum free memory (MB) required to launch the browser |
| `BROWSER_AGENT_MAX_LOAD` | unchecked | 1-min loadavg ceiling; refuse to start above it |
| `BROWSER_AGENT_QUEUE_TIMEOUT` | 600 | Max seconds a command batch waits in queue (0 = unlimited); sessions never queue against each other — they run in parallel |
| `BROWSER_AGENT_IDLE_SHUTDOWN_SEC` | 900 | Reclaim after all sessions idle this long (0 = disable, effective immediately): managed closes the browser; attach closes own tabs but **keeps the connection** (reconnecting needs user re-authorization) |
| `BROWSER_AGENT_TAB_IDLE_SEC` | 1800 | Close self-created tabs idle this long (0 = disable); each session's active tab and pages of sessions with an in-flight batch are never reclaimed; an adopted user tab is only ever unregistered, never closed (unregistered when its batch ends; this sweep is the backstop); swept event-driven after each batch (throttled) with a heartbeat backstop |
| `BROWSER_AGENT_REPORT_DIR` | repo temp/ (cwd temp/ once installed) | Output directory for reports / screenshots / clip screenshots (always returned as absolute paths) |
| `BROWSER_AGENT_LOG_LEVEL` | INFO | Log level of the full-lifecycle service log (DEBUG / INFO / WARNING / ERROR / CRITICAL; logs live in `~/.browser-agent/logs/server-<PORT>.log`, one per instance) |
| `BROWSER_AGENT_CONFIG` | — | Override config file path |
| `BROWSER_AGENT_HOME` | `~/.browser-agent` | User-data root (profiles / site experience / state / downloads) |
| `BROWSER_AGENT_MODE` | — | `attach` / `managed`; when unset, an attach target (configured, or remembered by the last `attach`) means attach |
| `BROWSER_AGENT_ATTACH_READY_SEC` | 20 | Window (seconds) `attach` waits for the browser to really connect: the authorization-prompt hint is printed during it; on timeout the service stays up and the CLI exits 2 (user action needed) |
| `BROWSER_AGENT_CONNECT_TIMEOUT_MS` | 120000 | Timeout (ms) for the attach-mode CDP connection — long enough for the user to click "Allow" in the browser |
| `BROWSER_AGENT_ATTACH_DIR` | — | attach: browser user-data directory (takes precedence over `attach_dir` in the config file and the attach.env preference) |
| `BROWSER_AGENT_CDP_ENDPOINT` | — | attach: explicit CDP endpoint (advanced) |

## Upgrading & data migration

User data (auth profiles, site experience, session state) lives in
`~/.browser-agent` and survives pip upgrades/reinstalls. Data still sitting in the legacy
locations (the package's `storage/`) is **copied over automatically** the first time the
service touches the data directory (copy-only — existing files are never overwritten, legacy
files are never deleted). Data locations, how to verify a migration and manual steps:
[docs/data-migration.md](docs/data-migration.md) (in Chinese).

## License

[MIT](LICENSE)
