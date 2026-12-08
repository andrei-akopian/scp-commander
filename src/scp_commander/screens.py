"""Modal dialogs."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Static


class ConfirmScreen(ModalScreen[bool]):
    """Yes/no question. `danger` styles it red; `enter_confirms=False` demands an explicit Y."""

    BINDINGS = [
        Binding("y", "answer(True)", "Yes"),
        Binding("n,escape", "answer(False)", "No"),
        Binding("ctrl+c", "answer(False)", "Cancel"),
        Binding("enter", "enter", "Confirm", show=False),
    ]

    def __init__(
        self, title: str, detail: str, enter_confirms: bool = True, danger: bool = False
    ) -> None:
        super().__init__()
        self._title, self._detail = title, detail
        self._enter_confirms = enter_confirms
        self._danger = danger

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="danger" if self._danger else ""):
            yield Static(self._title, id="dialog-title")
            yield Static(self._detail, id="dialog-detail")
            yes = "[b]Y[/b]es / [b]Enter[/b]" if self._enter_confirms else "[b]Y[/b]es"
            yield Static(f"{yes}  ·  [b]N[/b]o / [b]Esc[/b] / [b]Ctrl+C[/b]", id="dialog-keys")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)

    def action_enter(self) -> None:
        if self._enter_confirms:
            self.dismiss(True)


HELP_TEXT = """\
[b]Navigate[/b]
  ↑ ↓ / W S / K J   move cursor          Enter   open directory
  ← → / A D / H L   switch panel         Esc     go up one directory
  R / F5            reload both panels   Q / Ctrl+C   quit

[b]Copy[/b]  (left = local, right = remote; scp, directories are recursive)
  Enter on a file   ask, then copy to the other panel
  Shift+→ / D / L   copy focused entry from the left panel to the right
  Shift+← / A / H   copy focused entry from the right panel to the left
  Ctrl+X            cancel a running operation
  (Shift+arrows need terminal support, e.g. not macOS Terminal.app by default;
   Shift+D/L and Shift+A/H always work. See README.)
  The copied entry is highlighted in the other panel afterwards.

[b]Delete[/b]
  Ctrl+D            delete focused entry (needs an explicit Y)

[b]Safety[/b]
  • Transfers above the size limit (default 100 MB; --large-mb) ask first,
    even Shift copies. Directory sizes are measured before asking.
  • Copies that would not fit in known free space are refused; unknown free space asks first.
  • Overwriting / merging into an existing entry asks first.
  • Root, top-level directories and your home directory cannot be deleted.
  • Quitting during an operation asks first; cancellation may leave partial changes.
  • Listings above 20,000 entries or the remote output safety limit are refused.
  • Passwords can't be typed here: use an ssh key or ssh-agent.
"""


class HelpScreen(ModalScreen[None]):
    BINDINGS = [
        Binding("escape,enter,q,question_mark,f1", "close", "Close"),
        Binding("ctrl+c", "quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="help"):
            yield Static("SCP Commander — help", id="dialog-title")
            yield Static(HELP_TEXT)
            yield Static("[b]Esc[/b] to close", id="dialog-keys")

    def action_close(self) -> None:
        self.dismiss(None)

    def action_quit(self) -> None:
        self.app.action_quit()
