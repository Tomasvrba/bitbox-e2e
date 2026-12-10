import re
from pathlib import Path

import pytest
from PIL import Image

from bitbox_e2e.domain import (
    FlowId,
    RepoId,
    Screen,
    StepFailed,
    StepObservation,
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
    DiffReport,
    FlowDiff,
    FrameAdded,
    FrameRemoved,
    FrameReplaced,
    MatrixEntry,
    MatrixReport,
    PrDiff,
    ReleaseMatrix,
    ScreenPair,
    Verdict,
    VisualRow,
)
from bitbox_e2e.domain.models import CommitRef, ReleaseRef, WorktreeRef
from bitbox_e2e.report import render_diff_html, render_matrix_html, render_pr_summary, resolve_png

XSS = "<script>alert(1)</script>"
IMG_XSS = "<img src=x onerror=alert(1)>"
MODE = PrDiff(
    repo=RepoId.FIRMWARE,
    base=CommitRef(sha="0123456789abcdef0123456789abcdef01234567"),
    head=WorktreeRef(path=Path("/work/bitbox02-firmware")),
)


def png(root: Path, rel: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 4)).save(path)
    return rel


@pytest.fixture
def assets(tmp_path: Path) -> Path:
    root = tmp_path / "assets"
    for rel in ("base/1.png", "head/1.png", "diffs/1.png", "head/app.png", "proof/ok.png"):
        png(root, rel)
    return root


def report(verdict: Verdict, *cases: CaseOutcome, **flow: object) -> DiffReport:
    diff = FlowDiff.model_validate(
        {"flow": FlowId.DEVICE, "verdict": verdict, "cases": cases, **flow}
    )
    return DiffReport(mode=MODE, verdict=verdict, flows=(diff,))


def render(assets: Path, rep: DiffReport) -> str:
    out = render_diff_html(rep, asset_root=assets, out_html=assets / "report" / "index.html")
    assert out == assets / "report" / "index.html"
    return out.read_text(encoding="utf-8")


def img_srcs(html: str) -> list[str]:
    return re.findall(r'<img src="([^"]*)"', html)


# --- resolve_png ------------------------------------------------------------------------------


def test_resolve_png_accepts_nested_png(assets: Path) -> None:
    assert resolve_png(assets, "base/1.png") == (assets / "base/1.png").resolve()
    png(assets, "deep/er/X.PNG")
    assert resolve_png(assets, "deep/er/X.PNG").name == "X.PNG"


@pytest.mark.parametrize(
    "rel", ["", "base/\x001.png", "../outside.png", "base/../../outside.png", "missing.png"]
)
def test_resolve_png_rejects_bad_paths(assets: Path, rel: str) -> None:
    png(assets.parent, "outside.png")
    with pytest.raises(ValueError, match="image path"):
        resolve_png(assets, rel)


def test_resolve_png_rejects_absolute_symlink_and_non_png(assets: Path) -> None:
    outside = assets.parent / png(assets.parent, "secret.png")
    (assets / "escape.png").symlink_to(outside)
    (assets / "dir.png").mkdir()
    for name in ("x.json", "x.txt", "x.svg"):
        (assets / name).write_text("{}")
    for rel in (str(outside), str(assets / "base/1.png"), "escape.png", "dir.png"):
        with pytest.raises(ValueError, match="image path"):
            resolve_png(assets, rel)
    for rel in ("x.json", "x.txt", "x.svg"):
        with pytest.raises(ValueError, match="not a PNG"):
            resolve_png(assets, rel)


# --- render_diff_html -------------------------------------------------------------------------


def test_pass_report_shows_open_proof_gallery(assets: Path) -> None:
    proof = (
        FrameAdded(step="sign", after="proof/ok.png", style="lcd"),
        FrameAdded(step="sign", after="head/app.png", style="photo"),
    )
    html = render(assets, report(Verdict.PASS, CaseUnchanged(case_id="sign"), proof_rows=proof))
    assert 'class="hero pass"' in html
    assert '<details class="proof" open>' in html
    assert img_srcs(html) == ["../proof/ok.png", "../head/app.png"]
    assert 'class="photo ' in html
    assert "prefers-color-scheme:light" in html
    assert "0123456789ab" in html
    assert "worktree bitbox02-firmware" in html
    assert "/work/" not in html


@pytest.mark.parametrize(
    "case",
    [
        CaseChanged(
            case_id="fee",
            screens=(
                ScreenPair(before=Screen(step="fee", kind="body", fields={"t": "1"}), after=None),
            ),
        ),
        CaseFrameOnly(case_id="fee", rows=(FrameAdded(step="fee", after="head/1.png"),)),
    ],
)
def test_warn_report(assets: Path, case: CaseOutcome) -> None:
    html = render(assets, report(Verdict.WARN, case))
    assert 'class="hero warn"' in html
    assert "Screens changed" in html
    assert "fee" in html


