"""Planning and running flows: isolation backends, the run cache and the flow engine."""

from bitbox_e2e.runner.cache import ContentCache, write_run_record
from bitbox_e2e.runner.engine import FlowRegistry, parse_pr_checkboxes, plan_flows, run_snapshot
from bitbox_e2e.runner.isolation import (
    DEFAULT_IMAGE,
    ContainerIsolation,
    IsolationError,
    IsolationKind,
    NamespaceIsolation,
    SerialHostLock,
    select_isolation,
)
from bitbox_e2e.twin import IsolationBackend, SimulatorProvider
from bitbox_e2e.workspace import WorkspaceSimulatorProvider

__all__ = [
    "DEFAULT_IMAGE",
    "ContainerIsolation",
    "ContentCache",
    "FlowRegistry",
    "IsolationError",
    "IsolationKind",
    "NamespaceIsolation",
    "SerialHostLock",
    "parse_pr_checkboxes",
    "plan_flows",
    "run_snapshot",
    "select_isolation",
    "write_run_record",
]


# Checked by basedpyright: these implement the twin interfaces, which workspace may not import.
_PROVIDERS: tuple[type[SimulatorProvider], ...] = (WorkspaceSimulatorProvider,)
_BACKENDS: tuple[type[IsolationBackend], ...] = (
    ContainerIsolation,
    NamespaceIsolation,
    SerialHostLock,
)
