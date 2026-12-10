import itertools
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from bitbox_e2e.diff import (
    aggregate_verdict,
    build_diff_report,
    compute_verdict,
    diff_runs,
    evaluate_matrix,
    evaluate_run,
    exit_code_for,
    merge_similar,
    pixel_diff,
)
from bitbox_e2e.domain import (
    FlowCompleted,
    FlowErrored,
    FlowId,
    RepoId,
    Screen,
    StepFailed,
    StepObservation,
    StepOutcome,
    StepPassed,
    StepRejected,
    TwinConfig,
)
from bitbox_e2e.domain.diff_models import (
    CaseChanged,
    CaseFixed,
    CaseFrameOnly,
    CaseKnownFailure,
    CaseNew,
    CaseOutcome,
    CaseRegressed,
    CaseUnchanged,
    FrameAdded,
    FrameRemoved,
    FrameReplaced,
    PrDiff,
    ReleaseMatrix,
    ScreenPair,
    Verdict,
)
from bitbox_e2e.domain.models import CommitRef, ShotPolicy

PASSED = StepPassed()
REJECTED = StepRejected(reason="user aborted")
FAILED = StepFailed(error="timeout waiting for screen")
OUTCOMES: dict[str, StepOutcome] = {"P": PASSED, "R": REJECTED, "F": FAILED}
PASSED_INSTEAD = "expected rejection, but step passed"
REJECT_MSG = "rejected: user aborted"
FAIL_MSG = "timeout waiting for screen"


def step(
    step_id: str = "sign",
    outcome: StepOutcome = PASSED,
    *,
    expect: Literal["pass", "reject"] = "pass",
    screens: tuple[Screen, ...] = (),
    frames: tuple[str, ...] = (),
    shots: tuple[str, ...] = (),
    policy: ShotPolicy = "exact",
) -> StepObservation:
    return StepObservation(
        id=step_id,
        label=f"{step_id} label",
        outcome=outcome,
        expect=expect,
        screens=screens,
        device_frames=frames,
        app_shots=shots,
        shot_policy=policy,
    )


def run(*steps: StepObservation, flow: FlowId = FlowId.DEVICE) -> FlowCompleted:
    return FlowCompleted(flow=flow, twin=TwinConfig(), steps=steps)


def errored(error: str = "simulator crashed", flow: FlowId = FlowId.DEVICE) -> FlowErrored:
    return FlowErrored(flow=flow, twin=TwinConfig(), error=error)


def screen(title: str, step_id: str = "sign", kind: str = "confirm") -> Screen:
    return Screen(step=step_id, kind=kind, fields={"title": title})


def png(
    root: Path,
    rel: str,
    *,
    size: tuple[int, int] = (32, 16),
    dot: tuple[int, int, int] | None = None,
    info: str | None = None,
) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (0, 0, 0))
    if dot is not None:
        img.putpixel((10, 5), dot)
    meta = PngInfo()
    if info is not None:
        meta.add_text("Comment", info)
    img.save(path, pnginfo=meta)
    return rel


# expect -> (base, head) -> (case type, error or None)
MATRIX: dict[str, dict[str, tuple[type[CaseOutcome], str | None]]] = {
    "pass": {
        "PP": (CaseUnchanged, None),
        "PR": (CaseRegressed, REJECT_MSG),
        "PF": (CaseRegressed, FAIL_MSG),
        "RP": (CaseFixed, None),
        "FP": (CaseFixed, None),
        "RR": (CaseKnownFailure, REJECT_MSG),
        "RF": (CaseKnownFailure, FAIL_MSG),
        "FR": (CaseKnownFailure, REJECT_MSG),
        "FF": (CaseKnownFailure, FAIL_MSG),
    },
    "reject": {
        "RR": (CaseUnchanged, None),
        "RP": (CaseRegressed, PASSED_INSTEAD),
        "RF": (CaseRegressed, FAIL_MSG),
        "PR": (CaseFixed, None),
        "FR": (CaseFixed, None),
        "PP": (CaseKnownFailure, PASSED_INSTEAD),
        "PF": (CaseKnownFailure, FAIL_MSG),
        "FP": (CaseKnownFailure, PASSED_INSTEAD),
        "FF": (CaseKnownFailure, FAIL_MSG),
    },
}


