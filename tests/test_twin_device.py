"""Device twin: screen parser, frame recorder, simulator lifecycle and the driver runner."""

import shutil
import stat
import sys
import textwrap
import time
from pathlib import Path
from typing import ClassVar

import pytest
from PIL import Image

from bitbox_e2e.domain import Screen, Settings
from bitbox_e2e.domain.driver_schema import (
    DoneEvent,
    DriverScenario,
    StepEndOkEvent,
    StepStartEvent,
)
from bitbox_e2e.twin import device as device_mod
from bitbox_e2e.twin import driver_exec
from bitbox_e2e.twin.device import DEFAULT_SIM_PORT, SimulatorDevice
from bitbox_e2e.twin.recorder import DeviceRecorder, RecordedFrame
from bitbox_e2e.twin.screen import ScreenParser, parse_screens


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def pid_alive(pid: int) -> bool:
    status = Path(f"/proc/{pid}/status")
    return status.exists() and "State:\tZ" not in status.read_text()


# --- screen parser ---------------------------------------------------------------------------


def test_screen_parser_single_line_fields_and_ignores_log_noise():
    parser = ScreenParser()
    lines = [
        "Listening on port 15423",
        "noise: not inside a screen",
        "CONFIRM SCREEN START",
        "TITLE: Send Bitcoin",
        "BODY: 0.5 BTC",
        "CONFIRM SCREEN END",
        "Waiting for new clients",
    ]
    for line in lines:
        parser.feed(line, "sign")
    assert parser.screens == (
        Screen(step="sign", kind="CONFIRM", fields={"TITLE": "Send Bitcoin", "BODY": "0.5 BTC"}),
    )
    assert parser.current == parser.screens[0]
    assert not parser.in_screen


def test_screen_parser_multiline_field_continuation():
    lines = [
        "CONFIRM SCREEN START",
        "line before any field is ignored",
        "TITLE: Address",
        "BODY: bc1qfirstline",
        "second line",
        "lowercase: stays part of body",
        "CONFIRM SCREEN END",
    ]
    assert parse_screens("\n".join(lines), step="verify") == (
        Screen(
            step="verify",
            kind="CONFIRM",
            fields={
                "TITLE": "Address",
                "BODY": "bc1qfirstline\nsecond line\nlowercase: stays part of body",
            },
        ),
    )


def test_screen_parser_multiple_screens_across_steps():
    parser = ScreenParser()
    for step, line in [
        ("output", "CONFIRM SCREEN START"),
        ("output", "TITLE: Output 1"),
        ("output", "BODY: 0.1 BTC"),
        ("output", "CONFIRM SCREEN END"),
        ("fee", "TRANSACTION FEE SCREEN START"),
        ("fee", "TITLE: Fee"),
        ("fee", "BODY: 1200 sat"),
        ("fee", "TRANSACTION FEE SCREEN END"),
    ]:
        parser.feed(line, step)
    assert parser.screens == (
        Screen(step="output", kind="CONFIRM", fields={"TITLE": "Output 1", "BODY": "0.1 BTC"}),
        Screen(step="fee", kind="TRANSACTION FEE", fields={"TITLE": "Fee", "BODY": "1200 sat"}),
    )


def test_screen_parser_incomplete_block_and_stray_end_are_not_emitted():
    parser = ScreenParser()
    for line in ["CONFIRM SCREEN END", "CONFIRM SCREEN START", "TITLE: Never closed", "BODY: x"]:
        parser.feed(line, "sign")
    assert parser.screens == ()
    assert parser.in_screen
    assert parser.current is None


# --- recorder --------------------------------------------------------------------------------


class FakeTarget:
    """Returns the given screen hashes, one per wait_stable(); records what the policy pressed."""

    def __init__(self, screens: list[str]):
        self.screens, self.pressed = iter(screens), []

    def choose_orientation(self) -> None:
        self.pressed.append("orientation")

    def wait_stable(self, _settle_s: float) -> str:
        return next(self.screens)

    def lcd_image(self) -> Image.Image:
        return Image.new("RGB", (4, 4))

    def tap(self, side, _pos) -> None:
        self.pressed.append(f"tap {side}")

    def pinch(self) -> None:
        self.pressed.append("pinch")


