"""Checkouts of the BitBox repos and simulators built from them. Build variables go to child
processes only; the process environment is never read or changed."""

import fcntl
import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import threading
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import MappingProxyType
from typing import Literal, TextIO

from bitbox_e2e.domain import StrictModel, TwinConfig
from bitbox_e2e.domain.models import CommitRef, RefSpec, ReleaseRef, RepoId, WorktreeRef
from bitbox_e2e.domain.settings import Settings

__all__ = [
    "REPOS",
    "RepoMeta",
    "WorkspaceError",
    "WorkspaceSimulatorProvider",
    "checkout_rev",
    "ensure_checkout",
    "file_lock",
    "repo_dir",
    "resolve_ref",
    "upstream_remote",
]


class WorkspaceError(RuntimeError):
    pass


class RepoMeta(StrictModel):
    repo: RepoId
    slug: str
    default_branch: str
    upstream_url: str


def _meta(repo: RepoId, slug: str, branch: str = "master") -> RepoMeta:
    url = f"https://github.com/{slug}.git"
    return RepoMeta(repo=repo, slug=slug, default_branch=branch, upstream_url=url)


REPOS: Mapping[RepoId, RepoMeta] = MappingProxyType(
    {
        RepoId.FIRMWARE: _meta(RepoId.FIRMWARE, "BitBoxSwiss/bitbox02-firmware"),
        RepoId.APP: _meta(RepoId.APP, "BitBoxSwiss/bitbox-wallet-app"),
        RepoId.BRIDGE: _meta(RepoId.BRIDGE, "BitBoxSwiss/bitbox-bridge"),
        RepoId.API_RS: _meta(RepoId.API_RS, "BitBoxSwiss/bitbox-api-rs"),
        RepoId.API_GO: _meta(RepoId.API_GO, "BitBoxSwiss/bitbox02-api-go"),
        RepoId.API_TS: _meta(RepoId.API_TS, "BitBoxSwiss/bitbox-api-ts"),
        RepoId.RABBY: _meta(RepoId.RABBY, "RabbyHub/Rabby", "develop"),
    }
)
# Build output in a worktree under test; not part of the source a simulator is keyed by.
_NOT_BUILD = ("--", ".", ":(exclude)build*")


def repo_dir(settings: Settings, repo: RepoId) -> Path:
    match repo:
        case RepoId.FIRMWARE:
            path = settings.firmware_dir
        case RepoId.APP:
            path = settings.wallet_app_dir
        case RepoId.BRIDGE:
            path = settings.bridge_dir
        case RepoId.API_RS:
            path = settings.api_rs_dir
        case RepoId.API_GO:
            path = settings.api_go_dir
        case RepoId.API_TS:
            path = settings.api_ts_dir
        case RepoId.RABBY:
            path = settings.rabby_dir
    return path


def _git_bytes(repo: Path, *args: str) -> bytes:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if res.returncode:
        detail = res.stderr.decode(errors="replace").strip()
        raise WorkspaceError(f"git {' '.join(args)} in {repo}: {detail}")
    return res.stdout


def _git(repo: Path, *args: str) -> str:
    return _git_bytes(repo, *args).decode().strip()


def _capture(*argv: str) -> str | None:
    res = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30)
    return None if res.returncode else (res.stdout + res.stderr).strip()


def _git_ok(repo: Path, *args: str) -> bool:
    return _capture("git", "-C", str(repo), *args) is not None


def upstream_remote(repo_path: Path, slug: str) -> str:
    """The remote of repo_path pointing at github.com/<slug>, else 'origin'. Remote names are per
    clone: a CI checkout only has origin, a developer's origin is often their fork."""
    url_re = re.compile(rf"github\.com[:/]{re.escape(slug)}(\.git)?/?$", re.IGNORECASE)
    for line in _git(repo_path, "remote", "-v").splitlines():
        name, url = line.split()[:2]
        if url_re.search(url):
            return name
    return "origin"


def resolve_ref(repo_path: Path, ref: str) -> str:
    return _git(repo_path, "rev-parse", "--verify", f"{ref}^{{commit}}")


def checkout_rev(repo_path: Path) -> str:
    """HEAD of the checkout at repo_path, '+dirty' with uncommitted changes under it."""
    dirty = _git(repo_path, "status", "--porcelain", "--", ".")
    return _git(repo_path, "rev-parse", "HEAD") + ("+dirty" if dirty else "")


