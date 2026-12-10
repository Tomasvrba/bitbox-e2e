"""Merging CI flow artifacts into one report and publishing it to gh-pages."""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image

from bitbox_e2e import ci_publish
from bitbox_e2e.ci_publish import (
    PublishConfig,
    assemble_diff_report,
    collect_report_files,
    prefix_evidence,
    prune_published_runs,
    publish_ci,
    publish_to_gh_pages,
    write_github_outputs,
    write_json_model,
)
from bitbox_e2e.domain import (
    CommitRef,
    FlowCompleted,
    FlowErrored,
    FlowId,
    RepoId,
    StepObservation,
    StepPassed,
    TwinConfig,
)
from bitbox_e2e.domain.diff_models import (
    CaseFrameOnly,
    DiffReport,
    FlowDiff,
    FrameAdded,
    FrameReplaced,
    PrDiff,
    Verdict,
)

MODE = PrDiff(repo=RepoId.FIRMWARE, base=CommitRef(sha="a" * 40), head=CommitRef(sha="b" * 40))
GIT = ("git", "-c", "user.name=Test", "-c", "user.email=test@example.com")
GIT += ("-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main")


@pytest.fixture(autouse=True)
def no_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAGES_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


def png(root: Path, rel: str, *, dot: bool = False) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (8, 4))
    if dot:
        img.putpixel((2, 2), (255, 0, 0))
    img.save(path)
    return rel


def config(tmp_path: Path, *flows: FlowId, run_id: str = "100", **extra: object) -> PublishConfig:
    return PublishConfig.model_validate(
        {
            "flows": flows,
            "repo": RepoId.FIRMWARE,
            "parts_dir": tmp_path / "parts",
            "out_dir": tmp_path / "report",
            "e2e_repo": "Example/bitbox-e2e",
            "caller_repo": "Example/bitbox-e2e",
            "run_id": run_id,
            **extra,
        }
    )


def device_part(parts: Path) -> FlowDiff:
    """What a device flow job uploads: <flow>/{base,head}/<flow>/ PNGs, diffs, flow-diff, mode."""
    before = png(parts, "device/base/device/sign.png")
    after = png(parts, "device/head/device/sign.png", dot=True)
    marked = png(parts, "device/diffs/0123.png", dot=True)
    row = FrameReplaced(step="sign", before=before, after=after, marked=marked)
    diff = FlowDiff(
        flow=FlowId.DEVICE,
        verdict=Verdict.WARN,
        cases=(CaseFrameOnly(case_id="sign", rows=(row,)),),
    )
    write_json_model(parts / "device" / "flow-diff.json", diff)
    write_json_model(parts / "device" / "mode.json", MODE)
    return diff


def rabby_part(parts: Path) -> FlowDiff:
    """Laid out as download-artifact without merge-multiple: e2e-flow-<flow>/<flow>/."""
    root = parts / "e2e-flow-rabby"
    proof = png(root, "rabby/head/rabby/popup.png")
    diff = FlowDiff(
        flow=FlowId.RABBY,
        verdict=Verdict.PASS,
        proof_rows=(FrameAdded(step="sign", after=proof, style="photo"),),
    )
    write_json_model(root / "rabby" / "flow-diff.json", diff)
    return diff


def git(*args: str, cwd: Path | None = None) -> str:
    res = subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout


def bare_repo(tmp_path: Path) -> Path:
    remote = tmp_path / "pages.git"
    git("init", "-q", "--bare", str(remote))
    return remote


def pages_files(remote: Path) -> set[str]:
    return set(git("--git-dir", str(remote), "ls-tree", "-r", "--name-only", "gh-pages").split())


def published_runs(remote: Path) -> set[str]:
    return {name.split("/")[1] for name in pages_files(remote) if name.startswith("runs/")}


# --- helpers --------------------------------------------------------------------------------------


def test_write_json_model_is_atomic(tmp_path: Path) -> None:
    path = write_json_model(tmp_path / "x" / "mode.json", MODE)
    assert PrDiff.model_validate_json(path.read_text()) == MODE
    assert [p.name for p in path.parent.iterdir()] == ["mode.json"]


def test_prefix_evidence_keeps_the_record_kind() -> None:
    step = StepObservation(
        id="s", label="S", outcome=StepPassed(), device_frames=("a.png",), app_shots=("b/c.png",)
    )
    done = FlowCompleted(flow=FlowId.DEVICE, twin=TwinConfig(), steps=(step,))
    moved = prefix_evidence(done, "device/base/device")
    assert isinstance(moved, FlowCompleted)
    assert moved.steps[0].device_frames == ("device/base/device/a.png",)
    assert moved.steps[0].app_shots == ("device/base/device/b/c.png",)
    errored = FlowErrored(flow=FlowId.WC, twin=TwinConfig(), error="boom", steps=(step,))
    moved_err = prefix_evidence(errored, "p")
    assert isinstance(moved_err, FlowErrored)
    assert moved_err.error == "boom"
    assert moved_err.steps[0].device_frames == ("p/a.png",)


