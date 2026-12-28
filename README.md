# MemCore

[简体中文](README_zh.md) · **v0.6.0** · Python 3.11+ · [MIT License](LICENSE)

**A local-first, plain-Markdown memory vault for AI coding agents — with zero mandatory cloud services, zero LLM key required to start, and a built-in local workbench.**

MemCore gives **Antigravity**, **Claude Code**, and **Codex** a shared, human-readable long-term memory that lives strictly on your machine (`PROFILE.md`, `working.md`, and dated `observations/YYYY-MM-DD.md`), backed by a rebuildable local SQLite FTS5 + optional ONNX BGE vector index.

---

## Preview (Local Workbench)

Running `memcore ui` opens a single-use loopback workbench (`127.0.0.1`) with strict CSP, light/dark themes, and English/Chinese UI switching — zero runtime Node.js dependency.

| Memories Space | Explicit Search & Uncertainty Notice |
| --- | --- |
| ![MemCore Memories](docs/assets/ui-home-light.png) | ![MemCore Explicit Search](docs/assets/ui-memories-light.png) |

<details>
<summary>Dark mode preview (Memories Workbench)</summary>

![MemCore Dark Mode](docs/assets/ui-memories-dark.png)

</details>

---

## Why MemCore?

- **Plain Markdown is the source of truth**: Every memory is an inspectable, editable Markdown line. `.index/index.sqlite` is purely a derived cache that can be rebuilt losslessly at any time.
- **Zero-LLM cold start**: Install, save your first preference or project decision with `memcore remember`, search it immediately, and inspect everything in `memcore ui` — no API key required.
- **Dual-mode retrieval (`explicit` vs `hook`)**:
  - **Explicit search** (`memcore search`, MCP `memory_search`, Web UI) maximizes evidence recall across dates, projects, and multi-evidence facts without being blocked by strict auto-injection rules.
  - **Hook auto-recall** (IDE/CLI hooks) stays conservative so generic coding questions never get polluted with unrelated memories.
- **Reversible by design**: Soft retraction marks entries inactive in-place (never deletes lines), previews downstream impact first, and supports one-click restore directly from **Memories → Retracted** or **Settings**.
- **Four independent opt-in boundaries**: Continuous session capture, LLM distillation, Git auto-backup, and local ONNX embeddings all default to **off** on new vaults.

---

## 60-Second Quick Start

Install the lightweight core (zero heavy ML dependencies) in a virtual environment:

```sh
python -m pip install --no-deps .
```

### 1. Create a vault and save your first memory (zero LLM)

When installed, MemCore defaults to `~/MemCore` (override anytime with `--vault` or `MEMCORE_VAULT`):

```sh
memcore setup --vault "$HOME/MemCore" --non-interactive \
  --first-memory "Prefer concise, evidence-backed answers and reversible commits" \
  --first-title "Working style" --first-type preference
```

### 2. Remember and search from the terminal

```sh
memcore remember "Always run tests in an isolated temp directory" \
  --title "Test isolation" --type hard_constraint --entity atlas_db --vault "$HOME/MemCore" --no-daemon

memcore search "isolated temp directory" --vault "$HOME/MemCore" --no-daemon
```

Every CLI command prints clean human-readable output by default (use `--lang en|zh` to choose display language) and supports `--json` for scripts and agents.

### 3. Open the local Web UI

```sh
memcore ui --vault "$HOME/MemCore" --no-daemon
```

Browse and search all memories, expand **Debug** to compare **Explicit search** vs **Hook preview**, review and edit your profile (`§1, §3–§7`) and current focus, check verified AI client hooks in **Settings**, or safely retract and restore records right from **Memories**.

---

## Architecture

```mermaid
flowchart LR
    U[You / CLI / Web UI] -->|remember / edit / forget| MD["Markdown SSOT<br/>PROFILE.md · working.md · observations/"]
    MD -->|FourStepCommitter + WAL=0B| IDX[".index/index.sqlite<br/>FTS5 + optional BGE vectors"]
    IDX --> RET["Dual-Mode Retrieval<br/>Explicit Search · Hook Auto-Recall"]
    RET --> UI["Local Workbench<br/>127.0.0.1 + strict CSP"]
    RET --> MCP["MCP Server (stdio)<br/>Antigravity · Claude · Codex"]
    RET --> HOOK["Lightweight Hooks<br/>< 25ms cold start"]
```

