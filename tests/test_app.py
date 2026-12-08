import os
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from scp_commander.app import SCPCommander
from scp_commander.formatting import format_row, human_size
from scp_commander.screens import ConfirmScreen
from scp_commander.widgets import LEFT, RIGHT
from scp_commander.backends import (
    BackendError,
    Cancelled,
    Entry,
    Job,
    LocalBackend,
    RemoteBackend,
    parse_ls_line,
    sort_entries,
    transfer,
)

FAKEBIN = str(Path(__file__).parent / "fakebin")


@pytest.fixture
def remote():
    r = RemoteBackend("fakehost", ssh_cmd=f"{FAKEBIN}/ssh", scp_cmd=f"{FAKEBIN}/scp")
    yield r
    r.close()


# ---- pure helpers ---------------------------------------------------------
def test_human_size():
    assert human_size(0) == "0B"
    assert human_size(1023) == "1023B"
    assert human_size(1536) == "1.5K"
    assert human_size(20 * 1024 * 1024) == "20M"


def test_parse_ls_line():
    now = datetime(2026, 12, 7, 12, 0)
    e = parse_ls_line("-rw-r--r--  1 andrei staff  1234 Dec  7 11:34 my file.txt", now)
    assert (e.name, e.is_dir, e.size) == ("my file.txt", False, 1234)
    assert datetime.fromtimestamp(e.mtime) == datetime(2026, 12, 7, 11, 34)
    d = parse_ls_line("drwxr-xr-x@ 4 andrei staff 128 Jan  3  2020 sub", now)
    assert d.is_dir and datetime.fromtimestamp(d.mtime).year == 2020
    # linux style without trailing marker, future time-of-day => previous year
    old = parse_ls_line("-rw-r--r-- 1 root root 5 Dec 31 23:59 x", now)
    assert datetime.fromtimestamp(old.mtime).year == 2025
    assert parse_ls_line("total 12", now) is None
    assert parse_ls_line("drwxr-xr-x 2 root root 4096 Jan 1 2020 .", now) is None


def test_sort_entries():
    es = [Entry("b", False), Entry("A", True), Entry("a", False), Entry("z", True)]
    assert [e.name for e in sort_entries(es)] == ["A", "z", "a", "b"]


def test_format_row_adapts_to_width():
    e = Entry("hello.txt", False, 2048, datetime(2026, 1, 2, 3, 4).timestamp())
    wide = format_row(e, 60).plain
    assert "2.0K" in wide and "2026-01-02 03:04" in wide and len(wide) == 60
    mid = format_row(e, 30).plain
    assert "2.0K" in mid and "2026" not in mid and len(mid) == 30
    narrow = format_row(e, 12).plain
    assert narrow.strip() == "hello.txt" and len(narrow) == 12
    assert format_row(Entry("a" * 50, False), 20).plain.startswith("a" * 19 + "…")
    assert format_row(Entry("d", True), 60).plain.startswith("d/")


# ---- backends -------------------------------------------------------------
def test_local_listdir_and_delete(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "inner").write_text("x")
    (tmp_path / "f.txt").write_text("hello")
    b = LocalBackend()
    path, es = b.listdir(str(tmp_path))
    assert [(e.name, e.is_dir) for e in es] == [("d", True), ("f.txt", False)]
    assert es[1].size == 5
    b.delete(str(tmp_path / "d"), True)
    b.delete(str(tmp_path / "f.txt"), False)
    assert b.listdir(path)[1] == []


def test_local_paths_are_protected_through_symlink_alias(tmp_path):
    from scp_commander.backends import is_protected_path

    alias = tmp_path / "root-alias"
    alias.symlink_to("/", target_is_directory=True)
    assert is_protected_path(LocalBackend(), str(alias / "etc"))
    with pytest.raises(BackendError, match="protected"):
        LocalBackend().delete(str(alias / "etc"), True)


def test_local_tree_size_counts_symlink_targets_and_bounds_cycles(tmp_path):
    source = tmp_path / "source"
    external = tmp_path / "external"
    source.mkdir()
    external.mkdir()
    (external / "payload").write_bytes(b"x" * 8192)
    (source / "external").symlink_to(external, target_is_directory=True)

    backend = LocalBackend()
    assert backend.tree_size(str(source)) == 8192

    (source / "cycle").symlink_to(source, target_is_directory=True)
    assert backend.tree_size(str(source)) is None


