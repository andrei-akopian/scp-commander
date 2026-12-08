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
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

LOCALHOST_NAMES = {"localhost", "127.0.0.1", "::1"}


class BackendError(Exception):
    """A file operation failed; the message is meant to be shown to the user."""


class Cancelled(BackendError):
    """The user cancelled a running transfer."""


@dataclass(frozen=True)
class Entry:
    name: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0


def sort_entries(entries: list[Entry]) -> list[Entry]:
    """Directories first, then case-insensitive by name."""
    return sorted(entries, key=lambda e: (not e.is_dir, e.name.lower(), e.name))


def explain_ssh_error(stderr: str, host: str = "") -> str:
    """Turn raw ssh/scp stderr into a one-line message, with a hint for common failures."""
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    last = lines[-1] if lines else ""
    low = (stderr or "").lower()
    if "permission denied (" in low:  # ssh authentication failure, not a remote rm/cp error
        return f"{last} — passwords can't be typed here; use an ssh key or ssh-agent."
    if "host key verification failed" in low or "host identification has changed" in low:
        return f"{last} — run `ssh {host}` once in a normal terminal to check the host key."
    if "could not resolve hostname" in low or "name or service not known" in low:
        return f"{last} — check the host name."
    if "connection refused" in low or "timed out" in low or "no route to host" in low:
        return f"{last} — check host, port (-p) and network."
    return last


class Backend:
    label: str = ""
    path_mod = os.path  # os.path or posixpath, used for joining/splitting paths
    home_dir: str | None = None

    def listdir(self, path: str) -> tuple[str, list[Entry]]:
        """Return (resolved absolute path, sorted entries without '..')."""
        raise NotImplementedError

    def join(self, path: str, name: str) -> str:
        return self.path_mod.join(path, name)

    def delete(self, path: str, is_dir: bool) -> None:
        raise NotImplementedError

    def tree_size(self, path: str) -> int | None:
        """Total bytes below `path`, or None when it could not be determined in time."""
        raise NotImplementedError

    def free_space(self, path: str) -> int | None:
        """Free bytes on the file system holding `path`, or None if unknown."""
        raise NotImplementedError

    def close(self) -> None:
        pass


class LocalBackend(Backend):
    label = "local"

    def __init__(self) -> None:
        self.home_dir = os.path.expanduser("~")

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
                        Entry(de.name, stat.S_ISDIR(st.st_mode), st.st_size, st.st_mtime)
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

    def tree_size(self, path: str, budget: float = 5.0) -> int | None:
        deadline = time.monotonic() + budget
        total = 0
        stack = [path]
        while stack:
            if time.monotonic() > deadline:
                return None
            try:
                with os.scandir(stack.pop()) as it:
                    for de in it:
                        try:
                            if de.is_dir(follow_symlinks=False):
                                stack.append(de.path)
                            else:
                                total += de.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def free_space(self, path: str) -> int | None:
        try:
            return shutil.disk_usage(path).free
        except OSError:
            return None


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
    path_mod = posixpath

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
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={self._ctl_dir}/%C",
            "-o", "ControlPersist=120",
        ]  # fmt: skip
        if identity:
            self._common += ["-i", identity]

    @property
    def hostname(self) -> str:
        return self.host.rsplit("@", 1)[-1]

    def is_localhost(self) -> bool:
        return self.hostname in LOCALHOST_NAMES

    # -- helpers -----------------------------------------------------------
    def _ssh(self, remote_cmd: str, timeout: float = 60) -> str:
        argv = [self.ssh_cmd, *self._common]
        if self.port:
            argv += ["-p", str(self.port)]
        argv += [self.host, remote_cmd]
        try:
            res = subprocess.run(
                argv, capture_output=True, text=True, errors="replace", timeout=timeout
            )
        except subprocess.TimeoutExpired as exc:
            raise BackendError(f"{self.host}: no answer within {timeout:.0f}s") from exc
        except OSError as exc:
            raise BackendError(f"cannot run {self.ssh_cmd}: {exc}") from exc
        if res.returncode != 0:
            raise BackendError(
                explain_ssh_error(res.stderr, self.host) or f"ssh exited with {res.returncode}"
            )
        return res.stdout

    def scp_argv(self, src: str, dst: str) -> list[str]:
        argv = [self.scp_cmd, *self._common, "-r", "-p"]
        if self.port:
            argv += ["-P", str(self.port)]
        return [*argv, "--", src, dst]

    def remote_spec(self, path: str) -> str:
        return f"{self.host}:{path}"

    # -- interface ---------------------------------------------------------
    def listdir(self, path: str) -> tuple[str, list[Entry]]:
        cd = f"cd -- {shlex.quote(path)}" if path else "cd"
        out = self._ssh(f"{cd} || exit 3; pwd; LC_ALL=C ls -lAL 2>/dev/null; true")
        lines = out.splitlines()
        if not lines:
            raise BackendError(f"{path or '~'}: cannot read directory")
        resolved = lines[0]
        if not path:
            self.home_dir = resolved
        entries = [e for e in (parse_ls_line(l) for l in lines[1:]) if e]
        return resolved, sort_entries(entries)

    def delete(self, path: str, is_dir: bool) -> None:
        flag = "-rf" if is_dir else "-f"
        self._ssh(f"rm {flag} -- {shlex.quote(path)}")

    def tree_size(self, path: str) -> int | None:
        try:
            out = self._ssh(f"du -sk -- {shlex.quote(path)} 2>/dev/null | tail -1", timeout=20)
            return int(out.split()[0]) * 1024
        except (BackendError, ValueError, IndexError):
            return None

    def free_space(self, path: str) -> int | None:
        try:
            out = self._ssh(f"df -Pk -- {shlex.quote(path)} | tail -1", timeout=15)
            return int(out.split()[3]) * 1024
        except (BackendError, ValueError, IndexError):
            return None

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


class Job:
    """Handle that lets another thread cancel a running transfer."""

    def __init__(self) -> None:
        self.cancelled = False
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def attach(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._proc = proc
            if self.cancelled:
                proc.terminate()

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()


def transfer(
    src: Backend, src_path: str, dst: Backend, dst_dir: str, job: Job | None = None
) -> None:
    """Copy src_path (file or directory) into dst_dir on the other backend via scp."""
    if isinstance(src, RemoteBackend) and isinstance(dst, LocalBackend):
        argv = src.scp_argv(src.remote_spec(src_path), dst_dir.rstrip("/") + "/")
        host = src.host
    elif isinstance(src, LocalBackend) and isinstance(dst, RemoteBackend):
        argv = dst.scp_argv(src_path, dst.remote_spec(dst_dir.rstrip("/") + "/"))
        host = dst.host
    else:
        raise BackendError("transfer needs one local and one remote side")
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"
        )
    except OSError as exc:
        raise BackendError(f"cannot run scp: {exc}") from exc
    if job:
        job.attach(proc)
    _, err = proc.communicate()
    if job and job.cancelled:
        raise Cancelled("transfer cancelled")
    if proc.returncode != 0:
        raise BackendError(explain_ssh_error(err, host) or f"scp exited with {proc.returncode}")


def is_protected_path(backend: Backend, path: str) -> bool:
    """Paths that must never be deleted from the UI: root, top-level dirs, and $HOME."""
    mod = backend.path_mod
    path = mod.normpath(path)
    if path == mod.sep or mod.dirname(path) == mod.sep:
        return True
    return backend.home_dir is not None and path == mod.normpath(backend.home_dir)
