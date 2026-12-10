"""Isolation backends, the run cache, flow planning and in-process flow runs."""

import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from bitbox_e2e.domain import (
    CommitRef,
    FlowCompleted,
    FlowErrored,
    FlowId,
    ReleaseRef,
    RepoId,
    RunRecord,
    Settings,
    StepObservation,
    StepPassed,
    TwinCapability,
    TwinConfig,
    TwinProfile,
    WorktreeRef,
)
from bitbox_e2e.runner import (
    ContainerIsolation,
    ContentCache,
    FlowRegistry,
    IsolationError,
    NamespaceIsolation,
    SerialHostLock,
    isolation,
    parse_pr_checkboxes,
    plan_flows,
    run_snapshot,
    select_isolation,
    write_run_record,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


def make_settings(tmp_path: Path) -> Settings:
    env = {
        "HOME": str(tmp_path / "home"),
        "BITBOX_WORKSPACE": str(tmp_path / "ws"),
        "BITBOX_E2E_CACHE": str(tmp_path / "cache"),
    }
    return Settings.from_env(env).model_copy(update={"e2e_dir": tmp_path / "e2e"})


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


# --- isolation ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("network", "net_args"), [("offline", ["--network=none"]), ("clearnet", []), ("tor", [])]
)
def test_container_wrap_per_network(tmp_path: Path, network: str, net_args: list[str]) -> None:
    settings = make_settings(tmp_path)
    backend = ContainerIsolation(settings, image="img:1")
    argv = backend.wrap(["e2e", "run", "--out", "/x"], network)  # type: ignore[arg-type]
    mounts = []
    for p in (settings.e2e_dir, settings.cache_dir, settings.workspace):
        mounts += ["-v", f"{p}:{p}"]
    assert list(argv) == [
        "docker",
        "run",
        "--rm",
        "--init",
        *net_args,
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        *mounts,
        "-w",
        str(settings.e2e_dir),
        "img:1",
        "e2e",
        "run",
        "--out",
        "/x",
    ]


def test_container_mounts_each_path_once_and_x11_on_request(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    backend = ContainerIsolation(settings, workdir=settings.workspace, mount_x11=True)
    argv = backend.wrap(["true"], "offline")
    volumes = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert volumes == [
        f"{settings.workspace}:{settings.workspace}",
        f"{settings.cache_dir}:{settings.cache_dir}",
        "/tmp/.X11-unix:/tmp/.X11-unix",
    ]
    assert argv[argv.index("-e") : argv.index("-e") + 2] == ("-e", "DISPLAY")
    assert argv[-2:] == (isolation.DEFAULT_IMAGE, "true")
    assert "-p" not in argv  # nothing published: the fixed ports stay in the container


def test_container_availability_probes_docker_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path)
    ok = script(tmp_path / "bin" / "docker-ok", "exit 0\n")
    down = script(tmp_path / "bin" / "docker-down", "echo 'Cannot connect' >&2; exit 1\n")
    hangs = script(tmp_path / "bin" / "docker-hangs", "exec sleep 5\n")
    broken = script(tmp_path / "bin" / "docker-broken", "")
    broken.write_bytes(b"\x7fELF not really")
    monkeypatch.setattr(isolation, "_PROBE_TIMEOUT_S", 0.2)
    assert ContainerIsolation(settings, docker=str(ok)).available
    assert not ContainerIsolation(settings, docker=str(down)).available
    assert not ContainerIsolation(settings, docker=str(hangs)).available
    assert not ContainerIsolation(settings, docker=str(broken)).available
    assert not ContainerIsolation(settings, docker=str(tmp_path / "missing")).available


