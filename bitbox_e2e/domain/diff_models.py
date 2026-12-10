"""What comparing two runs produces: per-case outcomes, visual rows, and the report verdict."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field

from bitbox_e2e.domain.models import (
    FlowId,
    RefSpec,
    RepoId,
    Screen,
    StepObservation,
    StrictModel,
    TwinConfig,
)

# "lcd": a device frame, scaled without smoothing. "photo": an app or browser screenshot.
ImageStyle = Literal["lcd", "photo"]


class FrameReplaced(StrictModel):
    kind: Literal["replaced"] = "replaced"
    step: str
    before: str
    after: str
    style: ImageStyle = "lcd"
    # The after image with changed pixels highlighted.
    marked: str | None = None


class FrameAdded(StrictModel):
    kind: Literal["added"] = "added"
    step: str
    after: str
    style: ImageStyle = "lcd"


class FrameRemoved(StrictModel):
    kind: Literal["removed"] = "removed"
    step: str
    before: str
    style: ImageStyle = "lcd"


VisualRow = Annotated[FrameReplaced | FrameAdded | FrameRemoved, Field(discriminator="kind")]


class ScreenPair(StrictModel):
    """The same screen on both sides; None where one side has no such screen."""

    before: Screen | None
    after: Screen | None


class CaseRegressed(StrictModel):
    """Worked on base, fails on head."""

    kind: Literal["regressed"] = "regressed"
    case_id: str
    error: str
    screens: tuple[ScreenPair, ...] = ()
    rows: tuple[VisualRow, ...] = ()


class CaseFixed(StrictModel):
    """Failed on base, works on head."""

    kind: Literal["fixed"] = "fixed"
    case_id: str


class CaseKnownFailure(StrictModel):
    """Fails on both sides, so the change under test did not cause it."""

    kind: Literal["known-failure"] = "known-failure"
    case_id: str
    error: str


class CaseChanged(StrictModel):
    """Passes on both sides, but the screens' text differs."""

    kind: Literal["changed"] = "changed"
    case_id: str
    screens: tuple[ScreenPair, ...]
    rows: tuple[VisualRow, ...] = ()


class CaseFrameOnly(StrictModel):
    """Same screen text, different pixels."""

    kind: Literal["frame-only"] = "frame-only"
    case_id: str
    rows: tuple[VisualRow, ...]


class CaseNew(StrictModel):
    kind: Literal["new"] = "new"
    case_id: str


class CaseUnchanged(StrictModel):
    kind: Literal["unchanged"] = "unchanged"
    case_id: str


CaseOutcome = Annotated[
    CaseRegressed
    | CaseFixed
    | CaseKnownFailure
    | CaseChanged
    | CaseFrameOnly
    | CaseNew
    | CaseUnchanged,
    Field(discriminator="kind"),
]


class Verdict(StrEnum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    ERROR = "error"


class PrDiff(StrictModel):
    """A change in one repo against the merge-base it branched from."""

    mode: Literal["pr"] = "pr"
    repo: RepoId
    base: RefSpec
    head: RefSpec


class ReleaseMatrix(StrictModel):
    """Released versions run side by side, with no change under test."""

    mode: Literal["matrix"] = "matrix"
    releases: tuple[str, ...]


ReportMode = Annotated[PrDiff | ReleaseMatrix, Field(discriminator="mode")]


class FlowDiff(StrictModel):
    flow: FlowId
    verdict: Verdict
    cases: tuple[CaseOutcome, ...] = ()
    # Head's screens for a flow that passed unchanged, so the report still shows what was checked.
    proof_rows: tuple[VisualRow, ...] = ()
    error: str | None = None


class DiffReport(StrictModel):
    mode: ReportMode
    verdict: Verdict
    flows: tuple[FlowDiff, ...]


class MatrixEntry(StrictModel):
    flow: FlowId
    release: str
    twin: TwinConfig
    verdict: Verdict
    steps: tuple[StepObservation, ...] = ()
    # Set when the flow could not run at all on this release.
    error: str | None = None


class MatrixReport(StrictModel):
    mode: ReleaseMatrix
    verdict: Verdict
    entries: tuple[MatrixEntry, ...]
