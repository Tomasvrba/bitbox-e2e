"""`e2e`: plan, build, run and compare flows, and render and publish their reports.

Exit codes: 0 nothing broke, 1 a regression (or a failed step), 2 the harness itself failed."""

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from bitbox_e2e import ci_publish as pub
from bitbox_e2e import diff as grade
from bitbox_e2e import workspace as ws
from bitbox_e2e.domain import diff_models as dm
from bitbox_e2e.domain import models as m
from bitbox_e2e.domain.settings import Settings
from bitbox_e2e.report import render_diff_html, render_matrix_html, render_pr_summary
from bitbox_e2e.runner import ContentCache, FlowRegistry, plan_flows, run_snapshot
from bitbox_e2e.twin import SimulatorKind, SimulatorProvider

__all__ = ["MatrixEntrySpec", "MatrixSpec", "build_parser", "main"]

_KINDS: TypeAdapter[tuple[SimulatorKind, ...]] = TypeAdapter(tuple[SimulatorKind, ...])
type _Refs = dict[m.RepoId, m.RefSpec]
type _Sides = tuple[dm.PrDiff, m.TwinConfig, m.TwinConfig]
type _Handler = Callable[[_Ctx, _Args], int]


class MatrixEntrySpec(m.StrictModel):
    release: str
    flow: m.FlowId
    twin: m.TwinConfig


class MatrixSpec(m.StrictModel):
    releases: tuple[str, ...]
    entries: tuple[MatrixEntrySpec, ...]


class _Args(argparse.Namespace):
    handler: "_Handler"
    repo: m.RepoId
    flows: str
    pr_body: Path | None
    base: str
    head: str
    head_repo: str
    pins: str
    product: m.Product
    edition: m.Edition
    kinds: str
    flow: m.FlowId
    out: Path
    network: m.NetworkMode
    bridge: m.BridgeMode
    no_cache: bool
    spec: Path
    root: Path
    report_url: str | None
    out_html: Path | None
    pr_number: int
    parts: Path
    e2e_repo: str
    caller_repo: str
    run_id: str
    github_output: Path | None
    step_summary: Path | None
    max_runs: int


@dataclass(frozen=True)
class _Ctx:
    registry: FlowRegistry
    settings: Settings
    provider: SimulatorProvider

    def cache(self, args: _Args) -> ContentCache | None:
        return None if args.no_cache else ContentCache.from_settings(self.settings)


def _git_out(path: Path, *args: str) -> str | None:
    argv = ["git", "-C", str(path), *args]
    res = subprocess.run(argv, capture_output=True, text=True, check=False)
    return None if res.returncode else res.stdout.strip()


def _fetch(path: Path, ref: str, remote: str) -> str:
    url = f"https://github.com/{remote}.git" if re.fullmatch(r"[\w.-]+/[\w.-]+", remote) else remote
    if _git_out(path, "fetch", "-q", url, ref) is None:
        raise ws.WorkspaceError(f"cannot fetch {ref} from {remote}")
    return ws.resolve_ref(path, "FETCH_HEAD")


def _local_sha(path: Path, repo: m.RepoId, ref: str) -> str | None:
    """ref as given, else as a branch of the upstream remote (all a CI checkout has)."""
    try:
        upstream = ws.upstream_remote(path, ws.REPOS[repo].slug)
    except ws.WorkspaceError:  # no clone here
        return None
    names = (ref, f"{upstream}/{ref}")
    shas = (_git_out(path, "rev-parse", "-q", "--verify", f"{n}^{{commit}}") for n in names)
    return next(filter(None, shas), None)


def _ref_spec(settings: Settings, repo: m.RepoId, text: str, remote: str | None) -> m.RefSpec:
    """WORKTREE, a commit SHA, or a branch or tag (a release when no local clone knows it)."""
    path = ws.repo_dir(settings, repo)
    if text == "WORKTREE":
        return m.WorktreeRef(path=path)
    if re.fullmatch(r"[0-9a-f]{40}", text):
        return m.CommitRef(sha=text, remote=remote)
    sha = _fetch(path, text, remote) if remote else _local_sha(path, repo, text)
    return m.ReleaseRef(version=text) if sha is None else m.CommitRef(sha=sha, remote=remote)


