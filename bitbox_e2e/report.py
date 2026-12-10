"""Renders diff and matrix reports as a self-contained HTML page, and a diff as a PR comment.

Every string in a report is untrusted (it comes from device screens, errors and logs): HTML is
autoescaped by Jinja, Markdown goes through `_md`, and image paths through `resolve_png`.
"""

from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import assert_never
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from bitbox_e2e.domain.chains import SETUP_STEPS
from bitbox_e2e.domain.diff_models import (
    CaseKnownFailure,
    CaseOutcome,
    CaseRegressed,
    DiffReport,
    FlowDiff,
    MatrixReport,
    Verdict,
)
from bitbox_e2e.domain.models import (
    CommitRef,
    RefSpec,
    ReleaseRef,
    StepObservation,
    StepPassed,
    StepRejected,
    WorktreeRef,
)

__all__ = ["render_diff_html", "render_matrix_html", "render_pr_summary", "resolve_png"]

TEMPLATES_DIR = Path(__file__).parent / "templates"
_ICONS = {Verdict.FAIL: "❌", Verdict.ERROR: "⚠️", Verdict.WARN: "⚠️", Verdict.PASS: "✅"}
_KINDS = {
    "regressed": "regressed",
    "changed": "changed",
    "frame-only": "pixels only",
    "fixed": "fixed",
    "new": "new",
    "known-failure": "known failure",
    "unchanged": "unchanged",
}
_BULLETS = {
    "regressed": "Regressions",
    "changed": "Screen changes",
    "frame-only": "Pixel-only changes",
    "fixed": "Fixed",
    "known-failure": "Known failures",
}
# Backslash-escape everything that can start Markdown links, images, HTML, emphasis or tables.
_MD_ESCAPES = str.maketrans({c: "\\" + c for c in "\\`*_[]<>!|#"} | {"\n": " ", "\r": " "})

type _Linker = Callable[[str | None], str | None]


def resolve_png(root: Path, rel: str) -> Path:
    """The PNG file `rel` names inside `root`; ValueError for anything else."""
    if not rel or "\0" in rel:
        raise ValueError("image path is empty or contains NUL")
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("image path must be relative and stay inside the asset root")
    base = root.resolve()
    candidate = (base / path).resolve()
    if not candidate.is_relative_to(base):
        raise ValueError("image path escapes the asset root")
    if candidate.suffix.lower() != ".png" or not candidate.is_file():
        raise ValueError("image path is not a PNG file")
    return candidate


def _linker(asset_root: Path, page_dir: Path) -> _Linker:
    def src(rel: str | None) -> str | None:
        if rel is None:
            return None
        try:
            path = resolve_png(asset_root, rel)
        except ValueError:
            return None
        # Quoting also turns a ':' into %3A, so a file name can never read as a URL scheme.
        return quote(path.relative_to(page_dir, walk_up=True).as_posix())

    return src


def _ref_label(ref: RefSpec) -> str:
    match ref:
        case CommitRef():
            return ref.sha[:12]
        case WorktreeRef():
            return f"worktree {ref.path.name}"
        case ReleaseRef():
            return ref.version
        case _:
            assert_never(ref)


def _step_ok(step: StepObservation) -> bool:
    wanted = StepPassed if step.expect == "pass" else StepRejected
    return isinstance(step.outcome, wanted)


def _scenario(steps: tuple[StepObservation, ...]) -> list[StepObservation]:
    return [s for s in steps if s.id not in SETUP_STEPS]


def _tally(steps: list[StepObservation]) -> str:
    return f"{sum(map(_step_ok, steps))}/{len(steps)}"


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _flow_summary(flow: FlowDiff) -> str:
    if flow.error is not None:
        return flow.error
    counts = Counter(c.kind for c in flow.cases)
    parts = [f"{counts[k]} {label}" for k, label in _KINDS.items() if counts[k]]
    return ", ".join(parts) or "no scenario steps"


