# browser-agent

> **Hands & eyes on a real browser for AI agents — a perception-first local Playwright microservice.**

[中文](README.md)

[![CI](https://github.com/Howie-Hoo/browser-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Howie-Hoo/browser-agent/actions/workflows/ci.yml)

One codebase for Windows / macOS / Linux — CI runs the unit tests and E2E suites on all three.

## Why

- **Works without vision or computer-use.** The perception layer turns pages into structured text (accessibility tree, page summaries, form analysis) — no screenshot vision, no proprietary computer-use capability. Any model that can make an HTTP request or run a shell command gets full control of a real browser.
- **Even with computer-use, often you shouldn't.** Screenshot-plus-coordinate loops push a full-page image into context every step — slow and expensive. Text-based perception carries far more information per token, and semantic targets survive UI refactors that break pixel coordinates.
- **Terminal coding agents have no browser.** After changing frontend code, agents like Claude Code can only verify indirectly through test assertions. This service lets them open the real page and check SPA rendering, cookies, auth state, and JS errors — truth, not guesses.
- **Selectors are brittle.** Semantic `find_and_act` (describe the target in natural language, no selector) plus automatic fuzzy-text self-healing on click timeouts survives UI refactors.
- **Cold-starting a browser per test is slow.** The service stays resident: one Chromium instance shared end-to-end, each task in an isolated context, command batches queued, idle browser reclaimed automatically.
- **Login state is a hassle.** Two ways out: named profiles persist auth (cookies + localStorage + validity rules) to disk — reused across restarts, isolated across accounts; or **attach mode** connects straight to your daily browser (Chrome / Edge / Brave / Arc — any Chromium), where login state is free and the fingerprint is real.
- **Every site starts from scratch.** Site experience accumulates per domain (URL patterns, platform traits, known pitfalls) and is reused across sessions — the tool knows your sites better over time.

Design philosophy: **the tool perceives, the AI decides.** (Operating philosophy / tradeoffs in [SKILL.md](SKILL.md), in Chinese.)

## How it works

```
AI agent (Claude Code / Cursor / any program)
   │  JSON command batches (HTTP)
   ▼
BrowserAgentClient (CLI / Python API; auto-starts & health-checks the service)
   ▼
browser-agent service (resident aiohttp: resource preflight / batch queueing / idle reclaim)
   │
   ├─ managed mode: single Chromium instance, reused
   │    ├─ session A — isolated context (cookies / localStorage separated)
   │    ├─ session B — isolated context + auth profile (login state across restarts)
   │    └─ always-available primitives: click / fill / eval_js / screenshot
   └─ attach mode: CDP-attached to the user's daily browser
        ├─ context=user sessions — real profile, login state for free
        ├─ context=isolated sessions — incognito isolation
        └─ minimal intrusion: never touches user tabs; closes only its own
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

# start the service (client-managed, recommended)
browser-agent-client start --url=http://localhost:3000 --port=7788   # headed by default; headless automatically on Linux without a display
```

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

**CLI:** `status | start | run <json> | check <type> | reset | stop-session | sites [domain] | find-url [keywords…] | attach <dir|--discover|--probe folder|--forget> | shutdown`

Full command reference (47+ commands / 20 HTTP endpoints): [docs/command-reference.md](docs/command-reference.md). More install options (plugin channel, one line to your AI) under [Install](#install).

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
| One browser, many sessions | Single Chromium, N isolated contexts; serialized command batches (`BROWSER_AGENT_QUEUE_TIMEOUT` caps waiting); idle browser auto-reclaimed |
| Attach to the daily browser | CDP-attach the user's daily Chromium browser: login state for free, real fingerprint, stealth auto-disabled; minimal-intrusion contract (never touches user tabs, never clears user storage, no focus stealing); no fixed-port scanning, hard errors instead of silently switching browsers, never switches target mid-run (process-level pin); self-created/adopted pages block page-script probes of the local debug port (anti-detection); off-list browsers via `attach --probe` (scoped discovery) |
| Auth profiles | Named login state on disk (Playwright storageState + rule: `url_pattern` / `js` / `cookie_exists`); `ensure_auth` reuses when valid, re-runs your login commands when stale; credentials never leave files/logs |
| Site experience | Per-domain operating knowledge (platform traits / proven patterns / known pitfalls, date-stamped); navigations hint at existing entries; `read_site` / `write_site` close the loop in-band; reused across sessions |
| Local browser search | `find-url` / `search_local`: search local browser **bookmarks + history** (intranet systems, pages you visited before); multi-browser multi-profile, time windows / visit-count sorting; purely local and read-only |
| User data out of the package | Profiles / site experience / state / downloads all live in `~/.browser-agent` — pip upgrades never wipe them; legacy in-package data migrates automatically on first run (copy-only, never overwrites) |
| Resource preflight | Memory check (min of host and cgroup v2) before launch; refuses below `BROWSER_AGENT_MIN_FREE_MB` to protect low-spec machines (skipped in attach mode); available memory is read natively per platform — Linux `/proc/meminfo`, macOS `vm_stat`, Windows `GlobalMemoryStatusEx`, no extra dependencies |
| AI-friendly details | Always HTTP 200 with an `ok` field, automatic failure screenshots + possible_cause, page summary + site-experience hints attached to navigations, clip screenshots to save tokens, stealth fingerprint evasion |
| Process cleanup | `browser-agent-cleanup` precisely reclaims **this service's own process tree** (triple identity check: pid file → HTTP identity → cmdline; graceful shutdown → tree termination → force-kill, `taskkill /T` on Windows) and reaps orphaned Playwright processes left by a hard-killed server; the same identity check on every platform, never pattern-kills processes by name |
| HTTP source guard | Beyond binding 127.0.0.1: loopback Host allowlist, reject any request carrying a browser Origin, and require application/json for bodies — no web page can cross-site drive the local service (CSRF / DNS-rebinding defense) |
| Full lifecycle logging | `~/.browser-agent/logs/server.log` (2MB×7 rotating): startup / browser connection / sessions / command batches / idle recycling / shutdown / guard rejections |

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

Copy `config.example.yaml` to `browser_agent.yaml` in `~/.browser-agent/` (the global location once installed: read no matter which directory the service starts from; the repo root also works when running from source), or point `BROWSER_AGENT_CONFIG` at any path. CLI flags take precedence; when the service is
started through the client, `base_url` / `slow_mo` come from the config file unless passed explicitly.

| Env var | Default | Meaning |
| --- | --- | --- |
| `BROWSER_AGENT_MIN_FREE_MB` | 768 | Minimum free memory (MB) required to launch the browser |
| `BROWSER_AGENT_MAX_LOAD` | unchecked | 1-min loadavg ceiling; refuse to start above it |
| `BROWSER_AGENT_QUEUE_TIMEOUT` | 600 | Max seconds a command batch waits in queue (0 = unlimited) |
| `BROWSER_AGENT_IDLE_SHUTDOWN_SEC` | 900 | Reclaim after all sessions idle this long (0 = disable, effective immediately): managed closes the browser; attach closes own tabs but **keeps the connection** (reconnecting needs user re-authorization) |
| `BROWSER_AGENT_TAB_IDLE_SEC` | 1800 | Close self-created tabs idle this long (0 = disable); adopted tabs, each session's active tab, and pages of sessions with an in-flight batch are never reclaimed; swept event-driven after each batch (throttled) with a heartbeat backstop |
| `BROWSER_AGENT_REPORT_DIR` | repo temp/ (cwd temp/ once installed) | Output directory for reports / screenshots / clip screenshots (always returned as absolute paths) |
| `BROWSER_AGENT_CONFIG` | — | Override config file path |
| `BROWSER_AGENT_HOME` | `~/.browser-agent` | User-data root (profiles / site experience / state / downloads) |
| `BROWSER_AGENT_MODE` | managed | Set to `attach` to force attach mode |
| `BROWSER_AGENT_ATTACH_DIR` | — | attach: browser user-data directory (overrides attach.env preference) |
| `BROWSER_AGENT_CDP_ENDPOINT` | — | attach: explicit CDP endpoint (advanced) |

## Upgrading & data migration

As of v2026.11.20, user data (auth profiles, site experience, session state) lives in
`~/.browser-agent` and survives pip upgrades/reinstalls; legacy in-package data migrates
**automatically on first run** (copy-only — never overwrites, never deletes). Verification
steps and manual commands: [docs/migration-2026.11.20.md](docs/migration-2026.11.20.md).

## License

[MIT](LICENSE)