@pytest.mark.parametrize(
    ("expect", "pair"),
    [(e, a + b) for e in ("pass", "reject") for a, b in itertools.product("PRF", repeat=2)],
)
def test_outcome_matrix(expect: Literal["pass", "reject"], pair: str) -> None:
    want_type, want_error = MATRIX[expect][pair]
    base = run(step(outcome=OUTCOMES[pair[0]], expect=expect))
    head = run(step(outcome=OUTCOMES[pair[1]], expect=expect))
    result = diff_runs(base, head)
    (case,) = result.cases
    assert type(case) is want_type
    assert case.case_id == "sign"
    assert getattr(case, "error", None) == want_error
    assert result.verdict is (Verdict.FAIL if want_type is CaseRegressed else Verdict.PASS)


def test_regression_keeps_screens_and_rows() -> None:
    base = run(step(screens=(screen("Send 1 BTC"),), frames=("a.png",)))
    head = run(step(outcome=FAILED, screens=(screen("Error"),), frames=("b.png",)))
    (case,) = diff_runs(base, head).cases
    assert isinstance(case, CaseRegressed)
    assert case.screens == (ScreenPair(before=screen("Send 1 BTC"), after=screen("Error")),)
    assert case.rows == (FrameReplaced(step="sign", before="a.png", after="b.png"),)


def test_errored_runs() -> None:
    ok = run(step())
    both = diff_runs(errored("base boom"), errored("head boom"))
    assert both.verdict is Verdict.ERROR
    assert both.error == "base errored: base boom; head errored: head boom"
    assert diff_runs(errored("x"), ok).error == "base errored: x"
    assert diff_runs(ok, errored("y")).error == "head errored: y"
    assert diff_runs(ok, errored("y")).cases == ()
    assert diff_runs(ok, ok).verdict is Verdict.PASS


def test_mismatched_flows_are_rejected() -> None:
    with pytest.raises(ValueError, match="cannot diff"):
        diff_runs(run(flow=FlowId.DEVICE), run(flow=FlowId.APP))
    with pytest.raises(ValueError, match="cannot diff"):
        diff_runs(errored(flow=FlowId.WC), run(flow=FlowId.RABBY))


def test_setup_steps_and_setup_screens_are_ignored() -> None:
    base = run(
        step("pairing", screens=(screen("1234", "pairing"),)),
        step("sign", screens=(screen("1234", "pairing"), screen("Send"))),
    )
    head = run(
        step("pairing", FAILED, screens=(screen("9876", "pairing"),)),
        step("sign", screens=(screen("9876", "pairing"), screen("Send"))),
    )
    assert diff_runs(base, head).cases == (CaseUnchanged(case_id="sign"),)


def test_screen_changes_warn() -> None:
    base = run(step(screens=(screen("Send"), screen("Fee"))))
    head = run(step(screens=(screen("Send"), screen("Fee 2"), screen("Done"))))
    result = diff_runs(base, head)
    assert result.verdict is Verdict.WARN
    (case,) = result.cases
    assert isinstance(case, CaseChanged)
    assert case.screens == (
        ScreenPair(before=screen("Fee"), after=screen("Fee 2")),
        ScreenPair(before=None, after=screen("Done")),
    )


@pytest.mark.parametrize("outcome", [PASSED, FAILED])
def test_new_steps_never_regress(outcome: StepOutcome) -> None:
    result = diff_runs(run(step()), run(step(), step("extra", outcome)))
    assert result.cases == (CaseUnchanged(case_id="sign"), CaseNew(case_id="extra"))
    assert result.verdict is Verdict.PASS


