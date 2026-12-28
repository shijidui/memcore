<div align="center">

<p>
  <a href="docs/assets/memcore-mark-light.svg#gh-light-mode-only"><img alt="MemCore" src="docs/assets/memcore-mark-light.svg#gh-light-mode-only" width="96" height="96"></a>
  <a href="docs/assets/memcore-mark-dark.svg#gh-dark-mode-only"><img alt="MemCore" src="docs/assets/memcore-mark-dark.svg#gh-dark-mode-only" width="96" height="96"></a>
</p>

<p>
  <a href="docs/assets/memcore-wordmark-light.svg#gh-light-mode-only"><img alt="MemCore" src="docs/assets/memcore-wordmark-light.svg#gh-light-mode-only" height="40"></a>
  <a href="docs/assets/memcore-wordmark-dark.svg#gh-dark-mode-only"><img alt="MemCore" src="docs/assets/memcore-wordmark-dark.svg#gh-dark-mode-only" height="40"></a>
</p>

<p><strong>面向 AI 编程助手的冷静、透明、纯 Markdown 本地记忆本。</strong><br/>
让 <strong>Antigravity</strong>、<strong>Claude Code</strong> 与 <strong>Codex</strong> 共享同一份可读可改的本机长期记忆——<br/>
无需云端账号、零 LLM 密钥即可上手，每一条记忆都看得见、改得了、随时可撤回。</p>

<p>
  <a href="README.md">English</a> ·
  <strong>v0.6.0</strong> ·
  Python 3.11+ ·
  macOS / Linux / Windows ·
  <a href="LICENSE">MIT 许可</a>
</p>

<p>
  <a href="#安装">安装</a> ·
  <a href="#3-分钟快速上手">3 分钟快速上手</a> ·
  <a href="#第-2-步接入-ai-编程助手">接入 AI 助手</a> ·
  <a href="#接下来按需配置什么">后续配置路线</a> ·
  <a href="docs/zh/architecture.md">架构与原理</a>
</p>

</div>

<br/>

<p align="center">
  <a href="docs/assets/ui-home-light.png#gh-light-mode-only"><img alt="MemCore 本地工作台 3D 轨道记忆画廊" src="docs/assets/ui-home-light.png#gh-light-mode-only" width="100%"></a>
  <a href="docs/assets/ui-memories-dark.png#gh-dark-mode-only"><img alt="MemCore 本地工作台 3D 轨道记忆画廊（深色模式）" src="docs/assets/ui-memories-dark.png#gh-dark-mode-only" width="100%"></a>
</p>

---

## 为什么做 MemCore？

日常在 **Claude Code**、**Codex** 和 **Antigravity** 之间切换时，你不得不一遍遍重复自己的沟通偏好、工程红线和项目约定；而平台自带的云端记忆往往是黑盒——你看不到它记了什么、不知道为什么被塞进上下文，记错了也难以干净撤回。

MemCore 把 AI 长期记忆做成一本**只存在你电脑上的个人工程笔记本**：

- **纯 Markdown 就是唯一事实源**：每条记忆都是 `observations/YYYY-MM-DD.md` 里清清楚楚的一行文本，配合 `PROFILE.md` 与 `working.md`，任何编辑器都能直接看和改；`.index/index.sqlite` 只是派生索引，随时可以无损重建。
- **AI 记住了什么一眼可见，随时安全撤回**：软撤回只在原 Markdown 行做状态标记（绝不删行），先预览影响范围再执行，在 `memcore ui` 里一键就能恢复。
- **不确定的匹配绝不装确定**：主动搜索时如果只找到相近版本（例如搜 `AtlasDB v2.5` 而记忆里只有 `v2.4`），工作台和 CLI 会明确给出「未确认参考提示」，绝不糊弄。
- **零 LLM 密钥开箱即用，进阶能力默认全关**：安装后即可零依赖运行记录、搜索与本地 Web 工作台；本地语义向量、持续会话采集、大模型自动提炼与 Git 自动备份在新库上全部默认**关闭**，按需逐项开启。

<p align="center">
  <a href="docs/assets/ui-memories-light.png#gh-light-mode-only"><img alt="MemCore 显式搜索展示 AtlasDB v2.5 与 v2.4 的未确认参考透明提示" src="docs/assets/ui-memories-light.png#gh-light-mode-only" width="92%"></a>
  <a href="docs/assets/ui-search-dark.png#gh-dark-mode-only"><img alt="MemCore 显式搜索展示 AtlasDB v2.5 与 v2.4 的未确认参考透明提示（深色模式）" src="docs/assets/ui-search-dark.png#gh-dark-mode-only" width="92%"></a>
