"""Checkouts and simulator builds, against throwaway git repos and fake build tools."""

import inspect
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bitbox_e2e.domain import CommitRef, ReleaseRef, RepoId, Settings, TwinConfig, WorktreeRef
from bitbox_e2e.workspace import (
    REPOS,
    WorkspaceError,
    WorkspaceSimulatorProvider,
    checkout_rev,
    ensure_checkout,
    file_lock,
    repo_dir,
    resolve_ref,
    upstream_remote,
)

if TYPE_CHECKING:
    from bitbox_e2e.twin import SimulatorProvider

VERSION = "bitbox02-multi-v9.99.0-simulator1.0.0-linux-amd64"
GIT_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")


def git(repo: Path, *args: str) -> str:
    cmd = ["git", "-C", str(repo), *GIT_IDENTITY, "-c", "tag.gpgsign=false", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, files: dict[str, str], msg: str = "change") -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


def new_repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    return commit(path, files, "initial")


def make_settings(tmp_path: Path, **update: object) -> Settings:
    env = {
        "HOME": str(tmp_path / "home"),
        "BITBOX_WORKSPACE": str(tmp_path / "ws"),
        "BITBOX_E2E_CACHE": str(tmp_path / "cache"),
        "BITBOX_E2E_TOOLS": str(tmp_path / "tools"),
        "BITBOX_E2E_JOBS": "3",
    }
    return Settings.from_env(env).model_copy(update=update)


def process_env() -> str:
    return subprocess.run(["env"], check=True, capture_output=True, text=True).stdout


# --- repo metadata --------------------------------------------------------------------------------


def test_repos_cover_every_repo_id() -> None:
    assert set(REPOS) == set(RepoId)
    assert {r: m.slug for r, m in REPOS.items()} == {
        RepoId.FIRMWARE: "BitBoxSwiss/bitbox02-firmware",
        RepoId.APP: "BitBoxSwiss/bitbox-wallet-app",
        RepoId.BRIDGE: "BitBoxSwiss/bitbox-bridge",
        RepoId.API_RS: "BitBoxSwiss/bitbox-api-rs",
        RepoId.API_GO: "BitBoxSwiss/bitbox02-api-go",
        RepoId.API_TS: "BitBoxSwiss/bitbox-api-ts",
        RepoId.RABBY: "RabbyHub/Rabby",
    }
    assert all(m.repo == r for r, m in REPOS.items())
    assert REPOS[RepoId.RABBY].default_branch == "develop"
    assert {m.default_branch for r, m in REPOS.items() if r != RepoId.RABBY} == {"master"}
    assert REPOS[RepoId.APP].upstream_url == "https://github.com/BitBoxSwiss/bitbox-wallet-app.git"
    with pytest.raises(TypeError):
        REPOS[RepoId.APP] = REPOS[RepoId.RABBY]  # type: ignore[index]


def test_repo_dir_maps_every_repo_to_its_setting() -> None:
    settings = Settings.from_env({"HOME": "/h", "BITBOX_WORKSPACE": "/ws", "BITBOX_RABBY": "/r"})
    assert {r: repo_dir(settings, r) for r in RepoId} == {
        RepoId.FIRMWARE: Path("/ws/bitbox02-firmware"),
        RepoId.APP: Path("/ws/bitbox-wallet-app"),
        RepoId.BRIDGE: Path("/ws/bitbox-bridge"),
        RepoId.API_RS: Path("/ws/bitbox-api-rs"),
        RepoId.API_GO: Path("/ws/bitbox02-api-go"),
        RepoId.API_TS: Path("/ws/bitbox-api-ts"),
        RepoId.RABBY: Path("/r"),
    }


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:BitBoxSwiss/bitbox02-firmware.git",
        "https://github.com/BitBoxSwiss/bitbox02-firmware",
        "https://github.com/bitboxswiss/bitbox02-firmware.git/",
        "ssh://git@github.com/BitBoxSwiss/bitbox02-firmware.git",
    ],
)
def test_upstream_is_the_remote_pointing_at_the_slug(tmp_path: Path, url: str) -> None:
    git(tmp_path, "init", "-q")
    git(tmp_path, "remote", "add", "origin", "git@github.com:someone/bitbox02-firmware.git")
    git(tmp_path, "remote", "add", "up", url)
    assert upstream_remote(tmp_path, "BitBoxSwiss/bitbox02-firmware") == "up"


