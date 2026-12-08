"""File-system backends: the local disk and a remote host reached over ssh/scp.

Both expose the same small interface so the UI does not care which side it is
talking to. All methods are blocking; the UI calls them from worker threads.
"""

from __future__ import annotations

import os
import posixpath
import re
import selectors
import shlex
import signal
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

LOCALHOST_NAMES = {"localhost", "127.0.0.1", "::1"}
MAX_LISTING_ENTRIES = 20_000
MAX_LISTING_BYTES = 8 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024


class BackendError(Exception):
    """A file operation failed; the message is meant to be shown to the user."""


class Cancelled(BackendError):
    """The user cancelled a running backend operation."""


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

    def listdir(self, path: str, job: Job | None = None) -> tuple[str, list[Entry]]:
        """Return (resolved absolute path, sorted entries without '..')."""
        raise NotImplementedError

    def join(self, path: str, name: str) -> str:
        return self.path_mod.join(path, name)

    def canonical_path(self, path: str) -> str:
        """Return the backend's physical path when already known, otherwise normalized."""
        return self.path_mod.normpath(path)

    def delete(self, path: str, is_dir: bool, job: Job | None = None) -> None:
        raise NotImplementedError

    def tree_size(self, path: str, job: Job | None = None) -> int | None:
        """Total bytes below `path`, or None when it could not be determined in time."""
        raise NotImplementedError

    def free_space(self, path: str, job: Job | None = None) -> int | None:
        """Free bytes on the file system holding `path`, or None if unknown."""
        raise NotImplementedError

    def close(self) -> None:
        pass


class LocalBackend(Backend):
    label = "local"

    def __init__(self) -> None:
        self.home_dir = os.path.realpath(os.path.expanduser("~"))

    def canonical_path(self, path: str) -> str:
        path = os.path.abspath(os.path.expanduser(path))
        if path == os.path.sep:
            return path
        parent, name = os.path.split(path)
        return os.path.join(os.path.realpath(parent or os.path.sep), name)

    def listdir(self, path: str, job: Job | None = None) -> tuple[str, list[Entry]]:
        path = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
        entries: list[Entry] = []
        try:
            with os.scandir(path) as it:
                scanned = 0
                for de in it:
                    if job and job.cancelled:
                        raise Cancelled("listing cancelled")
                    scanned += 1
                    if scanned > MAX_LISTING_ENTRIES:
                        raise BackendError(
                            f"{path}: more than {MAX_LISTING_ENTRIES:,} entries; "
                            "refusing to load an unbounded listing."
                        )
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

    def delete(self, path: str, is_dir: bool, job: Job | None = None) -> None:
        path = self.canonical_path(path)
        if is_protected_path(self, path):
            raise BackendError(f"refusing to delete protected path: {path}")
        try:
            if job and job.cancelled:
                raise Cancelled("delete cancelled")
            if is_dir and not os.path.islink(path):
                self._delete_tree(path, job)
            else:
                os.remove(path)
        except Cancelled:
            raise
        except OSError as exc:
            raise BackendError(f"delete failed: {exc.strerror or exc}") from exc

    def _delete_tree(self, path: str, job: Job | None) -> None:
        """Delete bottom-up, checking cancellation between entries and never following links."""
        stack: list[tuple[str, os.ScandirIterator]] = [(path, os.scandir(path))]
        try:
            while stack:
                if job and job.cancelled:
                    raise Cancelled("delete cancelled; some contents may already be removed")
                current, entries = stack[-1]
                try:
                    entry = next(entries)
                except StopIteration:
                    entries.close()
                    stack.pop()
                    os.rmdir(current)
                    continue
                child = entry.path
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((child, os.scandir(child)))
                    else:
                        os.remove(child)
                except OSError as exc:
                    raise BackendError(f"delete failed: {exc.strerror or exc}") from exc
        finally:
            for _, entries in stack:
                entries.close()

    def tree_size(
        self, path: str, job: Job | None = None, budget: float = 5.0
    ) -> int | None:
        deadline = time.monotonic() + budget
        total = 0
        stack: list[tuple[str, bool, tuple[int, int] | None]] = [(path, False, None)]
        active: set[tuple[int, int]] = set()
        while stack:
            if job and job.cancelled:
                raise Cancelled("size check cancelled")
            if time.monotonic() > deadline:
                return None
            current, exiting, identity = stack.pop()
            if exiting:
                if identity is not None:
                    active.discard(identity)
                continue
            try:
                st = os.stat(current, follow_symlinks=True)
                if stat.S_ISDIR(st.st_mode):
                    identity = (st.st_dev, st.st_ino)
                    if identity in active:
                        return None  # symlink cycle; report unknown rather than undercount
                    active.add(identity)
                    stack.append((current, True, identity))
                    with os.scandir(current) as it:
                        for de in it:
                            if job and job.cancelled:
                                raise Cancelled("size check cancelled")
                            if time.monotonic() > deadline:
                                return None
                            child_stat = de.stat(follow_symlinks=True)
                            if stat.S_ISDIR(child_stat.st_mode):
                                stack.append((de.path, False, None))
                            else:
                                total += child_stat.st_size
                else:
                    total += st.st_size
            except OSError:
                return None
        return total

    def free_space(self, path: str, job: Job | None = None) -> int | None:
        if job and job.cancelled:
            raise Cancelled("operation cancelled")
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


