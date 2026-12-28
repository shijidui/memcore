# Architecture & Development

[简体中文](zh/architecture.md) · [Back to README](../README.md)

---

## System Overview

```mermaid
flowchart LR
    U["You / CLI / Web Workbench"] -->|remember · edit · forget| MD["Markdown SSOT<br/>PROFILE.md · working.md · observations/"]
    MD -->|Crash-safe commit + WAL=0B| IDX[".index/index.sqlite<br/>FTS5 + optional BGE vectors"]
    IDX --> RET["Dual-Mode Retrieval<br/>Explicit Search · Hook Auto-Recall"]
    RET --> UI["Local Workbench<br/>127.0.0.1 + strict CSP"]
    RET --> MCP["MCP Server (stdio)<br/>Antigravity · Claude · Codex"]
    RET --> HOOK["Lightweight Hooks<br/>< 25ms cold start"]
```

---

## Vault Layout (Markdown SSOT)

Everything meaningful lives in human-readable plain text inside your vault (`~/MemCore` by default):

```text
~/MemCore/
├── PROFILE.md                 # Confirmed long-term profile (§1–§7), rules (§8), pending proposals (§9)
├── working.md                 # Active focus, open decisions, upcoming milestones
├── observations/
│   └── YYYY-MM-DD.md          # Dated memory entries with immutable mem_id, type, entities & provenance
├── state/
│   └── memcore.toml           # Explicit opt-in configuration (all 4 optional features off by default)
└── .index/                    # Derived caches & runtime metadata (never the source of truth)
    ├── index.sqlite           # Rebuildable FTS5 + optional BGE vector index (WAL truncated to 0B)
    └── runtime.sqlite         # Capture cursors, run ledger, recall logs, dedup windows
```

### Dual-SQLite Isolation

- **`.index/index.sqlite`** is purely a derived read/search cache generated from your Markdown files. After every sync, its WAL is truncated to `0B`. Deleting `.index/index.sqlite` and running `memcore rebuild` reconstructs it losslessly from Markdown.
- **`.index/runtime.sqlite`** holds operational telemetry (session cursors, nightly run history, recall logs, deduplication windows) so runtime writes never contend with or corrupt the search index.

---

## Dual-Mode Retrieval (`explicit` vs. `hook`)

A common failure in AI memory tools is using the same retrieval threshold for automatic prompt injection and intentional user search. MemCore separates them explicitly:

- **Explicit mode** (`memcore search`, MCP `memory_search`, Web UI search): Maximizes evidence recall across dates, entities, and facets using multi-pass diversity reranking. When exact identifiers or version tokens in your query do not appear in the returned records, MemCore attaches an explicit unconfirmed-match notice (`Related reference — match unconfirmed`) rather than fabricating certainty.
- **Hook mode** (`memcore hook`, `memcore search --mode hook`): Stays conservative and fast (`< 25ms` cold start, zero heavy ML imports). Generic programming questions short-circuit immediately so everyday coding chats are never polluted with unrelated personal context. Every final hook candidate is re-verified against its source Markdown line before injection.

---

## Local Workbench Security Model

Running `memcore ui` starts a lightweight stdlib HTTP server designed strictly for single-user local review:

- **Loopback-only binding**: Binds exclusively to `127.0.0.1:0` (ephemeral local port), never `0.0.0.0`.
- **Single-use launch token**: The initial URL carries a one-time `#token=...` fragment exchanged for an in-memory session header and immediately scrubbed via `history.replaceState`.
- **Strict browser headers**: Validates `Host`, `Origin`, and `Sec-Fetch-Site`, enforces strict CSP (zero external fonts, zero external scripts, zero `innerHTML`/`eval`), and auto-shuts down after idle timeout (default 15 minutes).
- **Sanitized diagnostics**: System health endpoints expose only whitelisted status fields — never raw remote URLs, private paths, secrets, or stack traces.
- **Zero runtime Node.js**: Pre-built static assets (`index.html`, `styles.css`, `app.js`) ship directly inside the Python wheel.

---

## Development & Testing

### Python unit tests

Run the full unit test suite (requires Python 3.11+):

```sh
python3 -B -m unittest discover -s tests/unit
```

### Frontend workbench (`ui/`)

Node.js (22+) is **only** needed when modifying `ui/src/`. Rebuilding regenerates the deterministic 3-file bundle in `src/memcore/ui/static/`:

```sh
cd ui
npm ci
npm run typecheck
npm run build
```

### Cross-platform CI

GitHub Actions (`.github/workflows/ci.yml`) validates every push and pull request across:

- **Platforms**: macOS, Linux (`ubuntu-latest`), and Windows (`windows-latest`)
- **Python versions**: 3.11, 3.12, 3.13, 3.14
- **Out-of-tree wheel verification**: Builds a single wheel, checks SHA-256 and static UI assets, and runs both core-only (`--no-deps`) smoke tests and full `[daemon]` unit tests outside the source checkout.
- **Frontend security scan**: Verifies zero forbidden DOM/eval sinks and deterministic bundle parity.