@contextmanager
def file_lock(lock_path: Path) -> Generator[None]:
    """Exclusive flock on lock_path, across threads and processes alike."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _safe_key(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)


@contextmanager
def _staged(target: Path) -> Generator[Path]:
    """A private sibling of target to fill; it replaces target only if the block succeeds."""
    stage = target.with_name(f"{target.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    shutil.rmtree(stage, ignore_errors=True)
    try:
        yield stage
        shutil.rmtree(target, ignore_errors=True)  # e.g. a half-written leftover
        stage.replace(target)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _remote_url(remote: str) -> str:
    owner_repo = re.fullmatch(r"[\w.-]+/[\w.-]+", remote)
    return f"https://github.com/{remote}.git" if owner_repo else remote


def _ensure_rev(repo: Path, rev: str, remote: str) -> str:
    if not _git_ok(repo, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}"):
        _git(repo, "fetch", "-q", remote, f"+{rev}:{rev}" if rev.startswith("refs/") else rev)
    return resolve_ref(repo, rev)


def _populate_submodules(stage: Path, local: Path | None) -> None:
    """Submodules from the local checkout's own submodule repos; the network only as fallback."""
    # Uninitialized submodules are listed as "-<sha> <path>".
    for line in _git(stage, "submodule", "status").splitlines():
        sub_sha, path = line.strip().lstrip("-").split()[:2]
        sub_src = local / path if local is not None else None
        if sub_src is not None and _git_ok(sub_src, "cat-file", "-e", f"{sub_sha}^{{commit}}"):
            with tarfile.open(fileobj=io.BytesIO(_git_bytes(sub_src, "archive", sub_sha))) as tar:
                tar.extractall(stage / path, filter="data")
        else:
            _git(stage, "submodule", "update", "--init", "--recursive", "--", path)


def _materialize(settings: Settings, repo: RepoId, rev: str, url: str | None, dest: Path) -> Path:
    meta, clone = REPOS[repo], ("clone", "-q", "--no-checkout")
    with file_lock(dest.with_name(f"{dest.name}.lock")):
        if (dest / ".git").exists():
            return dest
        src = repo_dir(settings, repo)
        local = src if (src / ".git").exists() else None
        with _staged(dest) as stage:
            if local is not None:
                with file_lock(settings.cache_dir / "locks" / f"fetch-{repo.value}.lock"):
                    sha = _ensure_rev(local, rev, url or upstream_remote(local, meta.slug))
                _git(dest.parent, *clone, "--shared", str(local), str(stage))
            else:
                _git(dest.parent, *clone, url or meta.upstream_url, str(stage))
                sha = _ensure_rev(stage, rev, "origin")
            _git(stage, "checkout", "-q", "--detach", sha)
            _populate_submodules(stage, local)
    return dest


def ensure_checkout(
    settings: Settings, repo: RepoId, ref: RefSpec, dest: Path | None = None
) -> Path:
    """repo at ref. Commits and releases are cloned once into dest or the cache; the user's
    checkout is only fetched into, never checked out."""
    src_root = settings.cache_dir / "src"
    match ref:
        case WorktreeRef(path=path):
            if not path.is_dir():
                raise WorkspaceError(f"{repo.value} worktree {path} does not exist")
            return path
        case CommitRef(sha=sha, remote=remote):
            target = dest or src_root / f"{repo.value}-{sha}"
            return _materialize(settings, repo, sha, remote and _remote_url(remote), target)
        case ReleaseRef(version=version):
            target = dest or src_root / f"{repo.value}-release-{_safe_key(version)}"
            return _materialize(settings, repo, f"refs/tags/{version}", None, target)


def _worktree_key(path: Path) -> str:
    """Same key while the sources are unchanged, a new one after any edit."""
    digest = hashlib.sha256()
    if _git_ok(path, "rev-parse", "--git-dir"):
        digest.update(_git_bytes(path, "rev-parse", "HEAD"))
        digest.update(_git_bytes(path, "status", "--porcelain", *_NOT_BUILD))
        digest.update(_git_bytes(path, "diff", "HEAD", "--binary", *_NOT_BUILD))
        untracked = _git(path, "ls-files", "-z", "--others", "--exclude-standard", *_NOT_BUILD)
        for name in filter(None, untracked.split("\0")):
            digest.update(name.encode() + b"\0")
            if (entry := path / name).is_symlink():  # may dangle; hash where it points
                digest.update(str(entry.readlink()).encode())
            elif entry.is_file():
                digest.update(entry.read_bytes())
    else:
        digest.update(str(path.resolve()).encode())
    return f"worktree-{digest.hexdigest()[:16]}"


def _ref_key(ref: RefSpec) -> str:
    match ref:
        case CommitRef(sha=sha):
            return sha
        case ReleaseRef(version=version):
            return f"release-{_safe_key(version)}"
        case WorktreeRef(path=path):
            return _worktree_key(path)


def _bin_name(twin: TwinConfig, kind: Literal["headless", "graphical"]) -> str:
    if kind == "graphical":
        return "simulator-graphical-bb03" if twin.product == "bb03" else "simulator-graphical"
    if twin.product == "bb03":
        raise WorkspaceError("bb03 has no headless simulator")
    return "simulator"


