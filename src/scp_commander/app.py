"""SCP Commander application: two panels, local on the left, remote on the right."""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from collections.abc import Callable
from typing import Any, TypeVar

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import ModalScreen
from textual.widgets import Static

from .backends import (
    BackendError,
    Cancelled,
    Entry,
    Job,
    LocalBackend,
    RemoteBackend,
    is_protected_path,
    transfer,
)
from .formatting import PARENT, human_size
from .screens import ConfirmScreen, HelpScreen
from .widgets import LEFT, RIGHT, Ghost, Panel

MB = 1024 * 1024
DEFAULT_LARGE_BYTES = 100 * MB

UP_KEYS, DOWN_KEYS = "↑/W/K", "↓/S/J"
TO_LEFT_KEYS, TO_RIGHT_KEYS = "←/A/H", "→/D/L"

KEYS_TEXT = (
    "[b]↑↓/WS/KJ[/b] move  [b]←→/AD/HL[/b] switch panel  [b]Enter[/b] open dir / copy file  "
    "[b]Esc[/b] parent dir  [b]R[/b] reload\n"
    "[b]Shift+→/D/L[/b] copy to right  [b]Shift+←/A/H[/b] copy to left  [b]Ctrl+D[/b] delete  "
    "[b]Ctrl+X[/b] cancel operation  [b]?[/b] help  [b]Ctrl+C / {q}[/b] quit"
)
IDLE_STATUS = "Press ? for help"
_T = TypeVar("_T")


