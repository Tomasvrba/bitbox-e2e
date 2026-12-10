"""Where a flow's processes run, so fixed ports (8178, 8082, 15423) don't collide between runs."""

import os
import shutil
import subprocess
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from bitbox_e2e.domain import NetworkMode
from bitbox_e2e.domain.settings import Settings
from bitbox_e2e.twin import IsolationBackend
from bitbox_e2e.workspace import file_lock

__all__ = [
    "DEFAULT_IMAGE",
    "ContainerIsolation",
    "IsolationError",
    "IsolationKind",
    "NamespaceIsolation",
    "SerialHostLock",
    "select_isolation",
]

IsolationKind = Literal["container", "namespace", "serial"]
DEFAULT_IMAGE = "ghcr.io/bitboxswiss/bitbox-e2e:latest"
_PROBE_TIMEOUT_S = 20.0
_X11 = Path("/tmp/.X11-unix")


class IsolationError(RuntimeError):
    pass


def _probe(argv: Sequence[str], timeout: float) -> bool:
    try:
        res = subprocess.run(argv, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


class ContainerIsolation:
    """One container per run: its own network namespace, so every fixed port is private.

    Paths are mounted at the same place inside, so the wrapped command line stays valid."""

    def __init__(
        self,
        settings: Settings,
        *,
        image: str = DEFAULT_IMAGE,
        workdir: Path | None = None,
        mount_x11: bool = False,
        docker: str = "docker",
    ) -> None:
        self._settings = settings
        self._image = image
        self._workdir = workdir or settings.e2e_dir
        self._mount_x11 = mount_x11
        self._docker = docker

    @property
    def available(self) -> bool:
        docker = shutil.which(self._docker)
        return docker is not None and _probe([docker, "info"], _PROBE_TIMEOUT_S)

    def wrap(self, argv: Sequence[str], network: NetworkMode, /) -> tuple[str, ...]:
        # offline: loopback only. clearnet/tor: docker's default bridge, still a private netns.
        net = ("--network=none",) if network == "offline" else ()
        paths = [self._workdir, self._settings.cache_dir, self._settings.workspace]
        mounts = [arg for p in dict.fromkeys(paths) for arg in ("-v", f"{p}:{p}")]
        if self._mount_x11:
            mounts += ["-v", f"{_X11}:{_X11}", "-e", "DISPLAY"]
        user = ("--user", f"{os.getuid()}:{os.getgid()}")
        workdir = ("-w", str(self._workdir))
        head = (self._docker, "run", "--rm", "--init", *net, *user, *mounts, *workdir)
        return (*head, self._image, *argv)


class NamespaceIsolation:
    """isolated.sh: an unprivileged user+network namespace with loopback only."""

    def __init__(self, settings: Settings) -> None:
        self._script = settings.e2e_dir / "isolated.sh"

    @property
    def available(self) -> bool:
        # Most CI containers and some distros block unprivileged user namespaces.
        script = self._script
        return (
            sys.platform == "linux"
            and script.is_file()
            and _probe([str(script), "true"], _PROBE_TIMEOUT_S)
        )

    def wrap(self, argv: Sequence[str], network: NetworkMode, /) -> tuple[str, ...]:
        if network != "offline":
            raise IsolationError(f"isolated.sh has no network, so it cannot run {network!r} flows")
        return (str(self._script), *argv)


class SerialHostLock:
    """No isolation: runs on the host one at a time, holding a lock for the fixed ports."""

    def __init__(self, settings: Settings, lock_path: Path | None = None) -> None:
        self._lock_path = lock_path or settings.cache_dir / "locks" / "serial-host.lock"

    @property
    def available(self) -> bool:
        return True

    def wrap(self, argv: Sequence[str], _network: NetworkMode, /) -> tuple[str, ...]:
        return tuple(argv)

    @contextmanager
    def acquire(self) -> Generator[None]:
        with file_lock(self._lock_path):
            yield


def _default_backends(settings: Settings) -> dict[IsolationKind, IsolationBackend]:
    return {
        "container": ContainerIsolation(settings),
        "namespace": NamespaceIsolation(settings),
        "serial": SerialHostLock(settings),
    }


def select_isolation(
    settings: Settings,
    *,
    prefer: IsolationKind | None = None,
    network: NetworkMode = "offline",
    backends: Mapping[IsolationKind, IsolationBackend] | None = None,
) -> IsolationBackend:
    """The preferred backend, else the first available of container, namespace, serial.

    `backends` replaces the default instances (tests use it to fake availability)."""
    candidates = backends if backends is not None else _default_backends(settings)
    if prefer is not None:
        if prefer == "namespace" and network != "offline":
            raise IsolationError(f"namespace isolation is offline only, not {network!r}")
        if not candidates[prefer].available:
            raise IsolationError(f"{prefer} isolation is not available here")
        return candidates[prefer]
    order: tuple[IsolationKind, ...] = ("container", "namespace", "serial")
    if network != "offline":
        order = ("container", "serial")
    for kind in order:
        if candidates[kind].available:
            return candidates[kind]
    raise IsolationError("no isolation backend is available")
