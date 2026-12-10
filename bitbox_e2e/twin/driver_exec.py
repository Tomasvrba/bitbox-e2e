"""Builds the Rust driver (driver/) and runs a scenario with it against a simulator.

Builds share one CARGO_TARGET_DIR, so dependencies compile once. Testing a bitbox-api-rs
checkout patches the pinned git dependency with `--config patch...` instead of editing
Cargo.toml; that rewrites Cargo.lock, so those builds run from a staged copy of the sources.
"""

import contextlib
import hashlib
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from pydantic import ValidationError

from bitbox_e2e.domain import Settings, StrictModel
from bitbox_e2e.domain.driver_schema import (
    DoneEvent,
    DriverEvent,
    DriverScenario,
    StepStartEvent,
    dump_driver_event,
    parse_driver_event,
)
from bitbox_e2e.twin._proc import atomic_install, env_argv, file_lock, stop_process

__all__ = [
    "API_RS_GIT",
    "DRIVER_NAME",
    "DriverRunOptions",
    "DriverRunResult",
    "cargo_build_argv",
    "ensure_driver_binary",
    "run_driver",
]

DRIVER_NAME = "bitbox-e2e-driver"
API_RS_GIT = "https://github.com/BitBoxSwiss/bitbox-api-rs.git"


class DriverRunResult(StrictModel):
    events: tuple[DriverEvent, ...]
    returncode: int
    timed_out: bool = False
    # Stdout lines that were not a driver event (a panic message, say); kept for the report.
    unparsed: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        done = [e for e in self.events if isinstance(e, DoneEvent)]
        return self.returncode == 0 and not self.timed_out and bool(done) and done[-1].ok


@dataclass(frozen=True)
class DriverRunOptions:
    # A bitbox-api-rs checkout to link instead of the pinned one.
    api_rs_dir: Path | None = None
    # Called before each step; the driver waits for it to return (E2E_HANDSHAKE=1).
    on_step_start: Callable[[str], None] | None = None
    timeout_s: float = 120.0


def _sources_hash(src: Path) -> str:
    files = [src / "Cargo.toml", src / "Cargo.lock", *sorted((src / "src").rglob("*.rs"))]
    h = hashlib.sha256()
    for f in files:
        h.update(f.relative_to(src).as_posix().encode() + b"\0" + f.read_bytes())
    return h.hexdigest()[:16]


def cargo_build_argv(manifest: Path, target_dir: Path, api_rs_dir: Path | None) -> list[str]:
    patch = (
        ["--config", f'patch."{API_RS_GIT}".bitbox-api.path="{api_rs_dir.resolve()}"']
        if api_rs_dir is not None
        else ["--locked"]
    )
    return [
        "cargo",
        "build",
        "--release",
        "-q",
        "--manifest-path",
        str(manifest),
        "--target-dir",
        str(target_dir),
        *patch,
    ]


def _stage_sources(src: Path, staged: Path) -> Path:
    """A private copy of driver/ to build from, swapped in whole (call under the build lock)."""
    tmp = staged.with_name(staged.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    for name in ("Cargo.toml", "Cargo.lock"):
        _ = shutil.copy2(src / name, tmp / name)
    _ = shutil.copytree(src / "src", tmp / "src")
    shutil.rmtree(staged, ignore_errors=True)
    _ = tmp.replace(staged)
    return staged


def ensure_driver_binary(settings: Settings, *, api_rs_dir: Path | None = None) -> Path:
    """The driver binary for driver/'s current sources, linking `api_rs_dir` when given (else
    the pinned bitbox-api-rs). Unpatched builds are cached by source hash; patched ones are
    rebuilt every time (cargo makes that a no-op when the checkout did not change)."""
    src = settings.e2e_dir / "driver"
    key = _sources_hash(src)
    if api_rs_dir is not None:
        key += "-" + hashlib.sha256(str(api_rs_dir.resolve()).encode()).hexdigest()[:12]
    drivers = settings.cache_dir / "drivers"
    out = drivers / key / DRIVER_NAME
    if api_rs_dir is None and out.exists():
        return out
    target_dir = settings.cargo_target_dir or settings.cache_dir / "cargo-target"
    with file_lock(drivers / ".build.lock"):
        if api_rs_dir is None and out.exists():
            return out
        manifest = src / "Cargo.toml"
        if api_rs_dir is not None:
            manifest = _stage_sources(src, drivers / "src" / key) / "Cargo.toml"
        _ = subprocess.run(cargo_build_argv(manifest, target_dir, api_rs_dir), check=True)
        return atomic_install(target_dir / "release" / DRIVER_NAME, out)


def _scenario_path(scenario: DriverScenario | Path, out_dir: Path) -> Path:
    if isinstance(scenario, Path):
        return scenario
    path = out_dir / "scenario.json"
    _ = path.write_text(scenario.model_dump_json(indent=2))
    return path


def _collect(
    proc: "subprocess.Popen[str]", on_step_start: Callable[[str], None] | None
) -> tuple[list[DriverEvent], list[str]]:
    events: list[DriverEvent] = []
    unparsed: list[str] = []
    stdout: IO[str] | None = proc.stdout
    stdin: IO[str] | None = proc.stdin
    if stdout is None or stdin is None:
        raise RuntimeError("driver started without pipes")
    for raw in stdout:
        line = raw.rstrip("\n")
        try:
            event = parse_driver_event(line)
        except ValidationError:
            unparsed.append(line)
            continue
        events.append(event)
        if on_step_start is not None and isinstance(event, StepStartEvent):
            on_step_start(event.step)
            # A driver that died mid-handshake still gets its events and returncode reported.
            with contextlib.suppress(BrokenPipeError):
                _ = stdin.write("go\n")
                stdin.flush()
    return events, unparsed


def run_driver(
    settings: Settings,
    scenario: DriverScenario | Path,
    sim_port: int,
    *,
    out_dir: Path,
    options: DriverRunOptions | None = None,
) -> DriverRunResult:
    """Runs `scenario` against the simulator on `sim_port`. With `options.on_step_start`, the
    driver waits before each step until the callback returned, so the caller can finish
    recording the previous step first. Writes driver.jsonl and driver.stderr.log."""
    opts = options or DriverRunOptions()
    out_dir.mkdir(parents=True, exist_ok=True)
    binary = ensure_driver_binary(settings, api_rs_dir=opts.api_rs_dir)
    argv = [str(binary), str(_scenario_path(scenario, out_dir)), f"127.0.0.1:{sim_port}"]
    handshake = {"E2E_HANDSHAKE": "1"} if opts.on_step_start is not None else None
    timed_out = threading.Event()
    with (out_dir / "driver.stderr.log").open("w") as stderr:
        proc = subprocess.Popen(
            env_argv(argv, handshake),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
        )

        def kill() -> None:
            timed_out.set()
            proc.kill()

        watchdog = threading.Timer(opts.timeout_s, kill)
        watchdog.start()
        try:
            events, unparsed = _collect(proc, opts.on_step_start)
            returncode = proc.wait()
        finally:
            watchdog.cancel()
            stop_process(proc)
    _ = (out_dir / "driver.jsonl").write_text("".join(dump_driver_event(e) + "\n" for e in events))
    return DriverRunResult(
        events=tuple(events),
        returncode=returncode,
        timed_out=timed_out.is_set(),
        unparsed=tuple(unparsed),
    )
