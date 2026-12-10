"""Compares two runs of a flow case by case, and grades single runs for the release matrix.

Pure apart from reading PNGs under `asset_root` and writing marked diffs under `out_dir`.
"""

import difflib
import hashlib
from collections.abc import Callable, Hashable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import zip_longest
from pathlib import Path
from typing import Literal, assert_never

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter

from bitbox_e2e.domain import diff_models as dm
from bitbox_e2e.domain.chains import SETUP_STEPS
from bitbox_e2e.domain.models import (
    FlowCompleted,
    FlowErrored,
    RunRecord,
    Screen,
    StepFailed,
    StepObservation,
    StepOutcome,
    StepPassed,
    StepRejected,
)

__all__ = [
    "aggregate_verdict",
    "build_diff_report",
    "compute_verdict",
    "diff_runs",
    "evaluate_matrix",
    "evaluate_run",
    "exit_code_for",
    "merge_similar",
    "pixel_diff",
]

type _Expect = Literal["pass", "reject"]
type _ScreenSig = tuple[str, tuple[tuple[str, str], ...]] | None

# Per-channel deltas up to this are noise under shot_policy="fuzzy" (antialiasing, scaling).
_FUZZY_TOLERANCE = 8
_RANK = (dm.Verdict.PASS, dm.Verdict.WARN, dm.Verdict.ERROR, dm.Verdict.FAIL)


def _load_rgb(path: Path) -> Image.Image:
    with Image.open(path) as img:
        return img.convert("RGB")


def _nonzero(v: int) -> int:
    return 255 if v else 0


def _write_marked(after: Image.Image, diff: Image.Image, out: Path) -> None:
    # Overlaying both sides makes changed text unreadable, so draw head dimmed, with the changed
    # area re-drawn in red (with a floor, so it shows on black too) and boxed.
    red_band, green_band, blue_band = diff.split()
    changed = ImageChops.lighter(ImageChops.lighter(red_band, green_band), blue_band)
    region = Image.eval(changed, _nonzero).filter(ImageFilter.MaxFilter(9))
    lum = after.convert("L")
    tint = ImageEnhance.Brightness(lum).enhance(0.2)
    red = Image.merge("RGB", (ImageChops.lighter(lum, Image.new("L", lum.size, 96)), tint, tint))
    marked = Image.composite(red, ImageEnhance.Brightness(after).enhance(1 / 3), region)
    if (box := region.getbbox()) is not None:
        x0, y0, x1, y1 = box
        ImageDraw.Draw(marked).rectangle((x0, y0, x1 - 1, y1 - 1), outline=(255, 60, 60), width=2)
    out.parent.mkdir(parents=True, exist_ok=True)
    marked.save(out, format="PNG")


def pixel_diff(before: Path, after: Path, marked_out: Path | None = None) -> bool:
    """Whether any pixel differs. Writes a marked copy of `after` when asked and sizes match."""
    img_a, img_b = _load_rgb(before), _load_rgb(after)
    if img_a.size != img_b.size:
        return True
    diff = ImageChops.difference(img_a, img_b)
    if diff.getbbox() is None:
        return False
    if marked_out is not None:
        _write_marked(img_b, diff, marked_out)
    return True


def _within_tolerance(before: Path, after: Path) -> bool:
    img_a, img_b = _load_rgb(before), _load_rgb(after)
    if img_a.size != img_b.size:
        return False
    noise = Image.new("RGB", img_a.size, (_FUZZY_TOLERANCE,) * 3)
    return ImageChops.subtract(ImageChops.difference(img_a, img_b), noise).getbbox() is None


def compute_verdict(cases: Sequence[dm.CaseOutcome], *, errored: bool = False) -> dm.Verdict:
    if any(isinstance(c, dm.CaseRegressed) for c in cases):
        return dm.Verdict.FAIL
    if errored:
        return dm.Verdict.ERROR
    if any(isinstance(c, dm.CaseChanged | dm.CaseFrameOnly) for c in cases):
        return dm.Verdict.WARN
    return dm.Verdict.PASS


def aggregate_verdict(verdicts: Sequence[dm.Verdict]) -> dm.Verdict:
    return max(verdicts, key=_RANK.index, default=dm.Verdict.PASS)


def exit_code_for(verdict: dm.Verdict) -> int:
    match verdict:
        case dm.Verdict.PASS | dm.Verdict.WARN:
            return 0
        case dm.Verdict.FAIL:
            return 1
        case dm.Verdict.ERROR:
            return 2
        case _:
            assert_never(verdict)


def _sig(screen: Screen | None) -> _ScreenSig:
    return None if screen is None else (screen.kind, tuple(sorted(screen.fields.items())))