def _parse_pins(settings: Settings, text: str, under_test: m.RepoId | None) -> _Refs:
    pins: _Refs = {}
    for item in text.split():
        name, sep, ref = item.partition("=")
        if not sep or not ref:
            raise ValueError(f"--pins {item!r}: expected <repo>=<ref>")
        if (repo := m.RepoId(name)) is under_test:
            raise ValueError(f"--pins {item!r}: {name} is the repo under test; use --base/--head")
        pins[repo] = _ref_spec(settings, repo, ref, None)
    return pins


def _base_ref(settings: Settings, repo: m.RepoId, text: str, head: m.RefSpec) -> m.RefSpec:
    """The base the change branched from: the merge-base of base and head when both are local."""
    path, meta = ws.repo_dir(settings, repo), ws.REPOS[repo]
    if not text:
        text = f"{ws.upstream_remote(path, meta.slug)}/{meta.default_branch}"
        text = text if _local_sha(path, repo, text) else "HEAD"
    base = _ref_spec(settings, repo, text, None)
    head_sha = head.sha if isinstance(head, m.CommitRef) else None
    if isinstance(head, m.WorktreeRef):
        head_sha = _git_out(path, "rev-parse", "HEAD")
    if isinstance(base, m.CommitRef) and head_sha is not None:
        merge_base = _git_out(path, "merge-base", base.sha, head_sha)
        return base if merge_base is None else m.CommitRef(sha=merge_base)
    return base


def _twin(args: _Args, refs: _Refs) -> m.TwinConfig:
    return m.TwinConfig(product=args.product, edition=args.edition, refs=refs)


def _pr_sides(settings: Settings, args: _Args) -> _Sides:
    pins = _parse_pins(settings, args.pins, args.repo)
    head = _ref_spec(settings, args.repo, args.head, args.head_repo or None)
    base = _base_ref(settings, args.repo, args.base, head)
    base_twin, head_twin = (_twin(args, {**pins, args.repo: ref}) for ref in (base, head))
    return dm.PrDiff(repo=args.repo, base=base, head=head), base_twin, head_twin


def _explicit_flows(text: str) -> tuple[m.FlowId, ...] | None:
    return tuple(m.FlowId(name) for name in text.split()) or None


def _plan(ctx: _Ctx, args: _Args) -> int:
    body = args.pr_body.read_text(encoding="utf-8") if args.pr_body else ""
    explicit = _explicit_flows(args.flows)
    selected = plan_flows(ctx.registry, args.repo, pr_body=body or None, explicit_flows=explicit)
    print(json.dumps([f.value for f in selected]))
    return 0


def _build_sim(ctx: _Ctx, args: _Args) -> int:
    """Each distinct firmware the change's twins run, once: both sides only for a firmware PR."""
    if args.repo is m.RepoId.FIRMWARE:
        sides = _pr_sides(ctx.settings, args)[1:]
    else:
        sides = (m.TwinConfig(refs=_parse_pins(ctx.settings, args.pins, args.repo)),)
    twins: dict[str, m.TwinConfig] = {}
    for side in sides:
        fw = {k: v for k, v in side.refs.items() if k is m.RepoId.FIRMWARE}
        twins.setdefault((twin := _twin(args, fw)).model_dump_json(), twin)
    default = ("graphical",) if args.product == "bb03" else ("headless", "graphical")
    kinds = _KINDS.validate_python(tuple(args.kinds.split())) or default
    for twin in twins.values():
        for kind in kinds:
            print(ctx.provider.simulator(twin, kind))
    return 0


def _run(ctx: _Ctx, args: _Args) -> int:
    twin = _twin(args, _parse_pins(ctx.settings, args.pins, None))
    twin = twin.model_copy(update={"network": args.network, "bridge": args.bridge})
    record = run_snapshot(ctx.registry.get(args.flow), twin, args.out, cache=ctx.cache(args))
    return grade.exit_code_for(grade.evaluate_run(record, release="snapshot").verdict)