def test_accepts_a_request_screen_but_leaves_the_idle_screen_alone(tmp_path):
    target = FakeTarget(["lockscreen", "lockscreen", "confirm"])
    rec = DeviceRecorder(target, tmp_path, {"boot"})
    rec.set_step("sign", settle_before=False)
    assert not rec.settle()
    rec.act()  # the setup-time screen between requests: the host's next request may be on its way
    assert target.pressed == ["orientation"]
    assert rec.settle()
    rec.act()
    rec.act()
    rec.act()  # policy exhausted
    assert target.pressed == ["orientation", "tap top", "pinch"]


def recorded(tmp_path: Path, hashes: list[str]) -> DeviceRecorder:
    rec = DeviceRecorder(FakeTarget([hashes[0]]), tmp_path, {"boot"})
    rec.set_step("sign", settle_before=False)
    for h in hashes[1:]:
        rec.capture(h)
    return rec


def test_finish_drops_idle_screens_inside_requests_but_keeps_the_final_frame(tmp_path):
    rec = recorded(tmp_path, ["lock", "confirm", "lock", "home", "fee", "home"])
    kept = rec.finish(tmp_path / "frames.json")
    assert [f.hash for f in kept] == ["lock", "confirm", "fee", "home"]
    assert sorted(p.name for p in tmp_path.glob("*.png")) == sorted(f.file for f in kept)
    on_disk = (tmp_path / "frames.json").read_text()
    assert [RecordedFrame.model_validate(f) for f in __import__("json").loads(on_disk)] == list(
        kept
    )


def test_finish_without_final_idle_keeps_screens_equal_to_the_last(tmp_path):
    rec = recorded(tmp_path, ["lock", "confirm", "lock", "home", "fee", "home"])
    kept = rec.finish(tmp_path / "frames.json", final_is_idle=False)
    assert [f.hash for f in kept] == ["lock", "confirm", "home", "fee", "home"]


def test_set_step_settles_first_so_the_previous_steps_screen_keeps_its_label(tmp_path):
    # The screen the previous step left up appears only on the next wait_stable(): without the
    # settle in set_step it would be filed under the new step.
    rec = DeviceRecorder(FakeTarget(["lock", "pairing code", "confirm"]), tmp_path, {"boot"})
    rec.set_step("pairing", settle_before=False)
    rec.set_step("sign")
    assert rec.settle()
    assert [(f.step, f.hash) for f in rec.frames] == [
        ("boot", "lock"),
        ("pairing", "pairing code"),
        ("sign", "confirm"),
    ]


# --- headless simulator ----------------------------------------------------------------------

FAKE_HEADLESS = """
import sys, time
from pathlib import Path
port = sys.argv[sys.argv.index("--port") + 1]
count = Path(sys.argv[0] + ".count")
n = int(count.read_text()) if count.exists() else 0
count.write_text(str(n + 1))
if n < int(Path(sys.argv[0] + ".fail").read_text()):
    print("ERROR binding", flush=True)
    sys.exit(1)
print("Memory setup success")
print(f"Listening on port {port}", flush=True)
time.sleep(0.5)  # the test labels the step meanwhile
print("CONFIRM SCREEN START", flush=True)
print("TITLE: Address", flush=True)
time.sleep(0.8)  # longer than the quiet period, inside the block
print("BODY: bc1qxyz", flush=True)
print("CONFIRM SCREEN END", flush=True)
time.sleep(60)
"""


def fake_headless(tmp_path: Path, failures: int) -> Path:
    binary = script(tmp_path / "simulator", FAKE_HEADLESS)
    (tmp_path / "simulator.fail").write_text(str(failures))
    return binary


def test_headless_retries_ports_and_drain_waits_out_an_open_screen(tmp_path):
    binary = fake_headless(tmp_path, failures=2)
    with SimulatorDevice(binary, tmp_path / "out") as dev:
        assert (tmp_path / "simulator.count").read_text() == "3"
        dev.set_step("address")
        time.sleep(0.7)  # the screen block has started and pauses longer than quiet_s
        screens = dev.drain_step(quiet_s=0.3, timeout_s=10)
        assert screens == (
            Screen(step="address", kind="CONFIRM", fields={"TITLE": "Address", "BODY": "bc1qxyz"}),
        )
        assert dev.current_screen() == screens[0]
        with pytest.raises(RuntimeError, match="LCD"):
            dev.frame_png()
    log = (tmp_path / "out" / "simulator.log").read_text()
    assert log.count("ERROR binding") == 2
    assert f"Listening on port {dev.port}" in log