</p>
<p align="center">
  <sub>主动搜索 <code>AtlasDB v2.5</code> 时，命中相近的 <code>v2.4</code> 约束并清晰标出「Related reference — match unconfirmed」。</sub>
</p>

---

## 安装

> [!IMPORTANT]
> **请勿执行 `pip install memcore`。** PyPI 上的 `memcore` 同名包属于其他作者，并非本项目。请直接通过下方官方 GitHub Release wheel 安装（纯 Python 3.11+、零第三方依赖、已内置 Web 工作台静态资源）。

### macOS

**推荐（使用 [`uv`](https://docs.astral.sh/uv/) 一行安装——自动建隔离环境并把 `memcore` 加入 `PATH`）：**

```sh
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

<details>
<summary>或仅用系统自带 Python 3.11+ 安装（<code>venv</code> + <code>pip</code>，无需额外工具）</summary>

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
"$HOME/.memcore-venv/bin/memcore" --help
```

想在任意终端直接输入 `memcore`，将 `"$HOME/.memcore-venv/bin"` 加入 `~/.zshrc` 的 `PATH`，或软链到 `~/.local/bin/memcore` 即可。

</details>

### Linux

**推荐（使用 [`uv`](https://docs.astral.sh/uv/) 一行安装）：**

```sh
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

<details>
<summary>或仅用系统自带 Python 3.11+ 安装（<code>venv</code> + <code>pip</code>，无需额外工具）</summary>

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
"$HOME/.memcore-venv/bin/memcore" --help
```

将 `"$HOME/.memcore-venv/bin"` 加入 `~/.bashrc` 或 `~/.zshrc` 的 `PATH`，或软链到 `~/.local/bin/memcore`。Debian / Ubuntu 如提示缺少 `venv`，先安装 `python3-venv`。

</details>

### Windows（PowerShell）

**推荐（使用 [`uv`](https://docs.astral.sh/uv/) 一行安装）：**

```powershell
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

<details>
<summary>或仅用系统自带 Python 3.11+ 安装（<code>venv</code> + <code>pip</code>，无需额外工具）</summary>

```powershell
py -3.11 -m venv "$env:USERPROFILE\.memcore-venv"
& "$env:USERPROFILE\.memcore-venv\Scripts\pip.exe" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
& "$env:USERPROFILE\.memcore-venv\Scripts\memcore.exe" --help
```

每次打开 PowerShell 时可激活环境（`& "$env:USERPROFILE\.memcore-venv\Scripts\Activate.ps1"`），或将 `%USERPROFILE%\.memcore-venv\Scripts` 加入用户 `PATH`。

</details>

任意平台验证安装成功：

```sh
memcore --help
```

需要 `pipx` 安装、加装本地语义向量 `[daemon]` 依赖、源码构建、版本升级或常见报错排查，请看 **[多平台安装与排障指南](docs/zh/install.md)**。

---

## 3 分钟快速上手

安装后，MemCore 默认将记忆库存放在 **`~/MemCore`**（Windows 为 `%USERPROFILE%\MemCore`）。平时无需反复写 `--vault`，需要自定义目录时再用 `--vault` 或环境变量 `MEMCORE_VAULT` 覆盖。

### 第 1 步：先在本地跑通闭环（1 分钟，零 API Key，不改任何 AI 配置）

**1. 初始化本地记忆库**（四项进阶自动化全部安全默认关闭）：

```sh
memcore setup --non-interactive
```

**2. 记下第一条偏好，并立刻搜索出来：**

```sh
memcore remember "偏好结论先行、附可复跑命令；改代码坚持小步可回滚。" --title "沟通偏好" --type preference
memcore search "可复跑命令"
```

终端真实输出示例：

```text
✓ 已保存并同步索引
  ID    : 20261228-uc4e23475c6f1
  文件  : observations/2026-12-28.md (preference)
  标题  : 沟通偏好
  内容  : 偏好结论先行、附可复跑命令；改代码坚持小步可回滚。

检索模式: explicit (bm25_fallback, 3.15ms) · 命中: 1
  1. [2026-12-28 · preference · 0.85] [沟通偏好] 偏好结论先行、附可复跑命令；改代码坚持小步可回滚。  #20261228-uc4e23475c6f1
```

打开 `~/MemCore/observations/2026-12-28.md`，你会看到这就是一份干干净净的纯文本 Markdown：

```markdown
# 2026-12-28 观察记录

## 今日样本
1. **沟通偏好** 偏好结论先行、附可复跑命令；改代码坚持小步可回滚。 <!-- mem:id=20261228-uc4e23475c6f1 type=preference src=manual:user -->
```

**3. 打开本地 Web 工作台**（仅监听 `127.0.0.1`，运行时不需要 Node.js）：

```sh
memcore ui
```

浏览器会自动打开工作台。你可以用 3D 轨道或网格总览查看记忆、在顶部胶囊框随时记录或搜索、编辑个人画像（`PROFILE.md`），或安全预览并撤回/恢复任意条目。

---

### 第 2 步：接入 AI 编程助手

**1. 先做零风险沙盒预演与召回自测**（不修改本机任何文件）：

```sh
memcore onboard --dry-run --verify-recall --print-mcp
```

```text
✓ 客户端与调度配置已处理 (dry_run)
  更新文件数: 4
  调度目标: daemon
  沙盒召回验证: 通过 (0.04s)
  已生成 MCP 配置片段（加 --json 查看完整 JSON）
```

**2. 正式接入你正在用的客户端**（支持 `antigravity`、`claude`、`codex`）：

```sh
memcore onboard --clients claude,codex --scheduler none
```

**3. 在真实对话里确认生效：**

1. 重启对应 AI 客户端（接入 **Codex** 时，重启后在弹窗中确认授权两个 Hook）。
2. 运行一次本地体检：
   ```sh
   memcore doctor --no-daemon
   ```
3. 新开一个对话，直接问它：*「你记得我的沟通偏好吗？」*——刚才记下的规则就会从 `~/MemCore` 被召回。

想了解三端各自改动了哪个配置文件、**Hook 自动召回与 MCP 主动工具的区别**、完整 MCP JSON 片段及 Codex 核对清单，请看 **[接入 AI 编程助手指南](docs/zh/clients.md)**。

---

## 接下来按需配置什么

跑通基础闭环后，你可以按实际需要逐级开启进阶能力。所有可选项在 `state/memcore.toml` 中默认**关闭**：

| 阶段 | 解决什么问题 | 默认状态 | 详细文档 |
| --- | --- | --- | --- |
| **0 · 基础记忆库** | 纯 Markdown 记录 + 毫秒级 FTS5 搜索 + 本地 Web 工作台 | **默认开启** | 已在上方跑通 |
| **1 · 接入 AI 客户端** | 为 Antigravity / Claude Code / Codex 接入 Hook 自动召回或 MCP 工具 | 按需接入 | **[接入 AI 编程助手指南](docs/zh/clients.md)** |
| **2 · 本地语义搜索** | 加装 `[daemon]` + 本地 ONNX BGE 模型，换个说法也能搜到（纯离线） | 关闭 | **[进阶配置指南 · 本地语义向量](docs/zh/advanced.md#1-本地语义搜索onnx-bge)** |
| **3 · 自动提炼与定时任务** | 持续采集对话、LLM 夜间提炼、一次性导入历史会话、三平台定时任务 | 关闭 | **[进阶配置指南 · 自动采集与提炼](docs/zh/advanced.md#2-持续会话采集与-llm-自动提炼)** |
| **4 · 备份与隐私边界** | Git 自动提交/推送、隐私跳过口令（`#私密`/`#不记`）、软撤回与 `rebuild` | 关闭 | **[进阶配置指南 · Git 备份与隐私](docs/zh/advanced.md#5-git-自动备份与隐私边界)** |
| **深入了解** | Markdown 事实源结构、双 SQLite 隔离、工作台安全模型与开发构建 | — | **[系统架构与开发指南](docs/zh/architecture.md)** |

---

## 文档导航

- **[多平台安装与排障指南](docs/zh/install.md)** — macOS / Linux / Windows 安装详解、`uv` / `pipx` / `venv`、`[daemon]` 可选包、升级与常见问题。
- **[接入 AI 编程助手指南](docs/zh/clients.md)** — Antigravity、Claude Code、Codex 接线细节、MCP 配置与实测验证步骤。
- **[进阶配置指南](docs/zh/advanced.md)** — 本地 ONNX 语义向量、持续采集与 LLM 提炼、历史导入、三平台定时任务与 Git 备份。
- **[系统架构与开发指南](docs/zh/architecture.md)** — Markdown 目录结构、双库设计、双模式检索、安全边界与本地单测/前端构建。

---

## 许可协议

本项目采用 [MIT 许可协议](LICENSE)。
