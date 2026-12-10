"""Merges the per-flow CI artifacts into one diff report and publishes it to gh-pages.

The publish job runs no code from the change under test: it reads the JSON and PNGs the flow
jobs uploaded, renders them, and pushes only the files the report links to.
"""

import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from bitbox_e2e.diff import build_diff_report
from bitbox_e2e.domain import FlowId, ReleaseRef, RepoId, RunRecord, StrictModel
from bitbox_e2e.domain.diff_models import (
    CaseChanged,
    CaseFrameOnly,
    CaseRegressed,
    DiffReport,
    FlowDiff,
    FrameAdded,
    FrameRemoved,
    FrameReplaced,
    PrDiff,
    Verdict,
    VisualRow,
)
from bitbox_e2e.report import render_diff_html, render_pr_summary, resolve_png

__all__ = [
    "MAX_PUBLISHED_RUNS",
    "PublishConfig",
    "PublishResult",
    "assemble_diff_report",
    "collect_report_files",
    "load_diff_report",
    "prefix_evidence",
    "prune_published_runs",
    "publish_ci",
    "publish_to_gh_pages",
    "write_github_outputs",
    "write_json_model",
]

MAX_PUBLISHED_RUNS = 50
_NO_RESULTS = "CI job produced no results; see the workflow log"
_NOTHING_RAN = "### BitBox E2E: No e2e flows selected, so nothing ran\n"
_BOT_NAME = "bitbox-e2e[bot]"
_BOT_EMAIL = "bitbox-e2e[bot]@users.noreply.github.com"
_PUSH_ATTEMPTS = 3
_REPO_SLUG = r"^[\w.-]+/[\w.-]+$"


class PublishConfig(StrictModel):
    flows: tuple[FlowId, ...]
    repo: RepoId
    pr_number: int = 0
    parts_dir: Path
    out_dir: Path
    e2e_repo: str = Field(pattern=_REPO_SLUG)
    caller_repo: str = Field(pattern=_REPO_SLUG)
    # A directory name on gh-pages, so no separators and no leading dot.
    run_id: str = Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")
    github_output: Path | None = None
    step_summary: Path | None = None
    max_runs: int = MAX_PUBLISHED_RUNS


class PublishResult(StrictModel):
    report: DiffReport | None
    summary: str
    report_url: str
    published: bool


def write_json_model(path: Path, model: BaseModel) -> Path:
    """Writes model to path atomically: readers see the old file or the whole new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        tmp.write_text(model.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def prefix_evidence(record: RunRecord, prefix: str) -> RunRecord:
    """record with its evidence paths made relative to `prefix`'s parent instead of the flow dir."""
    steps = tuple(
        step.model_copy(
            update={
                "device_frames": tuple(f"{prefix}/{rel}" for rel in step.device_frames),
                "app_shots": tuple(f"{prefix}/{rel}" for rel in step.app_shots),
            }
        )
        for step in record.steps
    )
    return record.model_copy(update={"steps": steps})


def _load[M: BaseModel](model: type[M], path: Path) -> M | None:
    try:
        return model.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None


def _copy_part(parts_dir: Path, out_dir: Path, flow: FlowId) -> None:
    dest = out_dir / flow.value
    for src in (parts_dir / flow.value, parts_dir / f"e2e-flow-{flow.value}" / flow.value):
        if src.is_dir() and src.resolve() != dest.resolve():
            # Symlinks stay links, so resolve_png refuses any that point outside the report.
            shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True)


def assemble_diff_report(
    parts_dir: Path, out_dir: Path, flows: Sequence[FlowId], repo: RepoId
) -> DiffReport:
    """One report from the <flow>/ directories the flow jobs uploaded; ERROR for a missing one."""
    diffs: list[FlowDiff] = []
    for flow in flows:
        _copy_part(parts_dir, out_dir, flow)
        diff = _load(FlowDiff, out_dir / flow.value / "flow-diff.json")
        if diff is None or diff.flow is not flow:
            diff = FlowDiff(flow=flow, verdict=Verdict.ERROR, error=_NO_RESULTS)
        diffs.append(diff)
    modes = (_load(PrDiff, out_dir / flow.value / "mode.json") for flow in flows)
    mode = next((m for m in modes if m is not None), None) or PrDiff(
        repo=repo, base=ReleaseRef(version="base"), head=ReleaseRef(version="head")
    )
    report = build_diff_report(mode, diffs)
    write_json_model(out_dir / "diff-report.json", report)
    return report


