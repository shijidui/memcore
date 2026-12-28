# Connecting AI Coding Agents

[简体中文](zh/clients.md) · [Back to README](../README.md)

MemCore connects to **Antigravity**, **Claude Code**, and **Codex** through two complementary surfaces:

1. **Lightweight Hooks (automatic, low-noise recall)**: Injects your confirmed profile at session start (`SessionStart`) and conservatively recalls relevant memories on prompts (`PreInvocation` / `UserPromptSubmit`) with `< 25ms` cold start and zero heavy ML imports.
2. **MCP Server over stdio (on-demand tools & resources)**: Lets the agent actively search across dates and projects (`memory_search`), inspect timelines (`memory_timeline`), read your profile or active focus (`memory_profile`, `memory_working`), propose profile updates (`memory_propose`), or preview soft retraction (`memory_forget`).

You can use Hooks alone, MCP alone, or both together.

---

## 1. Safe Dry-Run & Sandbox Recall Verification

Before modifying any client settings file, run a read-only preview + synthetic sandbox recall test across all three client protocols:

```sh
memcore onboard --dry-run --verify-recall --print-mcp
```

This creates a temporary sandbox vault in memory/tempdir, verifies `SessionStart` and prompt recall for `antigravity`, `claude`, and `codex`, and leaves your real vault and home config untouched.

---

## 2. Wire Client Hooks Automatically

Connect one or more clients with `--clients`:

```sh
# Example: connect Claude Code and Codex (without creating background OS schedules yet)
memcore onboard --clients claude,codex --scheduler none

# Or connect all three supported clients
memcore onboard --clients antigravity,claude,codex --scheduler none
```

### What files `memcore onboard` touches

MemCore only splices its own hook section into each JSON file, leaves unrelated settings untouched, refuses symlinks, and rolls back atomically if a concurrent edit is detected:

| Client | Config file updated | Hook events registered |
| --- | --- | --- |
| **Antigravity** | `~/.gemini/config/plugins/memcore/hooks.json` (+ `plugin.json`) | `SessionStart`, `PreInvocation` |
| **Claude Code** | `~/.claude/settings.json` (`hooks` section only) | `SessionStart`, `UserPromptSubmit` |
| **Codex** | `~/.codex/hooks.json` | `SessionStart`, `UserPromptSubmit` |

On Windows, `~` resolves to `%USERPROFILE%`.

---

## 3. Client-Specific Verification Checklists

### Claude Code

1. Restart Claude Code after running `memcore onboard --clients claude --scheduler none`.
2. Start a new session and ask about a memory you saved (e.g., *"What do you remember about my review style?"*).
3. Run `memcore doctor --no-daemon` to confirm hook wiring reports `PASS`.

### Codex

After running `memcore onboard --clients codex --scheduler none`:

1. Restart Codex and approve the two MemCore hook commands when prompted.
2. Verify `[hooks.state]` is enabled in `~/.codex/config.toml`.
3. To avoid competing memory systems injecting duplicate context, check that Codex native memory is disabled in `~/.codex/config.toml`:
   ```toml
   [features]
   memories = false

   [memories]
   use_memories = false
   ```
4. Open a fresh Codex thread, confirm `SessionStart` runs cleanly, and test a prompt that asks about a saved memory.

### Antigravity

1. Run `memcore onboard --clients antigravity --scheduler none`.
2. Confirm the `memcore` plugin is enabled in Antigravity and start a new conversation.
3. Ask about a saved preference or project rule; verify recall succeeds and run `memcore doctor --no-daemon`.

---

## 4. Connecting via MCP (stdio)

If you want your AI client to explicitly search memories, read timelines, or submit profile proposals on demand, generate the exact MCP JSON snippet pinned to your installed Python interpreter and vault path:

```sh
memcore onboard --dry-run --print-mcp --json
```

The `mcp` field in the JSON output looks like:

```json
{
  "mcpServers": {
    "memcore": {
      "command": "<path-to-your-memcore-venv-python>",
      "args": ["-I", "-B", "-m", "memcore.cli", "mcp", "--vault", "<path-to-your-vault>"]
    }
  }
}
```

Paste the `memcore` entry into your client's MCP server configuration and restart the client.

### Exposed MCP tools & read-only resources

| Name | Kind | Purpose |
| --- | --- | --- |
| `memory_search` | Tool (read-only) | Explicit search across memories (`top_k` 1–10, default 3) with unconfirmed-match notices |
| `memory_timeline` | Tool (read-only) | Filter chronological history by `mem_id`, `entity`, or `query` |
| `memory_profile` | Tool (read-only) | Read `PROFILE.md` sections `§1–§7` and pending proposals |
| `memory_working` | Tool (read-only) | Read `working.md` and active focus items |
| `memory_propose` | Tool (write) | Submit a proposed profile update to `§9` for human approval |
| `memory_forget` | Tool (guarded) | Preview soft retraction; disabled by default unless `mcp.allow_forget = true` in `state/memcore.toml` |
| `memcore://profile` | Resource | Read-only confirmed profile projection |
| `memcore://working` | Resource | Read-only active focus projection |

---

## 5. Health Check & Diagnostics

Run diagnostics anytime (pass `--no-daemon` on core-only installs without the optional ONNX vector daemon):

```sh
memcore doctor --no-daemon
```

Want to inspect **why** a query matched or was skipped in either mode?

```sh
# Compare conservative hook auto-recall vs. recall-first explicit search
memcore explain --mode hook "how do I format a Python list?"
memcore explain --mode explicit "AtlasDB v2.5"
```

---

**Next:** Ready for offline semantic vector search, automated session distillation, OS schedulers, or Git backup? Continue to **[Advanced Configuration](advanced.md)**.