def test_headless_gives_up_after_bounded_attempts(tmp_path):
    binary = fake_headless(tmp_path, failures=99)
    with pytest.raises(RuntimeError, match="3 attempt"):
        SimulatorDevice(binary, tmp_path / "out")
    assert (tmp_path / "simulator.count").read_text() == "3"


def test_headless_with_a_fixed_port_tries_once(tmp_path):
    binary = fake_headless(tmp_path, failures=1)
    with pytest.raises(RuntimeError, match="1 attempt"):
        SimulatorDevice(binary, tmp_path / "out", port=45123)


def cached_simulator(name: str) -> Path | None:
    """A simulator from the host's cache; graphical ones must take --port (no fixed 15423)."""
    sims = Settings.from_env().cache_dir / "sims"
    found = sorted(sims.glob(f"*/{name}")) if sims.is_dir() else []
    if name == "simulator-graphical":
        found = [b for b in found if device_mod.takes_port(b, "nova")]
    return found[0] if found else None


@pytest.mark.skipif(cached_simulator("simulator") is None, reason="no cached headless simulator")
def test_real_headless_simulator_listens(tmp_path):
    binary = cached_simulator("simulator")
    assert binary is not None
    with SimulatorDevice(binary, tmp_path) as dev:
        assert dev.current_screen() is None
        assert dev.drain_step(quiet_s=0.2) == ()
        port = dev.port
    assert f"Listening on port {port}" in (tmp_path / "simulator.log").read_text()


# --- graphical simulator ---------------------------------------------------------------------


class FakeXvfb:
    instances: ClassVar[list["FakeXvfb"]] = []

    def __init__(self, _log_path: Path, _timeout_s: float = 10.0):
        self.disp, self.closed = ":99", False
        FakeXvfb.instances.append(self)

    def close(self) -> None:
        self.closed = True


class FakeWindow:
    fail_after: Path | None = None
    instances: ClassVar[list["FakeWindow"]] = []

    def __init__(self, _disp: str):
        self.closed = False
        FakeWindow.instances.append(self)

    def wait_rendered(self, _proc, _timeout_s: float = 10.0) -> None:
        if FakeWindow.fail_after is not None:
            deadline = time.monotonic() + 5
            while not FakeWindow.fail_after.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            raise RuntimeError("simulator window never rendered")

    def lcd_image(self) -> Image.Image:
        return Image.new("RGB", (8, 4), "white")

    def close(self) -> None:
        self.closed = True


FAKE_GRAPHICAL = """
import os, sys, time
from pathlib import Path
if "--help" in sys.argv:
    print(Path(sys.argv[0] + ".help").read_text())
    sys.exit(0)
Path(sys.argv[0] + ".run").write_text(" ".join(sys.argv[1:]) + "\\n" + str(os.getpid()))
time.sleep(60)
"""


@pytest.fixture
def fake_x11(monkeypatch):
    FakeXvfb.instances, FakeWindow.instances, FakeWindow.fail_after = [], [], None
    monkeypatch.setattr(device_mod, "XvfbDisplay", FakeXvfb)
    monkeypatch.setattr(device_mod, "X11Window", FakeWindow)
    monkeypatch.setattr(device_mod.GraphicalSimulator, "choose_orientation", lambda _self: None)


def fake_graphical(tmp_path: Path, help_text: str) -> Path:
    binary = script(tmp_path / "simulator-graphical", FAKE_GRAPHICAL)
    (tmp_path / "simulator-graphical.help").write_text(help_text)
    return binary


def run_info(binary: Path) -> tuple[str, int]:
    args, pid = Path(str(binary) + ".run").read_text().splitlines()
    return args, int(pid)


@pytest.mark.usefixtures("fake_x11")
def test_graphical_startup_failure_cleans_up_everything(tmp_path):
    binary = fake_graphical(tmp_path, "--preseed --port")
    FakeWindow.fail_after = Path(str(binary) + ".run")
    with pytest.raises(RuntimeError, match="never rendered"):
        SimulatorDevice(binary, tmp_path / "out", kind="graphical")
    _, pid = run_info(binary)
    assert not pid_alive(pid)
    assert FakeXvfb.instances[0].closed
    assert FakeWindow.instances[0].closed
    assert not (tmp_path / "out" / "fake-memory").exists()


def wait_for_run(binary: Path) -> tuple[str, int]:
    deadline = time.monotonic() + 5
    while not Path(str(binary) + ".run").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return run_info(binary)