def _pr_flow(ctx: _Ctx, args: _Args, flow: m.FlowId, sides: _Sides) -> dm.FlowDiff:
    """Runs one flow on both sides into <out>/<flow>/ and nothing outside it."""
    flow_dir, plugin, cache = args.out / flow.value, ctx.registry.get(flow), ctx.cache(args)
    shutil.rmtree(flow_dir, ignore_errors=True)  # an earlier run's results must not show up

    def snapshot(side: str, twin: m.TwinConfig) -> m.RunRecord:
        record = run_snapshot(plugin, twin, flow_dir / side, cache=cache)
        return pub.prefix_evidence(record, f"{flow}/{side}/{flow}")  # relative to <out>

    base, head = snapshot("base", sides[1]), snapshot("head", sides[2])
    flow_diff = grade.diff_runs(base, head, asset_root=args.out, out_dir=flow_dir)
    pub.write_json_model(flow_dir / "flow-diff.json", flow_diff)
    pub.write_json_model(flow_dir / "mode.json", sides[0])
    return flow_diff


def _render_diff(report: dm.DiffReport, root: Path, out_html: Path, url: str | None) -> None:
    render_diff_html(report, asset_root=root, out_html=out_html)
    summary = render_pr_summary(report, report_url=url)
    (root / "summary.md").write_text(summary, encoding="utf-8")


def _pr(ctx: _Ctx, args: _Args) -> int:
    sides = _pr_sides(ctx.settings, args)
    flows = plan_flows(ctx.registry, args.repo, explicit_flows=_explicit_flows(args.flows))
    args.out.mkdir(parents=True, exist_ok=True)
    report = grade.build_diff_report(sides[0], [_pr_flow(ctx, args, f, sides) for f in flows])
    pub.write_json_model(args.out / "diff-report.json", report)
    _render_diff(report, args.out, args.out / "report.html", None)
    return grade.exit_code_for(report.verdict)


def _matrix_run(ctx: _Ctx, args: _Args, entry: MatrixEntrySpec) -> m.RunRecord:
    release_dir = re.sub(r"[^A-Za-z0-9._-]", "_", entry.release)
    plugin, out = ctx.registry.get(entry.flow), args.out / release_dir
    record = run_snapshot(plugin, entry.twin, out, cache=ctx.cache(args))
    return pub.prefix_evidence(record, f"{release_dir}/{entry.flow}")


def _matrix(ctx: _Ctx, args: _Args) -> int:
    spec = MatrixSpec.model_validate_json(args.spec.read_bytes())
    if unknown := sorted({e.release for e in spec.entries} - set(spec.releases)):
        raise ValueError(f"matrix entries name unlisted releases: {', '.join(unknown)}")
    runs = [(e.release, _matrix_run(ctx, args, e)) for e in spec.entries]
    report = grade.evaluate_matrix(runs, releases=spec.releases)
    pub.write_json_model(args.out / "matrix-report.json", report)
    render_matrix_html(report, asset_root=args.out, out_html=args.out / "report.html")
    return grade.exit_code_for(report.verdict)


def _report(_ctx: _Ctx, args: _Args) -> int:
    root = args.root
    out_html = args.out_html or root / "report.html"
    if (matrix := root / "matrix-report.json").is_file():
        report = dm.MatrixReport.model_validate_json(matrix.read_bytes())
        render_matrix_html(report, asset_root=root, out_html=out_html)
    else:
        _render_diff(pub.load_diff_report(root), root, out_html, args.report_url)
    return 0