def load_diff_report(root: Path) -> DiffReport:
    """What `e2e pr` wrote: the flows' own flow-diff.json files, else diff-report.json."""
    whole = root / "diff-report.json"
    files = [(root / f / "flow-diff.json", root / f / "mode.json") for f in FlowId]
    diffs = [FlowDiff.model_validate_json(d.read_bytes()) for d, _ in files if d.is_file()]
    if not diffs:  # FileNotFoundError when root holds no report at all
        return DiffReport.model_validate_json(whole.read_bytes())
    modes = (PrDiff.model_validate_json(p.read_bytes()) for _, p in files if p.is_file())
    mode = next(modes, None) or DiffReport.model_validate_json(whole.read_bytes()).mode
    return build_diff_report(mode, diffs)


def _row_paths(row: VisualRow) -> tuple[str | None, ...]:
    match row:
        case FrameReplaced():
            return (row.before, row.after, row.marked)
        case FrameAdded():
            return (row.after,)
        case FrameRemoved():
            return (row.before,)


def _report_images(report: DiffReport) -> Iterator[str]:
    for flow in report.flows:
        rows = [*flow.proof_rows]
        for case in flow.cases:
            if isinstance(case, CaseRegressed | CaseChanged | CaseFrameOnly):
                rows += case.rows
        yield from (rel for row in rows for rel in _row_paths(row) if rel is not None)


def collect_report_files(report: DiffReport, asset_root: Path) -> tuple[Path, ...]:
    """report.html, diff-report.json and every PNG the report shows, relative to asset_root."""
    root = asset_root.resolve()
    found = {Path(n) for n in ("report.html", "diff-report.json") if (asset_root / n).is_file()}
    for rel in _report_images(report):
        try:
            found.add(resolve_png(asset_root, rel).relative_to(root))
        except ValueError:
            continue
    return tuple(sorted(found))


def _run_age(path: Path) -> tuple[bool, int, str]:
    # GitHub run ids grow, so numeric order is age order whatever the file times say.
    numeric = path.name.isdigit()
    return (numeric, int(path.name) if numeric else 0, path.name)


def prune_published_runs(runs_dir: Path, *, keep: int, current: str) -> tuple[str, ...]:
    """Removes the oldest run directories (never `current`) so at most max(1, keep) remain."""
    if not runs_dir.is_dir():
        return ()
    runs = sorted((p for p in runs_dir.iterdir() if p.is_dir()), key=_run_age)
    excess = max(0, len(runs) - max(1, keep))
    victims = [p for p in runs if p.name != current][:excess]
    for path in victims:
        shutil.rmtree(path)
    return tuple(p.name for p in victims)


class _GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class _Remote:
    url: str
    repo: str  # owner/name of the repository whose Pages site serves the report
    git_options: tuple[str, ...] = ()


def _env_set(name: str) -> bool:
    # Asks a shell, so the token never passes through this process.
    probe = 'test -n "${' + name + ':-}"'
    return subprocess.run(["sh", "-c", probe], check=False).returncode == 0


def _credential_options(var: str) -> tuple[str, ...]:
    # git asks this helper for the token, so it never lands in a URL, .git/config or an error.
    credentials = 'printf "username=x-access-token\\npassword=%s\\n"'
    helper = f'!f() {{ [ "$1" = get ] && {credentials} "${var}"; }}; f'
    return ("-c", "credential.helper=", "-c", f"credential.helper={helper}")


def _remote(config: PublishConfig, override: str | None) -> _Remote | None:
    if override is not None:
        return _Remote(url=override, repo=config.e2e_repo)
    pages_token = _env_set("PAGES_TOKEN")
    if not pages_token and not _env_set("GH_TOKEN"):
        return None
    # Without PAGES_TOKEN the workflow token can only write to the repository running it.
    own = pages_token or config.caller_repo == config.e2e_repo
    repo = config.e2e_repo if own else config.caller_repo
    options = _credential_options("PAGES_TOKEN" if pages_token else "GH_TOKEN")
    return _Remote(url=f"https://github.com/{repo}.git", repo=repo, git_options=options)


def _git(cwd: Path, remote: _Remote, *args: str) -> subprocess.CompletedProcess[str]:
    argv = ["git", *remote.git_options, *args]
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)


def _must(cwd: Path, remote: _Remote, *args: str) -> None:
    res = _git(cwd, remote, *args)
    if res.returncode:
        raise _GitError(f"git {args[0]}: {res.stderr.strip()}")


