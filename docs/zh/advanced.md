# 进阶配置指南

[English](../advanced.md) · [返回 README](../../README_zh.md)

每个新建的 MemCore 记忆库都默认处于**安全默认关闭（fail-closed）核心模式**：纯 Markdown 存储、FTS5 词法搜索和本地 Web 工作台开箱即用，而以下四项进阶能力在 `state/memcore.toml` 中全部默认**关闭**：

| 进阶能力 | 默认状态 | 显式开启参数 |
| --- | --- | --- |
| 本地 ONNX 语义向量 | 关闭 | `--model-source offline \| hf \| mirror` |
| 持续会话采集 | 关闭 | `--enable-ingest --sources ...` |
| 大模型自动提炼 | 关闭 | `--enable-llm --llm-base-url ... --llm-model ...` |
| Git 自动备份 | 关闭 | `--enable-git --git-auto-commit`（可选 `--git-auto-push`） |

你可以按需逐项开启，互不强绑定。

---

## 1. 本地语义搜索（ONNX BGE）

核心包默认使用 SQLite FTS5 词法检索。加装可选的 `[daemon]` 依赖后，可以开启**纯离线混合语义检索**（本地量化 `bge-small-zh-v1.5` 模型，不向外部发请求），解决“换个说法也能搜到”的问题。

### 第 1 步：加装 `[daemon]` 依赖

按 **[多平台安装指南 · 可选 `[daemon]` 依赖](install.md#可选加装本地语义向量依赖daemon)** 为当前环境安装 `numpy`、`onnxruntime` 和 `tokenizers`。

### 第 2 步：安装或指定本地 BGE 模型

安装器会按固定 SHA-256 校验 `model_quantized.onnx` 和 `tokenizer.json`：

```sh
# 方式 A：从 Hugging Face 下载
memcore init --model-source hf

# 方式 B：通过 Hugging Face 镜像下载
memcore init --model-source mirror

# 方式 C：指向已提前下载好的本地模型目录（纯离线）
memcore init --model-source offline --model-dir ./bge-model
```

如需使用自定义兼容 BGE CLS 池化的本地 ONNX 模型，附加 `--allow-custom-model`。

### 第 3 步：启动本地向量服务

```sh
memcore daemon
```

服务启动后，`memcore search`、`memcore ui`、MCP 工具和客户端 Hook 会自动从纯词法兜底升级为混合语义召回。此时运行 `memcore doctor`（不加 `--no-daemon`）即可核对服务状态。

---

## 2. 持续会话采集与 LLM 自动提炼

如果你想让 MemCore 自动读取新的 AI 编程对话，并把稳定的偏好、约束与项目决策提炼进 `observations/` 和 `working.md`，可以显式授权**采集**与**提炼模型**。

MemCore 绝不在配置文件中存明文 API Key——配置里只写密钥环境变量名（默认 `MEMCORE_API_KEY`）或操作系统钥匙串服务名。

```sh
# 授权会话采集（默认仅从当前时刻起采集）并配置 OpenAI 兼容接口
memcore init \
  --enable-ingest --sources claude,codex \
  --enable-llm --llm-base-url https://api.example.com/v1 --llm-model your-model-name \
  --llm-api-key-env MEMCORE_API_KEY
```

- `--sources` 支持：`agy`、`claude`、`codex`、`dsh`、`gemini`（逗号分隔）。
- 默认 `--start-after` 为授权当下的带时区时间戳，绝不会未经确认就把过往历史聊天直接发给模型。
- 随时可手动触发一次夜间提炼流程：
  ```sh
  memcore nightly
  ```
- 自动生成的个人画像建议会进入 `PROFILE.md §9`，打开 `memcore ui`（**Profile / 画像**页）或用 `memcore profile --help` 审核通过或拒绝。

---

## 3. 一次性历史会话导入（先预览、后执行）

不想开持续采集、只想把过去几天的对话一次性整理进记忆库时，使用 `memcore import`。它默认**只读预览**（零写入、零模型调用）：

```sh
# 1. 先预览最近 7 天会扫描多少会话与大致 Token 消耗
memcore import --sources claude,codex --since-days 7

# 2. 确认规模可控后再加 --apply 正式执行（需已配置授权模型）
memcore import --sources claude,codex --since-days 7 --apply
```

常用范围与预算护栏：`--after <带时区ISO时间>`、`--max-batches`、`--max-chars`、`--daily-token-limit`。

---

## 4. 三平台后台定时任务（macOS / Linux / Windows）

MemCore 原生支持生成三大平台的后台常驻（向量 daemon）与夜间定时任务模板，且默认**只生成不擅自拉起服务**。

先预览将要生成的模板内容：

```sh
# 自动识别当前系统，也可用 --platform macos | linux | windows 指定
memcore onboard --clients "" --scheduler print
```

确认无误后写入系统标准用户目录：

```sh
memcore onboard --clients "" --scheduler install
```

| 平台 | 写入目录 | 生成模板 | 启用方式 |
| --- | --- | --- | --- |
| **macOS** | `~/Library/LaunchAgents/` | `*.plist`（`launchd`） | `launchctl bootstrap "gui/$(id -u)" <plist路径>` |
| **Linux** | `~/.config/systemd/user/` | `memcore-daemon.service`、`memcore-nightly.service`、`memcore-nightly.timer` | `systemctl --user daemon-reload && systemctl --user enable --now memcore-daemon.service`（开启夜间提炼时一并启用 `memcore-nightly.timer`） |
| **Windows** | `%USERPROFILE%\AppData\Local\MemCore\tasks\` | 任务计划程序 `.xml` 文件 | 在「任务计划程序」导入，或执行 `schtasks /Create /TN "MemCore Daemon" /XML "<xml路径>"` |

可通过 `--scheduler-target daemon`、`nightly` 或 `all` 指定只生成哪类模板。

---

## 5. Git 自动备份与隐私边界

### Git 自动备份

先在你的记忆库目录初始化私有 Git 仓库（`git -C ~/MemCore init`），再显式开启自动提交或推送：

```sh
# 仅自动本地提交（不推送）
memcore init --enable-git --git-auto-commit

# 自动本地提交并推送到你配置的私有远端
memcore init --enable-git --git-auto-commit --git-auto-push
```

### 隐私跳过口令

任何对话轮次或输入只要包含以下任一标记，就会被自动排除在检索和持久化之外：

- `#私密`
- `#不记`
- `别记这轮`
- `不要记这轮`

### 软撤回、一键恢复与无损重建

撤回记忆时，MemCore 绝不物理删除原 Markdown 行：

```sh
# 先预览该条目关联的下游影响
memcore forget <mem_id> --impact-only

# 执行软撤回并获取可回滚事务 ID
memcore forget <mem_id> --reason "已有新方案替代"

# 随时恢复（终端命令，或在 Web 工作台「记忆 → 已撤回」一键恢复）
memcore undo <tx_id>

# 仅凭纯文本 Markdown 完全无损重建 .index/index.sqlite
memcore rebuild --no-daemon
```

加固记忆库目录与文件最小权限（POSIX `0700`/`0600`，Windows 私有 ACL）：

```sh
memcore chmod
```

---

**下一步**：想了解 Markdown 事实源结构、双 SQLite 隔离、工作台安全模型与本地开发构建？阅读 **[系统架构与开发指南](architecture.md)**。
