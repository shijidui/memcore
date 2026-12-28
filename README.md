<div align="center">

<p>
  <a href="docs/assets/memcore-mark-light.svg#gh-light-mode-only"><img alt="MemCore" src="docs/assets/memcore-mark-light.svg#gh-light-mode-only" width="96" height="96"></a>
  <a href="docs/assets/memcore-mark-dark.svg#gh-dark-mode-only"><img alt="MemCore" src="docs/assets/memcore-mark-dark.svg#gh-dark-mode-only" width="96" height="96"></a>
</p>

<p>
  <a href="docs/assets/memcore-wordmark-light.svg#gh-light-mode-only"><img alt="MemCore" src="docs/assets/memcore-wordmark-light.svg#gh-light-mode-only" height="40"></a>
  <a href="docs/assets/memcore-wordmark-dark.svg#gh-dark-mode-only"><img alt="MemCore" src="docs/assets/memcore-wordmark-dark.svg#gh-dark-mode-only" height="40"></a>
</p>

<p><strong>A calm, local-first Markdown memory vault for your AI coding agents.</strong><br/>
Share one inspectable long-term memory across <strong>Antigravity</strong>, <strong>Claude Code</strong>, and <strong>Codex</strong> —<br/>
zero cloud account, zero LLM key to start, and always reversible.</p>

<p>
  <a href="README_zh.md">简体中文</a> ·
  <strong>v0.6.0</strong> ·
  Python 3.11+ ·
  macOS / Linux / Windows ·
  <a href="LICENSE">MIT License</a>
</p>

<p>
  <a href="#install">Install</a> ·
  <a href="#3-minute-quick-start">3-Minute Quick Start</a> ·
  <a href="#step-2-connect-your-ai-coding-agents">Connect AI Clients</a> ·
  <a href="#what-to-configure-next">Next Steps</a> ·
  <a href="docs/architecture.md">Architecture</a>
</p>

</div>

<br/>

<p align="center">
  <a href="docs/assets/ui-home-light.png#gh-light-mode-only"><img alt="MemCore local workbench showing memories in the 3D orbital archive" src="docs/assets/ui-home-light.png#gh-light-mode-only" width="100%"></a>
  <a href="docs/assets/ui-memories-dark.png#gh-dark-mode-only"><img alt="MemCore local workbench showing memories in the 3D orbital archive (dark mode)" src="docs/assets/ui-memories-dark.png#gh-dark-mode-only" width="100%"></a>
</p>

---

## Why MemCore?

Switch between **Claude Code**, **Codex**, and **Antigravity** and you end up repeating the same engineering constraints, review preferences, and project decisions over and over. Cloud memory features lock those notes inside opaque vendor silos where you cannot see what was stored, why it was injected, or how to cleanly undo a mistake.

MemCore treats AI memory like a **personal engineering notebook on your own disk**:

- **Plain Markdown is the source of truth.** Every memory is a readable line in `observations/YYYY-MM-DD.md`, paired with `PROFILE.md` and `working.md`. Open them in any editor; rebuild `.index/index.sqlite` losslessly anytime.
- **See what AI remembers — and retract anything safely.** Soft retraction marks an entry inactive in place without deleting lines, previews impact first, and can be restored in one click from `memcore ui`.
- **Honest about uncertainty.** When an explicit search finds a nearby note (for example, querying `AtlasDB v2.5` when only `v2.4` is recorded), MemCore flags the match as unconfirmed instead of pretending it matched.
- **Zero-LLM cold start, strictly opt-in automation.** Install, record memories, search, and browse the built-in local Web UI with zero API keys and zero heavy ML dependencies. Local semantic vectors, session capture, LLM distillation, and Git auto-backup all start **off**.

<p align="center">
  <a href="docs/assets/ui-memories-light.png#gh-light-mode-only"><img alt="MemCore explicit search showing the unconfirmed-match transparency notice for AtlasDB v2.5 vs v2.4" src="docs/assets/ui-memories-light.png#gh-light-mode-only" width="92%"></a>
  <a href="docs/assets/ui-search-dark.png#gh-dark-mode-only"><img alt="MemCore explicit search showing the unconfirmed-match transparency notice for AtlasDB v2.5 vs v2.4 (dark mode)" src="docs/assets/ui-search-dark.png#gh-dark-mode-only" width="92%"></a>
