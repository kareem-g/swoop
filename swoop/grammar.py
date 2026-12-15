"""The one-command-per-line grammar the planner speaks.

Lines (coordinates are screenshot pixels):
  move X Y
  click X Y [left|right|middle] [xN]
  double X Y
  drag X1 Y1 X2 Y2
  scroll X Y DX DY
  type "text"
  press KEY[+KEY...]
  hold KEY | release KEY | hold mouse | release mouse
  wait MS                (wait up to MS; returns early on change)
  inspect X Y W H
  say "..."
  done "..."
  task add "..." | task activate N | task done [N]
  note "..."
  press #N | type #N "..." | focus #N     (accessibility element N)
  open "App Name"                         (launch a desktop app)
Blank lines and lines starting with # are ignored (but "#N" after a verb
is an element reference, handled before comment stripping).
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field


@dataclass
class Command:
    verb: str
    args: list = field(default_factory=list)   # ints / strs, verb-specific
    raw: str = ""

    @property
    def is_pointer(self) -> bool:
        return self.verb in ("move", "click", "double", "drag", "scroll")

    @property
    def point(self) -> tuple[int, int] | None:
        if self.verb in ("move", "click", "double", "scroll", "inspect"):
            return (int(self.args[0]), int(self.args[1]))
        if self.verb == "drag":
            return (int(self.args[2]), int(self.args[3]))
        return None

    def describe(self) -> str:
        return self.raw or self.verb


class ParseError(ValueError):
    pass


_INT = re.compile(r"^-?\d+$")
_ELEM = re.compile(r"^#(\d+)$")


def _ints(tokens: list[str], n: int, raw: str) -> list[int]:
    if len(tokens) < n or not all(_INT.match(t) for t in tokens[:n]):
        raise ParseError(f"expected {n} integers: {raw!r}")
    return [int(t) for t in tokens[:n]]


def parse_line(line: str) -> Command | None:
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None
    # Strip a leading list marker / code fence the model may add.
    raw = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", raw)
    raw = raw.strip("`").strip()
    if not raw:
        return None
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise ParseError(f"unbalanced quotes: {raw!r}") from exc
    if not tokens:
        return None
    verb = tokens[0].lower()
    rest = tokens[1:]

    if verb == "move":
        return Command("move", _ints(rest, 2, raw), raw)
    if verb == "click":
        xy = _ints(rest, 2, raw)
        button, count = "left", 1
        for tok in rest[2:]:
            low = tok.lower()
            if low in ("left", "right", "middle"):
                button = low
            elif re.fullmatch(r"x\d+", low):
                count = max(1, min(5, int(low[1:])))
            else:
                raise ParseError(f"bad click option {tok!r}: {raw!r}")
        return Command("click", [*xy, button, count], raw)
    if verb == "double":
        return Command("double", _ints(rest, 2, raw), raw)
    if verb == "drag":
        return Command("drag", _ints(rest, 4, raw), raw)
    if verb == "scroll":
        return Command("scroll", _ints(rest, 4, raw), raw)
    if verb == "inspect":
        return Command("inspect", _ints(rest, 4, raw), raw)
    if verb == "wait":
        ms = _ints(rest, 1, raw)[0]
        return Command("wait", [max(0, min(ms, 30_000))], raw)
    if verb == "type":
        if rest and _ELEM.match(rest[0]):
            if len(rest) < 2:
                raise ParseError(f"type #N needs text: {raw!r}")
            return Command("type_elem",
                           [int(_ELEM.match(rest[0]).group(1)),
                            " ".join(rest[1:])], raw)
        if not rest:
            raise ParseError(f"type needs text: {raw!r}")
        text = " ".join(rest).replace("\\n", "\n").replace("\\t", "\t")
        return Command("type", [text], raw)
    if verb in ("say", "done", "note", "open"):
        if verb == "open" and not rest:
            raise ParseError(f"open needs an app name: {raw!r}")
        return Command(verb, [" ".join(rest)], raw)
    if verb == "press":
        if rest and _ELEM.match(rest[0]):
            return Command("press_elem",
                           [int(_ELEM.match(rest[0]).group(1))], raw)
        if not rest:
            raise ParseError(f"press needs a key: {raw!r}")
        return Command("press", [rest[0]], raw)
    if verb in ("hold", "release"):
        if not rest:
            raise ParseError(f"{verb} needs a key or 'mouse': {raw!r}")
        return Command(verb, [rest[0]], raw)
    if verb == "focus":
        if rest and _ELEM.match(rest[0]):
            return Command("focus_elem",
                           [int(_ELEM.match(rest[0]).group(1))], raw)
        raise ParseError(f"focus needs #N: {raw!r}")
    if verb == "task":
        if not rest:
            raise ParseError(f"task needs add/activate/done: {raw!r}")
        sub = rest[0].lower()
        if sub == "add":
            return Command("task_add", [" ".join(rest[1:])], raw)
        if sub == "activate":
            return Command("task_activate", _ints(rest[1:], 1, raw), raw)
        if sub == "done":
            n = int(rest[1]) if len(rest) > 1 and _INT.match(rest[1]) else 0
            return Command("task_done", [n], raw)
        raise ParseError(f"unknown task action {sub!r}: {raw!r}")
    raise ParseError(f"unknown verb {verb!r}: {raw!r}")


class LineSplitter:
    """Feed streamed text chunks; get complete lines as they finish, so a
    command can run while the model is still writing the next one."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[str]:
        self._buf += chunk
        lines = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            lines.append(line)
        return lines

    def flush(self) -> list[str]:
        if self._buf.strip():
            out, self._buf = [self._buf], ""
            return out
        self._buf = ""
        return []


GRAMMAR_HELP = """Reply with ONE command per line, nothing else. Coordinates are
pixels in the screenshot you were given.
  move X Y
  click X Y [left|right|middle] [xN]
  double X Y
  drag X1 Y1 X2 Y2
  scroll X Y DX DY
  type "text to type"   (use \n inside the quotes for new lines)
  press KEY  or  press ctrl+l  (keys: enter esc tab space backspace delete
              up down left right home end pageup pagedown f1..f12, letters)
  hold KEY | release KEY | hold mouse | release mouse
  wait MS                (wait up to MS; returns early on change)
  inspect X Y W H        (ask for a zoomed crop next turn)
  say "..."              (tell the user something)
  note "..."             (remember for later turns)
  task add "..." | task activate N | task done [N]
  press #N | type #N "..." | focus #N   (numbered accessibility elements,
              only when a list is provided this turn)
  open "App Name"       (launch a desktop application by name)
  done "..."             (task finished; summary for the user)
Look at the fresh screenshot each turn before acting. Prefer element
references (#N) when listed. Never guess coordinates you cannot see."""