def test_namespace_wraps_offline_runs_in_isolated_sh(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    backend = NamespaceIsolation(settings)
    sh = str(settings.e2e_dir / "isolated.sh")
    assert backend.wrap(["e2e", "device"], "offline") == (sh, "e2e", "device")
    for network in ("clearnet", "tor"):
        with pytest.raises(IsolationError, match="no network"):
            backend.wrap(["e2e"], network)


@pytest.mark.parametrize(("body", "available"), [("exit 0\n", True), ("exit 1\n", False)])
def test_namespace_availability_runs_the_probe(tmp_path: Path, body: str, available: bool) -> None:
    settings = make_settings(tmp_path)
    log = tmp_path / "probe.log"
    script(settings.e2e_dir / "isolated.sh", f'echo "$@" >> {log}\n{body}')
    assert NamespaceIsolation(settings).available is available
    assert log.read_text() == "true\n"


def test_namespace_is_unavailable_without_the_script(tmp_path: Path) -> None:
    assert not NamespaceIsolation(make_settings(tmp_path)).available


def test_serial_host_lock_passes_argv_through_and_runs_one_at_a_time(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    first, second = SerialHostLock(settings), SerialHostLock(settings)
    assert first.available
    assert first.wrap(["e2e", "wc"], "clearnet") == ("e2e", "wc")

    order: list[str] = []
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with first.acquire():
            order.append("first")
            held.set()
            release.wait(5)

    def wait() -> None:
        with second.acquire():
            order.append("second")

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    waiter = threading.Thread(target=wait)
    waiter.start()
    time.sleep(0.2)
    assert order == ["first"]
    release.set()
    holder.join(5)
    waiter.join(5)
    assert order == ["first", "second"]
    assert (settings.cache_dir / "locks" / "serial-host.lock").exists()


@dataclass
class FakeBackend:
    name: str
    available: bool

    def wrap(self, argv, _network, /):
        return (self.name, *argv)


def fakes(**available: bool):
    return {
        k: FakeBackend(k, available.get(k, False)) for k in ("container", "namespace", "serial")
    }


def test_select_isolation_prefers_container_then_namespace_then_serial(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    def pick(network="offline", **available):
        return select_isolation(settings, network=network, backends=fakes(**available)).name

    assert pick(container=True, namespace=True, serial=True) == "container"
    assert pick(namespace=True, serial=True) == "namespace"
    assert pick(serial=True) == "serial"
    # Namespaces have no network, so online flows skip them.
    assert pick("clearnet", namespace=True, serial=True) == "serial"
    assert pick("tor", container=True, namespace=True, serial=True) == "container"
    with pytest.raises(IsolationError, match="no isolation"):
        pick()


def test_select_isolation_honours_an_explicit_preference(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    backends = fakes(container=True, namespace=True, serial=True)
    chosen = select_isolation(settings, prefer="serial", backends=backends)
    assert chosen is backends["serial"]
    with pytest.raises(IsolationError, match="not available"):
        select_isolation(settings, prefer="container", backends=fakes(serial=True))
    with pytest.raises(IsolationError, match="offline only"):
        select_isolation(settings, prefer="namespace", network="clearnet", backends=backends)
    assert isinstance(select_isolation(settings, prefer="serial"), SerialHostLock)


# --- run records and the cache --------------------------------------------------------------------


def completed(flow: FlowId = FlowId.DEVICE, twin: TwinConfig | None = None) -> FlowCompleted:
    step = StepObservation(id="s1", label="sign", outcome=StepPassed(result={"sig": "00"}))
    return FlowCompleted(flow=flow, twin=twin or TwinConfig(), steps=(step,))


def twin_with(refs: dict[RepoId, CommitRef | ReleaseRef | WorktreeRef]) -> TwinConfig:
    return TwinConfig(refs=refs)


def test_write_run_record_round_trips_and_leaves_no_temp_files(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "run.json"
    record = completed()
    assert write_run_record(path, record) == path
    assert FlowCompleted.model_validate_json(path.read_text()) == record
    assert path.read_text().startswith("{\n  ")
    write_run_record(path, FlowErrored(flow=FlowId.APP, twin=TwinConfig(), error="boom"))
    assert '"errored"' in path.read_text()
    assert [p.name for p in path.parent.iterdir()] == ["run.json"]


def test_cache_key_ignores_ref_order(tmp_path: Path) -> None:
    cache = ContentCache(tmp_path)
    one = twin_with({RepoId.FIRMWARE: CommitRef(sha=SHA_A), RepoId.APP: CommitRef(sha=SHA_B)})
    other = twin_with({RepoId.APP: CommitRef(sha=SHA_B), RepoId.FIRMWARE: CommitRef(sha=SHA_A)})
    assert list(one.refs) != list(other.refs)
    assert cache.key(FlowId.APP, one) == cache.key(FlowId.APP, other)
    assert cache.key(FlowId.APP, one) != cache.key(FlowId.WC, one)
    changed = twin_with({RepoId.FIRMWARE: CommitRef(sha=SHA_B), RepoId.APP: CommitRef(sha=SHA_B)})
    assert cache.key(FlowId.APP, one) != cache.key(FlowId.APP, changed)
    assert cache.key(FlowId.APP, one) != cache.key(
        FlowId.APP, one.model_copy(update={"product": "bb02"})
    )


def test_cache_round_trip_and_bundle_format_invalidation(tmp_path: Path) -> None:
    twin = twin_with({RepoId.FIRMWARE: CommitRef(sha=SHA_A)})
    record = completed(FlowId.DEVICE, twin)
    cache = ContentCache(tmp_path)
    assert cache.load(FlowId.DEVICE, twin) is None
    path = cache.store(record)
    assert path == cache.path_for(FlowId.DEVICE, twin)
    assert path.parent == tmp_path / "device"
    assert cache.load(FlowId.DEVICE, twin) == record
    assert ContentCache(tmp_path, bundle_format=5).load(FlowId.DEVICE, twin) is None


@pytest.mark.parametrize("content", [b"", b"{not json", b'{"status": "completed"}', b"\xff\xfe"])
def test_corrupt_cache_entries_are_misses(tmp_path: Path, content: bytes) -> None:
    cache = ContentCache(tmp_path)
    twin = TwinConfig()
    path = cache.path_for(FlowId.WC, twin) / "run.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    assert cache.load(FlowId.WC, twin) is None
    path.unlink()
    path.mkdir()
    assert cache.load(FlowId.WC, twin) is None


def with_evidence(
    record: FlowCompleted, frames: tuple[str, ...], shots: tuple[str, ...]
) -> FlowCompleted:
    step = record.steps[0].model_copy(update={"device_frames": frames, "app_shots": shots})
    return record.model_copy(update={"steps": (step,)})


def write_files(root: Path, names: tuple[str, ...]) -> None:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(f"\x89PNG {name}".encode())


def test_store_needs_every_evidence_file(tmp_path: Path) -> None:
    cache = ContentCache(tmp_path / "cache")
    record = with_evidence(completed(), ("frames/1.png",), ("shots/1.png",))
    with pytest.raises(ValueError, match="source_dir"):
        cache.store(record)
    write_files(tmp_path / "src", ("frames/1.png",))
    with pytest.raises(FileNotFoundError, match=r"shots/1\.png"):
        cache.store(record, source_dir=tmp_path / "src")
    assert cache.load(FlowId.DEVICE, TwinConfig()) is None
    assert [p.name for p in (tmp_path / "cache" / "device").iterdir()] == [
        f"{cache.key(FlowId.DEVICE, TwinConfig())}.lock"
    ]


@pytest.mark.parametrize(
    ("frames", "shots"), [(("../escape.png",), ()), ((), ("/abs.png",)), (("a/../../b.png",), ())]
)
def test_evidence_paths_outside_the_flow_dir_are_rejected(
    tmp_path: Path, frames: tuple[str, ...], shots: tuple[str, ...]
) -> None:
    cache = ContentCache(tmp_path / "cache")
    record = with_evidence(completed(), frames, shots)
    with pytest.raises(ValueError, match="escapes"):
        cache.store(record, source_dir=tmp_path)
    # An entry tampered with after the fact is a miss, and nothing is copied out.
    write_run_record(cache.path_for(FlowId.DEVICE, TwinConfig()) / "run.json", record)
    (tmp_path / "escape.png").write_bytes(b"outside")
    assert cache.load(FlowId.DEVICE, TwinConfig(), dest_dir=tmp_path / "out" / "x") is None
    assert not (tmp_path / "out").exists()


def test_cache_from_settings(tmp_path: Path) -> None:
    settings = make_settings(tmp_path).model_copy(update={"bundle_format": 7})
    cache = ContentCache.from_settings(settings)
    assert (
        cache.path_for(FlowId.RABBY, TwinConfig()).parent == settings.cache_dir / "runs" / "rabby"
    )
    assert cache.key(FlowId.RABBY, TwinConfig()) == ContentCache(tmp_path, bundle_format=7).key(
        FlowId.RABBY, TwinConfig()
    )


# --- registry and planning ------------------------------------------------------------------------


@dataclass
class FakePlugin:
    flow_id: FlowId
    repos: frozenset[RepoId]
    result: Callable[[TwinConfig, Path], RunRecord] | BaseException | None = None
    calls: list[tuple[int, Path]] = field(default_factory=list)

    @property
    def display_name(self) -> str:
        return self.flow_id.value.upper()

    @property
    def profile(self) -> TwinProfile:
        return TwinProfile(repos=self.repos, capabilities=frozenset({TwinCapability.DEVICE}))

    def run(self, twin: TwinConfig, out: Path, /) -> RunRecord:
        self.calls.append((os.getpid(), out))
        if isinstance(self.result, BaseException):
            raise self.result
        if self.result is not None:
            return self.result(twin, out)
        (out / "evidence.txt").write_text("ran")
        return completed(self.flow_id, twin)


FW, APP, GO, TS, RS, RABBY = (
    RepoId.FIRMWARE,
    RepoId.APP,
    RepoId.API_GO,
    RepoId.API_TS,
    RepoId.API_RS,
    RepoId.RABBY,
)
# The v1 repo -> flows table, as profiles: a flow is eligible for every repo it builds on.
PROFILES = {
    FlowId.DEVICE: frozenset({FW, RS, GO, TS}),
    FlowId.APP: frozenset({FW, APP, GO}),
    FlowId.WC: frozenset({FW, APP, GO}),
    FlowId.RABBY: frozenset({FW, RABBY, TS}),
}


def full_registry() -> FlowRegistry:
    registry = FlowRegistry()
    for flow in reversed(FlowId):
        registry.register(FakePlugin(flow, PROFILES[flow]))
    return registry


def test_registry_basics() -> None:
    registry = FlowRegistry()
    assert len(registry) == 0
    assert registry.all_flows() == ()
    wc = FakePlugin(FlowId.WC, PROFILES[FlowId.WC])
    registry.register(wc)
    registry.register(FakePlugin(FlowId.DEVICE, PROFILES[FlowId.DEVICE]))
    assert registry.get(FlowId.WC) is wc
    assert FlowId.WC in registry
    assert FlowId.RABBY not in registry
    assert len(registry) == 2
    assert registry.all_flows() == (FlowId.DEVICE, FlowId.WC)
    assert [p.flow_id for p in registry.plugins()] == [FlowId.DEVICE, FlowId.WC]
    with pytest.raises(ValueError, match="already registered"):
        registry.register(FakePlugin(FlowId.WC, frozenset()))
    with pytest.raises(KeyError, match="rabby"):
        registry.get(FlowId.RABBY)


def test_eligible_flows_come_from_profiles_in_canonical_order() -> None:
    registry = full_registry()
    assert registry.all_flows() == tuple(FlowId)
    assert registry.eligible_for(FW) == (FlowId.DEVICE, FlowId.APP, FlowId.WC, FlowId.RABBY)
    assert registry.eligible_for(RS) == (FlowId.DEVICE,)
    assert registry.eligible_for(GO) == (FlowId.DEVICE, FlowId.APP, FlowId.WC)
    assert registry.eligible_for(TS) == (FlowId.DEVICE, FlowId.RABBY)
    assert registry.eligible_for(APP) == (FlowId.APP, FlowId.WC)
    assert registry.eligible_for(RABBY) == (FlowId.RABBY,)
    assert registry.eligible_for(RepoId.BRIDGE) == ()


ALL = (FlowId.DEVICE, FlowId.APP, FlowId.WC, FlowId.RABBY)
APP_FLOWS = (FlowId.APP, FlowId.WC)


def test_checked_subset_returns_only_checked_flows_in_canonical_order() -> None:
    body = """
    Fix signing flow.

    ### E2E tests
    - [ ] `device` — scenarios and API suites
    - [x] `rabby` — Rabby extension
    - [X] wc — WalletConnect
    - [ ] app
    """
    assert parse_pr_checkboxes(body, ALL) == (FlowId.WC, FlowId.RABBY)


def test_unchecked_checklist_returns_no_flows() -> None:
    assert parse_pr_checkboxes("### E2E tests\n- [ ] device\n- [ ] app\n", ALL) == ()


def test_body_without_flow_checkboxes_defaults_to_every_eligible_flow() -> None:
    body = "Regular PR checklist:\n- [x] Updated changelog\n- [ ] Added unit tests\n"
    assert parse_pr_checkboxes(body, ALL) == ALL
    assert parse_pr_checkboxes(None, APP_FLOWS) == APP_FLOWS
    assert parse_pr_checkboxes("", APP_FLOWS) == APP_FLOWS


def test_flows_not_eligible_are_ignored() -> None:
    body = "- [x] device\n- [x] rabby\n- [x] wc\n"
    assert parse_pr_checkboxes(body, APP_FLOWS) == (FlowId.WC,)
    # Only ineligible boxes: as if there were none.
    assert parse_pr_checkboxes("- [ ] device\n- [x] rabby\n", APP_FLOWS) == APP_FLOWS


def test_checkboxes_inside_html_comments_and_code_fences_are_ignored() -> None:
    body = """
    <!--
    - [x] rabby
    -->
    ```markdown
    - [x] wc
    ```
    - [x] device
    - [ ] app
    """
    assert parse_pr_checkboxes(body, ALL) == (FlowId.DEVICE,)


@pytest.mark.parametrize(
    "line",
    ["* [x] `app`: BitBoxApp tests", "- [X] APP", "  - [x] app \u2013 BitBoxApp", "-[x]app"],
)
def test_checkbox_spellings(line: str) -> None:
    assert parse_pr_checkboxes(f"{line}\n- [ ] wc\n", APP_FLOWS) == (FlowId.APP,)


def test_flow_name_must_end_at_a_word_boundary() -> None:
    assert parse_pr_checkboxes("- [x] apps\n", APP_FLOWS) == APP_FLOWS


def test_plan_flows_uses_explicit_flows_or_the_pr_body() -> None:
    registry = full_registry()
    explicit = [FlowId.RABBY, FlowId.DEVICE, FlowId.RABBY]
    assert plan_flows(registry, APP, explicit_flows=explicit) == (FlowId.DEVICE, FlowId.RABBY)
    assert plan_flows(registry, APP, explicit_flows=[]) == ()
    assert plan_flows(registry, APP, pr_body="- [x] wc\n- [ ] app\n") == (FlowId.WC,)
    assert plan_flows(registry, APP) == APP_FLOWS
    partial = FlowRegistry()
    partial.register(FakePlugin(FlowId.APP, PROFILES[FlowId.APP]))
    with pytest.raises(ValueError, match="not registered: rabby, wc"):
        plan_flows(partial, APP, explicit_flows=[FlowId.WC, FlowId.RABBY])


# --- run_snapshot ---------------------------------------------------------------------------------

PINNED = twin_with(
    {FW: CommitRef(sha=SHA_A), APP: ReleaseRef(version="v4.50.0"), GO: CommitRef(sha=SHA_B)}
)


def test_run_snapshot_runs_in_process_and_writes_only_its_flow_dir(tmp_path: Path) -> None:
    out = tmp_path / "report"
    sibling = out / "wc" / "evidence.txt"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("from another flow")
    plugin = FakePlugin(FlowId.APP, PROFILES[FlowId.APP])

    record = run_snapshot(plugin, PINNED, out)
    assert record == completed(FlowId.APP, PINNED)
    assert plugin.calls == [(os.getpid(), out / "app")]
    assert FlowCompleted.model_validate_json((out / "app" / "run.json").read_text()) == record
    assert sibling.read_text() == "from another flow"
    assert sorted(p.name for p in out.iterdir()) == ["app", "wc"]


def test_run_snapshot_reuses_a_cached_completed_run(tmp_path: Path) -> None:
    cache = ContentCache(tmp_path / "cache")
    first = FakePlugin(FlowId.APP, PROFILES[FlowId.APP])
    record = run_snapshot(first, PINNED, tmp_path / "one", cache=cache)
    assert cache.load(FlowId.APP, PINNED) == record

    again = FakePlugin(FlowId.APP, PROFILES[FlowId.APP], result=AssertionError("must not run"))
    assert run_snapshot(again, PINNED, tmp_path / "two", cache=cache) == record
    assert again.calls == []
    assert (tmp_path / "two" / "app" / "run.json").read_bytes() == (
        tmp_path / "one" / "app" / "run.json"
    ).read_bytes()


FRAMES = ("frames/s1-0.png", "frames/s1-1.png")
SHOTS = ("shots/s1.png",)


def plugin_with_evidence() -> FakePlugin:
    def run(twin: TwinConfig, out: Path) -> RunRecord:
        write_files(out, FRAMES + SHOTS)
        return with_evidence(completed(FlowId.APP, twin), FRAMES, SHOTS)

    return FakePlugin(FlowId.APP, PROFILES[FlowId.APP], result=run)


def test_a_cache_hit_restores_the_evidence_files(tmp_path: Path) -> None:
    cache = ContentCache(tmp_path / "cache")
    record = run_snapshot(plugin_with_evidence(), PINNED, tmp_path / "one", cache=cache)

    again = FakePlugin(FlowId.APP, PROFILES[FlowId.APP], result=AssertionError("must not run"))
    assert run_snapshot(again, PINNED, tmp_path / "two", cache=cache) == record
    assert again.calls == []
    one, two = tmp_path / "one" / "app", tmp_path / "two" / "app"
    for name in ("run.json", *FRAMES, *SHOTS):
        assert (two / name).read_bytes() == (one / name).read_bytes()


def test_a_cache_entry_missing_evidence_is_a_miss(tmp_path: Path) -> None:
    cache = ContentCache(tmp_path / "cache")
    run_snapshot(plugin_with_evidence(), PINNED, tmp_path / "one", cache=cache)
    (cache.path_for(FlowId.APP, PINNED) / SHOTS[0]).unlink()
    assert cache.load(FlowId.APP, PINNED) is None

    rerun = plugin_with_evidence()
    run_snapshot(rerun, PINNED, tmp_path / "two", cache=cache)
    assert rerun.calls == [(os.getpid(), tmp_path / "two" / "app")]
    assert (cache.path_for(FlowId.APP, PINNED) / SHOTS[0]).is_file()


@pytest.mark.parametrize(
    "exc",
    [
        OSError("disk full"),
        subprocess.TimeoutExpired(["anvil"], 5),
        RuntimeError("simulator died"),
        ValueError("bad screen"),
        TimeoutError("no frame"),
    ],
)
def test_operational_errors_become_errored_records_and_are_not_cached(
    tmp_path: Path, exc: Exception
) -> None:
    cache = ContentCache(tmp_path / "cache")
    plugin = FakePlugin(FlowId.APP, PROFILES[FlowId.APP], result=exc)
    record = run_snapshot(plugin, PINNED, tmp_path / "out", cache=cache)
    assert isinstance(record, FlowErrored)
    assert record.flow == FlowId.APP
    assert record.twin == PINNED
    assert record.error == f"{type(exc).__name__}: {exc}"
    saved = FlowErrored.model_validate_json((tmp_path / "out" / "app" / "run.json").read_text())
    assert saved == record
    assert cache.load(FlowId.APP, PINNED) is None


def test_errored_records_returned_by_a_flow_are_not_cached(tmp_path: Path) -> None:
    cache = ContentCache(tmp_path / "cache")
    errored = FlowErrored(flow=FlowId.APP, twin=PINNED, error="anvil did not start")
    plugin = FakePlugin(FlowId.APP, PROFILES[FlowId.APP], result=lambda _t, _o: errored)
    assert run_snapshot(plugin, PINNED, tmp_path / "out", cache=cache) == errored
    assert cache.load(FlowId.APP, PINNED) is None


def test_harness_bugs_propagate(tmp_path: Path) -> None:
    plugin = FakePlugin(FlowId.APP, PROFILES[FlowId.APP], result=TypeError("bug"))
    with pytest.raises(TypeError, match="bug"):
        run_snapshot(plugin, PINNED, tmp_path / "out")


@pytest.mark.parametrize(
    "twin",
    [
        TwinConfig(),  # every repo from its sibling checkout as it is
        twin_with({FW: CommitRef(sha=SHA_A), APP: CommitRef(sha=SHA_B)}),  # api-go unpinned
        twin_with(
            {FW: CommitRef(sha=SHA_A), APP: CommitRef(sha=SHA_B), GO: WorktreeRef(path=Path("/go"))}
        ),
    ],
)
def test_runs_on_unpinned_sources_bypass_the_cache(tmp_path: Path, twin: TwinConfig) -> None:
    cache = ContentCache(tmp_path / "cache")
    cache.store(completed(FlowId.APP, twin).model_copy(update={"steps": ()}))
    plugin = FakePlugin(FlowId.APP, PROFILES[FlowId.APP])
    record = run_snapshot(plugin, twin, tmp_path / "out", cache=cache)
    assert len(plugin.calls) == 1
    assert record.steps
    assert cache.load(FlowId.APP, twin).steps == ()  # type: ignore[union-attr]
