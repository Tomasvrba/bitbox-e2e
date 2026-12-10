"""Parses the `<KIND> SCREEN START ... END` blocks the headless simulator prints."""

import re

from bitbox_e2e.domain import Screen

__all__ = ["ScreenParser", "parse_screens"]

_SCREEN_START = re.compile(r"^(.*) SCREEN START$")
_SCREEN_END = re.compile(r"^(.*) SCREEN END$")
_FIELD = re.compile(r"^([A-Z]+): ?(.*)$")


class ScreenParser:
    """Feed it the simulator's output line by line. A field runs until the next `NAME:` line, so
    multi-line values (long addresses) keep their line breaks. Lines outside a block are noise."""

    def __init__(self) -> None:
        self._screens: list[Screen] = []
        self._kind: str | None = None
        self._step = ""
        self._fields: dict[str, str] = {}
        self._field: str | None = None

    @property
    def screens(self) -> tuple[Screen, ...]:
        return tuple(self._screens)

    @property
    def current(self) -> Screen | None:
        """The last complete screen; None until the first one ends."""
        return self._screens[-1] if self._screens else None

    @property
    def in_screen(self) -> bool:
        """Inside a block that has not ended yet: more of the same screen is on its way."""
        return self._kind is not None

    def feed(self, line: str, step: str) -> None:
        if m := _SCREEN_START.match(line):
            self._kind, self._step, self._fields, self._field = m.group(1), step, {}, None
        elif self._kind is not None and _SCREEN_END.match(line):
            self._screens.append(Screen(step=self._step, kind=self._kind, fields=self._fields))
            self._kind = None
        elif self._kind is not None:
            if m := _FIELD.match(line):
                self._field = name = m.group(1)
                self._fields[name] = m.group(2)
            elif self._field is not None:
                self._fields[self._field] += "\n" + line


def parse_screens(log_text: str, *, step: str = "device") -> tuple[Screen, ...]:
    """Every complete screen in a simulator log, all labelled `step`."""
    parser = ScreenParser()
    for line in log_text.splitlines():
        parser.feed(line, step)
    return parser.screens