def _is_exe(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _toolchain(src: Path) -> str | None:
    # The pin moved from src/rust/ to the repo root (firmware f74c90519); older refs keep it there.
    for pin in (src / "rust-toolchain.toml", src / "src" / "rust" / "rust-toolchain.toml"):
        if pin.is_file() and (m := re.search(r'^channel\s*=\s*"([^"]+)"', pin.read_text(), re.M)):
            return m.group(1)
    return None


class WorkspaceSimulatorProvider:
    """Simulators built from firmware sources, cached by product, edition, ref and kind."""

    def __init__(
        self,
        settings: Settings,
        *,
        prebuilt_dir: Path | None = None,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self._settings = settings
        self._prebuilt_dir = prebuilt_dir
        self._base_env = base_env

    def simulator(self, twin: TwinConfig, kind: Literal["headless", "graphical"], /) -> Path:
        bin_name = _bin_name(twin, kind)
        fw_ref = twin.refs.get(RepoId.FIRMWARE) or WorktreeRef(path=self._settings.firmware_dir)
        key = f"{twin.product}-{twin.edition}-{_ref_key(fw_ref)}-{kind}"
        out = self._settings.cache_dir / "sims" / key
        with file_lock(out.with_name(f"{key}.lock")):
            candidates = [out / bin_name]
            if self._prebuilt_dir is not None:
                candidates += [self._prebuilt_dir / key / bin_name, self._prebuilt_dir / bin_name]
            if found := next((c for c in candidates if _is_exe(c)), None):
                return found
            if twin.edition == "btconly":  # the host simulator build is Multi-only for now
                raise WorkspaceError("building btconly simulators from source is not supported yet")
            src = ensure_checkout(self._settings, RepoId.FIRMWARE, fw_ref)
            # Every kind builds in src/build-e2e, so builds of one checkout take turns.
            src_key = hashlib.sha256(str(src.resolve()).encode()).hexdigest()[:16]
            locks = self._settings.cache_dir / "locks"
            with file_lock(locks / f"build-{src_key}.lock"), _staged(out) as stage:
                self._build(src, stage, bin_name, out.with_name(f"{key}.build.log"))
        return out / bin_name

    def _build(self, src: Path, stage: Path, bin_name: str, log: Path) -> None:
        stage.mkdir(parents=True)
        env = self._overrides(src)
        cmake = ["cmake", "-S", ".", "-B", "build-e2e", "-DCOVERAGE=OFF"]
        cmake += ["-DSANITIZE_ADDRESS=OFF", "-DSANITIZE_UNDEFINED=OFF"]
        make = ["make", "-C", "build-e2e", "-j", str(self._settings.jobs), bin_name]
        with log.open("w") as log_file:
            if _is_exe(src / "scripts" / "bootstrap-cargo-config"):
                self._run(["./scripts/bootstrap-cargo-config"], src, env, log_file)
            self._run(cmake, src, env, log_file)
            self._run(make, src, env, log_file)
        shutil.copy2(src / "build-e2e" / "bin" / bin_name, stage / bin_name)
        if bin_name == "simulator":
            _write_version(stage)

    def _overrides(self, src: Path) -> dict[str, str]:
        target = self._settings.cargo_target_dir
        found = {
            "RUSTUP_TOOLCHAIN": _toolchain(src),
            "CARGO_TARGET_DIR": None if target is None else str(target),
            "LIBCLANG_PATH": self._libclang(),
        }
        return {k: v for k, v in found.items() if v}

    def _libclang(self) -> str | None:
        # bindgen loads libclang at runtime: the tools dir's LLVM, else a system LLVM 22.
        llvm = self._settings.tools_dir / "llvm"
        if (llvm / "bin" / "clang").exists():
            return str(llvm / "lib")
        search_path = self._base_env.get("PATH") if self._base_env is not None else None
        for name in ("llvm-config-22", "llvm-config"):
            exe = shutil.which(name, path=search_path)
            if exe and (_capture(exe, "--version") or "").startswith("22."):
                return _capture(exe, "--libdir")
        return None

    def _run(
        self, cmd: Sequence[str], cwd: Path, overrides: Mapping[str, str], log: TextIO
    ) -> None:
        env = None if self._base_env is None else {**self._base_env, **overrides}
        wrap = [f"{k}={v}" for k, v in overrides.items()] if self._base_env is None else []
        argv = ["env", *wrap, *cmd] if wrap else list(cmd)
        res = subprocess.run(argv, cwd=cwd, env=env, stdout=log, stderr=log, check=False)
        if res.returncode:
            raise WorkspaceError(f"{cmd[0]} failed in {cwd} ({res.returncode}); see {log.name}")


def _write_version(stage: Path) -> None:
    # Host test harnesses (e.g. bitbox-api-ts) parse the firmware version out of the file name.
    lines = (_capture(str(stage / "simulator"), "--version") or "").splitlines()
    if lines and re.fullmatch(r"bitbox02-\S*-simulator\S*", version := lines[0].strip()):
        (stage / "version.txt").write_text(version + "\n")
        (stage / version).symlink_to("simulator")