def test_collect_report_files_skips_unsafe_and_missing(tmp_path: Path) -> None:
    root = tmp_path / "out"
    png(root, "device/a.png")
    png(tmp_path, "outside.png")
    (root / "report.html").write_text("<html>")
    rows = (
        FrameReplaced(
            step="s", before="device/a.png", after="../outside.png", marked="missing.png"
        ),
        FrameAdded(step="s", after="/etc/passwd.png"),
    )
    diff = FlowDiff(
        flow=FlowId.DEVICE, verdict=Verdict.WARN, cases=(CaseFrameOnly(case_id="s", rows=rows),)
    )
    report = DiffReport(mode=MODE, verdict=Verdict.WARN, flows=(diff,))
    assert collect_report_files(report, root) == (Path("device/a.png"), Path("report.html"))


def test_prune_keeps_newest_numeric_runs_and_current(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    for name in ("9", "10", "100", "11", "manual"):
        (runs / name).mkdir(parents=True)
    # Names sort before numbers; numbers by value, not text: manual, 9, 10, 11, 100.
    assert prune_published_runs(runs, keep=2, current="9") == ("manual", "10", "11")
    assert sorted(p.name for p in runs.iterdir()) == ["100", "9"]
    assert prune_published_runs(runs, keep=0, current="100") == ("9",)
    assert prune_published_runs(tmp_path / "none", keep=1, current="1") == ()


def test_github_outputs_survive_multiline_markdown(tmp_path: Path) -> None:
    out = tmp_path / "github_output"
    out.write_text("flows=[]\n")
    tricky = "### Title\n\nEOF\nsummary<<EOF\n| a | b |\n"
    write_github_outputs(out, summary=tricky, report_url="https://x.example/r.html")
    write_github_outputs(out, summary="second", report_url="")
    text = out.read_text()
    assert text.startswith("flows=[]\nreport_url=https://x.example/r.html\n")
    delims = re.findall(r"^summary<<(EOF_[0-9a-f]{32})$", text, re.MULTILINE)
    assert len(delims) == 2
    assert delims[0] != delims[1]
    body = text.split(f"summary<<{delims[0]}\n")[1].split(f"\n{delims[0]}\n")[0]
    assert body == tricky.rstrip("\n")


# --- publish_ci -----------------------------------------------------------------------------------


def test_no_flows_writes_summary_and_skips_everything_else(tmp_path: Path) -> None:
    step_summary, output = tmp_path / "step_summary.md", tmp_path / "output"
    step_summary.write_text("earlier step\n")
    remote = bare_repo(tmp_path)
    cfg = config(tmp_path, github_output=output, step_summary=step_summary)
    result = publish_ci(cfg, remote_override=str(remote))
    assert not (tmp_path / "parts").exists()
    assert result.report is None
    assert not result.published
    assert "No e2e flows selected" in result.summary
    assert (tmp_path / "report" / "summary.md").read_text() == result.summary
    assert step_summary.read_text() == "earlier step\n" + result.summary
    assert "report_url=\n" in output.read_text()
    assert "No e2e flows selected" in output.read_text()
    assert git("--git-dir", str(remote), "branch", "--list") == ""


def test_merges_parts_and_reports_missing_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device, rabby = device_part(tmp_path / "parts"), rabby_part(tmp_path / "parts")
    calls: list[str] = []
    for name in ("render_diff_html", "render_pr_summary"):
        real: Callable[..., object] = getattr(ci_publish, name)

        def counted(
            *args: object, _real: Callable[..., object] = real, _name: str = name, **kw: object
        ) -> object:
            calls.append(_name)
            return _real(*args, **kw)

        monkeypatch.setattr(ci_publish, name, counted)
    result = publish_ci(config(tmp_path, FlowId.DEVICE, FlowId.WC, FlowId.RABBY))
    assert sorted(calls) == ["render_diff_html", "render_pr_summary"]
    report = result.report
    assert report is not None
    assert report.mode == MODE
    assert [f.flow for f in report.flows] == [FlowId.DEVICE, FlowId.WC, FlowId.RABBY]
    assert report.flows[0] == device
    assert report.flows[2] == rabby
    assert report.flows[1].verdict is Verdict.ERROR
    assert "no results" in (report.flows[1].error or "")
    assert report.verdict is Verdict.ERROR
    out = tmp_path / "report"
    assert DiffReport.model_validate_json((out / "diff-report.json").read_text()) == report
    html = (out / "report.html").read_text()
    srcs = re.findall(r'<img src="([^"]*)"', html)
    assert len(srcs) == 4
    assert all((out / src).is_file() for src in srcs)
    assert (out / "summary.md").read_text() == result.summary
    assert "| wc |" in result.summary
    assert result.report_url == ""
    assert not result.published


def test_corrupt_part_and_mode_fall_back(tmp_path: Path) -> None:
    (tmp_path / "parts" / "app").mkdir(parents=True)
    (tmp_path / "parts" / "app" / "flow-diff.json").write_text("{not json")
    report = assemble_diff_report(tmp_path / "parts", tmp_path / "out", [FlowId.APP], RepoId.APP)
    assert report.flows[0].verdict is Verdict.ERROR
    assert isinstance(report.mode, PrDiff)
    assert report.mode.repo is RepoId.APP
    assert (tmp_path / "out" / "diff-report.json").is_file()


def test_no_token_skips_gh_pages(tmp_path: Path) -> None:
    (tmp_path / "report").mkdir()
    assert publish_to_gh_pages(tmp_path / "report", (), config(tmp_path, FlowId.DEVICE)) == ""


# --- gh-pages -------------------------------------------------------------------------------------


def publish_run(tmp_path: Path, remote: Path, run_id: str, max_runs: int = 50) -> str:
    out = tmp_path / f"report-{run_id}"
    files = [Path(png(out, "device/head/device/sign.png")), Path("report.html")]
    (out / "report.html").write_text(f"run {run_id}")
    cfg = config(tmp_path, FlowId.DEVICE, run_id=run_id, max_runs=max_runs, out_dir=out)
    return publish_to_gh_pages(out, files, cfg, remote_override=str(remote))


def test_publishes_appends_and_prunes_runs(tmp_path: Path) -> None:
    remote = bare_repo(tmp_path)
    url = publish_run(tmp_path, remote, "9", max_runs=2)
    assert url == "https://example.github.io/bitbox-e2e/runs/9/report.html"
    assert pages_files(remote) == {
        ".nojekyll",
        "runs/9/report.html",
        "runs/9/device/head/device/sign.png",
    }
    assert publish_run(tmp_path, remote, "10", max_runs=2)
    assert published_runs(remote) == {"9", "10"}
    assert publish_run(tmp_path, remote, "11", max_runs=2)
    assert publish_run(tmp_path, remote, "12", max_runs=2)
    assert published_runs(remote) == {"11", "12"}
    page = git("--git-dir", str(remote), "show", "gh-pages:runs/12/report.html")
    assert page == "run 12"
    log = git("--git-dir", str(remote), "log", "--format=%s %an", "gh-pages").splitlines()
    assert log[0] == "e2e report: run 12 bitbox-e2e[bot]"
    assert len(log) == 4


def test_push_retries_on_top_of_a_concurrent_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = bare_repo(tmp_path)
    assert publish_run(tmp_path, remote, "1")
    real_run = subprocess.run
    pushes: list[str] = []

    def racing_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if "push" in argv and not pushes:
            # Another workflow run publishes between our fetch and our push.
            clone = tmp_path / "other"
            real_run([*GIT, "clone", "-q", "-b", "gh-pages", str(remote), str(clone)], check=True)
            png(clone, "runs/2/report.png")
            real_run([*GIT, "add", "-A"], cwd=clone, check=True)
            real_run([*GIT, "commit", "-q", "-m", "run 2"], cwd=clone, check=True)
            real_run([*GIT, "push", "-q"], cwd=clone, check=True)
        if "push" in argv:
            pushes.append(argv[-1])
        return real_run(argv, **kw)

    monkeypatch.setattr(subprocess, "run", racing_run)
    assert publish_run(tmp_path, remote, "3")
    monkeypatch.setattr(subprocess, "run", real_run)
    assert len(pushes) == 2
    assert published_runs(remote) == {"1", "2", "3"}


def test_failed_push_returns_empty_url(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert publish_run(tmp_path, tmp_path / "missing.git", "5") == ""
    assert "warning" in capsys.readouterr().err


def test_publish_ci_end_to_end_to_bare_repo(tmp_path: Path) -> None:
    device_part(tmp_path / "parts")
    remote, output = bare_repo(tmp_path), tmp_path / "output"
    result = publish_ci(
        config(tmp_path, FlowId.DEVICE, run_id="77", github_output=output),
        remote_override=str(remote),
    )
    assert result.published
    assert result.report_url == "https://example.github.io/bitbox-e2e/runs/77/report.html"
    assert f"({result.report_url})" in result.summary or f"<{result.report_url}>" in result.summary
    assert f"report_url={result.report_url}\n" in output.read_text()
    assert pages_files(remote) == {
        ".nojekyll",
        "runs/77/diff-report.json",
        "runs/77/report.html",
        "runs/77/device/base/device/sign.png",
        "runs/77/device/head/device/sign.png",
        "runs/77/device/diffs/0123.png",
    }
