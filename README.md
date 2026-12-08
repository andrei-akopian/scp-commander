# SCP Commander

TUI applications for managing file management over scp.

Implementation in python and textual.

Functionality is very simple two panel. Left is local, right is remote. Remote is passed at the beginning via cli when starting up.

Each panel (insofar space allows) displays file size and modify date.

WASD / arrow keys and enter for navigating directories
1. up and down is up and down on ls list
2. enter enters the directory
3. left right switches between left and right panels

Ctrl+D for delete

Q to quit the app, escape to move up directories. If escape is pressed very repeatedly, highlight a hint to use Q to quit.

Several keybindings for file transfer:
1. If user presses "enter" on a file (maybe or maybe not by accident), popup asking to confirm whether to transfer.
2. Shift+arrow/AD key immediately copies file over to the other side.

after copying file highlight it wherever it is in the other directory / scroll it into view.

Because program is so simple, list all the key bindings on screen.

---

## Usage

```sh
uv run scp-commander [user@]host[:path] [-l LOCAL_DIR] [-p PORT] [-i IDENTITY_FILE] [--large-mb N]
# e.g.
uv run scp-commander me@example.com:/var/www -l ~/site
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
| `Ctrl+X` | cancel a running transfer |
| `R` / `F5` | reload both panels (also retries a failed connection) |
| `?` | help |
| `Q` | quit |

The keys that would take you to an entry are shown faintly on that entry, and a dim ghost row
opposite the focused entry shows the copy key. Directories are copied recursively; the copied
entry is highlighted in the destination panel afterwards.

### Safety

- Transfers above `--large-mb` (default 100 MB) ask first, even Shift copies. Directory sizes are
  measured before asking; an unknown size also asks.
- A copy larger than the free space on the destination is refused.
- Overwriting a file or merging into an existing directory asks first; a file-vs-directory name
  clash is refused; copying a file onto itself (remote `localhost`) is refused.
- `/`, top-level directories (e.g. `/etc`) and your home directory cannot be deleted. Deleting a
  directory shows its total size and requires `Y` (Enter does not confirm).
- Quitting during a transfer asks first; `Ctrl+X` cancels (a partial copy may remain).
- Errors (bad host key, auth failure, timeouts, missing directories) show a one-line explanation
  in the status bar; an unreachable remote panel shows the reason inside the panel.
- Some terminals do not report Shift+arrow; use Shift+A / Shift+D (or Shift+H / Shift+L) instead.

## Development

```sh
uv run pytest   # uses fake ssh/scp scripts in tests/fakebin, no network needed
```

Layout: `backends.py` (local + ssh/scp operations, no UI), `formatting.py` (row rendering),
`widgets.py` (panel), `screens.py` (dialogs, help), `app.py` (bindings and workflows),
`__init__.py` (CLI).
