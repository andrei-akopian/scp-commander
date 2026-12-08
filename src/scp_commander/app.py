"""Textual UI for SCP Commander: two panels, local on the left, remote on the right."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from datetime import datetime

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from .backends import (
    Backend,
    BackendError,
    Entry,
    LocalBackend,
    RemoteBackend,
    transfer,
)

SIZE_W = 6
DATE_W = 16
PARENT = Entry("..", True)

LEFT, RIGHT = "left", "right"


# --------------------------------------------------------------------------
# formatting helpers (pure, unit tested)
# --------------------------------------------------------------------------
def human_size(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    value = float(n)
    for unit in "KMGTP":
        value /= 1024
        if value < 1024 or unit == "P":
            return f"{value:.1f}{unit}" if value < 10 else f"{value:.0f}{unit}"
    return f"{n}B"  # pragma: no cover


HINT_STYLE = "dim italic"


def format_row(entry: Entry, width: int, hint: str | None = None) -> Text:
    """Render one list row, showing size/date only as far as `width` allows.

    `hint` is a key hint (e.g. "↑/W") drawn faintly at the right end of the name
    column, dropped if the panel is too narrow to keep a readable name.
    """
    show_date = width >= 44
    show_size = width >= 28
    extra = (SIZE_W + 1 if show_size else 0) + (DATE_W + 1 if show_date else 0)
    name_w = max(width - extra, 1)

    label = entry.name + ("/" if entry.is_dir and entry.name != ".." else "")
    hint_w = 0
    if hint and name_w >= len(hint) + 7:
        hint_w = len(hint) + 1  # one blank cell between name and hint
    avail = name_w - hint_w
    if len(label) > avail:
        label = label[: max(avail - 1, 0)] + "…" if avail > 1 else label[:avail]
    text = Text(label.ljust(avail), style="bold cyan" if entry.is_dir else "")
    if hint_w:
        text.append(" " + hint, style=HINT_STYLE)
    if entry.name == "..":
        return text
    if show_size:
        size = "<DIR>" if entry.is_dir else human_size(entry.size)
        text.append(" " + size.rjust(SIZE_W), style="dim")
    if show_date:
        when = datetime.fromtimestamp(entry.mtime).strftime("%Y-%m-%d %H:%M") if entry.mtime else ""
        text.append(" " + when.ljust(DATE_W), style="dim")
    return text


# --------------------------------------------------------------------------
# widgets
# --------------------------------------------------------------------------
class FileList(OptionList):
    can_focus = False  # keys are handled by the App so both panels behave alike

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self.app.call_later(self.app.update_ghost)


class Ghost(Static):
    """Faint overlay row in the *other* panel, level with the focused entry."""


class Panel(Vertical):
    def __init__(self, side: str, backend: Backend, **kw) -> None:
        super().__init__(id=f"panel-{side}", **kw)
        self.side = side
        self.backend = backend
        self.path = ""
        self.entries: list[Entry] = []  # real entries only (no "..")
        self.hints: dict[int, str] = {}  # row index -> key hint text
        self.row_width = 1
        self.show_parent = False

    def compose(self) -> ComposeResult:
        yield FileList()
        yield Ghost("", classes="ghost")

    @property
    def olist(self) -> FileList:
        return self.query_one(FileList)

    @property
    def rows(self) -> list[Entry]:
        return ([PARENT] if self.show_parent else []) + self.entries

    @property
    def current(self) -> Entry | None:
        """Entry under the cursor, None if on '..' or empty."""
        idx = self.olist.highlighted
        rows = self.rows
        if idx is None or idx >= len(rows) or rows[idx] is PARENT:
            return None
        return rows[idx]

    def show(self, path: str, entries: list[Entry], select: str | None = None) -> None:
        keep = self.olist.highlighted
        self.hints = {}
        self.path = path
        self.entries = entries
        self.show_parent = path != self.backend.sep_path.dirname(path)
        self.border_title = f"{self.backend.label}:{path}"
        self.render_rows()
        rows = self.rows
        target = None
        if select is not None:
            target = next((i for i, e in enumerate(rows) if e.name == select), None)
        if target is None:
            target = 1 if len(rows) > 1 and keep is None else 0
        self.set_cursor(target)

    def render_rows(self) -> None:
        ol = self.olist
        width = self.row_width = max(ol.scrollable_content_region.width, 1)
        keep = ol.highlighted
        ol.clear_options()
        ol.add_options(
            [Option(format_row(e, width, self.hints.get(i))) for i, e in enumerate(self.rows)]
        )
        if keep is not None:
            self.set_cursor(keep)

    def set_cursor(self, idx: int) -> None:
        rows = self.rows
        if not rows:
            self.olist.highlighted = None
            return
        self.olist.highlighted = max(0, min(idx, len(rows) - 1))
        self.olist.scroll_to_highlight()

    def set_hints(self, hints: dict[int, str]) -> None:
        """Update key hints, redrawing only the rows whose hint changed."""
        old, self.hints = self.hints, hints
        rows = self.rows
        for i in set(old) | set(hints):
            if i < len(rows) and old.get(i) != hints.get(i):
                self.olist.replace_option_prompt_at_index(
                    i, format_row(rows[i], self.row_width, hints.get(i))
                )

    def move(self, delta: int) -> None:
        cur = self.olist.highlighted or 0
        self.set_cursor(cur + delta)

    def on_resize(self, event: events.Resize) -> None:
        if self.rows:
            self.render_rows()
        self.app.call_after_refresh(self.app.update_ghost)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [
        Binding("y", "answer(True)", "Yes"),
        Binding("n,escape", "answer(False)", "No"),
        Binding("enter", "enter", "Confirm", show=False),
    ]

    def __init__(self, title: str, detail: str, enter_confirms: bool = True, danger: bool = False):
        super().__init__()
        self._title, self._detail = title, detail
        self._enter_confirms = enter_confirms
        self._danger = danger

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="danger" if self._danger else ""):
            yield Static(self._title, id="dialog-title")
            yield Static(self._detail, id="dialog-detail")
            keys = "[b]Y[/b]es / [b]Enter[/b]  ·  [b]N[/b]o / [b]Esc[/b]" if self._enter_confirms else "[b]Y[/b]es  ·  [b]N[/b]o / [b]Esc[/b]"
            yield Static(keys, id="dialog-keys")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)

    def action_enter(self) -> None:
        if self._enter_confirms:
            self.dismiss(True)


# --------------------------------------------------------------------------
# app
# --------------------------------------------------------------------------
KEYS_TEXT = (
    "[b]↑/W[/b] up  [b]↓/S[/b] down  [b]←/→[/b] [b]A/D[/b] switch panel  "
    "[b]Enter[/b] open dir / transfer file  [b]Esc[/b] parent dir\n"
    "[b]Shift+→/D[/b] copy to right  [b]Shift+←/A[/b] copy to left  "
    "[b]Ctrl+D[/b] delete  [b]{q}[/b] quit"
)


class SCPCommander(App):
    ENABLE_COMMAND_PALETTE = False
    TITLE = "SCP Commander"
    CSS = """
    #panels { height: 1fr; }
    Panel { width: 1fr; height: 100%; border: round $primary-darken-2; layers: base ghost; }
    Panel > FileList { layer: base; }
    Panel > .ghost { layer: ghost; display: none; height: 1; width: 100%; background: #0c0c0c; color: #7a7a7a; }
    Panel.active { border: round $accent; }
    Panel.active > FileList > .option-list--option-highlighted { background: $accent; color: $text; text-style: bold; }
    Panel > FileList { scrollbar-gutter: stable; border: none; padding: 0; background: transparent; height: 1fr; }
    Panel > FileList > .option-list--option-highlighted { background: $primary-darken-3; }
    #status { height: 1; padding: 0 1; background: $surface; }
    #status.error { color: $error; }
    #keys { height: auto; padding: 0 1; background: $panel; color: $text-muted; }
    #keys.hint { background: $warning; color: $text; }
    ConfirmScreen { align: center middle; }
    #dialog { width: 64; max-width: 90%; height: auto; padding: 1 2; border: thick $accent; background: $surface; }
    #dialog.danger { border: thick $error; }
    #dialog-title { text-style: bold; margin-bottom: 1; }
    #dialog-keys { margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [
        Binding("up,w", "move(-1)", "Up", show=False),
        Binding("down,s", "move(1)", "Down", show=False),
        Binding("left,a", "switch('left')", "Left", show=False),
        Binding("right,d", "switch('right')", "Right", show=False),
        Binding("enter", "activate", "Open", show=False),
        Binding("escape", "parent", "Parent", show=False),
        Binding("shift+right,D,shift+d", "copy('right')", "Copy right", show=False),
        Binding("shift+left,A,shift+a", "copy('left')", "Copy left", show=False),
        Binding("ctrl+d", "delete", "Delete", show=False),
        Binding("q,Q,shift+q", "quit", "Quit", show=False),
    ]

    def __init__(self, local: LocalBackend, remote: RemoteBackend, local_path: str = ".") -> None:
        super().__init__()
        self.backends = {LEFT: local, RIGHT: remote}
        self.start_paths = {LEFT: local_path, RIGHT: remote.home()}
        self.active = LEFT
        self.busy = False
        self._esc_times: deque[float] = deque(maxlen=5)
        self._hint_timer = None

    # -- layout ------------------------------------------------------------
    def compose(self) -> ComposeResult:
        with Horizontal(id="panels"):
            yield Panel(LEFT, self.backends[LEFT])
            yield Panel(RIGHT, self.backends[RIGHT])
        yield Static("", id="status")
        yield Static(KEYS_TEXT.format(q="Q"), id="keys")

    def on_mount(self) -> None:
        self.set_active(LEFT)
        for side in (LEFT, RIGHT):
            self.load(side, self.start_paths[side])

    def on_unmount(self) -> None:
        for b in self.backends.values():
            b.close()

    # -- helpers -----------------------------------------------------------
    def panel(self, side: str) -> Panel:
        return self.query_one(f"#panel-{side}", Panel)

    @property
    def cur(self) -> Panel:
        return self.panel(self.active)

    @property
    def other(self) -> Panel:
        return self.panel(RIGHT if self.active == LEFT else LEFT)

    def set_active(self, side: str) -> None:
        self.active = side
        for s in (LEFT, RIGHT):
            self.panel(s).set_class(s == side, "active")

    def status(self, msg: str, error: bool = False) -> None:
        bar = self.query_one("#status", Static)
        bar.update(Text(msg))
        bar.set_class(error, "error")

    # -- key hints on the entries --------------------------------------------
    def refresh_hints(self) -> None:
        """Label the entries each key would lead to, and place the copy ghost row."""
        for side in (LEFT, RIGHT):
            p = self.panel(side)
            hints: dict[int, list[str]] = {}
            idx = p.olist.highlighted
            if idx is not None and idx < len(p.rows):
                if side != self.active:
                    hints.setdefault(idx, []).append("→/D" if side == RIGHT else "←/A")
                else:
                    hints.setdefault(idx - 1, []).append("↑/W")
                    hints.setdefault(idx + 1, []).append("↓/S")
                    row = p.rows[idx]
                    if row is PARENT:
                        hints.setdefault(idx, []).append("Enter/Esc up")
                    else:
                        hints.setdefault(idx, []).append("Enter open" if row.is_dir else "Enter copy…")
                        if p.show_parent:
                            hints.setdefault(0, []).append("Esc up")
            n = len(p.rows)
            p.set_hints({i: " · ".join(h) for i, h in hints.items() if 0 <= i < n})
        self.update_ghost()
        self.call_after_refresh(self.update_ghost)

    def update_ghost(self) -> None:
        """Faint row in the other panel, level with the focused entry, naming the
        key that copies it over."""
        for p in (self.panel(LEFT), self.panel(RIGHT)):
            p.query_one(Ghost).display = False
        src, dst = self.cur, self.other
        entry = src.current
        if entry is None or src.olist.highlighted is None:
            return
        y = src.olist.highlighted - int(src.olist.scroll_offset.y)
        if not 0 <= y < dst.olist.size.height:
            return
        key = "Shift+→ / D" if src.side == LEFT else "Shift+← / A"
        name = entry.name + ("/" if entry.is_dir else "")
        text = Text(f" {key}  copy ‘{name}’ here")
        if any(e.name == entry.name for e in dst.entries):
            text.append("  (overwrites)", style="#b58900")
        dh = dst.olist.highlighted
        if dh is not None and dh - int(dst.olist.scroll_offset.y) == y:
            text.append("   ·   " + ("→/D" if dst.side == RIGHT else "←/A") + " go here")
        ghost = dst.query_one(Ghost)
        ghost.styles.offset = (0, y)
        ghost.update(text)
        ghost.display = True

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        return not isinstance(self.screen, ModalScreen)

    # -- loading -----------------------------------------------------------
    def load(self, side: str, path: str, select: str | None = None) -> None:
        self.run_worker(self._load(side, path, select), group=f"load-{side}", exclusive=True)

    async def _load(self, side: str, path: str, select: str | None) -> None:
        panel = self.panel(side)
        self.status(f"Loading {panel.backend.label}:{path or '~'} …")
        try:
            resolved, entries = await asyncio.to_thread(panel.backend.listdir, path)
        except BackendError as exc:
            self.status(str(exc), error=True)
            return
        panel.show(resolved, entries, select)
        self.refresh_hints()
        self.status("")

    # -- navigation actions -------------------------------------------------
    def action_move(self, delta: int) -> None:
        self.cur.move(delta)
        self.refresh_hints()

    def action_switch(self, side: str) -> None:
        self.set_active(side)
        self.refresh_hints()

    def action_parent(self) -> None:
        now = time.monotonic()
        self._esc_times.append(now)
        if len(self._esc_times) == self._esc_times.maxlen and now - self._esc_times[0] < 2.0:
            self.flash_quit_hint()
        panel = self.cur
        parent = panel.backend.sep_path.dirname(panel.path)
        if panel.path and parent != panel.path:
            self.load(self.active, parent, select=panel.backend.sep_path.basename(panel.path))

    def flash_quit_hint(self) -> None:
        keys = self.query_one("#keys", Static)
        keys.update(KEYS_TEXT.format(q="Q  ← press Q to quit!"))
        keys.add_class("hint")
        self.status("Hint: press Q to quit.")
        if self._hint_timer:
            self._hint_timer.stop()

        def clear() -> None:
            keys.update(KEYS_TEXT.format(q="Q"))
            keys.remove_class("hint")

        self._hint_timer = self.set_timer(3.0, clear)

    def action_activate(self) -> None:
        panel = self.cur
        idx = panel.olist.highlighted
        if idx is None:
            return
        row = panel.rows[idx]
        if row is PARENT:
            self.action_parent()
        elif row.is_dir:
            self.load(self.active, panel.backend.join(panel.path, row.name))
        else:
            self.request_transfer(panel, row, ask=True)

    # -- transfer -----------------------------------------------------------
    def action_copy(self, direction: str) -> None:
        if self.active != (RIGHT if direction == LEFT else LEFT):
            side_from = "left" if direction == RIGHT else "right"
            self.status(f"Shift+{'←' if direction == LEFT else '→'} copies from the {side_from} panel.", error=True)
            return
        entry = self.cur.current
        if entry is None:
            self.status("Nothing selected to copy.", error=True)
            return
        self.request_transfer(self.cur, entry, ask=False)

    def request_transfer(self, src: Panel, entry: Entry, ask: bool) -> None:
        dst = self.panel(RIGHT if src.side == LEFT else LEFT)
        exists = any(e.name == entry.name for e in dst.entries)
        if not (ask or exists):
            self.start_transfer(src, entry)
            return
        detail = f"{entry.name}{'/' if entry.is_dir else ''}\n→ {dst.backend.label}:{dst.path}"
        if exists:
            detail += "\n\n[b]Already exists there and will be overwritten.[/b]"
        title = "Overwrite?" if exists else ("Transfer directory?" if entry.is_dir else "Transfer file?")

        def done(ok: bool | None) -> None:
            if ok:
                self.start_transfer(src, entry)

        self.push_screen(ConfirmScreen(title, detail, danger=exists), done)

    def start_transfer(self, src: Panel, entry: Entry) -> None:
        if self.busy:
            self.status("A transfer is already in progress.", error=True)
            return
        self.busy = True
        self.run_worker(self._transfer(src, entry), group="transfer")

    async def _transfer(self, src: Panel, entry: Entry) -> None:
        dst = self.panel(RIGHT if src.side == LEFT else LEFT)
        src_path = src.backend.join(src.path, entry.name)
        dst_dir = dst.path
        self.status(f"Copying {entry.name} → {dst.backend.label}:{dst_dir} …")
        try:
            await asyncio.to_thread(transfer, src.backend, src_path, dst.backend, dst_dir)
            resolved, entries = await asyncio.to_thread(dst.backend.listdir, dst.path)
        except BackendError as exc:
            self.status(f"Transfer failed: {exc}", error=True)
            return
        finally:
            self.busy = False
        dst.show(resolved, entries, select=entry.name)
        self.refresh_hints()
        self.status(f"Copied {entry.name} → {dst.backend.label}:{dst_dir}")

    # -- delete -------------------------------------------------------------
    def action_delete(self) -> None:
        panel = self.cur
        entry = panel.current
        if entry is None:
            return
        extra = "\n\nThe directory and ALL its contents will be removed." if entry.is_dir else ""
        detail = f"{entry.name}{'/' if entry.is_dir else ''}\non {panel.backend.label}:{panel.path}{extra}"

        def done(ok: bool | None) -> None:
            if ok:
                self.run_worker(self._delete(panel, entry), group="delete")

        self.push_screen(ConfirmScreen("Delete?", detail, enter_confirms=False, danger=True), done)

    async def _delete(self, panel: Panel, entry: Entry) -> None:
        names = [e.name for e in panel.entries]
        i = names.index(entry.name) if entry.name in names else 0
        neighbour = names[i + 1] if i + 1 < len(names) else (names[i - 1] if i > 0 else None)
        try:
            await asyncio.to_thread(
                panel.backend.delete, panel.backend.join(panel.path, entry.name), entry.is_dir
            )
            resolved, entries = await asyncio.to_thread(panel.backend.listdir, panel.path)
        except BackendError as exc:
            self.status(f"Delete failed: {exc}", error=True)
            return
        panel.show(resolved, entries, select=neighbour)
        self.refresh_hints()
        self.status(f"Deleted {entry.name}")
