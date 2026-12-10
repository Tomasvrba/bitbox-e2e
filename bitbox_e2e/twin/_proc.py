"""Process, port and file helpers the twins share. Nothing here reads the environment."""

import contextlib
import fcntl
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from pathlib import Path
from typing import IO

__all__ = [
    "atomic_install",
    "end_process",
    "env_argv",
    "file_lock",
    "free_port",
    "is_port_free",
    "stop_process",
    "wait_tcp",
    "wait_until",
]


def free_port() -> int:
    """A port a simulator can bind right now. Bound like the headless simulator binds (0.0.0.0,
    no SO_REUSEADDR), so the kernel does not hand out a port in TIME_WAIT."""
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        name: tuple[str, int] = s.getsockname()  # pyright: ignore[reportAny]
        return name[1]


def is_port_free(port: int) -> bool:
    """Whether nothing accepts TCP connections on 127.0.0.1:<port>."""
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def wait_until(check: Callable[[], bool], what: str, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        with contextlib.suppress(OSError):
            if check():
                return
        if time.monotonic() > deadline:
            raise TimeoutError(f"{what} not ready after {timeout_s}s")
        time.sleep(0.1)


def wait_tcp(port: int, proc: "subprocess.Popen[bytes] | None", timeout_s: float) -> None:
    """Waits until 127.0.0.1:<port> accepts connections; fails early once `proc` has exited."""

    def ready() -> bool:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"process exited with {proc.returncode} before :{port} came up")
        return not is_port_free(port)

    wait_until(ready, f"127.0.0.1:{port}", timeout_s)


def end_process(proc: "subprocess.Popen[bytes] | subprocess.Popen[str] | None") -> None:
    """Terminate, then kill what ignores SIGTERM. Leaves its pipes open for readers to drain."""
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            _ = proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            _ = proc.wait()


def stop_process(proc: "subprocess.Popen[bytes] | subprocess.Popen[str] | None") -> None:
    """end_process, then closes the pipes we opened to it."""
    if proc is None:
        return
    end_process(proc)
    streams: Iterable[IO[bytes] | IO[str] | None] = (proc.stdin, proc.stdout, proc.stderr)
    for stream in streams:
        # Closing stdin flushes what a dead child never read; the fd is closed regardless.
        if stream is not None:
            with contextlib.suppress(BrokenPipeError):
                stream.close()


def env_argv(
    argv: Sequence[str], extra: Mapping[str, str] | None = None, unset: Sequence[str] = ()
) -> list[str]:
    """`argv` run through POSIX env(1): the child inherits our environment (PATH, HOME) plus
    `extra`, minus `unset`, without this process reading or changing its own environment."""
    if not extra and not unset:
        return list(argv)
    return [
        "env",
        *(a for name in unset for a in ("-u", name)),
        *(f"{k}={v}" for k, v in (extra or {}).items()),
        *argv,
    ]


@contextlib.contextmanager
def file_lock(path: Path) -> Generator[None]:
    """An exclusive flock on `path`, held for the block; other processes wait for it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def atomic_install(src: Path, dst: Path) -> Path:
    """Copies `src` next to `dst` and renames it into place: readers see the old file or the
    complete new one, never a half-written binary."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    _ = shutil.copy2(src, tmp)
    _ = tmp.replace(dst)
    return dst
