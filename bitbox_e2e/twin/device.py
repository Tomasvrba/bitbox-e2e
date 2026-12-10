"""The device twin: a BitBox simulator, headless (text screens) or graphical (LCD frames).

headless: the C simulator auto-accepts everything and prints every screen as text.
graphical: simulator-graphical on its own Xvfb, driven by XTest, read back as LCD frames.
"""

import shutil
import socket
import subprocess
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import IO

from PIL import Image

from bitbox_e2e.domain import Screen
from bitbox_e2e.domain.models import Product
from bitbox_e2e.twin._proc import end_process, env_argv, free_port, stop_process
from bitbox_e2e.twin.driver_exec import run_driver
from bitbox_e2e.twin.protocols import SimulatorKind
from bitbox_e2e.twin.recorder import DeviceRecorder
from bitbox_e2e.twin.screen import ScreenParser, parse_screens
from bitbox_e2e.twin.x11 import Side, X11Window, XvfbDisplay

__all__ = [
    "DEFAULT_SIM_PORT",
    "DeviceRecorder",
    "GraphicalSimulator",
    "SimulatorDevice",
    "parse_screens",
    "run_driver",
]

# Where simulators without --port listen (and simulator-graphical for bb03 always).
DEFAULT_SIM_PORT = 15423
PORT_ATTEMPTS = 3


class GraphicalSimulator:
    """A running simulator-graphical as the recorder's GraphicalTarget."""

    def __init__(self, window: X11Window, proc: "subprocess.Popen[bytes]", port: int) -> None:
        self._window, self._proc, self.port = window, proc, port
        self._oriented = False

    def accepting(self) -> bool:
        """Whether the simulator keeps a client: until its startup task (orientation, logo) is
        done it accepts TCP connections and drops them right away."""
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1) as s:
                s.settimeout(0.3)
                return s.recv(1) != b""
        except TimeoutError:
            return True
        except OSError:
            return False

    def choose_orientation(self, timeout_s: float = 30.0) -> None:
        """Taps "Tap this side" at the bottom until the simulator accepts clients. Taps are
        ignored while the intro animation runs, so one tap at a fixed time is not enough; the
        accept policy must not run here, its top tap means upside down. Idempotent."""
        deadline = time.monotonic() + timeout_s
        while not self._oriented and time.monotonic() < deadline and self._proc.poll() is None:
            self._window.tap("bottom", 128)
            if self.accepting():
                time.sleep(0.1)  # let the simulator see the probe's disconnect
                self._oriented = True
        if not self._oriented:
            raise RuntimeError("simulator never finished startup (orientation screen)")

    def wait_stable(self, settle_s: float = 0.4, timeout_s: float = 10.0) -> str:
        """Waits until the LCD stops changing (animations, scrolling text); returns its hash."""
        deadline = time.monotonic() + timeout_s
        last, since = self._window.lcd_hash(), time.monotonic()
        while time.monotonic() < deadline:
            time.sleep(0.03)
            h = self._window.lcd_hash()
            if h != last:
                last, since = h, time.monotonic()
            elif time.monotonic() - since >= settle_s:
                break
        return last

    def lcd_image(self) -> Image.Image:
        return self._window.lcd_image()

    def tap(self, side: Side, pos: int) -> None:
        self._window.tap(side, pos)

    def pinch(self) -> None:
        self._window.pinch()


