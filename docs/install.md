# Multi-Platform Installation Guide

[简体中文](zh/install.md) · [Back to README](../README.md)

MemCore core is pure Python (**3.11+**) with **zero third-party runtime dependencies**, and the release wheel already bundles the local Web Workbench static files (no Node.js required at runtime).

> [!IMPORTANT]
> **Do not run `pip install memcore`.** The `memcore` name on PyPI belongs to an unrelated package. Always install from the official GitHub Release wheel URL or a checked-out copy of `https://github.com/shijidui/memcore`.

---

## Release Wheel URL (`v0.6.0`)

```text
https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

---

## Option A — Recommended: `uv` (macOS, Linux, Windows)

[`uv`](https://docs.astral.sh/uv/getting-started/installation/) creates an isolated environment automatically, puts `memcore` on your `PATH`, and can even download Python 3.11+ if your machine does not have it yet.

### macOS & Linux

```sh
# Install uv once if you do not have it yet
curl -LsSf https://astral.sh/uv/install.sh | sh

# Install MemCore core (zero heavy ML dependencies)
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

### Windows (PowerShell)

```powershell
# Install uv once if you do not have it yet
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# Install MemCore core
uv tool install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

After installation, open a new terminal (if `uv` was just installed) and verify:

```sh
memcore --help
```

---

## Option B — `pipx` (macOS, Linux, Windows)

If you already use [`pipx`](https://pipx.pypa.io/) with Python 3.11+:

```sh
pipx install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

---

## Option C — Built-in Python `venv` + `pip` (No Extra Tools)

Use this path if you prefer not to install `uv` or `pipx`. Make sure `python3 --version` (or `py -3.11 --version` on Windows) reports **3.11 or newer**.

### macOS

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

Expose `memcore` globally (choose one):

```sh
# Option 1: symlink into ~/.local/bin (make sure ~/.local/bin is on PATH)
mkdir -p "$HOME/.local/bin"
ln -sf "$HOME/.memcore-venv/bin/memcore" "$HOME/.local/bin/memcore"

# Option 2: add the venv bin folder to ~/.zshrc
echo 'export PATH="$HOME/.memcore-venv/bin:$PATH"' >> "$HOME/.zshrc"
source "$HOME/.zshrc"
```

### Linux

On Debian/Ubuntu, ensure `python3-venv` is available (`sudo apt install python3-venv` if needed):

```sh
python3 -m venv "$HOME/.memcore-venv"
"$HOME/.memcore-venv/bin/pip" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
mkdir -p "$HOME/.local/bin"
ln -sf "$HOME/.memcore-venv/bin/memcore" "$HOME/.local/bin/memcore"
```

Ensure `$HOME/.local/bin` is on your `PATH` (in `~/.bashrc` or `~/.zshrc`), then run `memcore --help`.

### Windows (PowerShell)

```powershell
py -3.11 -m venv "$env:USERPROFILE\.memcore-venv"
& "$env:USERPROFILE\.memcore-venv\Scripts\pip.exe" install https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl
```

Add the venv `Scripts` directory to your user `PATH` (PowerShell):

```powershell
$memcoreBin = "$env:USERPROFILE\.memcore-venv\Scripts"
[Environment]::SetEnvironmentVariable("Path", "$([Environment]::GetEnvironmentVariable('Path', 'User'));$memcoreBin", "User")
```

Open a new PowerShell window and run `memcore --help`.

---

## Optional: Installing Local Semantic Vector Support (`[daemon]`)

The core install works completely out of the box using SQLite FTS5 lexical search. If you later want local hybrid semantic search (`numpy`, `onnxruntime`, `tokenizers`), add the `[daemon]` extra:

**With `uv`:**

```sh
uv tool install --force "memcore[daemon] @ https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl"
```

**With `venv` + `pip` (macOS / Linux):**

```sh
"$HOME/.memcore-venv/bin/pip" install "memcore[daemon] @ https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl"
```

**With `venv` + `pip` (Windows PowerShell):**

```powershell
& "$env:USERPROFILE\.memcore-venv\Scripts\pip.exe" install "memcore[daemon] @ https://github.com/shijidui/memcore/releases/download/v0.6.0/memcore-0.6.0-py3-none-any.whl"
```

Then follow **[Advanced Configuration — Local Semantic Search](advanced.md#1-local-semantic-search-onnx-bge)** to download or point to a local BGE model.

---

## Installing from Source (Contributors)

```sh
git clone https://github.com/shijidui/memcore.git
cd memcore
python3 -m venv .venv
.venv/bin/pip install --no-deps .          # or: .venv/bin/pip install ".[daemon]"
```

On Windows PowerShell, use `.venv\Scripts\pip.exe install --no-deps .`.

---

## Upgrading & Uninstalling

### Upgrade to a new release wheel

- **`uv`**: `uv tool install --force <NEW_WHEEL_URL>`
- **`pipx`**: `pipx install --force <NEW_WHEEL_URL>`
- **`venv` + `pip`**: `<venv>/bin/pip install --upgrade <NEW_WHEEL_URL>`

Your Markdown vault (`~/MemCore` or `%USERPROFILE%\MemCore`) lives outside the Python environment and is untouched by upgrades or uninstalls.

### Uninstall

- **`uv`**: `uv tool uninstall memcore`
- **`pipx`**: `pipx uninstall memcore`
- **`venv`**: delete `~/.memcore-venv` (or `%USERPROFILE%\.memcore-venv`) and remove any symlink you created.

---

## Troubleshooting

- **`memcore: command not found`**: Confirm the tool bin directory (`~/.local/bin` for `uv`/`pipx`, or your venv's `bin`/`Scripts` folder) is in `PATH`, then restart your terminal.
- **Wrong package / missing subcommands (`setup`, `remember`, `ui`)**: Check `memcore --help`. If you accidentally ran `pip install memcore` from PyPI, uninstall it first (`pip uninstall memcore`) and reinstall from the GitHub Release wheel URL above.
- **Python version error**: MemCore requires Python 3.11+ (uses stdlib `tomllib`). With `uv`, run `uv tool install --python 3.12 <WHEEL_URL>` to fetch a compatible Python automatically.
- **Windows path note**: Keep your vault path free of `%`, `!`, and `"` characters so client hook commands quote cleanly on Windows.
- **Custom vault location**: Set `MEMCORE_VAULT` in your shell profile (`export MEMCORE_VAULT="$HOME/Documents/MyVault"` on POSIX, or `$env:MEMCORE_VAULT = "$env:USERPROFILE\Documents\MyVault"` in PowerShell) so every CLI command targets that folder automatically.

---

**Next:** Return to the **[3-Minute Quick Start](../README.md#3-minute-quick-start)** or go straight to **[Connecting AI Coding Agents](clients.md)**.
