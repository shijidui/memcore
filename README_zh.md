# MemCore

[English](README.md) · **v0.6.0** · Python 3.11+ · [MIT 许可](LICENSE)

**面向 AI 编程助手的本地优先、纯 Markdown 长期记忆库——无需云端服务、零 LLM 密钥即可上手，内置本地 Web 工作台。**

MemCore 为 **Antigravity**、**Claude Code** 和 **Codex** 提供共享的个人长期记忆底座：全部原始事实以人类可读的 Markdown 保存在你的本机目录（`PROFILE.md`、`working.md` 与按日记录的 `observations/YYYY-MM-DD.md`），由可无损重建的本地 SQLite FTS5 + 可选 ONNX 向量索引驱动毫秒级检索。

---

## 本地工作台预览

运行 `memcore ui` 即可打开仅监听本机回环（`127.0.0.1`）的工作台：严格 CSP、三态浅/深色主题、中英文切换，且**运行时不依赖 Node.js**。

| 记忆空间 | 显式搜索与未确认参考提示 |
| --- | --- |
| ![MemCore 记忆空间](docs/assets/ui-home-light.png) | ![MemCore 显式搜索](docs/assets/ui-memories-light.png) |

<details>
<summary>深色主题预览（记忆库工作台）</summary>

![MemCore 深色模式](docs/assets/ui-memories-dark.png)

</details>

---

## 核心设计特点

- **纯 Markdown 是唯一事实源**：每条记忆都是清晰可审阅的 Markdown 文本，`.index/index.sqlite` 只是派生索引，随时可无损重建。
- **零 LLM 冷启动闭环**：安装后直接用 `memcore remember` 记下偏好或项目决定，立刻可查，打开 `memcore ui` 就能浏览、编辑和撤回，无需先配大模型 API。
- **双模式检索解耦（`explicit` 与 `hook`）**：
  - **显式搜索**（`memcore search`、MCP `memory_search`、Web 工作台）：面向主动查询，最大化跨日期、跨维度与双证据召回，不被 Hook 自动注入门禁误杀。
  - **Hook 自动召回**（IDE/终端钩子）：保持克制精准，通用技术提问直接短路，绝不往对话里塞入无关背景。
- **安全可逆**：软撤回只在原 Markdown 行追加撤回标记（绝不删行），先预览下游影响再执行，随时可在「记忆 → 已撤回」或「设置」中一键恢复。
- **四项独立授权默认全关**：持续会话采集、LLM 自动提炼、Git 自动备份与本地向量模型在新库上全部默认关闭，按需显式开启。

---

## 60 秒快速上手

在虚拟环境中安装轻量核心（零重型 ML 依赖）：

```sh
python -m pip install --no-deps .
```

### 1. 初始化记忆库并记下第一条记忆（无需 LLM）

安装态默认使用 `~/MemCore`（随时可通过 `--vault` 或 `MEMCORE_VAULT` 指定其他目录）：

```sh
memcore setup --vault "$HOME/MemCore" --non-interactive --lang zh \
  --first-memory "偏好结论先行、附可复跑命令的简洁沟通方式" \
  --first-title "沟通偏好" --first-type preference
```

### 2. 在终端随手记住与搜索

```sh
memcore remember "所有测试必须运行在隔离临时目录，严禁污染生产库" \
  --title "测试隔离原则" --type hard_constraint --entity atlas_db --vault "$HOME/MemCore" --no-daemon

memcore search "隔离临时目录" --vault "$HOME/MemCore" --no-daemon
```

所有面向用户的 CLI 命令默认输出简洁可读的中文/英文结果（可用 `--lang zh|en` 指定），同时完整保留 `--json` 供脚本与 Agent 调用。

### 3. 打开本地 Web 工作台

```sh
memcore ui --vault "$HOME/MemCore" --no-daemon
```

打开终端输出的一次性本机链接，即可在「记忆 / 画像 / 设置」三个空间里浏览与搜索记忆、按需展开高级调试对比显式搜索与 Hook 模拟、编辑个人画像（`§1, §3–§7`）与近期焦点、核对真实 AI 接入状态，或在「已撤回」视图中直接一键恢复记录。

---

## 系统架构

```mermaid
flowchart LR
    U[用户 / CLI / Web 工作台] -->|remember / edit / forget| MD["Markdown 事实源<br/>PROFILE.md · working.md · observations/"]
    MD -->|四步崩溃安全提交 + WAL=0B| IDX[".index/index.sqlite<br/>FTS5 + 可选本地 BGE 向量"]
    IDX --> RET["双模式检索引擎<br/>显式检索 · Hook 自动召回"]
    RET --> UI["本地 Web 工作台<br/>127.0.0.1 + 严格 CSP"]
    RET --> MCP["MCP 服务 (stdio)<br/>Antigravity · Claude · Codex"]
    RET --> HOOK["轻量客户端 Hook<br/>< 25ms 冷启动"]
```

