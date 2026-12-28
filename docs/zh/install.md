# 多平台安装与排障指南

[English](../install.md) · [返回 README](../../README_zh.md)

MemCore 核心包是纯 Python（**3.11+**）实现，**零第三方运行时依赖**，官方 Release wheel 已内置本地 Web 工作台静态资源（运行时不需要 Node.js）。

> [!IMPORTANT]
> **请勿执行 `pip install memcore`。** PyPI 上的 `memcore` 同名包属于其他作者，并非本项目。请始终从下方官方 GitHub Release wheel 链接或 `https://github.com/shijidui/memcore` 源码安装。

---

## 官方 Release Wheel 链接（`v0.6.0`）

```text
https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

---

## 方式 A（推荐）：使用 `uv`（macOS / Linux / Windows 通用）

[`uv`](https://docs.astral.sh/uv/getting-started/installation/) 会自动创建独立隔离环境、把 `memcore` 放到 `PATH` 中，甚至可以在本机缺少 Python 3.11+ 时自动下载合适版本。

### macOS 与 Linux

```sh
# 如果本机尚未安装 uv，先执行这一行
curl -LsSf https://astral.sh/uv/install.sh | sh

# 安装 MemCore 核心包（零重型 ML 依赖）
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

### Windows（PowerShell）

```powershell
# 如果本机尚未安装 uv，先执行这一行
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# 安装 MemCore 核心包
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

如果刚刚新装了 `uv`，重开一个终端后运行下面命令确认成功：

```sh
memcore --help
```

---

## 方式 B：使用 `pipx`（macOS / Linux / Windows）

如果本机已经装有基于 Python 3.11+ 的 [`pipx`](https://pipx.pypa.io/)：

```sh
pipx install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

---

## 方式 C：仅用系统自带 Python `venv` + `pip`（不装任何额外工具）

如果你不想引入 `uv` 或 `pipx`，确认 `python3 --version`（Windows 为 `py -3.11 --version`）在 **3.11 及以上**即可按平台照做。

### macOS

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

让任意终端都能直接运行 `memcore`（二选一）：

```sh
# 做法 1：软链到 ~/.local/bin（请确认 ~/.local/bin 已在 PATH 中）
mkdir -p "$HOME/.local/bin"
ln -sf "$HOME/.memcore-venv/bin/memcore" "$HOME/.local/bin/memcore"

# 做法 2：直接把虚拟环境的 bin 目录加入 ~/.zshrc
echo 'export PATH="$HOME/.memcore-venv/bin:$PATH"' >> "$HOME/.zshrc"
source "$HOME/.zshrc"
```

### Linux

Debian / Ubuntu 如提示缺少 `venv` 模块，先执行 `sudo apt install python3-venv`：

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
mkdir -p "$HOME/.local/bin"
ln -sf "$HOME/.memcore-venv/bin/memcore" "$HOME/.local/bin/memcore"
```

确保 `$HOME/.local/bin` 在 `~/.bashrc` 或 `~/.zshrc` 的 `PATH` 中，然后运行 `memcore --help` 验证。

### Windows（PowerShell）

```powershell
py -3.11 -m venv "$env:USERPROFILE\.memcore-venv"
& "$env:USERPROFILE\.memcore-venv\Scripts\pip.exe" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

将虚拟环境的 `Scripts` 目录加入用户 `PATH`（PowerShell）：

```powershell
$memcoreBin = "$env:USERPROFILE\.memcore-venv\Scripts"
[Environment]::SetEnvironmentVariable("Path", "$([Environment]::GetEnvironmentVariable('Path', 'User'));$memcoreBin", "User")
```

重新打开一个 PowerShell 窗口，运行 `memcore --help` 即可。

---

## 可选：加装本地语义向量依赖（`[daemon]`）

核心包默认通过 SQLite FTS5 词法检索开箱即用。后续如果想启用**纯离线本地语义混合检索**（`numpy`、`onnxruntime`、`tokenizers`），再加装 `[daemon]` 可选依赖：

**使用 `uv`：**

```sh
uv tool install --force "memcore[daemon] @ https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl"
```

**使用 `venv` + `pip`（macOS / Linux）：**

```sh
"$HOME/.memcore-venv/bin/pip" install "memcore[daemon] @ https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl"
```

**使用 `venv` + `pip`（Windows PowerShell）：**

```powershell
& "$env:USERPROFILE\.memcore-venv\Scripts\pip.exe" install "memcore[daemon] @ https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl"
```

装好依赖后，按 **[进阶配置指南 · 本地语义搜索](advanced.md#1-本地语义搜索onnx-bge)** 下载或指向本地 BGE 模型即可。

---

## 从源码安装（贡献者）

```sh
git clone https://github.com/shijidui/memcore.git
cd memcore
python3 -m venv .venv
.venv/bin/pip install --no-deps .          # 或安装含向量依赖：.venv/bin/pip install ".[daemon]"
```

Windows PowerShell 下使用 `.venv\Scripts\pip.exe install --no-deps .`。

---

## 升级与卸载

### 升级到新版本 wheel

- **`uv`**：`uv tool install --force <新版_WHEEL_URL>`
- **`pipx`**：`pipx install --force <新版_WHEEL_URL>`
- **`venv` + `pip`**：`<venv>/bin/pip install --upgrade <新版_WHEEL_URL>`

你的 Markdown 记忆库（默认 `~/MemCore` 或 `%USERPROFILE%\MemCore`）独立存放在 Python 环境之外，升级或卸载程序都不会碰你的记忆数据。

### 卸载

- **`uv`**：`uv tool uninstall memcore`
- **`pipx`**：`pipx uninstall memcore`
- **`venv`**：直接删除 `~/.memcore-venv`（或 `%USERPROFILE%\.memcore-venv`）以及此前创建的软链。

---

## 常见问题排查

- **提示 `memcore: command not found`**：确认工具目录（`uv`/`pipx` 为 `~/.local/bin`，`venv` 为其 `bin` 或 `Scripts` 目录）已在 `PATH` 中，并重新打开终端。
- **装完发现没有 `setup` / `remember` / `ui` 子命令**：多半是误敲了 PyPI 的 `pip install memcore`。先 `pip uninstall memcore` 卸载，再按上方 GitHub Release wheel 链接重新安装。
- **Python 版本过低报错**：MemCore 需要 Python 3.11+（直接使用标准库 `tomllib`）。用 `uv` 时可直接执行 `uv tool install --python 3.12 <WHEEL_URL>` 自动拉取兼容版本。
- **Windows 路径提醒**：自定义记忆库路径请避免包含 `%`、`!`、`"` 字符，以免客户端 Hook 命令在 Windows 下转义失败。
- **固定使用自定义记忆库目录**：在 shell 配置里设置环境变量 `MEMCORE_VAULT`（macOS/Linux：`export MEMCORE_VAULT="$HOME/Documents/MyVault"`；Windows PowerShell：`$env:MEMCORE_VAULT = "$env:USERPROFILE\Documents\MyVault"`），之后所有命令都会自动指向该目录。

---

**下一步**：回到 **[3 分钟快速上手](../../README_zh.md#3-分钟快速上手)**，或直接阅读 **[接入 AI 编程助手指南](clients.md)**。