def test_upstream_falls_back_to_origin(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    git(tmp_path, "remote", "add", "fork", "git@github.com:someone/bitbox02-firmware.git")
    # A fork whose name merely ends in the slug is not upstream.
    git(tmp_path, "remote", "add", "x", "git@github.com:NotBitBoxSwiss/bitbox02-firmware-old.git")
    assert upstream_remote(tmp_path, "BitBoxSwiss/bitbox02-firmware") == "origin"


def test_resolve_ref_and_checkout_rev(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    first = new_repo(repo, {"a.txt": "1"})
    second = commit(repo, {"a.txt": "2"})
    git(repo, "tag", "v1", first)
    assert resolve_ref(repo, "v1") == first
    assert resolve_ref(repo, "HEAD") == second
    assert checkout_rev(repo) == second
    (repo / "a.txt").write_text("dirty")
    assert checkout_rev(repo) == f"{second}+dirty"
    with pytest.raises(WorkspaceError, match="rev-parse"):
        resolve_ref(repo, "no-such-ref")


# --- checkouts ------------------------------------------------------------------------------------


@pytest.mark.parametrize("repo", [RepoId.FIRMWARE, RepoId.APP, RepoId.RABBY])
def test_worktree_ref_is_used_as_is_for_every_repo(tmp_path: Path, repo: RepoId) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    settings = make_settings(tmp_path)
    assert ensure_checkout(settings, repo, WorktreeRef(path=tree)) == tree
    with pytest.raises(WorkspaceError, match="does not exist"):
        ensure_checkout(settings, repo, WorktreeRef(path=tmp_path / "missing"))


def test_commit_ref_clones_into_the_cache_without_touching_the_checkout(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    src = settings.firmware_dir
    old = new_repo(src, {"version": "old"})
    head = commit(src, {"version": "new"})
    (src / "version").write_text("uncommitted")

    path = ensure_checkout(settings, RepoId.FIRMWARE, CommitRef(sha=old))
    assert path == settings.cache_dir / "src" / f"firmware-{old}"
    assert (path / "version").read_text() == "old"
    assert git(path, "rev-parse", "HEAD") == old
    assert git(src, "rev-parse", "HEAD") == head
    assert (src / "version").read_text() == "uncommitted"
    assert not list(path.parent.glob("*.tmp-*"))

    dest = tmp_path / "elsewhere"
    assert ensure_checkout(settings, RepoId.FIRMWARE, CommitRef(sha=head), dest) == dest
    assert (dest / "version").read_text() == "new"


def test_commit_ref_fetches_a_fork_commit_into_the_local_checkout(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    src = settings.api_go_dir
    new_repo(src, {"go.mod": "module x\n"})
    fork = tmp_path / "forks" / "someone" / "bitbox02-api-go.git"
    git(tmp_path, "clone", "-q", str(src), str(fork))
    fork_sha = commit(fork, {"fix.go": "package x\n"}, "fork fix")
    # The owner/repo shorthand means GitHub; point GitHub at the local forks dir to stay offline.
    git(src, "config", f"url.file://{tmp_path / 'forks'}/.insteadOf", "https://github.com/")

    ref = CommitRef(sha=fork_sha, remote="someone/bitbox02-api-go")
    path = ensure_checkout(settings, RepoId.API_GO, ref)
    assert (path / "fix.go").read_text() == "package x\n"
    assert git(src, "cat-file", "-t", fork_sha) == "commit"


def test_commit_ref_clones_the_remote_when_there_is_no_local_checkout(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    remote = tmp_path / "remote"
    sha = new_repo(remote, {"Cargo.toml": "[package]\n"})
    assert not settings.api_rs_dir.exists()
    path = ensure_checkout(settings, RepoId.API_RS, CommitRef(sha=sha, remote=str(remote)))
    assert (path / "Cargo.toml").exists()
    assert git(path, "rev-parse", "HEAD") == sha


def test_commit_ref_fills_submodules_from_the_local_checkout(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    lib = tmp_path / "lib"
    new_repo(lib, {"lib.c": "int lib;\n"})
    src = settings.firmware_dir
    new_repo(src, {"main.c": "int main;\n"})
    git(src, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "external/lib")
    sha = commit(src, {}, "add submodule")
    # Unreachable now: only the local submodule checkout can provide its files.
    lib.rename(tmp_path / "lib-gone")

    path = ensure_checkout(settings, RepoId.FIRMWARE, CommitRef(sha=sha))
    assert (path / "external" / "lib" / "lib.c").read_text() == "int lib;\n"


def test_release_ref_uses_a_local_tag_or_fetches_it(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    upstream = tmp_path / "upstream"
    new_repo(upstream, {"v": "1"})
    git(upstream, "tag", "v1.0.0")
    git(tmp_path, "clone", "-q", str(upstream), str(settings.bridge_dir))
    path = ensure_checkout(settings, RepoId.BRIDGE, ReleaseRef(version="v1.0.0"))
    assert path == settings.cache_dir / "src" / "bridge-release-v1.0.0"
    assert (path / "v").read_text() == "1"

    commit(upstream, {"v": "2"})
    git(upstream, "tag", "release/2")  # only upstream has it; '/' is not kept in the cache name
    path = ensure_checkout(settings, RepoId.BRIDGE, ReleaseRef(version="release/2"))
    assert path.name == "bridge-release-release_2"
    assert (path / "v").read_text() == "2"


def test_a_stale_partial_target_is_replaced(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    sha = new_repo(settings.firmware_dir, {"f": "x"})
    target = settings.cache_dir / "src" / f"firmware-{sha}"
    target.mkdir(parents=True)
    (target / "half-written").write_text("")
    path = ensure_checkout(settings, RepoId.FIRMWARE, CommitRef(sha=sha))
    assert not (path / "half-written").exists()
    assert (path / "f").read_text() == "x"


def test_a_failed_checkout_leaves_nothing_behind(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    new_repo(settings.firmware_dir, {"f": "x"})
    with pytest.raises(WorkspaceError, match="fetch"):
        ensure_checkout(settings, RepoId.FIRMWARE, CommitRef(sha="0" * 40))
    assert [p.name for p in (settings.cache_dir / "src").iterdir()] == [f"firmware-{'0' * 40}.lock"]


def test_concurrent_checkouts_of_one_commit_share_one_clone(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    sha = new_repo(settings.firmware_dir, {"f": "x"})
    with ThreadPoolExecutor(8) as pool:
        paths = set(
            pool.map(
                lambda _: ensure_checkout(settings, RepoId.FIRMWARE, CommitRef(sha=sha)), range(8)
            )
        )
    assert len(paths) == 1
    assert not list((settings.cache_dir / "src").glob("*.tmp-*"))


def test_file_lock_excludes_other_holders(tmp_path: Path) -> None:
    lock = tmp_path / "deep" / "x.lock"
    order: list[str] = []
    held = threading.Event()
    release = threading.Event()

    def first() -> None:
        with file_lock(lock):
            order.append("first")
            held.set()
            release.wait(5)

    def second() -> None:
        with file_lock(lock):
            order.append("second")

    t1 = threading.Thread(target=first)
    t1.start()
    held.wait(5)
    t2 = threading.Thread(target=second)
    t2.start()
    time.sleep(0.2)
    assert order == ["first"]
    release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["first", "second"]


# --- simulators -----------------------------------------------------------------------------------


def fake_tools(tmp_path: Path, log: Path) -> Path:
    """cmake, make and llvm-config stand-ins that log their arguments and build variables."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    record = (
        f'echo "$(basename "$0") $* | RUSTUP=${{RUSTUP_TOOLCHAIN-}} '
        f'CARGO=${{CARGO_TARGET_DIR-}} LIBCLANG=${{LIBCLANG_PATH-}}" >> {log}\n'
    )
    scripts = {
        "cmake": record,
        "make": record
        + 'for a; do target="$a"; done\nmkdir -p build-e2e/bin\n'
        + f"printf '#!/bin/sh\\necho {VERSION}\\n' > \"build-e2e/bin/$target\"\n"
        + 'chmod +x "build-e2e/bin/$target"\n',
        # Older than 22, so neither is picked; shadows any LLVM on the host.
        "llvm-config-22": "echo 19.1.0\n",
        "llvm-config": "echo 18.1.0\n",
    }
    for name, body in scripts.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body)
        (bin_dir / name).chmod(0o755)
    return bin_dir


def firmware_repo(settings: Settings, log: Path, *, pin: str = "rust-toolchain.toml") -> str:
    sha = new_repo(
        settings.firmware_dir,
        {
            pin: '[toolchain]\nchannel = "1.88.0"\n',
            "scripts/bootstrap-cargo-config": f"#!/bin/sh\necho bootstrap >> {log}\n",
            "main.c": "int main;\n",
            ".gitignore": "",
        },
    )
    (settings.firmware_dir / "scripts" / "bootstrap-cargo-config").chmod(0o755)
    return commit(settings.firmware_dir, {}, f"make the bootstrap of {sha[:9]} executable")


def base_env(bin_dir: Path) -> dict[str, str]:
    return {"PATH": f"{bin_dir}:/usr/bin:/bin"}


def log_lines(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_provider_matches_the_simulator_provider_interface(tmp_path: Path) -> None:
    provider: SimulatorProvider = WorkspaceSimulatorProvider(make_settings(tmp_path))
    params = inspect.signature(provider.simulator).parameters.values()
    assert [p.kind for p in params] == [inspect.Parameter.POSITIONAL_ONLY] * 2


def test_headless_build_from_the_worktree_and_its_cache(tmp_path: Path) -> None:
    log = tmp_path / "build.log"
    settings = make_settings(tmp_path, cargo_target_dir=tmp_path / "target")
    (settings.tools_dir / "llvm" / "bin").mkdir(parents=True)
    (settings.tools_dir / "llvm" / "bin" / "clang").write_text("")
    firmware_repo(settings, log)
    provider = WorkspaceSimulatorProvider(settings, base_env=base_env(fake_tools(tmp_path, log)))

    sim = provider.simulator(TwinConfig(), "headless")
    assert sim.name == "simulator"
    assert sim.parent.parent == settings.cache_dir / "sims"
    assert sim.parent.name.startswith("nova-multi-worktree-")
    assert sim.parent.name.endswith("-headless")
    assert (sim.parent / "version.txt").read_text() == VERSION + "\n"
    assert (sim.parent / VERSION).readlink() == Path("simulator")
    env = f"RUSTUP=1.88.0 CARGO={tmp_path / 'target'} LIBCLANG={settings.tools_dir / 'llvm/lib'}"
    assert log_lines(log) == [
        "bootstrap",
        "cmake -S . -B build-e2e -DCOVERAGE=OFF -DSANITIZE_ADDRESS=OFF -DSANITIZE_UNDEFINED=OFF"
        f" | {env}",
        f"make -C build-e2e -j 3 simulator | {env}",
    ]

    # Unchanged sources, build output included: straight from the cache.
    assert provider.simulator(TwinConfig(), "headless") == sim
    assert len(log_lines(log)) == 3
    # An edit is a different worktree state, so a new build.
    (settings.firmware_dir / "main.c").write_text("int main(void);\n")
    rebuilt = provider.simulator(TwinConfig(), "headless")
    assert rebuilt != sim
    assert len(log_lines(log)) == 6
    (settings.firmware_dir / "new.c").write_text("int x;\n")
    assert provider.simulator(TwinConfig(), "headless") != rebuilt


@pytest.mark.parametrize(
    ("product", "binary"),
    [
        ("nova", "simulator-graphical"),
        ("bb02", "simulator-graphical"),
        ("bb03", "simulator-graphical-bb03"),
    ],
)
def test_graphical_targets_per_product(tmp_path: Path, product: str, binary: str) -> None:
    log = tmp_path / "build.log"
    settings = make_settings(tmp_path)
    sha = firmware_repo(settings, log, pin="src/rust/rust-toolchain.toml")
    provider = WorkspaceSimulatorProvider(settings, base_env=base_env(fake_tools(tmp_path, log)))
    twin = TwinConfig.model_validate(
        {"product": product, "refs": {"firmware": {"kind": "commit", "sha": sha}}}
    )

    sim = provider.simulator(twin, "graphical")
    assert sim == settings.cache_dir / "sims" / f"{product}-multi-{sha}-graphical" / binary
    assert not (sim.parent / "version.txt").exists()
    assert log_lines(log)[-1] == f"make -C build-e2e -j 3 {binary} | RUSTUP=1.88.0 CARGO= LIBCLANG="
    assert (settings.cache_dir / "src" / f"firmware-{sha}" / "build-e2e").is_dir()
    assert not (settings.firmware_dir / "build-e2e").exists()


def test_bb03_has_no_headless_simulator(tmp_path: Path) -> None:
    provider = WorkspaceSimulatorProvider(make_settings(tmp_path))
    with pytest.raises(WorkspaceError, match="bb03"):
        provider.simulator(TwinConfig(product="bb03"), "headless")


def test_cached_and_prebuilt_simulators_skip_the_build(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)  # no firmware checkout at all
    release = TwinConfig(refs={RepoId.FIRMWARE: ReleaseRef(version="v9.99.0")})
    cached = settings.cache_dir / "sims" / "nova-multi-release-v9.99.0-headless" / "simulator"
    cached.parent.mkdir(parents=True)
    cached.write_text("#!/bin/sh\n")
    cached.chmod(0o755)
    assert WorkspaceSimulatorProvider(settings).simulator(release, "headless") == cached

    prebuilt = tmp_path / "prebuilt"
    per_key = prebuilt / "bb02-btconly-release-v9.99.0-graphical" / "simulator-graphical"
    flat = prebuilt / "simulator-graphical-bb03"
    for exe in (per_key, flat):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    provider = WorkspaceSimulatorProvider(settings, prebuilt_dir=prebuilt)
    bb02 = release.model_copy(update={"product": "bb02", "edition": "btconly"})
    assert provider.simulator(bb02, "graphical") == per_key
    assert provider.simulator(release.model_copy(update={"product": "bb03"}), "graphical") == flat


def test_btconly_is_never_built_from_source(tmp_path: Path) -> None:
    log = tmp_path / "build.log"
    settings = make_settings(tmp_path)
    firmware_repo(settings, log)
    provider = WorkspaceSimulatorProvider(settings, base_env=base_env(fake_tools(tmp_path, log)))
    btconly = TwinConfig(edition="btconly")
    with pytest.raises(WorkspaceError, match="btconly"):
        provider.simulator(btconly, "headless")
    assert log_lines(log) == []
    assert not [p for p in (settings.cache_dir / "sims").iterdir() if p.is_dir()]

    # A binary built elsewhere (CI artifact, earlier cache) is still used.
    multi = provider.simulator(TwinConfig(), "headless")
    built = len(log_lines(log))
    cached = settings.cache_dir / "sims" / multi.parent.name.replace("-multi-", "-btconly-")
    cached.mkdir()
    (cached / "simulator").symlink_to(multi)
    assert provider.simulator(btconly, "headless") == cached / "simulator"
    assert len(log_lines(log)) == built


def test_dangling_untracked_symlinks_key_the_worktree_without_crashing(tmp_path: Path) -> None:
    log = tmp_path / "build.log"
    settings = make_settings(tmp_path)
    firmware_repo(settings, log)
    (settings.firmware_dir / "dangling").symlink_to("missing.c")
    (settings.firmware_dir / "to-dir").symlink_to("scripts")
    provider = WorkspaceSimulatorProvider(settings, base_env=base_env(fake_tools(tmp_path, log)))

    sim = provider.simulator(TwinConfig(), "headless")
    assert provider.simulator(TwinConfig(), "headless") == sim
    (settings.firmware_dir / "dangling").unlink()
    (settings.firmware_dir / "dangling").symlink_to("elsewhere.c")
    assert provider.simulator(TwinConfig(), "headless") != sim


def test_build_variables_reach_the_tools_without_touching_this_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "build.log"
    settings = make_settings(tmp_path, cargo_target_dir=tmp_path / "target")
    firmware_repo(settings, log)
    bin_dir = fake_tools(tmp_path, log)
    (bin_dir / "llvm-config-22").write_text(
        '#!/bin/sh\ncase "$1" in --version) echo 22.1.3;; --libdir) echo /opt/llvm-22/lib;; esac\n'
    )
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    before = process_env()

    WorkspaceSimulatorProvider(settings).simulator(TwinConfig(), "headless")
    env = f"RUSTUP=1.88.0 CARGO={tmp_path / 'target'} LIBCLANG=/opt/llvm-22/lib"
    assert log_lines(log)[-1] == f"make -C build-e2e -j 3 simulator | {env}"
    assert process_env() == before


def test_a_failed_build_caches_nothing(tmp_path: Path) -> None:
    log = tmp_path / "build.log"
    settings = make_settings(tmp_path)
    firmware_repo(settings, log)
    bin_dir = fake_tools(tmp_path, log)
    (bin_dir / "make").write_text("#!/bin/sh\necho 'error: boom' >&2\nexit 2\n")
    provider = WorkspaceSimulatorProvider(settings, base_env=base_env(bin_dir))
    with pytest.raises(WorkspaceError, match="make failed"):
        provider.simulator(TwinConfig(), "headless")
    sims = settings.cache_dir / "sims"
    assert not [p for p in sims.iterdir() if p.is_dir()]
    build_log = next(sims.glob("*.build.log"))
    assert "error: boom" in build_log.read_text()