@pytest.mark.usefixtures("fake_x11")
def test_graphical_bb03_never_gets_a_port_argument(tmp_path):
    binary = fake_graphical(tmp_path, "--preseed --port")
    dev = SimulatorDevice(binary, tmp_path / "out", kind="graphical", product="bb03")
    try:
        args, pid = wait_for_run(binary)
        assert args == "--preseed"
        assert dev.port == DEFAULT_SIM_PORT
        assert dev.frame_png().startswith(b"\x89PNG")
    finally:
        dev.close()
        dev.close()  # idempotent
    assert not pid_alive(pid)
    assert FakeXvfb.instances[0].closed


@pytest.mark.usefixtures("fake_x11")
def test_graphical_passes_a_free_port_when_supported(tmp_path):
    binary = fake_graphical(tmp_path, "Options: --preseed --port <PORT>")
    with SimulatorDevice(binary, tmp_path / "out", kind="graphical") as dev:
        args, _ = wait_for_run(binary)
        assert args == f"--preseed --port {dev.port}"
        assert dev.port != DEFAULT_SIM_PORT


@pytest.mark.usefixtures("fake_x11")
def test_graphical_without_port_support_rejects_another_port(tmp_path):
    binary = fake_graphical(tmp_path, "--preseed")
    with pytest.raises(ValueError, match="always listens"):
        SimulatorDevice(binary, tmp_path / "out", kind="graphical", port=4000)
    assert FakeXvfb.instances[0].closed


@pytest.mark.skipif(
    cached_simulator("simulator-graphical") is None or shutil.which("Xvfb") is None,
    reason="no cached graphical simulator or Xvfb",
)
def test_real_graphical_simulator_renders_a_frame(tmp_path):
    binary = cached_simulator("simulator-graphical")
    assert binary is not None
    with SimulatorDevice(binary, tmp_path, kind="graphical") as dev:
        rec = DeviceRecorder(dev.target, tmp_path / "frames", {"boot"})
        assert rec.frames[0].step == "boot"
        assert dev.frame_png().startswith(b"\x89PNG")


# --- driver ----------------------------------------------------------------------------------

FAKE_DRIVER = """
import json, os, sys, time
Path_scenario, addr = sys.argv[1], sys.argv[2]
if os.environ.get("SLEEP"):
    time.sleep(60)
print(json.dumps({"event": "pairing-code", "code": None}), flush=True)
for step in ("pairing", "addr"):
    print(json.dumps({"event": "step-start", "step": step}), flush=True)
    if os.environ.get("E2E_HANDSHAKE") == "1":
        assert sys.stdin.readline() == "go\\n"
    print(json.dumps({"event": "step-end", "step": step, "result": {"address": addr}}), flush=True)
print("thread 'main' panicked: not an event", flush=True)
print(json.dumps({"event": "done", "ok": True}), flush=True)
"""


@pytest.fixture
def fake_driver(tmp_path, monkeypatch):
    binary = script(tmp_path / "bitbox-e2e-driver", FAKE_DRIVER)
    monkeypatch.setattr(driver_exec, "ensure_driver_binary", lambda *_a, **_k: binary)
    return binary


@pytest.mark.usefixtures("fake_driver")
def test_run_driver_parses_typed_events_and_releases_each_step(tmp_path):
    released: list[str] = []
    scenario = tmp_path / "scenario.json"
    scenario.write_text('{"steps": []}')
    opts = driver_exec.DriverRunOptions(on_step_start=released.append)
    res = driver_exec.run_driver(
        Settings.from_env(), scenario, 4242, out_dir=tmp_path / "out", options=opts
    )
    assert released == ["pairing", "addr"]
    assert res.ok
    assert res.unparsed == ("thread 'main' panicked: not an event",)
    assert isinstance(res.events[1], StepStartEvent)
    assert isinstance(res.events[2], StepEndOkEvent)
    assert res.events[2].result.model_dump() == {"address": "127.0.0.1:4242"}
    assert isinstance(res.events[-1], DoneEvent)
    lines = (tmp_path / "out" / "driver.jsonl").read_text().splitlines()
    assert len(lines) == 6
    assert lines[-1] == '{"event":"done","ok":true}'