def test_proof_rows_only_on_pass() -> None:
    steps = (
        step("sign", frames=("f1.png",), shots=("s1.png",)),
        step("abort", REJECTED, expect="reject", frames=("f2.png",)),
        step("broken", FAILED, frames=("f3.png",)),
        step("boot", frames=("f0.png",)),
    )
    result = diff_runs(run(*steps), run(*steps))
    assert result.verdict is Verdict.PASS
    assert result.proof_rows == (
        FrameAdded(step="sign", after="f1.png", style="lcd"),
        FrameAdded(step="sign", after="s1.png", style="photo"),
        FrameAdded(step="abort", after="f2.png", style="lcd"),
    )
    failing = diff_runs(run(*steps), run(step("sign", FAILED, frames=("f1.png",))))
    assert failing.verdict is Verdict.FAIL
    assert failing.proof_rows == ()


def test_frames_without_assets_align_by_path() -> None:
    base = run(step(frames=("a.png", "b.png"), shots=("x.png",)))
    head = run(step(frames=("a.png", "c.png", "d.png"), shots=()))
    (case,) = diff_runs(base, head).cases
    assert isinstance(case, CaseFrameOnly)
    assert case.rows == (
        FrameReplaced(step="sign", before="b.png", after="c.png"),
        FrameAdded(step="sign", after="d.png"),
        FrameRemoved(step="sign", before="x.png", style="photo"),
    )


def test_frames_align_by_content(tmp_path: Path) -> None:
    same_a, same_b = png(tmp_path, "base/1.png"), png(tmp_path, "head/1.png")
    base = run(step(frames=(same_a,)))
    head = run(step(frames=(same_b,)))
    assert diff_runs(base, head, asset_root=tmp_path).cases == (CaseUnchanged(case_id="sign"),)


def test_metadata_only_change_is_not_a_frame_change(tmp_path: Path) -> None:
    a = png(tmp_path, "base/1.png", info="run 1")
    b = png(tmp_path, "head/1.png", info="run 2")
    assert (tmp_path / a).read_bytes() != (tmp_path / b).read_bytes()
    result = diff_runs(run(step(frames=(a,))), run(step(frames=(b,))), asset_root=tmp_path)
    assert result.cases == (CaseUnchanged(case_id="sign"),)


@pytest.mark.parametrize("out_inside", [True, False])
def test_exact_policy_marks_changed_pixels(tmp_path: Path, out_inside: bool) -> None:
    root = tmp_path / "assets"
    a = png(root, "base/1.png")
    b = png(root, "head/1.png", dot=(255, 255, 255))
    out_dir = root / "out" if out_inside else tmp_path / "elsewhere"
    result = diff_runs(
        run(step(frames=(a,))), run(step(frames=(b,))), asset_root=root, out_dir=out_dir
    )
    (case,) = result.cases
    assert isinstance(case, CaseFrameOnly)
    (row,) = case.rows
    assert isinstance(row, FrameReplaced)
    assert row.marked is not None
    assert row.marked.startswith("out/diffs/" if out_inside else "diffs/")
    assert ((root if out_inside else out_dir) / row.marked).is_file()


def test_mismatched_sizes_have_no_marked_image(tmp_path: Path) -> None:
    a = png(tmp_path, "base/1.png")
    b = png(tmp_path, "head/1.png", size=(40, 16))
    result = diff_runs(
        run(step(frames=(a,))),
        run(step(frames=(b,))),
        asset_root=tmp_path,
        out_dir=tmp_path / "out",
    )
    (case,) = result.cases
    assert isinstance(case, CaseFrameOnly)
    assert case.rows == (FrameReplaced(step="sign", before=a, after=b, marked=None),)


