"""The e2e command line, driven with fake flows, fake simulators and real git repos."""

import json
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image

from bitbox_e2e.cli import MatrixEntrySpec, MatrixSpec, main
from bitbox_e2e.domain import (
    CommitRef,
    FlowCompleted,
    FlowId,
    RefSpec,
    ReleaseRef,
    RepoId,
    RunRecord,
    Settings,
    StepFailed,
    StepObservation,
    StepPassed,
    TwinConfig,
    TwinProfile,
    WorktreeRef,
)
from bitbox_e2e.domain.diff_models import DiffReport, FlowDiff, MatrixReport, PrDiff, Verdict
from bitbox_e2e.runner import FlowRegistry

ROOT = Path(__file__).resolve().parents[1]
GIT = ("git", "-c", "user.name=Test", "-c", "user.email=test@example.com")
GIT += ("-c", "commit.gpgsign=false", "-c", "init.defaultBranch=master")

type Behaviour = Literal["same", "pixel", "fail", "error"]


@dataclass
class FakeFlow:
    """Writes one LCD frame per run; the twin holding `head` behaves as `on_head` says."""

    flow_id: FlowId
    repos: frozenset[RepoId]
    head: RefSpec | None = None
    on_head: Behaviour = "same"
    display_name: str = "fake"
    twins: list[TwinConfig] = field(default_factory=list)

    @property
    def profile(self) -> TwinProfile:
        return TwinProfile(repos=self.repos, capabilities=frozenset())

    def run(self, twin: TwinConfig, out: Path, /) -> RunRecord:
        self.twins.append(twin)
        behaviour = self.on_head if self.head in twin.refs.values() else "same"
        if behaviour == "error":
            raise RuntimeError("simulator crashed")
        img = Image.new("RGB", (16, 8))
        if behaviour == "pixel":
            img.putpixel((3, 3), (255, 255, 255))
        img.save(out / "sign.png")
        outcome = StepFailed(error="timeout") if behaviour == "fail" else StepPassed()
        step = StepObservation(
            id="sign", label="Sign", outcome=outcome, device_frames=("sign.png",)
        )
        return FlowCompleted(flow=self.flow_id, twin=twin, steps=(step,))


@dataclass
class FakeProvider:
    root: Path
    calls: list[tuple[TwinConfig, str]] = field(default_factory=list)

    def simulator(self, twin: TwinConfig, kind: Literal["headless", "graphical"], /) -> Path:
        self.calls.append((twin, kind))
        return self.root / f"sim-{len(self.calls)}-{kind}"


@dataclass
class World:
    tmp: Path
    settings: Settings
    shas: list[str]  # firmware: base commit, then head commit on a branch
    flows: dict[FlowId, FakeFlow]
    provider: FakeProvider

    @property
    def fw(self) -> Path:
        return self.settings.firmware_dir

    def registry(self) -> FlowRegistry:
        registry = FlowRegistry()
        for flow in self.flows.values():
            registry.register(flow)
        return registry

    def e2e(self, *argv: str | Path) -> int:
        args = [str(a) for a in argv]
        return main(
            args, registry=self.registry(), settings=self.settings, simulator_provider=self.provider
        )