class SCPCommander(App):
    ENABLE_COMMAND_PALETTE = False
    TITLE = "SCP Commander"
    CSS = """
    #panels { height: 1fr; }
    Panel { width: 1fr; height: 100%; border: round $primary-darken-2; layers: base ghost; }
    Panel.active { border: round $accent; }
    Panel > FileList { layer: base; scrollbar-gutter: stable; border: none; padding: 0; background: transparent; height: 1fr; }
    Panel > FileList > .option-list--option-highlighted { background: $primary-darken-3; }
    Panel.active > FileList > .option-list--option-highlighted { background: $accent; color: $text; text-style: bold; }
    Panel > .ghost { layer: ghost; display: none; height: 1; width: 100%; background: #0c0c0c; color: #7a7a7a; }
    Panel > .notice { layer: ghost; display: none; height: auto; width: 100%; margin-top: 3; padding: 0 2; text-align: center; color: $text-muted; }
    Panel > .notice.error { color: $error; }
    #status { height: 1; padding: 0 1; background: $surface; color: $text-muted; }
    #status.error { color: $error; }
    #keys { height: auto; padding: 0 1; background: $panel; color: $text-muted; }
    #keys.hint { background: $warning; color: $text; }
    ConfirmScreen, HelpScreen { align: center middle; }
    #dialog { width: 64; max-width: 90%; height: auto; padding: 1 2; border: thick $accent; background: $surface; }
    #dialog.danger { border: thick $error; }
    #help { width: 84; max-width: 95%; height: auto; max-height: 95%; padding: 1 2; border: thick $accent; background: $surface; }
    #dialog-title { text-style: bold; margin-bottom: 1; }
    #dialog-keys { margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [
        Binding("up,w,k", "move(-1)", "Up", show=False),
        Binding("down,s,j", "move(1)", "Down", show=False),
        Binding("left,a,h", "switch('left')", "Left", show=False),
        Binding("right,d,l", "switch('right')", "Right", show=False),
        Binding("enter", "activate", "Open", show=False),
        Binding("escape", "parent", "Parent", show=False),
        Binding("shift+right,D,shift+d,L,shift+l", "copy('right')", "Copy right", show=False),
        Binding("shift+left,A,shift+a,H,shift+h", "copy('left')", "Copy left", show=False),
        Binding("ctrl+d", "delete", "Delete", show=False),
        Binding("ctrl+x", "cancel", "Cancel", show=False),
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("r,R,f5", "reload", "Reload", show=False),
        Binding("question_mark,f1", "help", "Help", show=False),
        Binding("q,Q,shift+q,ctrl+q", "quit", "Quit", show=False),
    ]

    def __init__(
        self,
        local: LocalBackend,
        remote: RemoteBackend,
        local_path: str = ".",
        remote_path: str = "",
        large_bytes: int = DEFAULT_LARGE_BYTES,
    ) -> None:
        super().__init__()
        self.backends = {LEFT: local, RIGHT: remote}
        self.start_paths = {LEFT: local_path, RIGHT: remote_path}
        self.large_bytes = large_bytes
        self.active = LEFT
        self.busy = False  # a transfer or delete is in progress
        self.job: Job | None = None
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
        self.status("")
        for side in (LEFT, RIGHT):
            self.load(side, self.start_paths[side])

    def on_unmount(self) -> None:
        if self.job:
            self.job.cancel()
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

    def opposite(self, panel: Panel) -> Panel:
        return self.panel(RIGHT if panel.side == LEFT else LEFT)

    def set_active(self, side: str) -> None:
        self.active = side
        for s in (LEFT, RIGHT):
            self.panel(s).set_class(s == side, "active")

    def status(self, msg: str, error: bool = False) -> None:
        bar = self.query_one("#status", Static)
        bar.update(Text(msg or IDLE_STATUS))
        bar.set_class(error, "error")

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        return not isinstance(self.screen, ModalScreen)  # dialogs handle their own keys

    async def _confirm(self, screen: ConfirmScreen) -> bool:
        """Show a dialog from a worker and wait for the answer."""
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

        def finish(ok: bool | None) -> None:
            if not fut.done():
                fut.set_result(bool(ok))

        self.push_screen(screen, finish)
        return await fut

    # -- key hints on the entries ------------------------------------------
    def refresh_hints(self) -> None:
        """Label the entries each key would lead to, and place the copy ghost row."""
        for side in (LEFT, RIGHT):
            p = self.panel(side)
            hints: dict[int, list[str]] = {}
            idx = p.olist.highlighted
            if idx is not None and idx < len(p.rows):
                if side != self.active:
                    hints.setdefault(idx, []).append(TO_RIGHT_KEYS if side == RIGHT else TO_LEFT_KEYS)
                else:
                    hints.setdefault(idx - 1, []).append(UP_KEYS)
                    hints.setdefault(idx + 1, []).append(DOWN_KEYS)
                    row = p.rows[idx]
                    if row is PARENT:
                        hints.setdefault(idx, []).append("Enter/Esc up")
                    else:
                        hints.setdefault(idx, []).append(
                            "Enter open" if row.is_dir else "Enter copy…"
                        )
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
        key = "Shift+→ / D / L" if src.side == LEFT else "Shift+← / A / H"
        name = entry.name + ("/" if entry.is_dir else "")
        text = Text(f" {key}  copy ‘{name}’ here")
        if any(e.name == entry.name for e in dst.entries):
            text.append("  (overwrites)", style="#b58900")
        dh = dst.olist.highlighted
        if dh is not None and dh - int(dst.olist.scroll_offset.y) == y:
            text.append("   ·   " + (TO_RIGHT_KEYS if dst.side == RIGHT else TO_LEFT_KEYS) + " go here")
        ghost = dst.query_one(Ghost)
        ghost.styles.offset = (0, y)
        ghost.update(text)
        ghost.display = True

    # -- loading -----------------------------------------------------------
    def load(self, side: str, path: str, select: str | None = None) -> None:
        job = Job()
        self.run_worker(self._load(side, path, select, job), group=f"load-{side}", exclusive=True)

    async def _blocking(
        self,
        func: Callable[..., _T],
        *args: Any,
        cancel_job: Job,
        **kwargs: Any,
    ) -> _T:
        """Run blocking backend work without abandoning its thread on worker cancellation."""
        task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancel_job.cancel()
            try:
                await asyncio.shield(task)
            except BaseException:
                pass
            raise

    async def _load(self, side: str, path: str, select: str | None, job: Job) -> None:
        panel = self.panel(side)
        self.status(f"Loading {panel.backend.label}:{path or '~'} …")
        try:
            resolved, entries = await self._blocking(
                panel.backend.listdir, path, job=job, cancel_job=job
            )
        except Cancelled:
            return
        except BackendError as exc:
            self.status(str(exc), error=True)
            if not panel.loaded:  # nothing to show yet: say why inside the panel
                panel.set_notice(f"⚠ {exc}\n\nPress R to retry, Q to quit.", error=True)
            return
        panel.show(resolved, entries, select)
        self.refresh_hints()
        self.status("")

    def action_reload(self) -> None:
        for side in (LEFT, RIGHT):
            p = self.panel(side)
            cur = p.current
            self.load(side, p.path or self.start_paths[side], select=cur.name if cur else None)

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
        mod = panel.backend.path_mod
        parent = mod.dirname(panel.path)
        if not panel.loaded:
            self.status("Nothing loaded here yet — press R to retry.", error=True)
        elif parent == panel.path:
            self.status("Already at the top of this file system.")
        else:
            self.load(self.active, parent, select=mod.basename(panel.path))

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
            self.status("Nothing here to open." if panel.loaded else "Not loaded — press R to retry.", error=not panel.loaded)
            return
        row = panel.rows[idx]
        if row is PARENT:
            self.action_parent()
        elif row.is_dir:
            self.load(self.active, panel.backend.join(panel.path, row.name))
        else:
            self.request_transfer(panel, row, ask=True)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_cancel(self) -> None:
        if self.busy and self.job:
            self.job.cancel()
            self.status("Cancelling …")
        else:
            self.status("Nothing to cancel.")

    # -- quit ---------------------------------------------------------------
    def action_quit(self) -> None:
        if self.busy:
            self.run_worker(self._confirm_quit(), group="quit", exclusive=True)
        else:
            self.exit()

    async def _confirm_quit(self) -> None:
        ok = await self._confirm(
            ConfirmScreen(
                "Quit?",
                "An operation is still running.\nQuitting cancels it; partial changes may remain.",
                enter_confirms=False,
                danger=True,
            )
        )
        if ok:
            if self.job:
                self.job.cancel()
            self.exit()

    # -- transfer -----------------------------------------------------------
    def action_copy(self, direction: str) -> None:
        if self.active != (RIGHT if direction == LEFT else LEFT):
            side_from = "left" if direction == RIGHT else "right"
            arrow = "←" if direction == LEFT else "→"
            self.status(f"Shift+{arrow} copies from the {side_from} panel.", error=True)
            return
        entry = self.cur.current
        if entry is None:
            self.status("Nothing selected to copy (move off '..').", error=True)
            return
        self.request_transfer(self.cur, entry, ask=False)

    def request_transfer(self, src: Panel, entry: Entry, ask: bool) -> None:
        dst = self.opposite(src)
        error = self.check_transfer(src, dst, entry)
        if error:
            self.status(error, error=True)
        elif self.busy:
            self.status("Another operation is still running (Ctrl+X cancels it).", error=True)
        else:
            self.busy = True
            self.job = Job()
            self.run_worker(self._transfer_flow(src, dst, entry, ask, self.job), group="op")

    def check_transfer(self, src: Panel, dst: Panel, entry: Entry) -> str | None:
        """Cheap synchronous sanity checks. Returns an error message or None."""
        for p in (src, dst):
            if not p.loaded:
                return f"The {p.side} panel isn't loaded — press R to retry."
        existing = next((e for e in dst.entries if e.name == entry.name), None)
        if existing and existing.is_dir != entry.is_dir:
            kind = lambda e: "a directory" if e.is_dir else "a file"  # noqa: E731
            return f"'{entry.name}' is {kind(entry)} here but {kind(existing)} there — refusing."
        remote = self.backends[RIGHT]
        if remote.is_localhost():
            src_path = src.backend.join(src.path, entry.name)
            dst_path = dst.backend.join(dst.path, entry.name)
            if src.backend.canonical_path(src_path) == dst.backend.canonical_path(dst_path):
                return "Source and destination are the same file (remote is localhost)."
            try:
                if os.path.samefile(src_path, dst_path):
                    return "Source and destination are the same file (remote is localhost)."
            except OSError:
                pass
        return None

    async def _transfer_flow(
        self, src: Panel, dst: Panel, entry: Entry, ask: bool, job: Job
    ) -> None:
        src_path = src.backend.join(src.path, entry.name)
        dst_dir = dst.path
        shown = entry.name + ("/" if entry.is_dir else "")
        try:
            # 1. preflight: size and free space
            self.status(f"Checking {shown} …")
            size = entry.size
            if entry.is_dir:
                size = await self._blocking(src.backend.tree_size, src_path, job=job, cancel_job=job)
            if job.cancelled:
                raise Cancelled()
            free = await self._blocking(dst.backend.free_space, dst_dir, job=job, cancel_job=job)
            if job.cancelled:
                raise Cancelled()
            if size is not None and free is not None and size > free:
                self.status(
                    f"Not enough space on {dst.backend.label}: need {human_size(size)}, "
                    f"only {human_size(free)} free.",
                    error=True,
                )
                return

            # 2. decide whether to ask
            existing = next((e for e in dst.entries if e.name == entry.name), None)
            notes: list[str] = []
            danger = False
            title = "Transfer directory?" if entry.is_dir else "Transfer file?"
            if existing:
                danger = True
                title = "Merge into existing directory?" if entry.is_dir else "Overwrite?"
                notes.append(
                    "Already exists there: files with the same name will be overwritten."
                    if entry.is_dir
                    else "Already exists there and will be overwritten."
                )
            if size is None:
                danger = True
                title = "Large transfer?"
                notes.append("Size could not be determined.")
            elif size >= self.large_bytes:
                danger = True
                title = "Large transfer?"
                notes.append(f"Large transfer (limit {human_size(self.large_bytes)}).")
            if free is None:
                danger = True
                if not notes:
                    title = "Destination space unknown?"
                notes.append("Destination free space could not be determined.")
            if ask or notes:
                detail = f"{shown}\n→ {dst.backend.label}:{dst_dir}"
                if size is not None:
                    detail += f"\nSize: {human_size(size)}"
                if notes:
                    detail += "\n\n[b]" + "\n".join(notes) + "[/b]"
                if not await self._confirm(ConfirmScreen(title, detail, danger=danger)):
                    self.status("Cancelled.")
                    return

            # 3. copy
            started = time.monotonic()
            label = f"{shown} → {dst.backend.label}:{dst_dir}"

            def tick() -> None:
                self.status(
                    f"Copying {label}  {time.monotonic() - started:.0f}s  (Ctrl+X to cancel)"
                )

            tick()
            timer = self.set_interval(1.0, tick)
            result: BackendError | None = None
            try:
                await self._blocking(
                    transfer,
                    src.backend,
                    src_path,
                    dst.backend,
                    dst_dir,
                    job,
                    cancel_job=job,
                )
            except BackendError as exc:
                result = exc
            finally:
                timer.stop()

            # 4. refresh the destination (even after a failure: partial files may exist)
            select = entry.name if not result else (dst.current.name if dst.current else None)
            if dst.path == dst_dir:
                try:
                    refresh_job = Job()
                    resolved, entries = await self._blocking(
                        dst.backend.listdir,
                        dst_dir,
                        job=refresh_job,
                        cancel_job=refresh_job,
                    )
                    dst.show(resolved, entries, select=select)
                    self.refresh_hints()
                except BackendError:
                    pass
            if isinstance(result, Cancelled):
                self.status(
                    f"Cancelled — a partial copy of {shown} may remain in {dst.backend.label}:{dst_dir}",
                    error=True,
                )
            elif result:
                self.status(f"Transfer failed: {result}", error=True)
            else:
                took = time.monotonic() - started
                size_txt = f" ({human_size(size)})" if size is not None else ""
                self.status(f"Copied {shown}{size_txt} → {dst.backend.label}:{dst_dir} in {took:.0f}s")
        except Cancelled:
            self.status("Cancelled.")
        except BackendError as exc:
            self.status(f"Transfer failed: {exc}", error=True)
        finally:
            self.busy = False
            self.job = None

    # -- delete -------------------------------------------------------------
    def action_delete(self) -> None:
        panel = self.cur
        entry = panel.current
        if entry is None:
            self.status("Select a file or folder to delete ('..' can't be deleted).", error=True)
            return
        path = panel.backend.join(panel.path, entry.name)
        if is_protected_path(panel.backend, path):
            self.status(
                f"Refusing to delete {path}: root, top-level and home directories are protected.",
                error=True,
            )
        elif self.busy:
            self.status("Another operation is still running (Ctrl+X cancels it).", error=True)
        else:
            self.busy = True
            self.job = Job()
            self.run_worker(self._delete_flow(panel, entry, path, self.job), group="op")

    async def _delete_flow(self, panel: Panel, entry: Entry, path: str, job: Job) -> None:
        shown = entry.name + ("/" if entry.is_dir else "")
        try:
            size: int | None = entry.size
            if entry.is_dir:
                self.status(f"Measuring {shown} …")
                size = await self._blocking(
                    panel.backend.tree_size, path, job=job, cancel_job=job
                )
            if job.cancelled:
                raise Cancelled()
            lines = [shown, f"on {panel.backend.label}:{panel.path}"]
            if entry.is_dir:
                lines.append(
                    f"\nThe directory and ALL its contents "
                    f"({human_size(size) if size is not None else 'size unknown'}) will be removed."
                )
            elif size is not None:
                lines.append(f"Size: {human_size(size)}")
            lines.append("\n[b]This cannot be undone.[/b]")
            screen = ConfirmScreen("Delete?", "\n".join(lines), enter_confirms=False, danger=True)
            if not await self._confirm(screen):
                self.status("Delete cancelled.")
                return
            if job.cancelled:
                raise Cancelled()

            names = [e.name for e in panel.entries]
            i = names.index(entry.name) if entry.name in names else 0
            neighbour = names[i + 1] if i + 1 < len(names) else (names[i - 1] if i > 0 else None)
            self.status(f"Deleting {shown} …")
            await self._blocking(
                panel.backend.delete, path, entry.is_dir, job, cancel_job=job
            )
            resolved, entries = await self._blocking(
                panel.backend.listdir, panel.path, job=job, cancel_job=job
            )
            panel.show(resolved, entries, select=neighbour)
            self.refresh_hints()
            self.status(f"Deleted {shown}")
        except Cancelled:
            self.status(
                f"Delete cancelled — some contents of {shown} may already be removed.", error=True
            )
        except BackendError as exc:
            self.status(f"Delete failed: {exc}", error=True)
        finally:
            self.busy = False
            if self.job is job:
                self.job = None