</p>
<p align="center">
  <sub>Explicit search for <code>AtlasDB v2.5</code> surfaces the related <code>v2.4</code> constraint with a clear unconfirmed-match notice.</sub>
</p>

---

## Install

> [!IMPORTANT]
> **Do not run `pip install memcore`.** The `memcore` name on PyPI belongs to an unrelated package. Install MemCore from the official GitHub Release wheel below (pure Python 3.11+, zero third-party dependencies, built-in Web UI included).

### macOS

**Recommended (1 command via [`uv`](https://docs.astral.sh/uv/) — isolated environment + `memcore` added to `PATH` automatically):**

```sh
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

<details>
<summary>Or install with built-in Python 3.11+ (<code>venv</code> + <code>pip</code>, no extra tools)</summary>

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
"$HOME/.memcore-venv/bin/memcore" --help
```

To use `memcore` directly from any shell, add `"$HOME/.memcore-venv/bin"` to your `PATH` (e.g. in `~/.zshrc`) or symlink it into `~/.local/bin/memcore`.

</details>

### Linux

**Recommended (1 command via [`uv`](https://docs.astral.sh/uv/)):**

```sh
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

<details>
<summary>Or install with built-in Python 3.11+ (<code>venv</code> + <code>pip</code>, no extra tools)</summary>

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
"$HOME/.memcore-venv/bin/memcore" --help
```

Add `"$HOME/.memcore-venv/bin"` to your `PATH` (e.g. in `~/.bashrc` or `~/.zshrc`), or symlink `memcore` into `~/.local/bin/memcore`. On Debian/Ubuntu, install `python3-venv` first if `venv` is missing.

</details>

### Windows (PowerShell)

**Recommended (1 command via [`uv`](https://docs.astral.sh/uv/)):**

```powershell
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

<details>
<summary>Or install with built-in Python 3.11+ (<code>venv</code> + <code>pip</code>, no extra tools)</summary>

```powershell
py -3.11 -m venv "$env:USERPROFILE\.memcore-venv"
& "$env:USERPROFILE\.memcore-venv\Scripts\pip.exe" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
& "$env:USERPROFILE\.memcore-venv\Scripts\memcore.exe" --help
```

Activate the environment whenever you open PowerShell (`& "$env:USERPROFILE\.memcore-venv\Scripts\Activate.ps1"`), or add `%USERPROFILE%\.memcore-venv\Scripts` to your user `PATH`.

</details>

Verify the installation on any platform:

```sh
memcore --help
```

Need `pipx`, optional local ONNX vector dependencies (`[daemon]`), source builds, upgrading, or platform troubleshooting? See the **[Multi-Platform Installation Guide](docs/install.md)**.

---

## 3-Minute Quick Start

When installed, MemCore uses **`~/MemCore`** by default (`%USERPROFILE%\MemCore` on Windows). You never need to repeat `--vault` unless you choose a custom directory or set `MEMCORE_VAULT`.

### Step 1: See it work locally (1 minute, zero AI config changes)

**1. Create your local vault** (all four optional automations start safely off):

```sh
memcore setup --non-interactive
```

**2. Save your first memory and search it right away:**

```sh
memcore remember "Lead with conclusions and runnable commands; keep diffs small and reversible." --title "Review style" --type preference
memcore search "reversible"
```

Example output:

```text
✓ Memory saved and indexed
  ID    : 20261228-u7b09b6e584f0
  File  : observations/2026-12-28.md (preference)
  Title : Review style
  Fact  : Lead with conclusions and runnable commands; keep diffs small and reversible.

Mode: explicit (bm25_fallback, 2.44ms) · Hits: 1
  1. [2026-12-28 · preference · 0.20] [Review style] Lead with conclusions and runnable commands; keep diffs small and reversible.  #20261228-u7b09b6e584f0
```

Open `~/MemCore/observations/2026-12-28.md` and you will see plain, human-readable Markdown:

```markdown
# 2026-12-28 观察记录

## 今日样本
1. **Review style** Lead with conclusions and runnable commands; keep diffs small and reversible. <!-- mem:id=20261228-u7b09b6e584f0 type=preference src=manual:user -->
```

**3. Open the local Web Workbench** (binds strictly to `127.0.0.1`, requires zero Node.js):

```sh
memcore ui
```

Your browser opens automatically. Browse memories in the 3D Orbit or Overview Grid, jot new facts from the top capsule, review your profile (`PROFILE.md`), or preview and safely retract/restore any record.

---

### Step 2: Connect your AI coding agents

**1. Preview wiring and run a zero-risk sandbox recall test** (modifies nothing on disk):

```sh
memcore onboard --dry-run --verify-recall --print-mcp
```

```text
✓ Client onboarding complete (dry_run)
  Changed files: 4
  Scheduler target: daemon
  Sandbox recall check: PASS (0.041s)
  MCP snippet ready (pass --json for raw JSON)
```

**2. Connect the client(s) you use** (`antigravity`, `claude`, `codex`):

```sh
memcore onboard --clients claude,codex --scheduler none
```

**3. Verify in a real conversation:**

1. Restart your AI client (if you connected **Codex**, approve the two MemCore hooks on restart).
2. Run a quick local health check:
   ```sh
   memcore doctor --no-daemon
   ```
3. Start a new chat and ask: *"What do you remember about my review style?"* — your saved preference is recalled directly from `~/MemCore`.

For per-client details, **Hook auto-recall vs. MCP tools**, exact MCP JSON generation (`--print-mcp --json`), and Codex checklists, read **[Connecting AI Coding Agents](docs/clients.md)**.

---

## What to Configure Next

MemCore grows with you in clear, independent stages. Every optional capability starts **off** in `state/memcore.toml` until you explicitly opt in:

| Stage | Goal | Default | Where to go next |
| --- | --- | --- | --- |
| **0 · Core Vault** | Plain Markdown memory + fast FTS5 search + local Web UI | **On** | Already working above |
| **1 · AI Clients** | Wire Hooks (auto-recall) and/or MCP tools into Antigravity, Claude Code, Codex | Opt-in | **[AI Clients Guide](docs/clients.md)** |
| **2 · Semantic Search** | Offline local ONNX BGE vector search (`[daemon]`, zero cloud calls) | Off | **[Advanced Configuration](docs/advanced.md#1-local-semantic-search-onnx-bge)** |
| **3 · Auto-Distill & Schedules** | Continuous session capture, LLM distillation, one-time history import, OS schedulers (`launchd` / `systemd` / Task Scheduler) | Off | **[Advanced Configuration](docs/advanced.md#2-continuous-capture-and-llm-distillation)** |
| **4 · Backup & Privacy** | Git auto-commit/push, privacy skip phrases (`#私密`, `#不记`), soft-retract/undo, lossless `rebuild` | Off | **[Advanced Configuration](docs/advanced.md#5-git-auto-backup-and-privacy-controls)** |
| **Deep Dive** | Markdown SSOT schema, dual-SQLite isolation, local UI security boundary, contributing | — | **[Architecture & Development](docs/architecture.md)** |

---

## Documentation

- **[Multi-Platform Installation Guide](docs/install.md)** — macOS, Linux, Windows setup, `uv` / `pipx` / `venv`, `[daemon]` extra, upgrades, and troubleshooting.
- **[Connecting AI Coding Agents](docs/clients.md)** — Antigravity, Claude Code, Codex hooks, MCP stdio setup, and verification checklist.
- **[Advanced Configuration](docs/advanced.md)** — Optional ONNX embeddings, session capture, LLM distillation, history import, OS schedulers, and Git backup.
- **[Architecture & Development](docs/architecture.md)** — Markdown SSOT layout, dual-SQLite design, retrieval modes, security boundaries, and local testing.

---

## License

Released under the [MIT License](LICENSE).
