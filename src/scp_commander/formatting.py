"""Pure text-formatting helpers (no Textual widgets), unit tested in tests/."""

from __future__ import annotations

from datetime import datetime

from rich.text import Text

from .backends import Entry

SIZE_W = 6
DATE_W = 16
HINT_STYLE = "dim italic"
PARENT = Entry("..", True)  # pseudo-entry for the "go up" row


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    value = float(n)
    for unit in "KMGTP":
        value /= 1024
        if value < 1024 or unit == "P":
            return f"{value:.1f}{unit}" if value < 10 else f"{value:.0f}{unit}"
    return f"{n}B"  # pragma: no cover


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
    hint_w = len(hint) + 1 if hint and name_w >= len(hint) + 7 else 0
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
        when = (
            datetime.fromtimestamp(entry.mtime).strftime("%Y-%m-%d %H:%M") if entry.mtime else ""
        )
        text.append(" " + when.ljust(DATE_W), style="dim")
    return text