def _signal_process_group(proc: subprocess.Popen, sig: int) -> None:
    """Signal a process launched in its own session, falling back to its direct PID."""
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        if proc.poll() is None:
            try:
                proc.send_signal(sig)
            except OSError:
                pass


def _terminate_process_tree(proc: subprocess.Popen, grace: float = 1.0) -> None:
    """Stop the subprocess group, escalating so pipe readers cannot be stranded."""
    _signal_process_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        _signal_process_group(proc, signal.SIGKILL)
        proc.wait()
        return
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, PermissionError):
        return
    _signal_process_group(proc, signal.SIGKILL)


def _run_process(
    argv: list[str],
    *,
    timeout: float | None = None,
    job: Job | None = None,
    max_stdout_bytes: int | None = None,
) -> tuple[str, str, int]:
    """Run a command with bounded pipe capture, cancellation, timeout, and child cleanup."""
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    if job:
        job.attach(proc)

    stdout = bytearray()
    stderr = bytearray()
    exceeded_output_limit = False
    deadline = time.monotonic() + timeout if timeout is not None else None
    selector = selectors.DefaultSelector()
    try:
        assert proc.stdout is not None and proc.stderr is not None
        selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
        selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map() or proc.poll() is None:
            if job and job.cancelled:
                _terminate_process_tree(proc)
                raise Cancelled("operation cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                _terminate_process_tree(proc)
                raise subprocess.TimeoutExpired(argv, timeout)

            for key, _ in selector.select(0.1):
                try:
                    chunk = os.read(key.fileobj.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if key.data == "stdout":
                    if max_stdout_bytes is None:
                        stdout.extend(chunk)
                    else:
                        room = max_stdout_bytes - len(stdout)
                        if room > 0:
                            stdout.extend(chunk[:room])
                        if len(chunk) > room and not exceeded_output_limit:
                            exceeded_output_limit = True
                            _terminate_process_tree(proc)
                elif len(stderr) < MAX_STDERR_BYTES:
                    stderr.extend(chunk[: MAX_STDERR_BYTES - len(stderr)])

        if job and job.cancelled:
            raise Cancelled("operation cancelled")
        if exceeded_output_limit:
            raise BackendError("command output exceeded the configured safety limit")
        return (
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
            proc.wait(),
        )
    finally:
        selector.close()
        if proc.poll() is None:
            _terminate_process_tree(proc)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
        if job:
            job.detach(proc)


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
        self._remote_os: str | None = None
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
    def _ssh(
        self,
        remote_cmd: str,
        timeout: float | None = 60,
        job: Job | None = None,
        max_stdout_bytes: int | None = None,
    ) -> str:
        argv = [self.ssh_cmd, *self._common]
        if self.port:
            argv += ["-p", str(self.port)]
        argv += [self.host, remote_cmd]
        try:
            stdout, stderr, returncode = _run_process(
                argv,
                timeout=timeout,
                job=job,
                max_stdout_bytes=max_stdout_bytes,
            )
        except subprocess.TimeoutExpired as exc:
            limit = f"{timeout:.0f}s" if timeout is not None else "the timeout"
            raise BackendError(f"{self.host}: no answer within {limit}") from exc
        except Cancelled:
            raise
        except BackendError as exc:
            if max_stdout_bytes and "output exceeded" in str(exc):
                raise BackendError(
                    f"{self.host}: command output exceeded the "
                    f"{max_stdout_bytes // (1024 * 1024)} MiB safety limit."
                ) from exc
            raise
        except OSError as exc:
            raise BackendError(f"cannot run {self.ssh_cmd}: {exc}") from exc
        if returncode != 0:
            raise BackendError(
                explain_ssh_error(stderr, self.host) or f"ssh exited with {returncode}"
            )
        return stdout

    def scp_argv(self, src: str, dst: str) -> list[str]:
        argv = [self.scp_cmd, *self._common, "-r", "-p"]
        if self.port:
            argv += ["-P", str(self.port)]
        return [*argv, "--", src, dst]

    def remote_spec(self, path: str) -> str:
        return f"{self.host}:{path}"

    # -- interface ---------------------------------------------------------
    def listdir(self, path: str, job: Job | None = None) -> tuple[str, list[Entry]]:
        if not path or path == "~":
            cd = 'cd -P -- "$HOME"'
        elif path.startswith("~/"):
            cd = f'cd -P -- "$HOME"/{shlex.quote(path[2:])}'
        else:
            cd = f"cd -P -- {shlex.quote(path)}"
        marker = "__SCP_COMMANDER_HOME__"
        command = (
            'home=$(cd -P -- "$HOME" 2>/dev/null && pwd -P) || home=""; '
            f"{cd} || exit 3; "
            f'printf "%s\\n%s\\n%s\\n" "{marker}" "$home" "$(pwd -P)"; '
            "LC_ALL=C ls -lAL"
        )
        out = self._ssh(command, job=job, max_stdout_bytes=MAX_LISTING_BYTES)
        lines = out.splitlines()
        try:
            marker_idx = lines.index(marker)
            home = lines[marker_idx + 1]
            resolved = lines[marker_idx + 2]
        except (ValueError, IndexError) as exc:
            raise BackendError(f"{path or '~'}: cannot read directory") from exc
        self.home_dir = posixpath.normpath(home) if home else None
        entries = [e for e in (parse_ls_line(l) for l in lines[marker_idx + 3 :]) if e]
        if len(entries) > MAX_LISTING_ENTRIES:
            raise BackendError(
                f"{resolved}: more than {MAX_LISTING_ENTRIES:,} entries; "
                "refusing to load an unbounded listing."
            )
        return resolved, sort_entries(entries)

    def delete(self, path: str, is_dir: bool, job: Job | None = None) -> None:
        flag = "-rf" if is_dir else "-f"
        path = posixpath.normpath(path)
        command = (
            f"p={shlex.quote(path)}; "
            'if [ -d "$p" ] && [ ! -L "$p" ]; then '
            'target=$(cd -P -- "$p" && pwd -P) || exit 4; '
            'else case "$p" in */*) parent=${p%/*}; base=${p##*/};; '
            '*) parent=.; base=$p;; esac; '
            '[ -n "$parent" ] || parent=/; '
            'resolved_parent=$(cd -P -- "$parent" && pwd -P) || exit 4; '
            'target=$resolved_parent/$base; fi; '
            'home=$(cd -P -- "$HOME" && pwd -P) || exit 4; '
            'parent=${target%/*}; base=${target##*/}; [ -n "$parent" ] || parent=/; '
            'if [ "$target" = / ] || [ "$parent" = / ] || [ "$target" = "$home" ]; then '
            'echo "refusing to delete protected path: $target" >&2; exit 5; fi; '
            'for root_entry in /*; do '
            'if [ -d "$root_entry" ]; then '
            'root_real=$(cd -P -- "$root_entry" && pwd -P) || continue; '
            'if [ "$root_real" = "$target" ]; then '
            'echo "refusing to delete protected path: $target" >&2; exit 5; fi; '
            'fi; done; '
            'cd -P -- "$parent" || exit 4; '
            f"rm {flag} -- \"$base\""
        )
        self._ssh(command, timeout=None, job=job)

    def tree_size(self, path: str, job: Job | None = None) -> int | None:
        try:
            if self._remote_os is None:
                self._remote_os = self._ssh("uname -s", timeout=10, job=job).strip()
            quoted_path = shlex.quote(path)
            if self._remote_os in {"Darwin", "FreeBSD", "OpenBSD", "NetBSD"}:
                command = f"du -L -A -s -k -- {quoted_path}"
            else:
                command = f"du -L --apparent-size -s -k -- {quoted_path}"
            out = self._ssh(command, timeout=20, job=job)
            return int(out.split()[0]) * 1024
        except Cancelled:
            raise
        except (BackendError, ValueError, IndexError):
            return None

    def free_space(self, path: str, job: Job | None = None) -> int | None:
        try:
            out = self._ssh(f"df -Pk -- {shlex.quote(path)}", timeout=15, job=job)
            return int(out.splitlines()[-1].split()[3]) * 1024
        except Cancelled:
            raise
        except (BackendError, ValueError, IndexError):
            return None

    def close(self) -> None:
        argv = [self.ssh_cmd, *self._common]
        if self.port:
            argv += ["-p", str(self.port)]
        argv += ["-O", "exit", self.host]
        try:
            subprocess.run(
                argv,
                capture_output=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(self._ctl_dir, ignore_errors=True)


class Job:
    """Cancellation handle shared by a UI worker and its blocking backend thread."""

    def __init__(self) -> None:
        self._cancelled = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def attach(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._proc = proc
            if self.cancelled:
                _signal_process_group(proc, signal.SIGTERM)

    def detach(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if self._proc is proc:
                self._proc = None

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            if self._proc:
                _signal_process_group(self._proc, signal.SIGTERM)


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
        _, err, returncode = _run_process(
            argv, job=job, max_stdout_bytes=MAX_STDERR_BYTES
        )
    except Cancelled:
        raise
    except OSError as exc:
        raise BackendError(f"cannot run scp: {exc}") from exc
    if returncode != 0:
        raise BackendError(explain_ssh_error(err, host) or f"scp exited with {returncode}")


def is_protected_path(backend: Backend, path: str) -> bool:
    """Check root, top-level, and home protection against physical path aliases."""
    mod = backend.path_mod
    path = backend.canonical_path(path)
    if path == mod.sep or mod.dirname(path) == mod.sep:
        return True
    if backend.home_dir is not None and path == backend.canonical_path(backend.home_dir):
        return True
    if isinstance(backend, LocalBackend):
        try:
            candidate = os.stat(path)
        except OSError:
            return False
        try:
            protected = [os.stat(os.path.sep)]
            with os.scandir(os.path.sep) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=True):
                            protected.append(entry.stat(follow_symlinks=True))
                    except OSError:
                        continue
        except OSError:
            return True
        if backend.home_dir:
            try:
                protected.append(os.stat(backend.home_dir))
            except OSError:
                return True
        return any(
            candidate.st_dev == item.st_dev and candidate.st_ino == item.st_ino
            for item in protected
        )
    return False