@pytest.mark.parametrize(
    ("policy", "delta", "changed"),
    [
        ("exact", 5, True),
        ("fuzzy", 5, False),
        ("fuzzy", 8, False),
        ("fuzzy", 9, True),
        ("ignore", 255, False),
    ],
)
def test_shot_policy(tmp_path: Path, policy: ShotPolicy, delta: int, changed: bool) -> None:
    a = png(tmp_path, "base/1.png")
    b = png(tmp_path, "head/1.png", dot=(delta, 0, 0))
    base = run(step(frames=(a,), policy=policy))
    head = run(step(frames=(b,), policy=policy))
    (case,) = diff_runs(base, head, asset_root=tmp_path).cases
    assert isinstance(case, CaseFrameOnly) is changed
    assert isinstance(case, CaseUnchanged) is not changed


def test_ignore_policy_still_reports_screens() -> None:
    base = run(step(screens=(screen("A"),), frames=("a.png",), policy="ignore"))
    head = run(step(screens=(screen("B"),), frames=("b.png", "c.png"), policy="ignore"))
    (case,) = diff_runs(base, head).cases
    assert isinstance(case, CaseChanged)
    assert case.rows == ()


def test_pixel_diff(tmp_path: Path) -> None:
    black = tmp_path / png(tmp_path, "black.png")
    also_black = tmp_path / png(tmp_path, "black2.png", info="other metadata")
    dotted = tmp_path / png(tmp_path, "dot.png", dot=(255, 255, 255))
    wide = tmp_path / png(tmp_path, "wide.png", size=(64, 16))
    marked = tmp_path / "out" / "nested" / "marked.png"

    assert not pixel_diff(black, also_black, marked)
    assert not marked.exists()
    assert pixel_diff(black, wide, marked)
    assert not marked.exists()
    assert pixel_diff(black, dotted)
    assert not marked.exists()
    assert pixel_diff(black, dotted, marked)

    with Image.open(marked) as img:
        rgb = img.convert("RGB")
    assert rgb.size == (32, 16)
    reds = [
        (x, y)
        for x in range(rgb.width)
        for y in range(rgb.height)
        if (p := rgb.getpixel((x, y))) and isinstance(p, tuple) and p[0] > 80 and p[0] > p[1] + 50
    ]
    assert reds, "the changed area should be highlighted in red"
    assert (10, 5) in reds
    assert rgb.getpixel((0, 15)) == (0, 0, 0), "far from the change stays dimmed black"


def changed(case_id: str, before: str, after: str, *, rows: bool = False) -> CaseChanged:
    pair = ScreenPair(before=screen(before, case_id), after=screen(after, case_id))
    extra = (FrameAdded(step=case_id, after=f"{case_id}.png"),) if rows else ()
    return CaseChanged(case_id=case_id, screens=(pair,), rows=extra)


def test_merge_similar() -> None:
    first = changed("sign-1", "Fee", "Fee 2")
    same_with_rows = changed("sign-2", "Fee", "Fee 2", rows=True)
    distinct = changed("sign-3", "Fee", "Fee 3")
    fixed = CaseFixed(case_id="other")
    regressed = CaseRegressed(case_id="bad", error="boom")
    cases = (fixed, first, regressed, same_with_rows, distinct, CaseFixed(case_id="other"))

    merged = merge_similar(cases)
    assert merged == (
        fixed,
        first.model_copy(update={"rows": same_with_rows.rows}),
        regressed,
        distinct,
        CaseFixed(case_id="other"),
    )
    assert merge_similar(merged) == merged
    assert merge_similar(()) == ()


def test_merge_keeps_first_rows() -> None:
    a = changed("a", "X", "Y", rows=True)
    b = changed("b", "X", "Y", rows=True)
    assert merge_similar((a, b)) == (a,)


def test_diff_runs_merges_identical_transitions() -> None:
    base = run(
        step("s1", screens=(screen("Fee", "s1"),)), step("s2", screens=(screen("Fee", "s2"),))
    )
    head = run(
        step("s1", screens=(screen("Fee2", "s1"),)), step("s2", screens=(screen("Fee2", "s2"),))
    )
    (case,) = diff_runs(base, head).cases
    assert case.case_id == "s1"