def test_fail_report_shows_side_by_side_images(assets: Path) -> None:
    rows: tuple[VisualRow, ...] = (
        FrameReplaced(step="sign", before="base/1.png", after="head/1.png", marked="diffs/1.png"),
        FrameRemoved(step="sign", before="base/1.png"),
        FrameAdded(step="sign", after="head/app.png", style="photo"),
    )
    pair = ScreenPair(
        before=Screen(step="sign", kind="confirm", fields={"title": "Send"}),
        after=Screen(step="sign", kind="error", fields={"title": "Failed"}),
    )
    regressed = CaseRegressed(case_id="sign", error="rejected: aborted", screens=(pair,), rows=rows)
    others = (
        CaseFixed(case_id="fixed-one"),
        CaseNew(case_id="new-one"),
        CaseKnownFailure(case_id="known-one", error="still broken"),
    )
    html = render(assets, report(Verdict.FAIL, regressed, *others))
    assert 'class="hero fail"' in html
    assert img_srcs(html)[:3] == ["../base/1.png", "../head/1.png", "../diffs/1.png"]
    assert 'class="lcd marked"' in html
    assert 'class="photo after-new"' in html
    assert "not on head" in html
    for text in ("Send", "Failed", "rejected: aborted", "fixed-one", "new-one", "still broken"):
        assert text in html
    assert '<details class="proof"' not in html


def test_error_report(assets: Path) -> None:
    html = render(assets, report(Verdict.ERROR, error="head errored: simulator crashed"))
    assert 'class="hero error"' in html
    assert "head errored: simulator crashed" in html


def test_unsafe_images_are_omitted_without_leaking_names(assets: Path, tmp_path: Path) -> None:
    secret = tmp_path / png(tmp_path, "secret-key-material.png")
    (assets / "secret-link.png").symlink_to(secret)
    (assets / "secret-notes.json").write_text("{}")
    bad = ("../secret-key-material.png", str(secret), "secret-link.png", "secret-notes.json")
    proof = tuple(FrameAdded(step="s", after=rel) for rel in bad)
    html = render(assets, report(Verdict.PASS, proof_rows=proof))
    assert img_srcs(html) == []
    assert html.count("image unavailable") == len(bad)
    assert "secret" not in html


def test_image_names_cannot_become_urls(assets: Path) -> None:
    png(assets, "javascript:alert(1).png")
    proof = (FrameAdded(step="s", after="javascript:alert(1).png"),)
    html = render(assets, report(Verdict.PASS, proof_rows=proof))
    assert img_srcs(html) == ["../javascript%3Aalert%281%29.png"]


def test_diff_html_escapes_untrusted_text(assets: Path) -> None:
    bad_screen = Screen(step=XSS, kind=IMG_XSS, fields={XSS: IMG_XSS})
    cases = (
        CaseRegressed(
            case_id=XSS, error=IMG_XSS, screens=(ScreenPair(before=bad_screen, after=None),)
        ),
        CaseKnownFailure(case_id=IMG_XSS, error=XSS),
        CaseChanged(case_id=XSS, screens=(ScreenPair(before=None, after=bad_screen),)),
    )
    rep = report(Verdict.FAIL, *cases, error=XSS)
    rep = rep.model_copy(update={"mode": MODE.model_copy(update={"head": ReleaseRef(version=XSS)})})
    html = render(assets, rep)
    assert XSS not in html
    assert IMG_XSS not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


# --- render_matrix_html -----------------------------------------------------------------------


def entry(
    release: str, verdict: Verdict, *steps: StepObservation, error: str | None = None
) -> MatrixEntry:
    return MatrixEntry(
        flow=FlowId.DEVICE,
        release=release,
        twin=TwinConfig(product="bb02", edition="btconly"),
        verdict=verdict,
        steps=steps,
        error=error,
    )


def matrix(*entries: MatrixEntry, verdict: Verdict = Verdict.FAIL) -> MatrixReport:
    releases = tuple(dict.fromkeys(e.release for e in entries))
    return MatrixReport(mode=ReleaseMatrix(releases=releases), verdict=verdict, entries=entries)


def render_matrix(assets: Path, rep: MatrixReport) -> str:
    out = render_matrix_html(rep, asset_root=assets, out_html=assets.parent / "site" / "m.html")
    return out.read_text(encoding="utf-8")