def _transition(case: dm.CaseChanged) -> tuple[tuple[_ScreenSig, _ScreenSig], ...]:
    return tuple((_sig(p.before), _sig(p.after)) for p in case.screens)


def merge_similar(cases: Sequence[dm.CaseOutcome]) -> tuple[dm.CaseOutcome, ...]:
    """Keeps one dm.CaseChanged per screen transition, wherever (in which step) it happened."""
    kept: dict[tuple[tuple[_ScreenSig, _ScreenSig], ...], dm.CaseChanged] = {}
    for case in cases:
        if isinstance(case, dm.CaseChanged):
            first = kept.setdefault(_transition(case), case)
            if not first.rows and case.rows:
                kept[_transition(case)] = first.model_copy(update={"rows": case.rows})
    merged: list[dm.CaseOutcome] = []
    for case in cases:
        if not isinstance(case, dm.CaseChanged):
            merged.append(case)
        elif (keep := kept.pop(_transition(case), None)) is not None:
            merged.append(keep)
    return tuple(merged)


def _unequal_pairs[T](
    a: Sequence[T], b: Sequence[T], key: Callable[[T], Hashable]
) -> Iterator[tuple[T | None, T | None]]:
    """Items that have no equal counterpart, aligned; None where one side has nothing."""
    matcher = difflib.SequenceMatcher(a=[key(x) for x in a], b=[key(x) for x in b], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            yield from zip_longest(a[i1:i2], b[j1:j2], fillvalue=None)


def _screen_pairs(before: Sequence[Screen], after: Sequence[Screen]) -> tuple[dm.ScreenPair, ...]:
    a, b = ([s for s in side if s.step not in SETUP_STEPS] for side in (before, after))
    pairs = _unequal_pairs(a, b, lambda s: (s.step, _sig(s)))
    return tuple(dm.ScreenPair(before=x, after=y) for x, y in pairs)


@dataclass(frozen=True)
class _Visual:
    root: Path | None
    out_dir: Path | None
    fuzzy: bool = False

    def find(self, rel: str) -> Path | None:
        if self.root is None:
            return None
        root = self.root.resolve()
        path = (root / rel).resolve()
        return path if path.is_relative_to(root) and path.is_file() else None

    def key(self, rel: str) -> Hashable:
        path = self.find(rel)
        return ("path", rel) if path is None else hashlib.sha256(path.read_bytes()).hexdigest()

    def _marked_target(self, before: str, after: str) -> tuple[Path, str] | None:
        if self.out_dir is None:
            return None
        name = hashlib.sha256(f"{before}\0{after}".encode()).hexdigest()[:16]
        out = (self.out_dir / "diffs" / f"{name}.png").resolve()
        root = self.root.resolve() if self.root else None
        base = root if root and self.out_dir.resolve().is_relative_to(root) else out.parent.parent
        return out, out.relative_to(base).as_posix()

    def _replaced(self, row: dm.FrameReplaced) -> dm.FrameReplaced | None:
        a, b = self.find(row.before), self.find(row.after)
        if a is None or b is None:
            return row
        if self.fuzzy and _within_tolerance(a, b):
            return None
        target = self._marked_target(row.before, row.after)
        if target is not None:
            target[0].unlink(missing_ok=True)
        if not pixel_diff(a, b, target[0] if target else None):
            return None
        marked = target[1] if target and target[0].is_file() else None
        return row.model_copy(update={"marked": marked})

    def lane(
        self, step: str, style: dm.ImageStyle, before: Sequence[str], after: Sequence[str]
    ) -> Iterator[dm.VisualRow]:
        for a, b in _unequal_pairs(before, after, self.key):
            if a is not None and b is not None:
                replaced = dm.FrameReplaced(step=step, before=a, after=b, style=style)
                if (row := self._replaced(replaced)) is not None:
                    yield row
            elif a is not None:
                yield dm.FrameRemoved(step=step, before=a, style=style)
            elif b is not None:
                yield dm.FrameAdded(step=step, after=b, style=style)

    def rows(self, base: StepObservation, head: StepObservation) -> tuple[dm.VisualRow, ...]:
        if head.shot_policy == "ignore":
            return ()
        visual = replace(self, fuzzy=head.shot_policy == "fuzzy")
        return (
            *visual.lane(head.id, "lcd", base.device_frames, head.device_frames),
            *visual.lane(head.id, "photo", base.app_shots, head.app_shots),
        )


def _shortfall(outcome: StepOutcome, expect: _Expect) -> str | None:
    """None when the outcome is what the step expects, else why it is not."""
    match outcome:
        case StepPassed():
            return None if expect == "pass" else "expected rejection, but step passed"
        case StepRejected(reason=reason):
            return None if expect == "reject" else f"rejected: {reason}"
        case StepFailed(error=error):
            return error
        case _:
            assert_never(outcome)


def _settle(
    case_id: str, screens: tuple[dm.ScreenPair, ...], rows: tuple[dm.VisualRow, ...]
) -> dm.CaseOutcome:
    if screens:
        return dm.CaseChanged(case_id=case_id, screens=screens, rows=rows)
    if rows:
        return dm.CaseFrameOnly(case_id=case_id, rows=rows)
    return dm.CaseUnchanged(case_id=case_id)


def _compare(base: StepObservation, head: StepObservation, visual: _Visual) -> dm.CaseOutcome:
    # Both sides are judged by head's expectation: head is the side the change under test made.
    base_short = _shortfall(base.outcome, head.expect)
    head_short = _shortfall(head.outcome, head.expect)
    if base_short is not None:
        if head_short is None:
            return dm.CaseFixed(case_id=head.id)
        return dm.CaseKnownFailure(case_id=head.id, error=head_short)
    screens = _screen_pairs(base.screens, head.screens)
    rows = visual.rows(base, head)
    if head_short is not None:
        return dm.CaseRegressed(case_id=head.id, error=head_short, screens=screens, rows=rows)
    return _settle(head.id, screens, rows)


def _scenario(steps: Sequence[StepObservation]) -> list[StepObservation]:
    return [s for s in steps if s.id not in SETUP_STEPS]


def _proof_rows(head: FlowCompleted) -> tuple[dm.VisualRow, ...]:
    rows: list[dm.VisualRow] = []
    for s in _scenario(head.steps):
        if _shortfall(s.outcome, s.expect) is not None:
            continue
        rows += [dm.FrameAdded(step=s.id, after=f, style="lcd") for f in s.device_frames]
        rows += [dm.FrameAdded(step=s.id, after=f, style="photo") for f in s.app_shots]
    return tuple(rows)


def _diff_completed(base: FlowCompleted, head: FlowCompleted, visual: _Visual) -> dm.FlowDiff:
    before = {s.id: s for s in base.steps}
    raw = [
        _compare(before[s.id], s, visual) if s.id in before else dm.CaseNew(case_id=s.id)
        for s in _scenario(head.steps)
    ]
    cases = merge_similar(raw)
    verdict = compute_verdict(cases)
    proof = _proof_rows(head) if verdict is dm.Verdict.PASS else ()
    return dm.FlowDiff(flow=head.flow, verdict=verdict, cases=cases, proof_rows=proof)


def diff_runs(
    base: RunRecord,
    head: RunRecord,
    *,
    asset_root: Path | None = None,
    out_dir: Path | None = None,
) -> dm.FlowDiff:
    """Frame paths are relative to `asset_root`; marked diffs go to `out_dir`/diffs."""
    if base.flow != head.flow:
        raise ValueError(f"cannot diff flow {base.flow} against flow {head.flow}")
    match (base, head):
        case (FlowCompleted() as b, FlowCompleted() as h):
            return _diff_completed(b, h, _Visual(asset_root, out_dir))
        case (FlowErrored() as b, FlowErrored() as h):
            error = f"base errored: {b.error}; head errored: {h.error}"
        case (FlowErrored() as b, FlowCompleted()):
            error = f"base errored: {b.error}"
        case (FlowCompleted(), FlowErrored() as h):
            error = f"head errored: {h.error}"
    return dm.FlowDiff(flow=head.flow, verdict=dm.Verdict.ERROR, error=error)


def build_diff_report(mode: dm.ReportMode, flows: Sequence[dm.FlowDiff]) -> dm.DiffReport:
    verdict = aggregate_verdict([f.verdict for f in flows])
    return dm.DiffReport(mode=mode, verdict=verdict, flows=tuple(flows))


def evaluate_run(record: RunRecord, *, release: str) -> dm.MatrixEntry:
    """PASS when every non-setup step did what it expects; no base to compare against."""
    match record:
        case FlowErrored():
            verdict, error = dm.Verdict.ERROR, record.error
        case FlowCompleted():
            ok = all(_shortfall(s.outcome, s.expect) is None for s in _scenario(record.steps))
            verdict, error = (dm.Verdict.PASS if ok else dm.Verdict.FAIL), None
        case _:
            assert_never(record)
    return dm.MatrixEntry(
        flow=record.flow,
        release=release,
        twin=record.twin,
        verdict=verdict,
        steps=record.steps,
        error=error,
    )


def evaluate_matrix(
    runs: Sequence[tuple[str, RunRecord]], *, releases: Sequence[str]
) -> dm.MatrixReport:
    entries = tuple(evaluate_run(record, release=release) for release, record in runs)
    return dm.MatrixReport(
        mode=dm.ReleaseMatrix(releases=tuple(releases)),
        verdict=aggregate_verdict([e.verdict for e in entries]),
        entries=entries,
    )