def test_compute_verdict() -> None:
    reg = CaseRegressed(case_id="a", error="e")
    chg = changed("b", "X", "Y")
    frame = CaseFrameOnly(case_id="c", rows=(FrameAdded(step="c", after="c.png"),))
    calm: list[CaseOutcome] = [
        CaseFixed(case_id="d"),
        CaseNew(case_id="e"),
        CaseUnchanged(case_id="f"),
    ]
    assert compute_verdict([]) is Verdict.PASS
    assert compute_verdict(calm) is Verdict.PASS
    assert compute_verdict([*calm, chg]) is Verdict.WARN
    assert compute_verdict([*calm, frame]) is Verdict.WARN
    assert compute_verdict([chg], errored=True) is Verdict.ERROR
    assert compute_verdict([], errored=True) is Verdict.ERROR
    assert compute_verdict([chg, reg], errored=True) is Verdict.FAIL
    assert compute_verdict([CaseKnownFailure(case_id="g", error="e")]) is Verdict.PASS


RANK = [Verdict.PASS, Verdict.WARN, Verdict.ERROR, Verdict.FAIL]


@pytest.mark.parametrize(("a", "b"), list(itertools.product(RANK, repeat=2)))
def test_aggregate_verdict_lattice(a: Verdict, b: Verdict) -> None:
    want = RANK[max(RANK.index(a), RANK.index(b))]
    assert aggregate_verdict([a, b]) is want
    assert aggregate_verdict([b, a, Verdict.PASS]) is want


def test_aggregate_empty_and_exit_codes() -> None:
    assert aggregate_verdict([]) is Verdict.PASS
    assert [exit_code_for(v) for v in RANK] == [0, 0, 2, 1]


def test_build_diff_report() -> None:
    flows = (diff_runs(run(step()), run(step())), diff_runs(errored(), errored()))
    mode = PrDiff(repo=RepoId.FIRMWARE, base=CommitRef(sha="a" * 40), head=CommitRef(sha="b" * 40))
    report = build_diff_report(mode, flows)
    assert report.verdict is Verdict.ERROR
    assert report.flows == flows
    assert build_diff_report(mode, []).verdict is Verdict.PASS


def test_evaluate_run() -> None:
    good = run(
        step("boot", FAILED),
        step("sign"),
        step("abort", REJECTED, expect="reject"),
    )
    entry = evaluate_run(good, release="v9.20.0")
    assert (entry.verdict, entry.release, entry.error) == (Verdict.PASS, "v9.20.0", None)
    assert entry.steps == good.steps
    assert evaluate_run(run(step("abort", PASSED, expect="reject")), release="r").verdict is (
        Verdict.FAIL
    )
    assert evaluate_run(run(step("sign", REJECTED)), release="r").verdict is Verdict.FAIL
    assert evaluate_run(run(step("sign", FAILED)), release="r").verdict is Verdict.FAIL
    bad = evaluate_run(errored("no simulator"), release="r")
    assert (bad.verdict, bad.error, bad.flow) == (Verdict.ERROR, "no simulator", FlowId.DEVICE)


def test_evaluate_matrix() -> None:
    runs = [
        ("v9.19.0", run(step())),
        ("v9.20.0", run(step("sign", FAILED))),
        ("v9.20.0", errored(flow=FlowId.APP)),
    ]
    report = evaluate_matrix(runs, releases=["v9.19.0", "v9.20.0"])
    assert report.mode == ReleaseMatrix(releases=("v9.19.0", "v9.20.0"))
    assert [e.verdict for e in report.entries] == [Verdict.PASS, Verdict.FAIL, Verdict.ERROR]
    assert [e.release for e in report.entries] == ["v9.19.0", "v9.20.0", "v9.20.0"]
    assert report.verdict is Verdict.FAIL
    assert evaluate_matrix([], releases=[]).verdict is Verdict.PASS