def test_matrix_scorecard_and_steps(assets: Path) -> None:
    ok = entry(
        "v9.19.0",
        Verdict.PASS,
        StepObservation(id="boot", label="Boot", outcome=StepFailed(error="setup noise")),
        StepObservation(
            id="sign", label="Sign", outcome=StepPassed(), device_frames=("proof/ok.png",)
        ),
        StepObservation(
            id="abort",
            label="Abort",
            outcome=StepRejected(reason="user aborted"),
            expect="reject",
            app_shots=("head/app.png", "../escape.png"),
        ),
    )
    bad = entry(
        "v9.20.0",
        Verdict.FAIL,
        StepObservation(
            id="sign",
            label="Sign",
            outcome=StepFailed(error="timeout", diagnostic="line 1\nline 2"),
        ),
    )
    down = entry("v9.21.0", Verdict.ERROR, error="simulator did not start")
    html = render_matrix(assets, matrix(ok, bad, down))
    assert 'class="hero fail"' in html
    assert "1 of 3 runs pass" in html
    assert html.count("<tr") >= 4
    assert ">2/2<" in html and ">0/1<" in html and ">0/0<" in html
    assert "bb02 · btconly · offline · fake bridge" in html
    assert "setup noise" not in html
    assert "user aborted" in html
    assert "<summary>Diagnostic</summary><pre>line 1\nline 2</pre>" in html
    assert "simulator did not start" in html
    assert img_srcs(html) == ["../assets/proof/ok.png", "../assets/head/app.png"]
    assert 'class="photo ' in html
    assert "image unavailable" in html
    for release in ("v9.19.0", "v9.20.0", "v9.21.0"):
        assert release in html


def test_matrix_html_escapes_untrusted_text(assets: Path) -> None:
    step = StepObservation(
        id=XSS,
        label=IMG_XSS,
        outcome=StepFailed(error=XSS, diagnostic=IMG_XSS),
        device_frames=(XSS,),
    )
    rejected = StepObservation(id="r", label="r", outcome=StepRejected(reason=XSS))
    html = render_matrix(assets, matrix(entry(XSS, Verdict.ERROR, step, rejected, error=IMG_XSS)))
    assert XSS not in html
    assert IMG_XSS not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html


# --- render_pr_summary ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("verdict", "icon", "words"),
    [
        (Verdict.FAIL, "❌", "1 regression against base"),
        (Verdict.ERROR, "⚠️", "the harness failed in 1 flow"),
        (Verdict.WARN, "⚠️", "1 screen change to review"),
        (Verdict.PASS, "✅", "no regressions and no screen changes"),
    ],
)
def test_pr_summary_verdicts(verdict: Verdict, icon: str, words: str) -> None:
    cases: dict[Verdict, tuple[CaseOutcome, ...]] = {
        Verdict.FAIL: (CaseRegressed(case_id="sign", error="boom"),),
        Verdict.WARN: (CaseFrameOnly(case_id="fee", rows=()),),
    }
    flow = {"error": "head errored: crash"} if verdict is Verdict.ERROR else {}
    md = render_pr_summary(report(verdict, *cases.get(verdict, ()), **flow))
    first = md.splitlines()[0]
    assert first.startswith(f"### {icon} BitBox E2E {verdict.value.upper()}")
    assert words in first
    assert "| Flow | Verdict | Summary |" in md
    assert "Open full HTML report" not in md


def test_pr_summary_lists_findings_and_link() -> None:
    rep = report(
        Verdict.FAIL,
        CaseRegressed(case_id="sign", error="boom"),
        CaseChanged(case_id="fee", screens=()),
        CaseFixed(case_id="fixed-one"),
        CaseKnownFailure(case_id="known-one", error="old bug"),
        CaseUnchanged(case_id="same"),
    )
    md = render_pr_summary(rep, report_url="https://example.com/r/1/index.html")
    assert "**[Open full HTML report](<https://example.com/r/1/index.html>)**" in md
    assert "- **Regressions (1):** device/sign (boom)" in md
    assert "- **Screen changes (1):** device/fee" in md
    assert "- **Fixed (1):** device/fixed-one" in md
    assert "- **Known failures (1):** device/known-one (old bug)" in md
    assert (
        "| device | ❌ fail | 1 regressed, 1 changed, 1 fixed, 1 known failure, 1 unchanged |" in md
    )


def test_pr_summary_escapes_markdown() -> None:
    evil = "![x](https://evil) [y](https://evil) <b>hi</b> | # *_`"
    rep = report(Verdict.FAIL, CaseRegressed(case_id=evil, error="a\nb"), error=evil)
    md = render_pr_summary(rep, report_url="https://ok.example/<x>\n")
    assert "![x](" not in md
    assert "[y](" not in md
    assert "<b>" not in md
    assert (
        "\\!\\[x\\](https://evil) \\[y\\](https://evil) \\<b\\>hi\\</b\\> \\| \\# \\*\\_\\`" in md
    )
    assert "a b" in md
    assert "(<https://ok.example/%3Cx%3E>)" in md
    table_rows = [line for line in md.splitlines() if line.startswith("| device")]
    assert len(table_rows) == 1
    assert table_rows[0].count(" | ") == 2
