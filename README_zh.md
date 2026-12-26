# MemCore

[English](README.md) · 0.5.0 · Python 3.11+ · [MIT](LICENSE)

MemCore 给编程助手提供一个本地记忆库。Antigravity、Claude Code 和 Codex 可以通过 Hook 读取同一份上下文。你可以在浏览器里审核画像提案、查看记忆的来源和时间线，或撤回一条记录。

## 从空库开始

在源码根目录、已激活的虚拟环境中执行以下命令。示例使用 POSIX shell，Windows 上可将 `"$vault"` 换成自己的库目录。请将库放在代码仓库之外。

```sh
python -m pip install --no-deps .
vault="$HOME/MemCore"
memcore init --vault "$vault" --non-interactive
memcore onboard --vault "$vault" --dry-run --verify-recall --print-mcp
memcore doctor --vault "$vault" --no-daemon
```

`--verify-recall` 在临时库写入合成事实，再由三个客户端的 Hook 读回。`--dry-run` 只预览接入改动。确认命令、解释器和库路径后，可用 `memcore onboard --vault "$vault" --clients codex --scheduler none` 写入所选客户端配置。重启客户端并核对 Hook 信任状态。

按需分别运行以下入口。看板和 MCP 各占用一个前台进程。

```sh
memcore ui --vault "$vault" --no-daemon
memcore mcp --vault "$vault" --no-daemon
memcore import --vault "$vault" --sources claude,codex --since-days 7
```

看板仅监听本机随机端口，启动链接只可兑换一次，请勿转发。MCP 通过标准输入输出通信，客户端配置可取自 `--print-mcp`。导入命令会读取指定来源的本地历史，默认只预览。加 `--apply` 需已明确授权提炼，执行后推进共享游标，不改变持续采集策略。

## 数据与召回

- Markdown 是记忆正文的事实源。画像在 `PROFILE.md`，观察记录在 `observations/`，`working.md` 根据近期状态生成。保留 `state/` 中的结构化状态和版本记录。
- `.index/index.sqlite` 保存可重建的全文和向量索引。`.index/runtime.sqlite` 保存采集游标、运行记录和召回日志，不能靠重建索引恢复。备份时应区分两者。
- Layer 0–5 先检查隐私和上下文，再用全文 BM25、实体与工作区线索查找候选。可选的本地 ONNX 服务（embed-daemon）加入向量召回和排序。策略过滤先于可选精排，最后去重并生成注入文本。核心包可独立做全文检索。用 `memcore explain "查询内容" --vault "$vault" --no-daemon` 查看决策。

## 四项授权与隐私

新库默认关闭以下四项。已有配置会保留，迁移旧库前请检查 `state/memcore.toml`。不要用 `init --force` 切换开关，它也会重置画像和近期状态。

| 能力 | 如何开启 |
| --- | --- |
| 向量模型 | 选择 `--model-source offline --model-dir DIR`，或明确选择联网来源 `hf`、`mirror` |
| 持续采集 | `--enable-ingest --sources claude,codex`，起点默认为现在，可用 `--start-after` 指定含时区时间 |
| 模型提炼 | `--enable-llm --llm-base-url URL --llm-model NAME`，允许向该端点发送筛选后的内容。凭证只配置环境变量名或系统凭证服务名 |
| Git 备份 | 已有仓库分别授权 `--enable-git`、`--git-auto-commit` 和 `--git-auto-push` |

采集按消息时间判断范围，起点包含等时消息。用户消息含 `#私密`、`#不记`、`别记这轮` 或 `不要记这轮` 时，MemCore 跳过这轮召回和记忆，后续回复也排除到下一条用户消息。客户端自身的记录、模型服务和已有备份仍由各自策略管理。

## 可选向量服务与平台

```sh
python -m pip install ".[daemon]"
memcore init --vault "$vault" --model-source offline --model-dir ./model
memcore daemon --vault "$vault"
```

使用 Xenova 的 `bge-small-zh-v1.5` 时，安装器按[内置 SHA256 清单](src/memcore/onboarding/models.py)校验 `model_quantized.onnx` 和 `tokenizer.json`，两者都通过才安装。离线自定义模型的 `--allow-custom-model` 会跳过固定摘要校验。外部插件在本机以当前用户权限运行。只加载已审查、明确声明并在本机独立批准入口与源码摘要的插件。

macOS、Linux、Windows 已有 CI 覆盖核心导入、单测、进程通信和调度模板。当前工作流还在树外验证同一 wheel 的核心与完整安装。launchd、systemd 用户服务和 Windows 任务计划程序只生成模板，`--scheduler install` 写文件，不注册或启动服务。CI 不代表三端原生调度已经实机运行。TCP 回环鉴权无法隔离同一用户下的其他进程。