- **Markdown 事实源**：`PROFILE.md`（经本人确认的核心画像 `§1–§7`、私有规则 `§8`、待核对提案 `§9`）、`working.md`（近期主线）、`observations/YYYY-MM-DD.md`（不可变 `mem_id`、双时态状态与出处）。
- **双库隔离**：`.index/index.sqlite`（可重建的全文与向量索引，同步后自动截断至 `WAL=0B`）与 `.index/runtime.sqlite`（采集游标、运行账本、召回日志、去重窗口）完全分离。

---

## 接入 AI 编程助手

先在独立临时沙盒里预览 Hook 接线并实测三端召回（不改动真实记忆库）：

```sh
memcore onboard --vault "$HOME/MemCore" --dry-run --verify-recall --print-mcp
```

确认无误后按需接入单个或多个客户端（`antigravity`、`claude`、`codex`）：

```sh
memcore onboard --vault "$HOME/MemCore" --clients codex,claude --scheduler none
```

- **MCP 服务（stdio）**：运行 `memcore mcp --vault "$HOME/MemCore"`（可通过 `memcore onboard --vault "$HOME/MemCore" --dry-run --print-mcp --json` 打印完整客户端 JSON 配置）。
- **一键体检**：随时运行 `memcore doctor --vault "$HOME/MemCore" --no-daemon` 检查索引、权限与 Hook 状态。

---

## 可选本地语义向量服务（ONNX BGE）

核心包默认使用 FTS5 词法检索即可开箱运行。如需本地混合语义召回（纯离线，不发外部请求），安装 `[daemon]` 可选依赖：

```sh
python -m pip install ".[daemon]"
memcore init --vault "$HOME/MemCore" --model-source offline --model-dir ./bge-model
memcore daemon --vault "$HOME/MemCore"
```

模型安装器会按固定 SHA-256 清单校验 `bge-small-zh-v1.5` 的 `model_quantized.onnx` 与 `tokenizer.json`（在线下载可用 `--model-source hf` 或 `mirror`，自定义本地 BGE 模型加 `--allow-custom-model`）。

---

## 隐私与四项显式授权

新记忆库在 `state/memcore.toml` 中默认关闭全部四项可选能力：

| 能力 | 默认状态 | 显式授权方式 |
| --- | --- | --- |
| 本地向量模型 | 关闭 | `--model-source offline --model-dir DIR`（或 `hf` / `mirror`） |
| 持续会话采集 | 关闭 | `--enable-ingest --sources claude,codex`（默认仅采集授权时刻之后的消息，也可用 `--start-after` 指定） |
| 模型自动提炼 | 关闭 | `--enable-llm --llm-base-url URL --llm-model NAME`（仅配置密钥环境变量名或系统钥匙串服务名） |
| Git 自动备份 | 关闭 | 在已有仓库中分别授权 `--enable-git`、`--git-auto-commit`、`--git-auto-push` |

- **隐私跳过口令**：包含 `#私密`、`#不记`、`别记这轮` 或 `不要记这轮` 的内容会被自动排除在检索和持久化之外。
- **一次性历史导入**：`memcore import --vault "$HOME/MemCore" --sources claude,codex --since-days 7` 默认仅做只读预览；只有显式传入 `--apply` 且已配置授权模型时才会写入记忆并推进游标。
- **本地工作台安全边界**：仅绑定 `127.0.0.1:0`，严格校验 `Host`/`Origin`/`Sec-Fetch-Site`，一次性启动令牌在页面加载后立即通过 `history.replaceState` 清除，空闲超时自动关闭服务，且系统诊断严格采用白名单脱敏输出（不向浏览器暴露 `origin_url`、本机路径或堆栈）。

---

## 开发与构建

- **Python 单测**：`python -B -m unittest discover -s tests/unit`
- **前端工作台（`ui/`）**：仅修改 `ui/src/` 时需要 Node.js。执行 `cd ui && npm ci && npm run typecheck && npm run build` 即可确定性生成 `src/memcore/ui/static/` 下的三文件包。
- **跨平台 CI**：在 macOS、Linux、Windows 上覆盖 Python 3.11–3.14 的树外核心包与 `[daemon]` wheel 验收，以及独立的前端安全扫描与构建校验任务。