def _stage_run(
    pages: Path, remote: _Remote, out_dir: Path, files: Sequence[Path], config: PublishConfig
) -> bool:
    """Puts this run on top of the remote's current gh-pages; whether there is a commit to push."""
    if _git(pages, remote, "fetch", "-q", "--depth=1", remote.url, "gh-pages").returncode == 0:
        _must(pages, remote, "checkout", "-q", "-f", "-B", "gh-pages", "FETCH_HEAD")
        _must(pages, remote, "clean", "-q", "-fdx")
    else:
        _must(pages, remote, "checkout", "-q", "--orphan", "gh-pages")
    (pages / ".nojekyll").touch()
    dest = pages / "runs" / config.run_id
    shutil.rmtree(dest, ignore_errors=True)
    for rel in files:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_dir / rel, dest / rel)
    prune_published_runs(pages / "runs", keep=config.max_runs, current=config.run_id)
    _must(pages, remote, "add", "-A")
    if _git(pages, remote, "diff", "--cached", "--quiet").returncode == 0:
        return False
    _must(pages, remote, "commit", "-q", "-m", f"e2e report: run {config.run_id}")
    return True


def _push_run(
    pages: Path, remote: _Remote, out_dir: Path, files: Sequence[Path], config: PublishConfig
) -> bool:
    _must(pages, remote, "init", "-q")
    for key, value in (("user.name", _BOT_NAME), ("user.email", _BOT_EMAIL)):
        _must(pages, remote, "config", key, value)
    _must(pages, remote, "config", "commit.gpgsign", "false")
    for _ in range(_PUSH_ATTEMPTS):
        # A rejected push means another run published first: rebuild on top of its commit.
        if not _stage_run(pages, remote, out_dir, files, config):
            return True
        if (
            _git(pages, remote, "push", "-q", remote.url, "HEAD:refs/heads/gh-pages").returncode
            == 0
        ):
            return True
    return False


def publish_to_gh_pages(
    out_dir: Path,
    files: Sequence[Path],
    config: PublishConfig,
    *,
    remote_override: str | None = None,
) -> str:
    """Pushes files to gh-pages under runs/<run_id>/; the report URL, or "" if not published."""
    remote = _remote(config, remote_override)
    if remote is None:
        return ""
    owner, _, name = remote.repo.partition("/")
    url = f"https://{owner.lower()}.github.io/{name}/runs/{config.run_id}/report.html"
    with tempfile.TemporaryDirectory(prefix="e2e-pages-") as tmp:
        try:
            pushed = _push_run(Path(tmp), remote, out_dir, files, config)
        except (_GitError, OSError) as exc:
            print(f"warning: not publishing to gh-pages: {exc}", file=sys.stderr)
            return ""
    if not pushed:
        print(f"warning: gh-pages push rejected {_PUSH_ATTEMPTS} times", file=sys.stderr)
        return ""
    return url


def write_github_outputs(path: Path, *, summary: str, report_url: str) -> None:
    """Appends report_url and summary to a $GITHUB_OUTPUT file."""
    # A random delimiter, so no line of the summary can end the value early.
    delimiter = f"EOF_{secrets.token_hex(16)}"
    with path.open("a", encoding="utf-8") as out:
        out.write(f"report_url={report_url}\n")
        out.write(f"summary<<{delimiter}\n{summary.rstrip(chr(10))}\n{delimiter}\n")


def publish_ci(config: PublishConfig, *, remote_override: str | None = None) -> PublishResult:
    """The CI publish job: merge, render, publish, and hand the summary to the workflow."""
    out = config.out_dir
    out.mkdir(parents=True, exist_ok=True)
    report: DiffReport | None = None
    report_url = ""
    if config.flows:
        report = assemble_diff_report(config.parts_dir, out, config.flows, config.repo)
        render_diff_html(report, asset_root=out, out_html=out / "report.html")
        files = collect_report_files(report, out)
        report_url = publish_to_gh_pages(out, files, config, remote_override=remote_override)
        summary = render_pr_summary(report, report_url=report_url or None)
    else:
        summary = _NOTHING_RAN
    (out / "summary.md").write_text(summary, encoding="utf-8")
    if config.step_summary is not None:
        with config.step_summary.open("a", encoding="utf-8") as step_summary:
            step_summary.write(summary)
    if config.github_output is not None:
        write_github_outputs(config.github_output, summary=summary, report_url=report_url)
    return PublishResult(
        report=report, summary=summary, report_url=report_url, published=bool(report_url)
    )
