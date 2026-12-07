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
uv run scp-commander [user@]host[:path] [-l LOCAL_DIR] [-p PORT] [-i IDENTITY_FILE]
# e.g.
uv run scp-commander me@example.com:/var/www -l ~/site
```

Requirements: `ssh` and `scp` on the PATH. Authentication must work non-interactively
(ssh key / agent, `BatchMode=yes` is used because the TUI cannot answer password prompts).
One ssh connection is shared (ControlMaster) for listing, deleting and copying.

Notes:
- Shift+arrow / Shift+A / Shift+D copies from the active panel to the other one
  (Shift+→ from the left panel, Shift+← from the right panel). Directories are copied recursively.
- If the target already exists on the other side, you are asked before it is overwritten.
- Delete requires pressing `Y` (Enter does not confirm a delete).
- Some terminals do not report Shift+arrow; use Shift+A / Shift+D instead.

## Development

```sh
uv run pytest   # uses fake ssh/scp scripts in tests/fakebin, no network needed
```