- **Markdown SSOT**: `PROFILE.md` (human-verified core profile `§1–§7`, private protocol `§8`, pending proposals `§9`), `working.md` (active focus), and `observations/YYYY-MM-DD.md` (immutable `mem_id`, bi-temporal status, provenance).
- **Dual SQLite isolation**: `.index/index.sqlite` (rebuildable FTS5 + vector index, truncated to `WAL=0B` after sync) is separated from `.index/runtime.sqlite` (cursors, run logs, recall metrics, dedup windows).

---

## Connecting AI Coding Agents

Preview hook wiring and run a synthetic sandbox recall test without touching your real vault:

```sh
memcore onboard --vault "$HOME/MemCore" --dry-run --verify-recall --print-mcp
```

Connect one or more clients (`antigravity`, `claude`, `codex`):

```sh
memcore onboard --vault "$HOME/MemCore" --clients codex,claude --scheduler none
```

- **MCP server (stdio)**: Run `memcore mcp --vault "$HOME/MemCore"` (generate the exact client JSON snippet with `memcore onboard --vault "$HOME/MemCore" --dry-run --print-mcp --json`).
- **Diagnostics**: Check index health, permissions, and hook alignment anytime with `memcore doctor --vault "$HOME/MemCore" --no-daemon`.

---

## Optional Local Semantic Search (ONNX BGE)

The core package works out of the box with FTS5 lexical search. Add local hybrid vector search (zero cloud calls) with the `[daemon]` extra:

```sh
python -m pip install ".[daemon]"
memcore init --vault "$HOME/MemCore" --model-source offline --model-dir ./bge-model
memcore daemon --vault "$HOME/MemCore"
```

The model installer verifies `model_quantized.onnx` and `tokenizer.json` for `bge-small-zh-v1.5` against pinned SHA-256 checksums (`--model-source hf` or `mirror` for online download, or `--allow-custom-model` for custom local BGE models).

---

## Privacy & Explicit Authorization

New vaults start with all four optional capabilities disabled in `state/memcore.toml`:

| Capability | Default | How to enable explicitly |
| --- | --- | --- |
| Local Embeddings | Off | `--model-source offline --model-dir DIR` (or `hf` / `mirror`) |
| Continuous Capture | Off | `--enable-ingest --sources claude,codex` (starts from now unless `--start-after` is set) |
| LLM Distillation | Off | `--enable-llm --llm-base-url URL --llm-model NAME` (reads API key only from named env var or OS keychain) |
| Git Auto-Backup | Off | `--enable-git --git-auto-commit` (and optionally `--git-auto-push`) |

- **Privacy skip phrases**: Any turn or input containing `#私密`, `#不记`, `别记这轮`, or `不要记这轮` is excluded from retrieval and persistence.
- **One-time history import**: `memcore import --vault "$HOME/MemCore" --sources claude,codex --since-days 7` defaults to a read-only preview; only `--apply` with an authorized LLM extracts memories and advances cursors.
- **Local Web UI security**: Binds exclusively to `127.0.0.1:0`, validates `Host`/`Origin`/`Sec-Fetch-Site`, exchanges a single-use launch token scrubbed via `history.replaceState`, auto-shuts down after idle timeout, and serves only whitelisted sanitized diagnostics.

---

## Development & Contributing

- **Python tests**: `python -B -m unittest discover -s tests/unit`
- **Frontend workbench (`ui/`)**: Node.js is only needed when editing `ui/src/`. Run `cd ui && npm ci && npm run typecheck && npm run build` to regenerate the deterministic 3-file bundle in `src/memcore/ui/static/`.
- **Platform CI**: Tested across macOS, Linux, and Windows on Python 3.11–3.14 (core-only wheel + `[daemon]` wheel installed outside the source tree, plus an independent frontend build & security scan job).
