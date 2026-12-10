"""The two extension points: integration flows and host API suites."""

from pathlib import Path
from typing import Protocol

from pydantic import Field

from bitbox_e2e.domain.models import (
    ApiSuite,
    FlowId,
    RunRecord,
    StrictModel,
    TwinConfig,
    TwinProfile,
)


class ApiSuiteResult(StrictModel):
    suite: ApiSuite
    # Test names, so a diff can tell tests that newly fail from ones that already failed on base.
    passed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    skipped: int = Field(default=0, ge=0)
    log: Path
    # Set when the suite could not run at all, as opposed to tests failing.
    error: str | None = None


class FlowPlugin(Protocol):
    @property
    def flow_id(self) -> FlowId: ...

    @property
    def display_name(self) -> str: ...

    @property
    def profile(self) -> TwinProfile: ...

    # Runs the flow on a twin built from the config, writing evidence under the directory.
    def run(self, _twin: TwinConfig, _out: Path, /) -> RunRecord: ...


class ApiAdapter(Protocol):
    @property
    def suite(self) -> ApiSuite: ...

    # Runs the repo's own simulator tests against the simulator, writing logs under the directory.
    def run_suite(self, _repo_dir: Path, _simulator_bin: Path, _out: Path, /) -> ApiSuiteResult: ...