def git(cwd: Path, *args: str) -> str:
    res = subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def make_repo(path: Path, slug: str) -> list[str]:
    """master with one commit, mirrored as origin/master, and a branch `feature` one ahead."""
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "remote", "add", "origin", f"https://github.com/{slug}.git")
    (path / "src.c").write_text("base\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    base = git(path, "rev-parse", "HEAD")
    git(path, "update-ref", "refs/remotes/origin/master", base)
    git(path, "checkout", "-q", "-b", "feature")
    (path / "src.c").write_text("head\n")
    git(path, "commit", "-q", "-am", "head")
    return [base, git(path, "rev-parse", "HEAD")]


@pytest.fixture(autouse=True)
def no_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAGES_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


@pytest.fixture
def world(tmp_path: Path) -> World:
    env = {
        "HOME": str(tmp_path / "home"),
        "BITBOX_WORKSPACE": str(tmp_path / "ws"),
        "BITBOX_E2E_CACHE": str(tmp_path / "cache"),
    }
    settings = Settings.from_env(env)
    shas = make_repo(settings.firmware_dir, "BitBoxSwiss/bitbox02-firmware")
    head = CommitRef(sha=shas[1])
    flows = {
        FlowId.DEVICE: FakeFlow(FlowId.DEVICE, frozenset({RepoId.FIRMWARE}), head),
        FlowId.APP: FakeFlow(FlowId.APP, frozenset({RepoId.FIRMWARE, RepoId.APP}), head),
        FlowId.RABBY: FakeFlow(FlowId.RABBY, frozenset({RepoId.FIRMWARE, RepoId.RABBY}), head),
    }
    return World(tmp_path, settings, shas, flows, FakeProvider(tmp_path / "sims"))


def img_srcs(html: Path) -> list[str]:
    return re.findall(r'<img src="([^"]*)"', html.read_text())


# --- help and plan --------------------------------------------------------------------------------


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    assert "ci-publish" in capsys.readouterr().out
    res = subprocess.run(
        ["uv", "run", "e2e", "--help"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, res.stderr
    assert "build-sim" in res.stdout


def plan(world: World, capsys: pytest.CaptureFixture[str], *argv: str) -> list[str]:
    assert world.e2e("plan", *argv) == 0
    return json.loads(capsys.readouterr().out)


def test_plan(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    body = world.tmp / "body.md"
    assert plan(world, capsys, "--repo", "firmware") == ["device", "app", "rabby"]
    assert plan(world, capsys, "--repo", "firmware", "--flows", "rabby device") == [
        "device",
        "rabby",
    ]
    body.write_text("Fixes a screen.\n\n- [x] device\n- [ ] app\n- [X] `rabby` — Rabby\n")
    assert plan(world, capsys, "--repo", "firmware", "--flows", "", "--pr-body", str(body)) == [
        "device",
        "rabby",
    ]
    assert plan(world, capsys, "--repo", "firmware", "--flows", "app", "--pr-body", str(body)) == [
        "app"
    ]
    body.write_text("- [ ] device\n- [ ] app\n- [ ] rabby\n")
    assert plan(world, capsys, "--repo", "firmware", "--pr-body", str(body)) == []
    body.write_text("No checkboxes here.\n")
    assert plan(world, capsys, "--repo", "app", "--pr-body", str(body)) == ["app"]
    body.write_text("")
    assert plan(world, capsys, "--repo", "rabby", "--pr-body", str(body)) == ["rabby"]


def test_plan_rejects_unknown_flows(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.e2e("plan", "--repo", "firmware", "--flows", "wc") == 2
    assert "not registered" in capsys.readouterr().err
    assert world.e2e("plan", "--repo", "firmware", "--flows", "nope") == 2


# --- build-sim ------------------------------------------------------------------------------------


def fw_refs(world: World) -> list[tuple[RefSpec | None, str]]:
    return [(twin.refs.get(RepoId.FIRMWARE), kind) for twin, kind in world.provider.calls]


def test_build_sim_firmware_pr_builds_both_sides(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = world.shas
    assert world.e2e("build-sim", "--repo", "firmware", "--base", "", "--head", "feature") == 0
    assert fw_refs(world) == [
        (CommitRef(sha=base), "headless"),
        (CommitRef(sha=base), "graphical"),
        (CommitRef(sha=head), "headless"),
        (CommitRef(sha=head), "graphical"),
    ]
    assert len(capsys.readouterr().out.splitlines()) == 4


def test_build_sim_other_repos_build_firmware_once(world: World) -> None:
    assert world.e2e("build-sim", "--repo", "app", "--head", "WORKTREE") == 0
    assert fw_refs(world) == [(None, "headless"), (None, "graphical")]
    world.provider.calls.clear()
    pin = world.shas[0]
    assert (
        world.e2e("build-sim", "--repo", "rabby", "--head", "x", "--pins", f"firmware={pin}") == 0
    )
    assert fw_refs(world) == [(CommitRef(sha=pin), "headless"), (CommitRef(sha=pin), "graphical")]
    assert all(twin.refs.keys() == {RepoId.FIRMWARE} for twin, _ in world.provider.calls)


def test_build_sim_bb03_and_kinds(world: World) -> None:
    assert world.e2e("build-sim", "--repo", "app", "--head", "WORKTREE", "--product", "bb03") == 0
    assert [(t.product, k) for t, k in world.provider.calls] == [("bb03", "graphical")]
    world.provider.calls.clear()
    assert world.e2e("build-sim", "--repo", "app", "--head", "WORKTREE", "--kinds", "headless") == 0
    assert [k for _, k in world.provider.calls] == ["headless"]
    assert world.e2e("build-sim", "--repo", "app", "--head", "WORKTREE", "--kinds", "fast") == 2


def test_build_sim_head_repo_sets_the_fork_remote(world: World) -> None:
    fork_sha = "c" * 40  # only in the fork, so no merge-base: base stays upstream master
    argv = ("build-sim", "--head", fork_sha, "--head-repo", "someone/bitbox02-firmware")
    assert world.e2e(*argv) == 0
    assert fw_refs(world)[0][0] == CommitRef(sha=world.shas[0])
    assert fw_refs(world)[-1][0] == CommitRef(sha=fork_sha, remote="someone/bitbox02-firmware")


def test_head_repo_branch_is_fetched_from_the_fork(world: World) -> None:
    fork = world.tmp / "fork"
    git(world.tmp, "clone", "-q", str(world.fw), str(fork))
    git(fork, "checkout", "-q", "-b", "fix")
    (fork / "src.c").write_text("fork\n")
    git(fork, "commit", "-q", "-am", "fork")
    fork_head = git(fork, "rev-parse", "HEAD")
    assert (
        world.e2e("build-sim", "--head", "fix", "--head-repo", str(fork), "--kinds", "headless")
        == 0
    )
    assert fw_refs(world)[-1][0] == CommitRef(sha=fork_head, remote=str(fork))
    assert world.e2e("build-sim", "--head", "nope", "--head-repo", str(fork)) == 2


# --- run ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("behaviour", "code"), [("same", 0), ("fail", 1), ("error", 2)])
def test_run_exit_codes(world: World, behaviour: Behaviour, code: int) -> None:
    flow = world.flows[FlowId.DEVICE]
    flow.on_head = behaviour
    out = world.tmp / "out"
    pin = f"firmware={world.shas[1]}"
    argv = (
        "run",
        "--flow",
        "device",
        "--out",
        out,
        "--pins",
        pin,
        "--network",
        "clearnet",
        "--no-cache",
    )
    assert world.e2e(*argv) == code
    assert (out / "device" / "run.json").is_file()
    assert flow.twins[-1].network == "clearnet"
    assert world.e2e("run", "--flow", "wc", "--out", out) == 2  # not registered


# --- pr -------------------------------------------------------------------------------------------


def pr(world: World, *argv: str) -> int:
    return world.e2e("pr", "--head", "feature", "--out", world.tmp / "out", "--no-cache", *argv)


@pytest.mark.parametrize(
    ("behaviour", "code", "verdict"),
    [
        ("same", 0, Verdict.PASS),
        ("pixel", 0, Verdict.WARN),
        ("fail", 1, Verdict.FAIL),
        ("error", 2, Verdict.ERROR),
    ],
)
def test_pr_verdicts(world: World, behaviour: Behaviour, code: int, verdict: Verdict) -> None:
    world.flows[FlowId.DEVICE].on_head = behaviour
    assert pr(world, "--flows", "device") == code
    out = world.tmp / "out"
    report = DiffReport.model_validate_json((out / "diff-report.json").read_text())
    assert report.verdict is verdict
    assert report.mode == PrDiff(
        repo=RepoId.FIRMWARE, base=CommitRef(sha=world.shas[0]), head=CommitRef(sha=world.shas[1])
    )
    assert (
        FlowDiff.model_validate_json((out / "device" / "flow-diff.json").read_text())
        == report.flows[0]
    )
    assert PrDiff.model_validate_json((out / "device" / "mode.json").read_text()) == report.mode
    assert f"BitBox E2E {verdict.value.upper()}" in (out / "summary.md").read_text()
    assert all((out / src).is_file() for src in img_srcs(out / "report.html"))


def test_pr_marks_changed_pixels(world: World) -> None:
    world.flows[FlowId.DEVICE].on_head = "pixel"
    assert pr(world, "--flows", "device") == 0
    out = world.tmp / "out"
    (case,) = FlowDiff.model_validate_json((out / "device" / "flow-diff.json").read_text()).cases
    assert case.kind == "frame-only"
    (row,) = case.rows
    assert row.kind == "replaced"
    assert (row.before, row.after) == ("device/base/device/sign.png", "device/head/device/sign.png")
    assert row.marked is not None
    assert re.fullmatch(r"device/diffs/[0-9a-f]{16}\.png", row.marked)
    assert (out / row.marked).is_file()
    srcs = img_srcs(out / "report.html")
    assert row.marked in srcs
    assert all((out / src).is_file() for src in srcs)


def test_pr_flow_subset_keeps_sibling_flows(world: World) -> None:
    out = world.tmp / "out"
    stale = out / "rabby" / "stale.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("from an earlier run")
    assert pr(world, "--flows", "device") == 0
    world.flows[FlowId.RABBY].on_head = "fail"
    assert pr(world, "--flows", "rabby") == 1
    assert (out / "device" / "flow-diff.json").is_file()
    assert not stale.exists()
    report = DiffReport.model_validate_json((out / "diff-report.json").read_text())
    assert [f.flow for f in report.flows] == [FlowId.RABBY]


def test_pr_runs_all_eligible_flows_by_default(world: World) -> None:
    assert pr(world) == 0
    report = DiffReport.model_validate_json((world.tmp / "out" / "diff-report.json").read_text())
    assert [f.flow for f in report.flows] == [FlowId.DEVICE, FlowId.APP, FlowId.RABBY]


def test_pr_worktree_of_another_repo_with_pins(world: World) -> None:
    app_dir = world.settings.wallet_app_dir
    app_base, app_head = make_repo(app_dir, "BitBoxSwiss/bitbox-wallet-app")
    (app_dir / "src.c").write_text("uncommitted\n")
    flow = world.flows[FlowId.APP]
    flow.head = WorktreeRef(path=app_dir)
    flow.on_head = "pixel"
    argv = ("pr", "--repo", "app", "--head", "WORKTREE", "--pins", f"firmware={world.shas[0]}")
    assert world.e2e(*argv, "--out", world.tmp / "out", "--no-cache") == 0
    mode = PrDiff.model_validate_json((world.tmp / "out" / "app" / "mode.json").read_text())
    assert mode.head == WorktreeRef(path=app_dir)
    assert mode.base == CommitRef(sha=app_base)  # merge-base of origin/master and the worktree HEAD
    assert app_head != app_base
    base_twin, head_twin = flow.twins
    assert base_twin.refs == {RepoId.FIRMWARE: CommitRef(sha=world.shas[0]), RepoId.APP: mode.base}
    assert head_twin.refs[RepoId.APP] == mode.head


def test_pr_rejects_pinning_the_repo_under_test(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert pr(world, "--pins", f"firmware={world.shas[0]}") == 2
    assert "repo under test" in capsys.readouterr().err
    assert pr(world, "--pins", "firmware") == 2
    assert pr(world, "--pins", "nope=v1") == 2


def test_pr_release_pins_and_explicit_base(world: World) -> None:
    git(world.fw, "tag", "v1.0.0", world.shas[0])
    assert pr(world, "--base", "v1.0.0", "--pins", "rabby=v0.94.15", "--flows", "rabby") == 0
    base_twin, _ = world.flows[FlowId.RABBY].twins
    assert base_twin.refs[RepoId.FIRMWARE] == CommitRef(sha=world.shas[0])
    assert base_twin.refs[RepoId.RABBY] == ReleaseRef(version="v0.94.15")


# --- matrix and report ----------------------------------------------------------------------------


def test_matrix(world: World) -> None:
    flow = world.flows[FlowId.DEVICE]
    flow.head, flow.on_head = ReleaseRef(version="v9.2"), "fail"
    spec = MatrixSpec(
        releases=("v9.1", "v9.2"),
        entries=tuple(
            MatrixEntrySpec(
                release=v,
                flow=FlowId.DEVICE,
                twin=TwinConfig(refs={RepoId.FIRMWARE: ReleaseRef(version=v)}),
            )
            for v in ("v9.1", "v9.2")
        ),
    )
    spec_file, out = world.tmp / "spec.json", world.tmp / "matrix"
    spec_file.write_text(spec.model_dump_json())
    assert world.e2e("matrix", "--spec", spec_file, "--out", out) == 1
    report = MatrixReport.model_validate_json((out / "matrix-report.json").read_text())
    assert [(e.release, e.verdict) for e in report.entries] == [
        ("v9.1", Verdict.PASS),
        ("v9.2", Verdict.FAIL),
    ]
    assert report.entries[0].steps[0].device_frames == ("v9.1/device/sign.png",)
    srcs = img_srcs(out / "report.html")
    assert len(srcs) == 2
    assert all((out / src).is_file() for src in srcs)
    flow.on_head = "same"
    assert world.e2e("matrix", "--spec", spec_file, "--out", out) == 1  # cached
    assert world.e2e("matrix", "--spec", spec_file, "--out", out, "--no-cache") == 0
    spec_file.write_text(spec.model_copy(update={"releases": ("v9.1",)}).model_dump_json())
    assert world.e2e("matrix", "--spec", spec_file, "--out", out) == 2
    spec_file.write_text('{"releases": []}')
    assert world.e2e("matrix", "--spec", spec_file, "--out", out) == 2


def test_report_rerenders_diff_reports(world: World) -> None:
    world.flows[FlowId.DEVICE].on_head = "pixel"
    assert pr(world, "--flows", "device") == 0
    world.flows[FlowId.RABBY].on_head = "fail"
    assert pr(world, "--flows", "rabby") == 1
    out = world.tmp / "out"
    (out / "report.html").unlink()
    url = "https://example.github.io/bitbox-e2e/runs/1/report.html"
    assert world.e2e("report", out, "--report-url", url) == 0
    summary = (out / "summary.md").read_text()
    assert "BitBox E2E FAIL" in summary
    assert url in summary
    assert "| device |" in summary
    assert "| rabby |" in summary
    assert all((out / src).is_file() for src in img_srcs(out / "report.html"))
    shutil.rmtree(out / "device")
    shutil.rmtree(out / "rabby")
    other = world.tmp / "elsewhere" / "page.html"
    assert world.e2e("report", out, "--out-html", other) == 0
    assert other.is_file()


def test_report_rerenders_matrix_reports(world: World) -> None:
    spec = MatrixSpec(
        releases=("v1",),
        entries=(MatrixEntrySpec(release="v1", flow=FlowId.DEVICE, twin=TwinConfig()),),
    )
    (world.tmp / "spec.json").write_text(spec.model_dump_json())
    out = world.tmp / "matrix"
    assert world.e2e("matrix", "--spec", world.tmp / "spec.json", "--out", out, "--no-cache") == 0
    (out / "report.html").unlink()
    assert world.e2e("report", out) == 0
    assert img_srcs(out / "report.html") == ["v1/device/sign.png"]


def test_report_on_an_empty_dir_fails(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    (world.tmp / "empty").mkdir()
    assert world.e2e("report", world.tmp / "empty") == 2
    assert "diff-report.json" in capsys.readouterr().err


# --- the commands as .github/workflows/pr.yml runs them -------------------------------------------


def workflow_commands(env: dict[str, str]) -> dict[str, list[str]]:
    """Each `e2e <command> ...` line of pr.yml, its shell variables expanded from env."""
    text = (ROOT / ".github" / "workflows" / "pr.yml").read_text().replace("\\\n", " ")
    commands: dict[str, list[str]] = {}
    for match in re.finditer(r"--no-dev e2e ([a-z-]+)([^\n)]*)", text):
        words = shlex.split(match.group(2))  # quoted words, as the shell splits them
        expanded = [
            re.sub(r"\$\{?(\w+)(?::-[^}]*)?\}?", lambda v: env[v.group(1)], w) for w in words
        ]
        commands[match.group(1)] = [match.group(1), *expanded]
    return commands


def test_workflow_commands_run_end_to_end(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    temp, workspace = world.tmp / "runner_temp", world.tmp / "gh_workspace"
    temp.mkdir()
    (temp / "pr-body.md").write_text("- [x] device\n- [ ] app\n- [ ] rabby\n")
    env = {
        "REPO": "firmware",
        "FLOWS": "",
        "RUNNER_TEMP": str(temp),
        "BASE": "",
        "HEAD": world.shas[1],
        "HEAD_REPO": "",
        "PINS": "",
        "FLOW": "device",
        "GITHUB_WORKSPACE": str(workspace),
        "PR_NUMBER": "12",
        "E2E_REPO": "Example/bitbox-e2e",
        "CALLER_REPO": "Example/bitbox02-firmware",
        "RUN_ID": "4242",
        "GITHUB_OUTPUT": str(temp / "output"),
        "GITHUB_STEP_SUMMARY": str(temp / "step-summary.md"),
    }
    commands = workflow_commands(env)
    assert sorted(commands) == ["build-sim", "ci-publish", "plan", "pr"]
    assert world.e2e(*commands["plan"]) == 0
    flows = capsys.readouterr().out.strip()
    assert flows == '["device"]'
    assert world.e2e(*commands["build-sim"]) == 0
    assert len(world.provider.calls) == 4
    world.flows[FlowId.DEVICE].on_head = "pixel"
    assert world.e2e(*commands["pr"]) == 0
    # download-artifact with merge-multiple: every flow job's report/ lands in one directory.
    shutil.copytree(workspace / "report", temp / "flows")
    env["FLOWS"] = flows
    assert world.e2e(*workflow_commands(env)["ci-publish"]) == 0
    out = temp / "report"
    report = DiffReport.model_validate_json((out / "diff-report.json").read_text())
    assert report.verdict is Verdict.WARN
    assert all((out / src).is_file() for src in img_srcs(out / "report.html"))
    assert "BitBox E2E WARN" in (temp / "step-summary.md").read_text()
    assert "report_url=\n" in (temp / "output").read_text()


def test_pr_workflow_container_jobs_set_pythonpath() -> None:
    # The image's editable install points at /work and UV_NO_SYNC=1 stops uv re-linking it, so
    # container jobs find bitbox_e2e only through PYTHONPATH; setup-uv would shadow the image's uv.
    text = (ROOT / ".github" / "workflows" / "pr.yml").read_text().split("\njobs:\n", 1)[1]
    jobs = dict(re.findall(r"^  ([\w-]+):\n((?:(?:    .*)?\n)*)", text, re.MULTILINE))
    container_jobs = {name: body for name, body in jobs.items() if "\n    container:\n" in body}
    assert sorted(container_jobs) == ["build-sim", "run-flow"]
    for body in container_jobs.values():
        env = re.search(r"^    env:\n((?:      .*\n)*)", body, re.MULTILINE)
        assert env is not None
        assert "      PYTHONPATH: ${{ github.workspace }}/e2e\n" in env.group(1)
        assert "astral-sh/setup-uv" not in body