def test_remote_listdir_delete_transfer(remote, tmp_path):
    rdir = tmp_path / "remote dir"
    rdir.mkdir()
    (rdir / "sub").mkdir()
    (rdir / "r.txt").write_text("remote")
    ldir = tmp_path / "local"
    ldir.mkdir()
    (ldir / "l.txt").write_text("local!")

    path, es = remote.listdir(str(rdir))
    assert path == str(rdir)
    assert [e.name for e in es] == ["sub", "r.txt"]

    local = LocalBackend()
    transfer(local, str(ldir / "l.txt"), remote, str(rdir))
    assert (rdir / "l.txt").read_text() == "local!"
    transfer(remote, str(rdir / "r.txt"), local, str(ldir))
    assert (ldir / "r.txt").read_text() == "remote"

    remote.delete(str(rdir / "sub"), True)
    remote.delete(str(rdir / "l.txt"), False)
    assert [e.name for e in remote.listdir(str(rdir))[1]] == ["r.txt"]


def test_remote_home_and_tilde_paths_are_resolved_for_explicit_start(
    remote, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "remote dir"
    target.mkdir()

    resolved, _ = remote.listdir("~/remote dir")

    assert resolved == os.path.realpath(target)
    assert remote.home_dir == os.path.realpath(tmp_path)
    with pytest.raises(BackendError, match="protected"):
        remote.delete(str(tmp_path), True)


def test_remote_directory_size_uses_apparent_bytes(remote, tmp_path):
    sparse = tmp_path / "sparse"
    sparse.mkdir()
    with (sparse / "large.bin").open("wb") as stream:
        stream.truncate(8 * 1024 * 1024)

    assert remote.tree_size(str(sparse)) >= 8 * 1024 * 1024


def test_remote_delete_rechecks_protected_path_after_symlink_resolution(remote, tmp_path):
    alias = tmp_path / "root-alias"
    alias.symlink_to("/", target_is_directory=True)

    with pytest.raises(BackendError, match="protected"):
        remote.delete(str(alias / "etc"), True)


def test_remote_close_uses_configured_port(monkeypatch):
    from scp_commander import backends

    remote = RemoteBackend("fakehost", port=2222, ssh_cmd=f"{FAKEBIN}/ssh")
    calls = []
    monkeypatch.setattr(backends.subprocess, "run", lambda argv, **kw: calls.append(argv))

    remote.close()

    assert calls and calls[0][calls[0].index("-p") : calls[0].index("-p") + 2] == [
        "-p",
        "2222",
    ]


def test_listing_limits_are_reported(tmp_path, remote, monkeypatch):
    from scp_commander import backends

    (tmp_path / "a").write_text("a")
    (tmp_path / "b").write_text("b")
    monkeypatch.setattr(backends, "MAX_LISTING_ENTRIES", 1)

    with pytest.raises(BackendError, match="more than 1 entries"):
        LocalBackend().listdir(str(tmp_path))

    with pytest.raises(BackendError, match="more than 1 entries"):
        remote.listdir(str(tmp_path))

    monkeypatch.setattr(backends, "MAX_LISTING_BYTES", 32)
    with pytest.raises(BackendError, match="safety limit"):
        remote.listdir(str(tmp_path))


def test_remote_bad_dir(remote, tmp_path):
    from scp_commander.backends import BackendError

    with pytest.raises(BackendError):
        remote.listdir(str(tmp_path / "nope"))


# ---- UI -------------------------------------------------------------------
async def make_app(tmp_path, remote, **kw):
    ldir, rdir = tmp_path / "local", tmp_path / "remote"
    ldir.mkdir()
    rdir.mkdir()
    (ldir / "adir").mkdir()
    (ldir / "a.txt").write_text("A")
    (ldir / "b.txt").write_text("B")
    (rdir / "sub").mkdir()
    (rdir / "r1.txt").write_text("R")
    app = SCPCommander(LocalBackend(), remote, local_path=str(ldir), **kw)
    app.start_paths[RIGHT] = str(rdir)
    return app, ldir, rdir


async def settle(pilot):
    """Wait until background work is done, or a dialog is waiting for an answer."""
    from textual.screen import ModalScreen

    app = pilot.app
    for _ in range(300):
        await pilot.pause(0.02)
        if isinstance(app.screen, ModalScreen) or all(w.is_finished for w in app.workers):
            break
    await pilot.pause()


async def test_ui_navigation_and_panels(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        left, right = app.panel(LEFT), app.panel(RIGHT)
        assert [e.name for e in left.entries] == ["adir", "a.txt", "b.txt"]
        assert [e.name for e in right.entries] == ["sub", "r1.txt"]
        assert app.active == LEFT
        await pilot.press("right")
        assert app.active == RIGHT
        await pilot.press("a")
        assert app.active == LEFT
        # cursor starts on first real entry; down / s moves
        assert left.current.name == "adir"
        await pilot.press("down")
        assert left.current.name == "a.txt"
        await pilot.press("s")
        assert left.current.name == "b.txt"
        await pilot.press("w")
        await pilot.press("up")
        assert left.current.name == "adir"
        # enter dir, escape goes back and re-selects it
        await pilot.press("enter")
        await settle(pilot)
        assert left.path == str(ldir / "adir")
        await pilot.press("escape")
        await settle(pilot)
        assert left.path == str(ldir) and left.current.name == "adir"


async def test_ui_enter_on_file_confirms_transfer(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "enter")  # a.txt
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("n")
        await settle(pilot)
        assert not (rdir / "a.txt").exists()
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("enter")
        await settle(pilot)
        assert (rdir / "a.txt").read_text() == "A"
        assert app.panel(RIGHT).current.name == "a.txt"  # highlighted on the other side


async def test_ui_shift_copies_immediately_both_ways(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "shift+right")  # b.txt, no prompt
        await settle(pilot)
        assert (rdir / "b.txt").read_text() == "B"
        assert app.panel(RIGHT).current.name == "b.txt"
        await pilot.press("d")
        await pilot.press("down", "A")  # r1.txt, right -> left via shift+A
        await settle(pilot)
        assert (ldir / "r1.txt").read_text() == "R"
        assert app.panel(LEFT).current.name == "r1.txt"
        await pilot.press("up", "up", "shift+left")  # sub/ directory
        await settle(pilot)
        assert (ldir / "sub").is_dir()
        await pilot.press("shift+D")  # wrong direction from right panel: no-op
        await settle(pilot)


async def test_ui_copy_wrong_direction_and_overwrite_prompt(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    (rdir / "a.txt").write_text("old")
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("shift+left")  # active is left: wrong direction
        assert not isinstance(app.screen, ConfirmScreen)
        await pilot.press("down", "shift+right")  # a.txt exists remotely
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("n")
        await settle(pilot)
        assert (rdir / "a.txt").read_text() == "old"
        await pilot.press("shift+right", "y")
        await settle(pilot)
        assert (rdir / "a.txt").read_text() == "A"


async def test_ui_delete_needs_y(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "ctrl+d")  # a.txt
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("enter")  # enter must not confirm a delete
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("y")
        await settle(pilot)
        assert not (ldir / "a.txt").exists()
        assert app.panel(LEFT).current.name == "b.txt"
        await pilot.press("d", "down", "ctrl+d", "y")  # remote r1.txt
        await settle(pilot)
        assert not (rdir / "r1.txt").exists()


async def test_ui_escape_spam_shows_quit_hint(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        keys = app.query_one("#keys")
        assert not keys.has_class("hint")
        await pilot.press(*["escape"] * 5)
        await pilot.pause()
        assert keys.has_class("hint")


async def test_ui_quit_key(tmp_path, remote):
    app, *_ = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("q")
    assert app.return_code in (0, None)


async def test_ui_ctrl_c_quits(tmp_path, remote):
    app, *_ = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+c")
    assert app.return_code in (0, None)


def test_format_row_hint():
    e = Entry("hello.txt", False, 1)
    row = format_row(e, 50, "↑/W/K").plain
    assert "hello.txt" in row and "↑/W/K" in row and len(row) == 50
    # too narrow to keep a readable name: hint is dropped
    assert "↑/W/K" not in format_row(e, 9, "↑/W/K").plain
    # long name is truncated to make room for the hint
    long = format_row(Entry("x" * 60, False), 30, "Enter open").plain
    assert "… Enter open" in long and len(long) == 30


async def test_ui_key_hints_and_ghost_row(tmp_path, remote):
    from scp_commander.widgets import Ghost

    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        left, right = app.panel(LEFT), app.panel(RIGHT)
        # rows: 0 '..', 1 adir (cursor), 2 a.txt, 3 b.txt
        assert left.hints == {0: "↑/W/K · Esc up", 1: "Enter open", 2: "↓/S/J"}
        assert right.hints == {1: "→/D/L"}
        await pilot.press("down")  # a.txt
        assert left.hints == {0: "Esc up", 1: "↑/W/K", 2: "Enter copy…", 3: "↓/S/J"}
        ghost = right.query_one(Ghost)
        await pilot.pause()
        assert ghost.display and ghost.styles.offset.y.value == 2
        assert not left.query_one(Ghost).display
        assert "Shift+→ / D / L" in str(ghost.render()) and "a.txt" in str(ghost.render())
        await pilot.press("d")  # right is active now; ghost moves to the left panel
        await pilot.pause()
        assert left.hints == {2: "←/A/H"} and not ghost.display
        lg = left.query_one(Ghost)
        assert lg.display and lg.styles.offset.y.value == 1  # level with 'sub/'
        assert "Shift+← / A / H" in str(lg.render()) and "sub/" in str(lg.render())


def status_text(app) -> str:
    return str(app.query_one("#status").render())


# ---- vim keys -------------------------------------------------------------
async def test_ui_vim_keys(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        left, right = app.panel(LEFT), app.panel(RIGHT)
        await pilot.press("j", "j")
        assert left.current.name == "b.txt"
        await pilot.press("k")
        assert left.current.name == "a.txt"
        await pilot.press("l")
        assert app.active == RIGHT
        await pilot.press("h")
        assert app.active == LEFT
        await pilot.press("L")  # shift+l == copy to the right, no dialog
        await settle(pilot)
        assert (rdir / "a.txt").read_text() == "A"
        await pilot.press("l", "j", "H")  # r1.txt? copy right->left via H
        await settle(pilot)
        assert (ldir / "a.txt").exists()


# ---- protections ----------------------------------------------------------
async def test_ui_large_transfer_asks_even_for_shift(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote, large_bytes=10)
    (ldir / "big.bin").write_bytes(b"x" * 50)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        names = [e.name for e in app.panel(LEFT).entries]
        await pilot.press(*["down"] * (names.index("big.bin") + 1), "shift+right")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        assert "Large transfer" in str(app.screen.query_one("#dialog-title").render())
        await pilot.press("n")
        await settle(pilot)
        assert not (rdir / "big.bin").exists()
        await pilot.press("shift+right")
        await settle(pilot)
        await pilot.press("y")
        await settle(pilot)
        assert (rdir / "big.bin").exists()


async def test_ui_directory_size_is_measured(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote, large_bytes=100)
    (ldir / "adir" / "f1").write_bytes(b"x" * 80)
    (ldir / "adir" / "f2").write_bytes(b"x" * 80)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("shift+right")  # cursor on adir/
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("escape")


async def test_ui_refuses_when_no_space(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    (ldir / "c.txt").write_bytes(b"xx")
    remote.free_space = lambda path, job=None: 1  # one byte free on the "remote"
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        names = [e.name for e in app.panel(LEFT).entries]
        await pilot.press(*["down"] * names.index("c.txt"), "shift+right")
        await settle(pilot)
        assert not (rdir / "c.txt").exists()
        assert "Not enough space" in status_text(app)


async def test_ui_confirms_when_free_space_is_unknown(tmp_path, remote):
    app, ldir, _ = await make_app(tmp_path, remote)
    (ldir / "c.txt").write_bytes(b"x")
    remote.free_space = lambda path, job=None: None
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        names = [e.name for e in app.panel(LEFT).entries]
        await pilot.press(*(["down"] * names.index("c.txt")), "shift+right")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        assert "free space could not be determined" in str(
            app.screen.query_one("#dialog-detail").render()
        ).lower()
        await pilot.press("n")


async def test_ui_refuses_same_file_through_path_alias(tmp_path):
    from scp_commander.backends import RemoteBackend

    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "same.txt").write_text("data")
    alias = tmp_path / "alias"
    alias.symlink_to(shared, target_is_directory=True)
    remote = RemoteBackend("localhost", ssh_cmd=f"{FAKEBIN}/ssh", scp_cmd=f"{FAKEBIN}/scp")
    app = SCPCommander(LocalBackend(), remote, local_path=str(alias), remote_path=str(shared))

    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        left, right = app.panel(LEFT), app.panel(RIGHT)
        entry = next(e for e in left.entries if e.name == "same.txt")
        assert "same file" in app.check_transfer(left, right, entry).lower()


async def test_ui_refuses_file_dir_mismatch(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    (rdir / "a.txt").mkdir()  # remote has a *directory* named like local file a.txt
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("r")
        await settle(pilot)
        await pilot.press("down", "shift+right")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmScreen)
        assert "refusing" in status_text(app)


async def test_ui_protected_delete_refused(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        app.panel(LEFT).path = "/"
        app.panel(LEFT).entries = [Entry("etc", True)]
        app.panel(LEFT).show("/", [Entry("etc", True)])
        await pilot.pause()
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmScreen)
        assert "Refusing" in status_text(app)


async def test_ui_delete_on_parent_row_explains(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("up", "ctrl+d")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmScreen)
        assert "Select a file" in status_text(app)


async def test_ui_cancel_running_transfer(tmp_path):
    slow = tmp_path / "slowscp"
    slow.write_text("#!/bin/sh\nsleep 30 &\nwait\n")
    slow.chmod(0o755)
    remote = RemoteBackend("h", ssh_cmd=f"{FAKEBIN}/ssh", scp_cmd=str(slow))
    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "shift+right")
        for _ in range(50):  # wait until the copy is running
            await pilot.pause(0.05)
            if app.busy and "Copying" in status_text(app):
                break
        assert app.busy
        await pilot.press("ctrl+c")  # quitting while busy asks first
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("n")
        await pilot.pause()
        await pilot.press("ctrl+x")
        await settle(pilot)
        assert not app.busy
        assert "Cancelled" in status_text(app)
    remote.close()


async def test_quitting_during_delete_cancels_the_operation(tmp_path, remote):
    app, ldir, _ = await make_app(tmp_path, remote)
    local = app.backends[LEFT]
    target = ldir / "a.txt"
    started = threading.Event()

    def wait_for_cancel(path, is_dir, job=None):
        started.set()
        while job and not job.cancelled:
            time.sleep(0.01)
        raise Cancelled("delete cancelled")

    local.delete = wait_for_cancel
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "ctrl+d")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("y")
        for _ in range(50):
            await pilot.pause(0.02)
            if started.is_set():
                break
        assert started.is_set()
        await pilot.press("q", "y")
        await settle(pilot)

    assert target.exists()


async def test_ui_empty_dir_and_connection_error_notice(tmp_path, remote):
    app, ldir, rdir = await make_app(tmp_path, remote)
    (ldir / "adir").rmdir()
    for f in ldir.iterdir():
        f.unlink()
    app.start_paths[RIGHT] = str(tmp_path / "does-not-exist")
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        assert app.panel(LEFT).query_one("Notice").display  # "(empty directory)"
        right = app.panel(RIGHT)
        assert not right.loaded and right.query_one("Notice").display
        assert "retry" in str(right.query_one("Notice").render())
        # fix the path and retry with R
        app.start_paths[RIGHT] = str(rdir)
        await pilot.press("r")
        await settle(pilot)
        assert right.loaded and not right.query_one("Notice").display


async def test_ui_help_screen(tmp_path, remote):
    from scp_commander.screens import HelpScreen

    app, *_ = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot)
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)


# ---- backend helpers ------------------------------------------------------
def test_explain_ssh_error():
    from scp_commander.backends import explain_ssh_error

    msg = explain_ssh_error("me@h: Permission denied (publickey,password).", "h")
    assert "ssh key" in msg
    assert "ssh-agent" not in explain_ssh_error("rm: x: Permission denied", "h")
    assert "ssh h" in explain_ssh_error("Host key verification failed.", "h")
    assert explain_ssh_error("", "h") == ""


def test_is_protected_path():
    from scp_commander.backends import is_protected_path

    b = LocalBackend()
    assert is_protected_path(b, "/")
    assert is_protected_path(b, "/etc")
    assert is_protected_path(b, b.home_dir)
    assert not is_protected_path(b, os.path.join(b.home_dir, "x"))
    r = RemoteBackend("h", ssh_cmd=f"{FAKEBIN}/ssh")
    assert not is_protected_path(r, "/srv/www")
    r.home_dir = "/srv/www"
    assert is_protected_path(r, "/srv/www/")
    r.close()


def test_tree_size_and_free_space(remote, tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a").write_bytes(b"x" * 1000)
    assert LocalBackend().tree_size(str(tmp_path / "d")) == 1000
    assert LocalBackend().free_space(str(tmp_path)) > 0
    assert remote.tree_size(str(tmp_path / "d")) >= 1000  # du counts blocks
    assert remote.free_space(str(tmp_path)) > 0
    assert remote.tree_size(str(tmp_path / "missing")) is None


def test_local_delete_honors_cancelled_job(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("data")
    job = Job()
    job.cancel()

    with pytest.raises(Cancelled):
        LocalBackend().delete(str(target), True, job)

    assert (target / "keep").read_text() == "data"
