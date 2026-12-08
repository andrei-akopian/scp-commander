# SCP Commander

[(this) Github Repo](https://github.com/andrei-akopian/scp-commander) | [MIT License](LICENSE.md)

A two panel TUI file manager for transfering files over ssh/scp. Author uses MacOS and Debian Linux, expect little maintainance outside of that. Project was implemented by Claude Sonnet 5.5 and ChatGPT-6 Luna.

Made with Python and [Textual](https://textual.textualize.io/)

Similar projects include:
- [Midnight Commander](https://midnight-commander.org/) (supposedly; I couldn't get it to work.)
- [nnn](https://github.com/jarun/nnn)
- [termscp](https://github.com/veeso/termscp)

The primary advantage of this project is simplicity of UI, though it is less feature rich.

![Screenshot of TUI app in use](images/screenshot.png)

## Installation

Requirements: Python 3.10+, and `ssh` + `scp` (OpenSSH) on your PATH. Replace the URL below if you
use a fork.

**With [uv](https://docs.astral.sh/uv/) (recommended)**
```sh
uv tool install git+https://github.com/andrei-akopian/scp-commander
scp-commander user@host:/some/path

# upgrade / remove
uv tool upgrade scp-commander
uv tool uninstall scp-commander

# or run once without installing
uvx --from git+https://github.com/andrei-akopian/scp-commander scp-commander user@host
```

**With pipx**
```sh
pipx install git+https://github.com/andrei-akopian/scp-commander
# upgrade: pipx upgrade scp-commander    remove: pipx uninstall scp-commander
```

**With pip** (inside a virtualenv)
```sh
python3 -m venv ~/.venvs/scp-commander
~/.venvs/scp-commander/bin/pip install git+https://github.com/andrei-akopian/scp-commander
~/.venvs/scp-commander/bin/scp-commander user@host
```

Pin a branch, tag or commit by appending `@name`, e.g.
`uv tool install git+https://github.com/andrei-akopian/scp-commander@main`.
Private repo over SSH: use `git+ssh://git@github.com/andrei-akopian/scp-commander`.

**From a clone (for development)**
```sh
git clone https://github.com/andrei-akopian/scp-commander
cd scp-commander
uv sync
uv run scp-commander user@host
```

## Usage

```sh
scp-commander [user@]host[:path] [-l LOCAL_DIR] [-p PORT] [-i IDENTITY_FILE] [--large-mb N]
# e.g.
scp-commander me@example.com:/var/www -l ~/site
```

Requirements: `ssh` and `scp` on the PATH. Authentication must work non-interactively
(ssh key / agent; `BatchMode=yes` is used because the TUI cannot answer password prompts).
One ssh connection is shared (ControlMaster) for listing, deleting and copying.

### Keys

| Key | Action |
| --- | --- |
| `↑` `↓` / `W` `S` / `K` `J` | move cursor |
| `←` `→` / `A` `D` / `H` `L` | switch panel |
| `Enter` | open directory; on a file, ask whether to copy it to the other panel |
| `Esc` | parent directory (mashing it highlights the quit hint) |
| `Shift+→` / `D` / `L` | copy focused entry from the left panel to the right |
| `Shift+←` / `A` / `H` | copy focused entry from the right panel to the left |
| `Ctrl+D` | delete (needs an explicit `Y`) |
| `Ctrl+X` | cancel a running transfer or deletion |
| `R` / `F5` | reload both panels (also retries a failed connection) |
| `?` | help |
| `Q` / `Ctrl+C` | quit |

The keys that would take you to an entry are shown faintly on that entry, and a dim ghost row
opposite the focused entry shows the copy key. Directories are copied recursively; the copied
entry is highlighted in the destination panel afterwards.

### Shift+arrow doesn't copy?

Shift+arrow only works if your terminal sends a distinct key code for it. Some terminals do not
(notably **macOS Terminal.app**, which sends nothing for Shift+arrow by default, so the app sees no
key press at all). Options:

- Use the letter alternatives, which work everywhere: `Shift+D` / `Shift+L` (to the right) and
  `Shift+A` / `Shift+H` (to the left).
- Or make Terminal.app send the standard codes: *Terminal ▸ Settings ▸ Profiles ▸ Keyboard ▸ `+`*,
  key `⇧→`, action *Send Text*, text `\033[1;2C`; and key `⇧←`, text `\033[1;2D`. Restart the
  terminal window.
- Or use a terminal that reports modifiers out of the box (iTerm2, kitty, Ghostty, WezTerm, Alacritty).

### Safety

- Transfers above `--large-mb` (default 100 MB) ask first, even Shift copies. Directory sizes are
  measured before asking; an unknown size also asks. This is a confirmation threshold, not a hard
  transfer cap.
- A copy larger than known free space on the destination is refused; unknown free space asks first.
- Overwriting a file or merging into an existing directory asks first; a file-vs-directory name
  clash is refused; copying a file onto itself (remote `localhost`) is refused.
- `/`, top-level directories (e.g. `/etc`) and your home directory cannot be deleted. Deleting a
  directory shows its total size and requires `Y` (Enter does not confirm).
- Quitting during an operation asks first; `Ctrl+X` cancels (a partial copy or deletion may remain).
- Listings above 20,000 entries or the remote output safety limit are refused instead of being
  loaded unboundedly.
- Errors (bad host key, auth failure, timeouts, missing directories) show a one-line explanation
  in the status bar; an unreachable remote panel shows the reason inside the panel.

## Development

```sh
uv run pytest   # uses fake ssh/scp scripts in tests/fakebin, no network needed
```

Layout: `backends.py` (local + ssh/scp operations, no UI), `formatting.py` (row rendering),
`widgets.py` (panel), `screens.py` (dialogs, help), `app.py` (bindings and workflows),
`__init__.py` (CLI).
