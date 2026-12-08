import os
from datetime import datetime
from pathlib import Path

import pytest

from scp_commander.app import LEFT, RIGHT, ConfirmScreen, SCPCommander, format_row, human_size
from scp_commander.backends import (
    Entry,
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


def test_remote_bad_dir(remote, tmp_path):
    from scp_commander.backends import BackendError

    with pytest.raises(BackendError):
        remote.listdir(str(tmp_path / "nope"))


# ---- UI -------------------------------------------------------------------
async def make_app(tmp_path, remote):
    ldir, rdir = tmp_path / "local", tmp_path / "remote"
    ldir.mkdir()
    rdir.mkdir()
    (ldir / "adir").mkdir()
    (ldir / "a.txt").write_text("A")
    (ldir / "b.txt").write_text("B")
    (rdir / "sub").mkdir()
    (rdir / "r1.txt").write_text("R")
    app = SCPCommander(LocalBackend(), remote, local_path=str(ldir))
    app.start_paths[RIGHT] = str(rdir)
    return app, ldir, rdir


async def settle(pilot):
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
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
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("n")
        await settle(pilot)
        assert not (rdir / "a.txt").exists()
        await pilot.press("enter")
        await pilot.pause()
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
        await pilot.pause()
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
        await pilot.pause()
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


def test_format_row_hint():
    e = Entry("hello.txt", False, 1)
    row = format_row(e, 50, "↑/W").plain
    assert "hello.txt" in row and "↑/W" in row and len(row) == 50
    # too narrow to keep a readable name: hint is dropped
    assert "↑/W" not in format_row(e, 9, "↑/W").plain
    # long name is truncated to make room for the hint
    long = format_row(Entry("x" * 60, False), 30, "Enter open").plain
    assert "… Enter open" in long and len(long) == 30


async def test_ui_key_hints_and_ghost_row(tmp_path, remote):
    from scp_commander.app import Ghost

    app, ldir, rdir = await make_app(tmp_path, remote)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot)
        left, right = app.panel(LEFT), app.panel(RIGHT)
        # rows: 0 '..', 1 adir (cursor), 2 a.txt, 3 b.txt
        assert left.hints == {0: "↑/W · Esc up", 1: "Enter open", 2: "↓/S"}
        assert right.hints == {1: "→/D"}
        await pilot.press("down")  # a.txt
        assert left.hints == {0: "Esc up", 1: "↑/W", 2: "Enter copy…", 3: "↓/S"}
        ghost = right.query_one(Ghost)
        await pilot.pause()
        assert ghost.display and ghost.styles.offset.y.value == 2
        assert not left.query_one(Ghost).display
        assert "Shift+→ / D" in str(ghost.render()) and "a.txt" in str(ghost.render())
        await pilot.press("d")  # right is active now; ghost moves to the left panel
        await pilot.pause()
        assert left.hints == {2: "←/A"} and not ghost.display
        lg = left.query_one(Ghost)
        assert lg.display and lg.styles.offset.y.value == 1  # level with 'sub/'
        assert "Shift+← / A" in str(lg.render()) and "sub/" in str(lg.render())
