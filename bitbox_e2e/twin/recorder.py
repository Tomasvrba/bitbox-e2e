"""The device policy every graphical run shares: record each new stable LCD screen, and advance
the device by accepting whatever it asks.

Policy for a screen that stays unchanged: tap the top-right control (accept/next), then the
hold-to-confirm gesture. Never top-left, which rejects.
"""

import json
import re
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Protocol

from PIL import Image

from bitbox_e2e.domain import StrictModel
from bitbox_e2e.twin.x11 import Side

__all__ = ["DeviceRecorder", "FrameRecorder", "GraphicalTarget", "RecordedFrame"]


class GraphicalTarget(Protocol):
    """What the recorder needs from a graphical simulator."""

    # Finishes the orientation screen; returns once the simulator accepts clients.
    def choose_orientation(self) -> None: ...

    # Waits until the LCD stops changing and returns its hash.
    def wait_stable(self, settle_s: float) -> str: ...

    def lcd_image(self) -> Image.Image: ...

    def tap(self, side: Side, pos: int) -> None: ...

    def pinch(self) -> None: ...


class RecordedFrame(StrictModel):
    file: str
    step: str
    hash: str


def _slug(step: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", step.lower())


class DeviceRecorder:
    """Finishes the orientation screen, then saves every new stable LCD screen to `out` as a PNG
    labelled with the current step. `setup_steps` come before the requests under test (unlock,
    a random pairing code, idle screens); `prefix` goes in front of file names in the list."""

    def __init__(
        self, target: GraphicalTarget, out: Path, setup_steps: Collection[str], prefix: str = ""
    ) -> None:
        self._target, self._out, self._prefix = target, out, prefix
        self._setup_steps = frozenset(setup_steps)
        self._frames: list[RecordedFrame] = []
        self._step = "boot"
        self._last: str | None = None
        self._tried = 0
        self._actions: tuple[Callable[[], None], ...] = (
            lambda: target.tap("top", 255),
            target.pinch,
        )
        out.mkdir(parents=True, exist_ok=True)
        target.choose_orientation()
        self.capture(target.wait_stable(0.4))

    @property
    def step(self) -> str:
        return self._step

    @property
    def frames(self) -> tuple[RecordedFrame, ...]:
        return tuple(self._frames)

    def capture(self, lcd_hash: str) -> None:
        name = f"{len(self._frames):02d}-{_slug(self._step)}.png"
        self._target.lcd_image().save(self._out / name)
        self._frames.append(RecordedFrame(file=self._prefix + name, step=self._step, hash=lcd_hash))
        self._last, self._tried = lcd_hash, 0

    def settle(self, settle_s: float = 0.5) -> bool:
        """Waits for a stable screen and captures it if it is new; returns whether it was. A new
        screen gets a full settle period before act(): some take input only after they have
        been up a while, e.g. the password entry ignores an immediate tap."""
        h = self._target.wait_stable(settle_s)
        if h == self._last:
            return False
        self.capture(h)
        return True

    def set_step(self, step: str, *, settle_before: bool = True, settle_s: float = 0.5) -> None:
        """Labels frames from now on with `step`. Settles first, so a screen the previous step
        left up is filed under that step, not the new one."""
        if settle_before:
            _ = self.settle(settle_s)
        self._step = step

    def _on_idle_screen(self) -> bool:
        return self._step not in self._setup_steps and any(
            f.hash == self._last for f in self._frames if f.step in self._setup_steps
        )

    def act(self) -> None:
        """The policy's next action on the current, unchanged screen. Not on the idle screen
        between requests: the host's next request can land while the pinch is held, and its
        release then accepts that request's first screen before it was captured."""
        if self._tried < len(self._actions) and not self._on_idle_screen():
            self._actions[self._tried]()
            self._tried += 1
        else:
            time.sleep(0.1)  # waiting on the host, or nothing we know how to press

    def finish(self, frames_json: Path, *, final_is_idle: bool = True) -> tuple[RecordedFrame, ...]:
        """Drops idle screens inside request steps, writes and returns the frame list. Between
        two requests the device shows its idle screen for as long as the host takes, so whether
        a step captures it is a race. Idle means seen during setup and, with final_is_idle, the
        screen the run ended on; the final frame itself stays."""
        frames = self._frames
        idle = {f.hash for f in frames if f.step in self._setup_steps}
        if final_is_idle and frames:
            idle.add(frames[-1].hash)
        keep: list[RecordedFrame] = []
        for i, f in enumerate(frames):
            is_final = final_is_idle and i == len(frames) - 1
            if f.step in self._setup_steps or f.hash not in idle or is_final:
                keep.append(f)
            else:
                (self._out / Path(f.file).name).unlink(missing_ok=True)
        _ = frames_json.write_text(json.dumps([f.model_dump() for f in keep], indent=2))
        return tuple(keep)


FrameRecorder = DeviceRecorder
