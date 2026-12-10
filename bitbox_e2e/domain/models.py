"""Core contracts: what a twin is made of and what a flow run records."""

from enum import StrEnum
from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    """Immutable and closed: unknown fields are an error, not silently dropped."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")


class RepoId(StrEnum):
    FIRMWARE = "firmware"
    APP = "app"
    BRIDGE = "bridge"
    API_RS = "api-rs"
    API_GO = "api-go"
    API_TS = "api-ts"
    RABBY = "rabby"


class FlowId(StrEnum):
    DEVICE = "device"
    APP = "app"
    WC = "wc"
    RABBY = "rabby"


class ApiSuite(StrEnum):
    API_RS = "api-rs"
    API_GO = "api-go"
    API_TS = "api-ts"


class TwinCapability(StrEnum):
    """A part of the digital twin a flow needs (see bitbox_e2e.twin.protocols)."""

    DEVICE = "device"
    BRIDGE = "bridge"
    EVM = "evm"
    GATEWAY = "gateway"
    APP = "app"
    BROWSER = "browser"


Product = Literal["bb02", "nova", "bb03"]
Edition = Literal["multi", "btconly"]
NetworkMode = Literal["offline", "clearnet", "tor"]
BridgeMode = Literal["fake", "real"]


class CommitRef(StrictModel):
    kind: Literal["commit"] = "commit"
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    # Where to fetch the commit from when the local clone lacks it, e.g. a fork PR's clone URL.
    remote: str | None = None


class WorktreeRef(StrictModel):
    """A checkout as it is on disk, uncommitted changes included."""

    kind: Literal["worktree"] = "worktree"
    path: Path


class ReleaseRef(StrictModel):
    kind: Literal["release"] = "release"
    version: str = Field(min_length=1)


RefSpec = Annotated[CommitRef | WorktreeRef | ReleaseRef, Field(discriminator="kind")]


class TwinConfig(StrictModel):
    product: Product = "nova"
    edition: Edition = "multi"
    network: NetworkMode = "offline"
    bridge: BridgeMode = "fake"
    refs: dict[RepoId, RefSpec] = Field(default_factory=dict[RepoId, RefSpec])


class TwinProfile(StrictModel):
    """What a flow needs from a twin: the repos it builds, the parts it drives, its network."""

    repos: frozenset[RepoId]
    capabilities: frozenset[TwinCapability]
    network: NetworkMode = "offline"


class Screen(StrictModel):
    """A device screen as text, parsed from the simulator's output."""

    step: str
    kind: str
    fields: dict[str, str] = Field(default_factory=dict[str, str])


class StepPassed(StrictModel):
    kind: Literal["passed"] = "passed"
    result: dict[str, str] = Field(default_factory=dict[str, str])


class StepRejected(StrictModel):
    """The device or wallet refused the request, e.g. the user aborted on the device."""

    kind: Literal["rejected"] = "rejected"
    reason: str


class StepFailed(StrictModel):
    kind: Literal["failed"] = "failed"
    error: str
    # Multi-line detail for the report (log excerpt, traceback); `error` stays one line.
    diagnostic: str | None = None


StepOutcome = Annotated[StepPassed | StepRejected | StepFailed, Field(discriminator="kind")]
ShotPolicy = Literal["exact", "fuzzy", "ignore"]


class StepObservation(StrictModel):
    id: str = Field(min_length=1)
    label: str
    outcome: StepOutcome
    expect: Literal["pass", "reject"] = "pass"
    screens: tuple[Screen, ...] = ()
    device_frames: tuple[str, ...] = ()
    app_shots: tuple[str, ...] = ()
    shot_policy: ShotPolicy = "exact"


class FlowCompleted(StrictModel):
    status: Literal["completed"] = "completed"
    flow: FlowId
    twin: TwinConfig
    steps: tuple[StepObservation, ...] = ()


class FlowErrored(StrictModel):
    """The harness itself failed, so the steps say nothing about the change under test."""

    status: Literal["errored"] = "errored"
    flow: FlowId
    twin: TwinConfig
    error: str
    steps: tuple[StepObservation, ...] = ()


RunRecord = Annotated[FlowCompleted | FlowErrored, Field(discriminator="status")]
