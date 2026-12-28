# Advanced Configuration

[简体中文](zh/advanced.md) · [Back to README](../README.md)

Every new MemCore vault starts in **fail-closed core mode**: plain Markdown storage, fast FTS5 lexical search, and the local Web Workbench work immediately, while all four optional capabilities stay **off** in `state/memcore.toml`:

| Capability | Default | Enable explicitly via |
| --- | --- | --- |
| Local ONNX embeddings | Off | `--model-source offline \| hf \| mirror` |
| Continuous session capture | Off | `--enable-ingest --sources ...` |
| LLM distillation | Off | `--enable-llm --llm-base-url ... --llm-model ...` |
| Git auto-backup | Off | `--enable-git --git-auto-commit` (and optional `--git-auto-push`) |

Enable only the layers you want, in any order.

---

## 1. Local Semantic Search (ONNX BGE)

Core MemCore uses SQLite FTS5 lexical search. Adding the optional `[daemon]` extra enables **offline hybrid lexical + vector retrieval** using a quantized local BGE model (`bge-small-zh-v1.5`, zero cloud calls).

### Step 1: Install the `[daemon]` extra

See **[Installation Guide — Optional `[daemon]` Extra](install.md#optional-installing-local-semantic-vector-support-daemon)**.

### Step 2: Install or point to the BGE model

The installer verifies `model_quantized.onnx` and `tokenizer.json` against pinned SHA-256 checksums:

```sh
# Option A: download from Hugging Face
memcore init --model-source hf

# Option B: download via Hugging Face mirror
memcore init --model-source mirror

# Option C: install from a pre-downloaded local folder (fully offline)
memcore init --model-source offline --model-dir ./bge-model
```

To use a custom BGE-compatible ONNX CLS-pooling model, add `--allow-custom-model`.

### Step 3: Start the local embedding daemon

```sh
memcore daemon
```

Once running, `memcore search`, `memcore ui`, MCP tools, and client hooks automatically upgrade from lexical fallback to hybrid semantic retrieval. Run `memcore doctor` (without `--no-daemon`) to verify daemon health.

---

## 2. Continuous Capture and LLM Distillation

If you want MemCore to automatically read new AI coding sessions and distill durable preferences, constraints, and project decisions into `observations/` and `working.md`, authorize **capture** and **LLM distillation** explicitly.

MemCore never stores raw API keys in config files — it reads the key only from a named environment variable (default `MEMCORE_API_KEY`) or an OS keychain service name.

```sh
# Configure capture boundary (starts from now by default) and an OpenAI-compatible endpoint
memcore init \
  --enable-ingest --sources claude,codex \
  --enable-llm --llm-base-url https://api.example.com/v1 --llm-model your-model-name \
  --llm-api-key-env MEMCORE_API_KEY
```

- Supported `--sources`: `agy`, `claude`, `codex`, `dsh`, `gemini` (comma-separated).
- By default, `--start-after` is set to the current timezone-aware timestamp so older unreviewed sessions are never retroactively uploaded.
- Run a single distillation cycle manually anytime:
  ```sh
  memcore nightly
  ```
- Review and accept/reject any profile suggestions generated in `PROFILE.md §9` from `memcore ui` (**Profile** tab) or `memcore profile --help`.

---

## 3. One-Time History Import (Preview First)

To import past sessions without turning on continuous capture, use `memcore import`. It defaults to a **read-only preview** (zero writes, zero LLM calls):

```sh
# 1. Preview how many sessions and tokens would be scanned (last 7 days)
memcore import --sources claude,codex --since-days 7

# 2. Apply explicitly after reviewing the estimate (requires an authorized LLM config)
memcore import --sources claude,codex --since-days 7 --apply
```

Useful guardrails: `--after <ISO-8601-with-tz>`, `--max-batches`, `--max-chars`, `--daily-token-limit`.

---

## 4. Background OS Schedulers (macOS, Linux, Windows)

MemCore generates native background service templates for all three operating systems without automatically starting services behind your back.

Preview templates first:

```sh
# Auto-detects current OS, or pass --platform macos | linux | windows
memcore onboard --clients "" --scheduler print
```

Install the template files into the platform's standard user directory:

```sh
memcore onboard --clients "" --scheduler install
```

| Platform | Target directory | Generated artifacts | How to enable |
| --- | --- | --- | --- |
| **macOS** | `~/Library/LaunchAgents/` | `*.plist` (`launchd`) | `launchctl bootstrap "gui/$(id -u)" <plist-path>` |
| **Linux** | `~/.config/systemd/user/` | `memcore-daemon.service`, `memcore-nightly.service`, `memcore-nightly.timer` | `systemctl --user daemon-reload && systemctl --user enable --now memcore-daemon.service` (and `memcore-nightly.timer` if nightly capture is enabled) |
| **Windows** | `%USERPROFILE%\AppData\Local\MemCore\tasks\` | Task Scheduler `.xml` files | Import via Task Scheduler UI or `schtasks /Create /TN "MemCore Daemon" /XML "<xml-path>"` |

Use `--scheduler-target daemon`, `nightly`, or `all` to pick which services to generate.

---

## 5. Git Auto-Backup and Privacy Controls

### Git auto-backup

Initialize a private Git repo inside your vault first (`git -C ~/MemCore init`), then opt in:

```sh
# Local auto-commit only (no push)
memcore init --enable-git --git-auto-commit

# Local auto-commit + push to your configured private remote
memcore init --enable-git --git-auto-commit --git-auto-push
```

### Privacy skip phrases

Any prompt or turn containing any of these markers is automatically excluded from both retrieval and persistence:

- `#私密`
- `#不记`
- `别记这轮`
- `不要记这轮`

### Soft retraction, undo, and lossless index rebuild

MemCore never deletes lines from your Markdown history when retracting a memory:

```sh
# Preview downstream impact before retracting
memcore forget <mem_id> --impact-only

# Soft-retract and get a reversible transaction ID
memcore forget <mem_id> --reason "Superseded by new architecture"

# Restore anytime (CLI or Web UI → Memories → Retracted)
memcore undo <tx_id>

# Rebuild .index/index.sqlite completely from plain Markdown files
memcore rebuild --no-daemon
```

Enforce private directory/file permissions (`0700`/`0600` on POSIX, private ACL on Windows):

```sh
memcore chmod
```

---

**Next:** Curious how the Markdown source of truth, dual-SQLite isolation, and local UI security work under the hood? Read **[Architecture & Development](architecture.md)**.