def _ci_publish(_ctx: _Ctx, args: _Args) -> int:
    config = pub.PublishConfig(
        flows=TypeAdapter(tuple[m.FlowId, ...]).validate_json(args.flows or "[]"),
        repo=args.repo,
        pr_number=args.pr_number,
        parts_dir=args.parts,
        out_dir=args.out,
        e2e_repo=args.e2e_repo,
        caller_repo=args.caller_repo,
        run_id=args.run_id,
        github_output=args.github_output,
        step_summary=args.step_summary,
        max_runs=args.max_runs,
    )
    pub.publish_ci(config)
    return 0


def _change_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", type=m.RepoId, default=m.RepoId.FIRMWARE, help="repo of the change")
    p.add_argument("--base", default="", help="branch or commit; empty: upstream default branch")
    p.add_argument("--head", required=True, help="branch, commit, or WORKTREE")
    p.add_argument("--head-repo", default="", help="fork holding head (owner/repo)")


def _twin_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--pins", default="", help="other repos at a fixed ref: 'firmware=v9.24.0 ...'")
    p.add_argument("--product", choices=("bb02", "nova", "bb03"), default="nova")
    p.add_argument("--edition", choices=("multi", "btconly"), default="multi")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="e2e", description=__doc__)
    sub = parser.add_subparsers(required=True)

    def _command(name: str, handler: _Handler, about: str) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=about)
        command.set_defaults(handler=handler)
        return command

    p = _command("plan", _plan, "print the flows a change runs, as a JSON list")
    p.add_argument("--repo", type=m.RepoId, required=True)
    p.add_argument("--flows", default="", help="space-separated flows; empty: from --pr-body")
    p.add_argument("--pr-body", type=Path, default=None, help="PR description with checkboxes")
    p = _command("build-sim", _build_sim, "build the simulators a change needs")
    _change_options(p)
    p.add_argument("--kinds", default="", help="'headless graphical'; empty: all the product has")
    p = _command("run", _run, "run one flow once")
    p.add_argument("--flow", type=m.FlowId, required=True)
    p.add_argument("--network", choices=("offline", "clearnet", "tor"), default="offline")
    p.add_argument("--bridge", choices=("fake", "real"), default="fake")
    p = _command("pr", _pr, "compare a change against its base")
    _change_options(p)
    p.add_argument("--flows", default="", help="space-separated flows; empty: all of the repo's")
    p = _command("matrix", _matrix, "run released versions side by side")
    p.add_argument("--spec", type=Path, required=True, help="JSON MatrixSpec")
    for name in ("build-sim", "run", "pr"):
        _twin_options(sub.choices[name])
    for name in ("run", "pr", "matrix"):
        sub.choices[name].add_argument("--out", type=Path, required=True)
        sub.choices[name].add_argument("--no-cache", action="store_true")
    p = _command("report", _report, "render report.html (and summary.md) again")
    p.add_argument("root", type=Path, metavar="dir")
    p.add_argument("--report-url", default=None)
    p.add_argument("--out-html", type=Path, default=None)
    p = _command("ci-publish", _ci_publish, "merge CI flow artifacts, render, publish")
    p.add_argument("--repo", type=m.RepoId, required=True)
    p.add_argument("--pr-number", type=int, default=0)
    p.add_argument("--parts", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    for flag in ("--flows", "--e2e-repo", "--caller-repo", "--run-id"):
        p.add_argument(flag, required=True)
    p.add_argument("--github-output", type=Path, default=None)
    p.add_argument("--step-summary", type=Path, default=None)
    p.add_argument("--max-runs", type=int, default=pub.MAX_PUBLISHED_RUNS)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    registry: FlowRegistry | None = None,
    settings: Settings | None = None,
    simulator_provider: SimulatorProvider | None = None,
) -> int:
    args = build_parser().parse_args(argv, namespace=_Args())
    settings = settings or Settings.from_env()
    ctx = _Ctx(
        registry=registry if registry is not None else FlowRegistry(),
        settings=settings,
        provider=simulator_provider or ws.WorkspaceSimulatorProvider(settings),
    )
    try:
        return args.handler(ctx, args)
    except (ws.WorkspaceError, ValueError, KeyError, OSError) as exc:
        print(f"e2e: {exc}", file=sys.stderr)
        return 2
