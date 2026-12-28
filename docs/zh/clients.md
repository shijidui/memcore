# 接入 AI 编程助手指南

[English](../clients.md) · [返回 README](../../README_zh.md)

MemCore 通过两条互补通道接入 **Antigravity**、**Claude Code** 和 **Codex**：

1. **轻量 Hook（自动、低打扰召回）**：会话启动时注入已确认的个人画像（`SessionStart`），提问时保守召回高度相关的背景事实（`PreInvocation` / `UserPromptSubmit`），冷启动 `< 25ms`、零重型 ML 导入。
2. **MCP 服务（stdio，按需主动查询与操作）**：让 AI 在需要时主动跨日期/跨项目检索（`memory_search`）、看演变时间线（`memory_timeline`）、读画像或近期主线（`memory_profile` / `memory_working`）、提交画像更新提案（`memory_propose`），或预览软撤回（`memory_forget`）。

你可以只接 Hook、只接 MCP，也可以两者同时使用。

---

## 1. 先做零风险沙盒预演

在改动任何客户端配置文件之前，先用 `--dry-run --verify-recall` 在独立临时沙盒里完整验证三端召回链路：

```sh
memcore onboard --dry-run --verify-recall --print-mcp
```

这一步不会改动你的真实记忆库，也不会改写任何本机配置。看到 `沙盒召回验证: 通过` 再正式接线。

---

## 2. 一键接入客户端 Hook

通过 `--clients` 指定要接入的客户端（逗号分隔）：

```sh
# 示例：接入 Claude Code 与 Codex（暂不安装后台定时任务）
memcore onboard --clients claude,codex --scheduler none

# 或一次接入全部三个客户端
memcore onboard --clients antigravity,claude,codex --scheduler none
```

### `memcore onboard` 具体会改哪些文件？

MemCore 只会精确合并对应的 Hook 配置段，绝不破坏文件中的其他设置；拒绝写入符号链接，并在检测到并发改动时自动原子回滚：

| 客户端 | 更新的配置文件 | 注册的 Hook 事件 |
| --- | --- | --- |
| **Antigravity** | `~/.gemini/config/plugins/memcore/hooks.json`（及 `plugin.json`） | `SessionStart`、`PreInvocation` |
| **Claude Code** | `~/.claude/settings.json`（仅 `hooks` 字段） | `SessionStart`、`UserPromptSubmit` |
| **Codex** | `~/.codex/hooks.json` | `SessionStart`、`UserPromptSubmit` |

在 Windows 下，`~` 对应 `%USERPROFILE%`。

---

## 3. 各客户端实测核对清单

### Claude Code

1. 执行 `memcore onboard --clients claude --scheduler none` 后，重启 Claude Code。
2. 新开一个会话，直接询问刚才记下的事实或偏好（例如：*「你记得我的沟通偏好吗？」*）。
3. 运行 `memcore doctor --no-daemon`，确认 Hook 检查项为 `PASS`。

### Codex

执行 `memcore onboard --clients codex --scheduler none` 后，请按顺序核对：

1. 重启 Codex，在客户端提示中确认并授权两个 MemCore Hook 命令。
2. 核对 `~/.codex/config.toml` 中已启用 `[hooks.state]`。
3. 为避免 Codex 自带记忆与 MemCore 互相重复注入，建议确认 `~/.codex/config.toml` 中关闭了双重记忆：
   ```toml
   [features]
   memories = false

   [memories]
   use_memories = false
   ```
4. 新开对话确认 `SessionStart` 正常触发，再问一条已知事实，核对 `UserPromptSubmit` 实际召回了对应内容。

### Antigravity

1. 执行 `memcore onboard --clients antigravity --scheduler none`。
2. 确认 Antigravity 已启用 `memcore` 插件，新建对话。
3. 提问测试已存记忆是否正常召回，并运行 `memcore doctor --no-daemon` 复核。

---

## 4. 接入 MCP 服务（stdio）

希望 AI 能主动调用工具搜索历史记忆、查看时间线或提交画像提案时，生成绑定当前安装态 Python 解释器和记忆库路径的精确 JSON 片段：

```sh
memcore onboard --dry-run --print-mcp --json
```

输出中的 `mcp` 字段结构如下：

```json
{
  "mcpServers": {
    "memcore": {
      "command": "<你的-memcore-虚拟环境-python-路径>",
      "args": ["-I", "-B", "-m", "memcore.cli", "mcp", "--vault", "<你的记忆库路径>"]
    }
  }
}
```

将 `memcore` 配置项粘贴到客户端的 MCP 服务器配置中并重启即可。

### 暴露的 MCP 工具与只读资源

| 名称 | 类型 | 用途 |
| --- | --- | --- |
| `memory_search` | 只读工具 | 显式搜索记忆（`top_k` 1–10，默认 3），支持未确认匹配提示 |
| `memory_timeline` | 只读工具 | 按 `mem_id`、`entity` 或关键词回溯记忆演变时间线 |
| `memory_profile` | 只读工具 | 读取 `PROFILE.md` `§1–§7` 与待核对提案 |
| `memory_working` | 只读工具 | 读取 `working.md` 与当前活跃焦点 |
| `memory_propose` | 写入工具 | 向 `PROFILE.md §9` 提交待人工审核的画像提案 |
| `memory_forget` | 受控工具 | 软撤回预览；默认关闭，仅在 `state/memcore.toml` 显式设 `mcp.allow_forget = true` 时启用 |
| `memcore://profile` | 只读资源 | 经本人确认的个人画像只读视图 |
| `memcore://working` | 只读资源 | 当前工作焦点只读视图 |

---

## 5. 一键体检与召回解释

随时运行体检命令（未安装可选 `[daemon]` 向量服务时加 `--no-daemon`）：

```sh
memcore doctor --no-daemon
```

想知道某条提问**为什么命中或为什么被跳过**，可以用 `explain` 对比两种检索模式：

```sh
# 对比克制的 Hook 自动召回 与 最大召回的显式搜索
memcore explain --mode hook "Python 列表怎么去重？"
memcore explain --mode explicit "AtlasDB v2.5"
```

---

**下一步**：想开启本地离线语义向量、自动会话提炼、三平台定时任务或 Git 自动备份？继续阅读 **[进阶配置指南](advanced.md)**。
