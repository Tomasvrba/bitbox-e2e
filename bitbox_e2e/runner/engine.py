"""Which flows a change runs, and running one flow in-process into its own output directory."""

import re
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path

from bitbox_e2e.domain import (
    FlowCompleted,
    FlowErrored,
    FlowId,
    FlowPlugin,
    RepoId,
    RunRecord,
    TwinConfig,
    WorktreeRef,
)
from bitbox_e2e.runner.cache import ContentCache, write_run_record

__all__ = ["FlowRegistry", "parse_pr_checkboxes", "plan_flows", "run_snapshot"]

# Failures of the harness or the twin, as opposed to bugs in the harness code itself.
_OPERATIONAL = (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TimeoutError)
_CHECKBOX = re.compile(r"^\s*[-*]\s*\[([ xX])\]\s*`?([a-zA-Z0-9_-]+)`?(?:\s|$|[:\u2014\u2013-])")
_FENCE = re.compile(r"^\s*```")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


class FlowRegistry:
    """The flow plugins a run can use, one per FlowId."""

    def __init__(self) -> None:
        self._plugins: dict[FlowId, FlowPlugin] = {}

    def register(self, plugin: FlowPlugin) -> None:
        if plugin.flow_id in self._plugins:
            raise ValueError(f"flow {plugin.flow_id.value!r} is already registered")
        self._plugins[plugin.flow_id] = plugin

    def get(self, flow_id: FlowId) -> FlowPlugin:
        if flow_id not in self._plugins:
            raise KeyError(f"flow {flow_id.value!r} is not registered")
        return self._plugins[flow_id]

    def all_flows(self) -> tuple[FlowId, ...]:
        return tuple(f for f in FlowId if f in self._plugins)

    def eligible_for(self, repo: RepoId) -> tuple[FlowId, ...]:
        """Flows that build on repo, so a change there can affect them."""
        return tuple(f for f in self.all_flows() if repo in self._plugins[f].profile.repos)

    def plugins(self) -> tuple[FlowPlugin, ...]:
        return tuple(self._plugins[f] for f in self.all_flows())

    def __contains__(self, flow_id: object) -> bool:
        return flow_id in self._plugins

    def __len__(self) -> int:
        return len(self._plugins)


def _checkbox_lines(body: str) -> Iterator[re.Match[str]]:
    """Checkbox lines outside HTML comments and fenced code blocks."""
    in_fence = False
    for line in _COMMENT.sub("", body).splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence and (match := _CHECKBOX.match(line)):
            yield match


def parse_pr_checkboxes(body: str | None, eligible: Sequence[FlowId]) -> tuple[FlowId, ...]:
    """Flows checked in a PR description, e.g. `- [x] wc` or `* [X] `rabby` — Rabby`.

    Once any eligible flow has a checkbox, checked or not, only the checked ones run (possibly
    none). Without any, all eligible flows run."""
    by_name = {f.value: f for f in eligible}
    seen: set[FlowId] = set()
    checked: set[FlowId] = set()
    for match in _checkbox_lines(body or ""):
        flow = by_name.get(match.group(2).lower())
        if flow is not None:
            seen.add(flow)
            if match.group(1) in "xX":
                checked.add(flow)
    return tuple(f for f in eligible if f in checked) if seen else tuple(eligible)


def plan_flows(
    registry: FlowRegistry,
    repo: RepoId,
    *,
    pr_body: str | None = None,
    explicit_flows: Sequence[FlowId] | None = None,
) -> tuple[FlowId, ...]:
    """The flows a change in repo runs: explicit_flows when given, else the PR's checkboxes."""
    if explicit_flows is None:
        return parse_pr_checkboxes(pr_body, registry.eligible_for(repo))
    unknown = sorted(f.value for f in explicit_flows if f not in registry)
    if unknown:
        raise ValueError(f"flows not registered: {', '.join(unknown)}")
    return tuple(f for f in FlowId if f in explicit_flows)


def _content_addressed(plugin: FlowPlugin, twin: TwinConfig) -> bool:
    # A repo without a ref runs from its sibling checkout as it is on disk, like a WorktreeRef:
    # its contents are not in the twin, so a cached record could be stale.
    pinned = {repo for repo, ref in twin.refs.items() if not isinstance(ref, WorktreeRef)}
    return plugin.profile.repos <= pinned


def run_snapshot(
    plugin: FlowPlugin, twin: TwinConfig, out: Path, *, cache: ContentCache | None = None
) -> RunRecord:
    """Runs plugin on twin, writing only under out/<flow>/, ending with its run.json.

    A cached completed run of the same flow and twin is reused when every repo the flow builds
    on is pinned to a commit or release."""
    flow_out = out / plugin.flow_id.value
    flow_out.mkdir(parents=True, exist_ok=True)
    if cache is not None and not _content_addressed(plugin, twin):
        cache = None
    cached = None if cache is None else cache.load(plugin.flow_id, twin, dest_dir=flow_out)
    if cached is not None:
        write_run_record(flow_out / "run.json", cached)
        return cached
    try:
        record = plugin.run(twin, flow_out)
    except _OPERATIONAL as exc:
        record = FlowErrored(flow=plugin.flow_id, twin=twin, error=f"{type(exc).__name__}: {exc}")
    write_run_record(flow_out / "run.json", record)
    if cache is not None and isinstance(record, FlowCompleted):
        cache.store(record, source_dir=flow_out)
    return record
