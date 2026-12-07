"""File-system backends: the local disk and a remote host reached over ssh/scp.

Both expose the same small interface so the UI does not care which side it is
talking to. All methods are blocking; the UI calls them from worker threads.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import shutil
import stat as _stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta


class BackendError(Exception):
    """Raised when a file operation fails (message is user presentable)."""


@dataclass(frozen=True)
class Entry:
    name: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0


def sort_entries(entries: list[Entry]) -> list[Entry]:
    """Directories first, then case-insensitive by name."""
    return sorted(entries, key=lambda e: (not e.is_dir, e.name.lower(), e.name))


class Backend:
    label: str = ""
    sep_path = os.path

    def home(self) -> str:
        raise NotImplementedError

    def listdir(self, path: str) -> tuple[str, list[Entry]]:
        """Return (resolved absolute path, sorted entries without '..')."""
        raise NotImplementedError

    def join(self, path: str, name: str) -> str:
        return self.sep_path.join(path, name)

    def delete(self, path: str, is_dir: bool) -> None:
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - default no-op
        pass


class LocalBackend(Backend):
    label = "local"

    def home(self) -> str:
        return os.path.expanduser("~")

    def listdir(self, path: str) -> tuple[str, list[Entry]]:
        path = os.path.abspath(os.path.expanduser(path))
        entries: list[Entry] = []
        try:
            with os.scandir(path) as it:
                for de in it:
                    try:
                        st = de.stat()  # follow symlinks
                    except OSError:
                        try:
                            st = de.stat(follow_symlinks=False)  # broken link
                        except OSError:
                            continue
                    entries.append(
                        Entry(de.name, _stat.S_ISDIR(st.st_mode), st.st_size, st.st_mtime)
                    )
        except OSError as exc:
            raise BackendError(f"{path}: {exc.strerror or exc}") from exc
        return path, sort_entries(entries)

    def delete(self, path: str, is_dir: bool) -> None:
        try:
            if is_dir and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
        except OSError as exc:
            raise BackendError(f"delete failed: {exc.strerror or exc}") from exc


# perms links owner group size Mon day (time|year) name
_LS_RE = re.compile(
    r"^(?P<perm>[-dlbcps?][-rwxsStT?]{9})[@+.]?\s+\d+\s+\S+\s+(?:\S+\s+)?"
    r"(?P<size>\d+)\s+(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+"
    r"(?P<when>\d{1,2}:\d{2}|\d{4})\s(?P<name>.+)$"
)


def parse_ls_line(line: str, now: datetime | None = None) -> Entry | None:
    """Parse one line of `LC_ALL=C ls -lAL` output. Returns None if not a file/dir."""
    m = _LS_RE.match(line.rstrip("\r\n"))
    if not m:
        return None
    now = now or datetime.now()
    name = m["name"]
    if name in (".", ".."):
        return None
    when = m["when"]
    try:
        if ":" in when:
            hh, mm = map(int, when.split(":"))
            dt = datetime.strptime(f"{now.year} {m['mon']} {m['day']}", "%Y %b %d").replace(
                hour=hh, minute=mm
            )
            if dt > now + timedelta(days=1):
                dt = dt.replace(year=now.year - 1)
        else:
            dt = datetime.strptime(f"{when} {m['mon']} {m['day']}", "%Y %b %d")
        mtime = dt.timestamp()
    except ValueError:
        mtime = 0.0
    return Entry(name, m["perm"][0] == "d", int(m["size"]), mtime)


class RemoteBackend(Backend):
    sep_path = posixpath

    def __init__(
        self,
        host: str,
        port: int | None = None,
        identity: str | None = None,
        ssh_cmd: str = "ssh",
        scp_cmd: str = "scp",
    ) -> None:
        self.host = host
        self.label = host
        self.port = port
        self.identity = identity
        self.ssh_cmd = ssh_cmd
        self.scp_cmd = scp_cmd
        # Short path: unix socket paths are length limited.
        self._ctl_dir = tempfile.mkdtemp(prefix="scpc", dir="/tmp")
        self._common = [
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={self._ctl_dir}/%C",
            "-o", "ControlPersist=120",
        ]  # fmt: skip
        if identity:
            self._common += ["-i", identity]

    # -- helpers -----------------------------------------------------------
    def _ssh(self, remote_cmd: str) -> str:
        argv = [self.ssh_cmd, *self._common]
        if self.port:
            argv += ["-p", str(self.port)]
        argv += [self.host, remote_cmd]
        try:
            res = subprocess.run(argv, capture_output=True, text=True, errors="replace")
        except OSError as exc:
            raise BackendError(f"cannot run {self.ssh_cmd}: {exc}") from exc
        if res.returncode != 0:
            err = (res.stderr or "").strip().splitlines()
            raise BackendError(err[-1] if err else f"ssh exited with {res.returncode}")
        return res.stdout

    def scp_argv(self, src: str, dst: str) -> list[str]:
        argv = [self.scp_cmd, *self._common, "-r", "-p"]
        if self.port:
            argv += ["-P", str(self.port)]
        return [*argv, "--", src, dst]

    def remote_spec(self, path: str) -> str:
        return f"{self.host}:{path}"

    # -- interface ---------------------------------------------------------
    def home(self) -> str:
        return ""  # empty means "login directory"

    def listdir(self, path: str) -> tuple[str, list[Entry]]:
        cd = f"cd -- {shlex.quote(path)}" if path else "cd"
        out = self._ssh(f"{cd} || exit 3; pwd; LC_ALL=C ls -lAL 2>/dev/null; true")
        lines = out.splitlines()
        if not lines:
            raise BackendError(f"{path or '~'}: cannot read directory")
        resolved = lines[0]
        entries = [e for e in (parse_ls_line(l) for l in lines[1:]) if e]
        return resolved, sort_entries(entries)

    def delete(self, path: str, is_dir: bool) -> None:
        flag = "-rf" if is_dir else "-f"
        self._ssh(f"rm {flag} -- {shlex.quote(path)}")

    def close(self) -> None:
        try:
            subprocess.run(
                [self.ssh_cmd, *self._common, "-O", "exit", self.host],
                capture_output=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(self._ctl_dir, ignore_errors=True)


def transfer(src: Backend, src_path: str, dst: Backend, dst_dir: str) -> None:
    """Copy src_path (file or directory) into dst_dir on the other backend via scp."""
    if isinstance(src, RemoteBackend) and isinstance(dst, LocalBackend):
        argv = src.scp_argv(src.remote_spec(src_path), dst_dir.rstrip("/") + "/")
    elif isinstance(src, LocalBackend) and isinstance(dst, RemoteBackend):
        argv = dst.scp_argv(src_path, dst.remote_spec(dst_dir.rstrip("/") + "/"))
    else:
        raise BackendError("transfer needs one local and one remote side")
    try:
        res = subprocess.run(argv, capture_output=True, text=True, errors="replace")
    except OSError as exc:
        raise BackendError(f"cannot run scp: {exc}") from exc
    if res.returncode != 0:
        err = (res.stderr or "").strip().splitlines()
        raise BackendError(err[-1] if err else f"scp exited with {res.returncode}")