def _headline(report: DiffReport) -> str:
    kinds = Counter(c.kind for f in report.flows for c in f.cases)
    match report.verdict:
        case Verdict.FAIL:
            return f"{_plural(kinds['regressed'], 'regression')} against base"
        case Verdict.ERROR:
            errored = sum(f.verdict is Verdict.ERROR for f in report.flows)
            return f"the harness failed in {_plural(errored, 'flow')}; no regressions found"
        case Verdict.WARN:
            n = kinds["changed"] + kinds["frame-only"]
            return f"no regressions; {_plural(n, 'screen change')} to review"
        case Verdict.PASS:
            return "no regressions and no screen changes"
        case _:
            assert_never(report.verdict)


def _render(view: str, page: dict[str, object], out_html: Path) -> Path:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=StrictUndefined,
    )
    css = (TEMPLATES_DIR / "report.css").read_text(encoding="utf-8")
    html = env.get_template("report.html.j2").render(view=view, css=css, **page)
    out_html.write_text(html, encoding="utf-8")
    return out_html


def render_diff_html(report: DiffReport, *, asset_root: Path, out_html: Path) -> Path:
    out_html.parent.mkdir(parents=True, exist_ok=True)
    page: dict[str, object] = {
        "report": report,
        "headline": _headline(report),
        "src": _linker(asset_root, out_html.parent.resolve()),
        "ref_label": _ref_label,
        "flow_summary": _flow_summary,
        "kinds": _KINDS,
    }
    return _render("diff", page, out_html)


def render_matrix_html(report: MatrixReport, *, asset_root: Path, out_html: Path) -> Path:
    out_html.parent.mkdir(parents=True, exist_ok=True)
    passed = sum(e.verdict is Verdict.PASS for e in report.entries)
    page: dict[str, object] = {
        "report": report,
        "headline": f"{passed} of {_plural(len(report.entries), 'run')} pass",
        "src": _linker(asset_root, out_html.parent.resolve()),
        "scenario": _scenario,
        "step_ok": _step_ok,
        "tally": _tally,
    }
    return _render("matrix", page, out_html)


def _md(text: str) -> str:
    return text.translate(_MD_ESCAPES)


def _case_name(flow: FlowDiff, case: CaseOutcome) -> str:
    name = f"{flow.flow.value}/{case.case_id}"
    return f"{name} ({case.error})" if isinstance(case, CaseRegressed | CaseKnownFailure) else name


def _bullets(report: DiffReport) -> list[str]:
    lines = [f"- **Error in {f.flow.value}:** {_md(f.error)}" for f in report.flows if f.error]
    for kind, label in _BULLETS.items():
        cases = [_case_name(f, c) for f in report.flows for c in f.cases if c.kind == kind]
        if cases:
            more = f" and {len(cases) - 10} more" if len(cases) > 10 else ""
            lines.append(f"- **{label} ({len(cases)}):** {_md('; '.join(cases[:10]))}{more}")
    return lines


def render_pr_summary(report: DiffReport, *, report_url: str | None = None) -> str:
    """A short PR comment; the HTML report carries the screens and pixels."""
    verdict = report.verdict
    lines = [f"### {_ICONS[verdict]} BitBox E2E {verdict.value.upper()}: {_md(_headline(report))}"]
    if report_url:
        url = "".join(report_url.split()).replace("<", "%3C").replace(">", "%3E")
        lines += ["", f"**[Open full HTML report](<{url}>)**"]
    lines += ["", "| Flow | Verdict | Summary |", "| --- | --- | --- |"]
    lines += [
        f"| {f.flow.value} | {_ICONS[f.verdict]} {f.verdict.value} | {_md(_flow_summary(f))} |"
        for f in report.flows
    ]
    bullets = _bullets(report)
    return "\n".join([*lines, *([""] if bullets else []), *bullets]) + "\n"
