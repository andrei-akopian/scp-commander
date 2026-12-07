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


def format_row(entry: Entry, width: int) -> Text:
    """Render one list row, showing size/date only as far as `width` allows."""
    show_date = width >= 44
    show_size = width >= 28
    extra = (SIZE_W + 1 if show_size else 0) + (DATE_W + 1 if show_date else 0)
    name_w = max(width - extra, 1)

    label = entry.name + ("/" if entry.is_dir and entry.name != ".." else "")
    if len(label) > name_w:
        label = label[: max(name_w - 1, 0)] + "…" if name_w > 1 else label[:name_w]
    text = Text(label.ljust(name_w), style="bold cyan" if entry.is_dir else "")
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


class Panel(Vertical):
    def __init__(self, side: str, backend: Backend, **kw) -> None:
        super().__init__(id=f"panel-{side}", **kw)
        self.side = side
        self.backend = backend
        self.path = ""
        self.entries: list[Entry] = []  # real entries only (no "..")
        self.show_parent = False

    def compose(self) -> ComposeResult:
        yield FileList()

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
        width = max(ol.scrollable_content_region.width, 1)
        keep = ol.highlighted
        ol.clear_options()
        ol.add_options([Option(format_row(e, width)) for e in self.rows])
        if keep is not None:
            self.set_cursor(keep)

    def set_cursor(self, idx: int) -> None:
        rows = self.rows
        if not rows:
            self.olist.highlighted = None
            return
        self.olist.highlighted = max(0, min(idx, len(rows) - 1))
        self.olist.scroll_to_highlight()

    def move(self, delta: int) -> None:
        cur = self.olist.highlighted or 0
        self.set_cursor(cur + delta)

    def on_resize(self, event: events.Resize) -> None:
        if self.rows:
            self.render_rows()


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
    Panel { width: 1fr; height: 100%; border: round $primary-darken-2; }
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
        self.status("")

    # -- navigation actions -------------------------------------------------
    def action_move(self, delta: int) -> None:
        self.cur.move(delta)

    def action_switch(self, side: str) -> None:
        self.set_active(side)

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
        self.status(f"Deleted {entry.name}")