def takes_port(binary: Path, product: Product) -> bool:
    """Whether this simulator-graphical has --port (firmware before a540c993b always binds
    15423, and bb03 hardcodes it)."""
    if product == "bb03":
        return False
    try:
        r = subprocess.run(
            [str(binary), "--help"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "--port" in r.stdout


class SimulatorDevice:
    """A DeviceTwin. Use as a context manager or call close(); close() is idempotent."""

    def __init__(
        self,
        binary: Path,
        out_dir: Path,
        *,
        kind: SimulatorKind = "headless",
        product: Product = "nova",
        port: int | None = None,
    ) -> None:
        self.kind: SimulatorKind = kind
        self.product: Product = product
        self._binary, self._out = binary, out_dir
        self._proc: subprocess.Popen[bytes] | subprocess.Popen[str] | None = None
        self._text_log: IO[str] | None = None
        self._bin_log: IO[bytes] | None = None
        self._xvfb: XvfbDisplay | None = None
        self._window: X11Window | None = None
        self._graphical: GraphicalSimulator | None = None
        self._pump_thread: threading.Thread | None = None
        self._cond = threading.Condition(threading.Lock())
        self._parser = ScreenParser()
        self._step = "boot"
        self._last_line = time.monotonic()
        self._eof = False
        self._port = port or DEFAULT_SIM_PORT
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            if kind == "headless":
                self._start_headless(port)
            else:
                self._start_graphical(port)
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> "SimulatorDevice":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def port(self) -> int:
        return self._port

    @property
    def target(self) -> GraphicalSimulator:
        if self._graphical is None:
            raise RuntimeError("only the graphical simulator has an LCD to drive")
        return self._graphical

    # --- headless ---------------------------------------------------------------------------

    def _spawn_headless(self, port: int) -> "tuple[subprocess.Popen[str], str]":
        argv = ["stdbuf", "-oL", str(self._binary), "--port", str(port)]
        proc = subprocess.Popen(
            env_argv(argv, unset=["FAKE_MEMORY_FILEPATH"]),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        watchdog = threading.Timer(20.0, proc.kill)
        watchdog.start()
        line = ""
        stdout: IO[str] | None = proc.stdout
        try:
            for raw in stdout or ():
                line = raw.rstrip("\n")
                self._write_log(line)
                if line.startswith(("Listening on port", "ERROR binding")):
                    break
        finally:
            watchdog.cancel()
        return proc, line

    def _start_headless(self, port: int | None) -> None:
        """Each run gets its own port. Another process can take it before the simulator binds;
        then the simulator says so and exits, and we try another, a bounded number of times."""
        self._text_log = (self._out / "simulator.log").open("w")
        attempts = 1 if port is not None else PORT_ATTEMPTS
        for _ in range(attempts):
            self._port = port or free_port()
            proc, line = self._spawn_headless(self._port)
            if line.startswith("Listening on port"):
                self._proc = proc
                self._pump_thread = threading.Thread(target=self._pump, args=(proc,), daemon=True)
                self._pump_thread.start()
                return
            stop_process(proc)
        raise RuntimeError(f"headless simulator did not listen after {attempts} attempt(s)")

    def _write_log(self, line: str) -> None:
        if self._text_log is not None and not self._text_log.closed:
            _ = self._text_log.write(f"{line}\n")

    def _pump(self, proc: "subprocess.Popen[str]") -> None:
        stdout: IO[str] | None = proc.stdout
        for raw in stdout or ():
            with self._cond:
                line = raw.rstrip("\n")
                self._write_log(line)
                self._parser.feed(line, self._step)
                self._last_line = time.monotonic()
                self._cond.notify_all()
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def set_step(self, step: str) -> None:
        """Labels screens printed from now on."""
        with self._cond:
            self._step = step

    def drain_step(self, quiet_s: float = 0.3, timeout_s: float = 10.0) -> tuple[Screen, ...]:
        """Waits until the simulator has been quiet for `quiet_s` outside a screen block, so
        everything the last request printed is parsed. Never returns mid-block."""
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while not self._eof:
                quiet_for = time.monotonic() - self._last_line
                if quiet_for >= quiet_s and not self._parser.in_screen:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"simulator output did not settle in {timeout_s}s")
                _ = self._cond.wait(
                    max(0.01, min(quiet_s - quiet_for, deadline - time.monotonic()))
                )
            return self._parser.screens

    def screens(self) -> tuple[Screen, ...]:
        with self._cond:
            return self._parser.screens

    def current_screen(self) -> Screen | None:
        with self._cond:
            return self._parser.current

    # --- graphical --------------------------------------------------------------------------

    def _start_graphical(self, port: int | None) -> None:
        memdir = self._out / "fake-memory"
        shutil.rmtree(memdir, ignore_errors=True)
        memdir.mkdir()
        self._xvfb = XvfbDisplay(self._out / "xvfb.log")
        if takes_port(self._binary, self.product):
            self._port = port or free_port()
            port_args = ["--port", str(self._port)]
        elif port not in (None, DEFAULT_SIM_PORT):
            raise ValueError(f"this simulator always listens on {DEFAULT_SIM_PORT}, not {port}")
        else:
            port_args = []
        env = {"DISPLAY": self._xvfb.disp, "FAKE_MEMORY_FILEPATH": str(memdir / "fm")}
        self._bin_log = log = (self._out / "simulator.log").open("wb")
        proc = subprocess.Popen(
            env_argv([str(self._binary), "--preseed", *port_args], env), stdout=log, stderr=log
        )
        self._proc = proc
        self._window = X11Window(self._xvfb.disp)
        self._window.wait_rendered(proc)
        self._graphical = GraphicalSimulator(self._window, proc, self._port)
        self._graphical.choose_orientation()

    def frame_png(self) -> bytes:
        buf = BytesIO()
        self.target.lcd_image().save(buf, format="PNG")
        return buf.getvalue()

    def close(self) -> None:
        # The pump must reach EOF before its stdout and the log it writes to are closed.
        proc, self._proc = self._proc, None
        end_process(proc)
        if self._pump_thread is not None:
            self._pump_thread.join(2.0)
            self._pump_thread = None
        stop_process(proc)
        if self._window is not None:
            self._window.close()
            self._window = None
        if self._xvfb is not None:
            self._xvfb.close()
            self._xvfb = None
        with self._cond:
            for log in (self._text_log, self._bin_log):
                if log is not None:
                    log.close()
        shutil.rmtree(self._out / "fake-memory", ignore_errors=True)
