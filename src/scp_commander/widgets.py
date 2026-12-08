"""Panel widget: a bordered file list plus the faint overlay rows drawn on top of it."""

from __future__ import annotations

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from .backends import Backend, Entry
from .formatting import PARENT, format_row

LEFT, RIGHT = "left", "right"


class FileList(OptionList):
    can_focus = False  # keys are handled by the App so both panels behave alike

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self.app.call_later(self.app.update_ghost)


class Ghost(Static):
    """Faint overlay row in the *other* panel, level with the focused entry."""


class Notice(Static):
    """Centered message inside an empty panel (empty directory, connection error)."""


class Panel(Vertical):
    def __init__(self, side: str, backend: Backend, **kw) -> None:
        super().__init__(id=f"panel-{side}", **kw)
        self.side = side
        self.backend = backend
        self.path = ""  # empty until the first listing succeeded
        self.entries: list[Entry] = []  # real entries only (no "..")
        self.show_parent = False
        self.hints: dict[int, str] = {}  # row index -> key hint text
        self.row_width = 1

    def compose(self) -> ComposeResult:
        yield FileList()
        yield Ghost("", classes="ghost")
        yield Notice("", classes="notice")

    @property
    def olist(self) -> FileList:
        return self.query_one(FileList)

    @property
    def loaded(self) -> bool:
        return bool(self.path)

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
        self.show_parent = path != self.backend.path_mod.dirname(path)
        self.border_title = f"{self.backend.label}:{path}"
        self.render_rows()
        rows = self.rows
        target = None
        if select is not None:
            target = next((i for i, e in enumerate(rows) if e.name == select), None)
        if target is None:
            target = 1 if len(rows) > 1 and keep is None else 0
        self.set_cursor(target)
        self.set_notice("(empty directory)" if not entries else None)

    def set_notice(self, text: str | None, error: bool = False) -> None:
        notice = self.query_one(Notice)
        notice.update(text or "")
        notice.set_class(error, "error")
        notice.display = bool(text)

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

    def set_hints(self, hints: dict[int, str]) -> None:
        """Update key hints, redrawing only the rows whose hint changed."""
        old, self.hints = self.hints, hints
        rows = self.rows
        for i in set(old) | set(hints):
            if i < len(rows) and old.get(i) != hints.get(i):
                self.olist.replace_option_prompt_at_index(
                    i, format_row(rows[i], self.row_width, hints.get(i))
                )

    def set_cursor(self, idx: int) -> None:
        rows = self.rows
        if not rows:
            self.olist.highlighted = None
            return
        self.olist.highlighted = max(0, min(idx, len(rows) - 1))
        self.olist.scroll_to_highlight()

    def move(self, delta: int) -> None:
        self.set_cursor((self.olist.highlighted or 0) + delta)

    def on_resize(self, event: events.Resize) -> None:
        if self.rows:
            self.render_rows()
        self.app.call_after_refresh(self.app.update_ghost)
