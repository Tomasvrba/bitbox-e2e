"""Xvfb and the graphical simulator's window, driven with XTest and read back with GetImage.

The simulator is a winit/OpenGL window that reacts only to pointer *position*: the cursor
entering the top/bottom slider strip is a touch, leaving it is a release. Geometry mirrors the
constants at the top of bitbox02-firmware's test/simulator-graphical/src/main.rs; change them
together. python-xlib's replies are untyped, so every Xlib call stays in this module.
"""

import hashlib
import os
import select
import subprocess
import time
from pathlib import Path
from typing import IO, Literal

from PIL import Image, ImageOps
from Xlib import X
from Xlib import display as xdisplay
from Xlib.ext import xtest
from Xlib.xobject.drawable import Window

from bitbox_e2e.twin._proc import stop_process

__all__ = [
    "BOTTOM_Y",
    "IDLE",
    "LCD_BOX",
    "MARGIN",
    "PADDING_LEFT",
    "PADDING_RIGHT",
    "PADDING_TOP_BOTTOM",
    "PINCH",
    "SCREEN_H",
    "SCREEN_W",
    "TOP_Y",
    "WIN_H",
    "WIN_W",
    "Side",
    "X11Window",
    "XvfbDisplay",
    "slider_x",
]

MARGIN = 20
PADDING_TOP_BOTTOM = 22
PADDING_LEFT = 60
PADDING_RIGHT = 35
SCREEN_W = 128
SCREEN_H = 64
WIN_W = 2 * MARGIN + PADDING_LEFT + SCREEN_W + PADDING_RIGHT
WIN_H = 2 * MARGIN + 2 * PADDING_TOP_BOTTOM + SCREEN_H
# The device display inside the window.
LCD_BOX = (
    MARGIN + PADDING_LEFT,
    MARGIN + PADDING_TOP_BOTTOM,
    MARGIN + PADDING_LEFT + SCREEN_W,
    MARGIN + PADDING_TOP_BOTTOM + SCREEN_H,
)
TOP_Y = MARGIN * 3 // 4  # inside [MARGIN/2, MARGIN)
BOTTOM_Y = WIN_H - MARGIN * 3 // 4  # inside [H-MARGIN, H-MARGIN/2)
IDLE = (WIN_W // 2, WIN_H // 2)  # over the screen, touches nothing
# Right of the device, vertically in the middle third of the LCD: both sliders at 255.
PINCH = (WIN_W - PADDING_RIGHT // 3, MARGIN + PADDING_TOP_BOTTOM + SCREEN_H // 2)

Side = Literal["top", "bottom"]


def slider_x(pos: int) -> int:
    """Window x for a slider position 0..255 (inverse of the simulator's mapping)."""
    span = SCREEN_W + PADDING_LEFT // 2 + PADDING_RIGHT
    return MARGIN + PADDING_LEFT // 2 + (pos * span + 254) // 255


def _read_display_number(fd: int, timeout_s: float) -> bytes:
    got, deadline = b"", time.monotonic() + timeout_s
    while not got.endswith(b"\n"):
        ready, _, _ = select.select([fd], [], [], max(0.0, deadline - time.monotonic()))
        if not ready:
            break
        chunk = os.read(fd, 16)
        if not chunk:
            break  # Xvfb exited
        got += chunk
    return got


class XvfbDisplay:
    """Xvfb on a display it picks itself (-displayfd): the first one without a lock file, so
    concurrent runs never collide. It writes the number once it accepts clients; a socket file
    left by a dead server can't pass for that. `disp` is ":<n>"."""

    def __init__(self, log_path: Path, timeout_s: float = 10.0) -> None:
        self._log: IO[bytes] = log_path.open("wb")
        self._proc: subprocess.Popen[bytes] | None = None
        try:
            number = self._start(timeout_s)
        except BaseException:
            self.close()
            raise
        if number is None:
            self.close()
            raise RuntimeError(f"Xvfb did not start, see {log_path}")
        self.disp = f":{number}"

    def _start(self, timeout_s: float) -> str | None:
        r, w = os.pipe()
        try:
            self._proc = subprocess.Popen(
                ["Xvfb", "-displayfd", str(w), "-screen", "0", "640x480x24", "-nolisten", "tcp"],
                stdout=self._log,
                stderr=self._log,
                pass_fds=(w,),
            )
            os.close(w)
            w = -1
            got = _read_display_number(r, timeout_s).decode().strip()
        finally:
            os.close(r)
            if w >= 0:
                os.close(w)
        return got if got.isdigit() else None

    def close(self) -> None:
        stop_process(self._proc)
        self._proc = None
        self._log.close()


def _reply_attr(reply: object, name: str) -> object:
    # python-xlib builds reply fields at run time; its stubs type them as Any.
    value: object = getattr(reply, name)  # pyright: ignore[reportAny]
    return value


class X11Window:
    """The simulator's window on display `disp`. Without a window manager it sits at the root
    origin, so window coordinates are root coordinates."""

    def __init__(self, disp: str) -> None:
        self._d = xdisplay.Display(disp)
        root = _reply_attr(self._d.screen(), "root")
        if not isinstance(root, Window):
            self._d.close()
            raise TypeError(f"no root window on {disp}")
        self._root = root
        self.move(*IDLE)

    def close(self) -> None:
        self._d.close()

    def has_window(self) -> bool:
        return bool(_reply_attr(self._root.query_tree(), "children"))

    def wait_rendered(self, proc: "subprocess.Popen[bytes]", timeout_s: float = 10.0) -> None:
        """Until the window exists and shows something other than black."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"simulator-graphical exited with {proc.returncode}")
            if self.has_window() and self.window_image().getextrema() != ((0, 0),) * 3:
                return
            time.sleep(0.05)
        raise RuntimeError("simulator window never rendered")

    def window_image(self) -> Image.Image:
        reply = self._root.get_image(0, 0, WIN_W, WIN_H, X.ZPixmap, 0xFFFFFFFF)
        data = _reply_attr(reply, "data")
        if not isinstance(data, bytes):
            raise TypeError("GetImage returned no pixel data")
        return Image.frombytes("RGB", (WIN_W, WIN_H), data, "raw", "BGRX")

    def lcd_image(self, scale: int = 4) -> Image.Image:
        return ImageOps.scale(self.window_image().crop(LCD_BOX), scale, Image.Resampling.NEAREST)

    def lcd_hash(self) -> str:
        """Screen identity. The last LCD row is the animated scroll-position hint on scrollable
        screens, so it is left out; otherwise those screens never look stable."""
        x0, y0, x1, y1 = LCD_BOX
        return hashlib.sha256(self.window_image().crop((x0, y0, x1, y1 - 1)).tobytes()).hexdigest()

    def move(self, x: int, y: int) -> None:
        xtest.fake_input(self._d, X.MotionNotify, x=x, y=y)
        self._d.sync()

    def tap(self, side: Side = "bottom", pos: int = 255, hold_s: float = 0.08) -> None:
        y, release_y = (BOTTOM_Y, WIN_H - 2) if side == "bottom" else (TOP_Y, 2)
        self.move(slider_x(pos), y)
        time.sleep(hold_s)
        self.move(slider_x(pos), release_y)
        time.sleep(0.05)
        self.move(*IDLE)

    def pinch(self, max_s: float = 20.0) -> None:
        """Touch both sliders at their right end (the simulator's pinch hitbox) until the screen
        settles: released once it has been still for 0.3s after changing (a hold-to-confirm
        animates until it fires, at a frame-rate dependent speed, so no fixed hold time fits a
        loaded machine), or for 1s if it never changed. The release is also a tap at 255 on both
        sliders, delivered to whatever screen is up by then."""
        start = last = self.lcd_hash()
        self.move(*PINCH)
        t0 = since = time.monotonic()
        while time.monotonic() - t0 < max_s:
            time.sleep(0.03)
            h = self.lcd_hash()
            if h != last:
                last, since = h, time.monotonic()
            elif time.monotonic() - since >= (1.0 if last == start else 0.3):
                break
        self.move(*IDLE)
