# MemCore

[简体中文](README_zh.md) · 0.5.0 · Python 3.11+ · [MIT](LICENSE)

MemCore gives coding agents a shared, local memory vault. Antigravity, Claude Code and Codex hooks can retrieve context across sessions. The local dashboard lets you review profile proposals, inspect the timeline and retract records.

## Start with an empty vault

Run these commands in an activated virtual environment at the repository root. The examples use a POSIX shell. On Windows, substitute your vault path for `"$vault"`. Keep the vault outside the checkout.

```sh
python -m pip install --no-deps .
vault="$HOME/MemCore"
memcore init --vault "$vault" --non-interactive
memcore onboard --vault "$vault" --dry-run --verify-recall --print-mcp
memcore doctor --vault "$vault" --no-daemon
```

The preview checks all three hooks against a synthetic fact in a temporary vault. Review the interpreter and paths. To connect one client, run `memcore onboard --vault "$vault" --clients codex --scheduler none`, restart the client and check hook trust.

Run these separately as needed. The dashboard and MCP server each occupy a foreground process.

```sh
memcore ui --vault "$vault" --no-daemon
memcore mcp --vault "$vault" --no-daemon
memcore import --vault "$vault" --sources claude,codex --since-days 7
```

Keep the dashboard's single-use loopback URL private. MCP uses stdio. Get the client configuration from `--print-mcp`. Import reads the selected local history for preview. Only `--apply` with explicit model authorization can extract memories and advance shared cursors. It leaves ongoing collection settings unchanged.

## Storage and retrieval

Markdown is the source of truth for the profile and dated observations in `PROFILE.md` and `observations/`. Structured state in `state/` also drives the generated `working.md`. The full-text and vector index in `.index/index.sqlite` can be rebuilt. Reindexing cannot restore the cursors, runs and recall logs in `.index/runtime.sqlite`.

Layers 0–5 check privacy and context, retrieve BM25, entity and workspace matches, and optionally combine them with vector results from a local ONNX service (embed-daemon). Policy filtering precedes optional reranking and deduplication. The core works with full-text search alone. Inspect a decision with `memcore explain "query" --vault "$vault" --no-daemon`.

## Permissions and privacy

New vaults start with four capabilities disabled. Check `state/memcore.toml` before migrating older vaults. Existing settings persist by default. Avoid `init --force` for permission changes because it also resets the profile and working document.

| Capability | Explicit grant |
| --- | --- |
| Embeddings | Choose `--model-source offline --model-dir DIR` or a network source, `hf` or `mirror` |
| Ongoing collection | `--enable-ingest --sources claude,codex` starts now unless given a timezone-aware `--start-after` |
| Model extraction | `--enable-llm --llm-base-url URL --llm-model NAME` allows filtered content to reach that endpoint. Configure only the environment variable or credential service name |
| Git backup | For an existing repository, grant `--enable-git`, `--git-auto-commit` and `--git-auto-push` separately |

Collection compares individual message times against the inclusive start time. A user turn containing `#私密`, `#不记`, `别记这轮` or `不要记这轮` opts out of MemCore recall and retention. Replies stay excluded until the next user message. This cannot change client logging, provider retention or existing backups.

## Optional embeddings and platform support

```sh
python -m pip install ".[daemon]"
memcore init --vault "$vault" --model-source offline --model-dir ./model
memcore daemon --vault "$vault"
```

The installer checks both `model_quantized.onnx` and `tokenizer.json` for Xenova's `bge-small-zh-v1.5` against a [pinned SHA256 manifest](src/memcore/onboarding/models.py). Offline `--allow-custom-model` bypasses those pins. Plugins run with your account privileges. Review the code, declare the plugin and approve its entry point and source digest locally.

CI covers core imports, unit tests, IPC and scheduler templates on macOS, Linux and Windows. The workflow also checks core and daemon installs of the same wheel outside the checkout. Native launchd, systemd user and Windows Task Scheduler templates still need host testing. `--scheduler install` writes files without registering or starting tasks. Authenticated TCP loopback cannot isolate other processes running as the same user.