def test_run_driver_times_out(tmp_path, monkeypatch):
    sleepy = script(tmp_path / "sleepy", "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(driver_exec, "ensure_driver_binary", lambda *_a, **_k: sleepy)
    t0 = time.monotonic()
    res = driver_exec.run_driver(
        Settings.from_env(),
        DriverScenario(steps=()),
        1,
        out_dir=tmp_path / "out",
        options=driver_exec.DriverRunOptions(timeout_s=0.5),
    )
    assert time.monotonic() - t0 < 10
    assert res.timed_out and not res.ok
    assert (tmp_path / "out" / "scenario.json").read_text().startswith("{")


CRASHING_DRIVER = """
import json, os, sys
print(json.dumps({"event": "step-start", "step": "pairing"}), flush=True)
os.close(0)
sys.exit(3)
"""


def test_run_driver_reports_a_driver_that_dies_mid_handshake(tmp_path, monkeypatch):
    crashing = script(tmp_path / "crashing", CRASHING_DRIVER)
    monkeypatch.setattr(driver_exec, "ensure_driver_binary", lambda *_a, **_k: crashing)

    def wait_for_exit(_step: str) -> None:
        time.sleep(0.3)  # the driver has closed stdin and exited by the time we answer

    res = driver_exec.run_driver(
        Settings.from_env(),
        DriverScenario(steps=()),
        1,
        out_dir=tmp_path / "out",
        options=driver_exec.DriverRunOptions(on_step_start=wait_for_exit),
    )
    assert res.returncode == 3 and not res.ok
    assert [type(e) for e in res.events] == [StepStartEvent]
    assert (tmp_path / "out" / "driver.jsonl").read_text().count("\n") == 1


def test_cargo_patch_points_bitbox_api_at_the_checkout(tmp_path):
    argv = driver_exec.cargo_build_argv(tmp_path / "Cargo.toml", tmp_path / "t", tmp_path / "api")
    i = argv.index("--config")
    assert argv[i + 1] == (
        'patch."https://github.com/BitBoxSwiss/bitbox-api-rs.git"'
        f'.bitbox-api.path="{(tmp_path / "api").resolve()}"'
    )
    assert "--locked" not in argv
    assert "--locked" in driver_exec.cargo_build_argv(tmp_path / "Cargo.toml", tmp_path, None)


FAKE_CARGO = """
import sys
from pathlib import Path
args = sys.argv[1:]
log = Path(__file__).with_name("cargo.calls")
log.write_text((log.read_text() if log.exists() else "") + " ".join(args) + "\\n")
target = Path(args[args.index("--target-dir") + 1]) / "release"
target.mkdir(parents=True, exist_ok=True)
(target / "bitbox-e2e-driver").write_text(args[args.index("--manifest-path") + 1])
"""


def test_driver_builds_are_cached_and_patched_builds_use_staged_sources(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script(bindir / "cargo", FAKE_CARGO)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    src = tmp_path / "e2e" / "driver"
    (src / "src").mkdir(parents=True)
    for name, text in [("Cargo.toml", "[package]"), ("Cargo.lock", "# lock"), ("src/main.rs", "")]:
        (src / name).write_text(text)
    settings = Settings.from_env().model_copy(
        update={
            "e2e_dir": tmp_path / "e2e",
            "cache_dir": tmp_path / "cache",
            "cargo_target_dir": None,
        }
    )
    first = driver_exec.ensure_driver_binary(settings)
    assert driver_exec.ensure_driver_binary(settings) == first
    calls = (bindir / "cargo.calls").read_text().splitlines()
    assert len(calls) == 1
    assert f"--target-dir {tmp_path / 'cache' / 'cargo-target'}" in calls[0]
    assert first.read_text() == str(src / "Cargo.toml")

    patched = driver_exec.ensure_driver_binary(settings, api_rs_dir=tmp_path / "api-rs")
    staged = Path(patched.read_text())
    assert staged != src / "Cargo.toml"
    assert staged.read_text() == "[package]"
    assert (staged.parent / "src" / "main.rs").exists()
    assert patched != first and first.exists()
    assert not list(patched.parent.glob(".*.tmp"))


def test_drain_never_returns_inside_an_unfinished_screen(tmp_path):
    binary = script(
        tmp_path / "simulator",
        """
        import sys, time
        print("Listening on port", sys.argv[-1], flush=True)
        print("CONFIRM SCREEN START", flush=True)
        print("TITLE: stuck", flush=True)
        time.sleep(60)
        """,
    )
    with SimulatorDevice(binary, tmp_path / "out") as dev:
        time.sleep(0.2)
        with pytest.raises(TimeoutError):
            dev.drain_step(quiet_s=0.05, timeout_s=0.5)
