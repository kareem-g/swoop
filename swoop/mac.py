"""macOS platform layer: capture, input, app launch, permission probes.

Stdlib-first, honest about limits:

- Capture: the system `screencapture -x` tool (main display, PNG).
  Needs the Screen Recording permission; without it macOS may hand
  back a wallpaper-only frame instead of failing, so doctor probes
  and the README says what a blank frame means.
- Mouse: `cliclick` when installed (preferred), else Quartz events
  when pyobjc is importable, else System Events via `osascript`
  (left click only -- move/drag/scroll/right-click need cliclick or
  pyobjc, and say so instead of pretending).
- Keyboard: Quartz when available, else System Events keystroke /
  key code. Needs the Accessibility permission either way.
- App launch: `open -a <name>`.
- Background (AT-SPI) mode does not exist here: there is no AT-SPI
  on macOS. Drive and dry-run only.

Coordinates everywhere in this module are screen *points* (what the
input APIs use), never Retina pixels. Capture frames record their
logical size in Frame.displays so the executor's screenshot-pixel ->
screen-point mapping stays correct on Retina displays.

Everything is importable and unit-testable on Linux: no darwin-only
imports at module level, subprocess/which/Quartz are injectable.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCREEN_RECORDING_FIX = (
    "System Settings -> Privacy & Security -> Screen Recording: "
    "enable the app that launches Swoop (Swoop.app, or Terminal if "
    "you run `swoop` from a terminal), then quit and reopen it. "
    "If frames show only the desktop wallpaper, this permission is "
    "the missing piece.")
ACCESSIBILITY_FIX = (
    "System Settings -> Privacy & Security -> Accessibility: "
    "enable the app that launches Swoop (Swoop.app, or Terminal if "
    "you run `swoop` from a terminal). Without it, clicks and "
    "keystrokes are refused by macOS.")
AUTOMATION_FIX = (
    "System Settings -> Privacy & Security -> Automation: allow "
    "the app that launches Swoop to control System Events, if "
    "macOS asks.")
MOUSE_FIX = (
    "install cliclick (`brew install cliclick`) or pyobjc "
    "(`pip install pyobjc-framework-Quartz` in Swoop's venv) for "
    "full mouse control; without either, only left-click and "
    "keyboard input work, via System Events.")
BACKGROUND_UNAVAILABLE = (
    "Background mode is unavailable on macOS (there is no AT-SPI); "
    "use Drive (real pointer/keyboard) or dry-run")


class MacError(RuntimeError):
    pass


def is_macos(platform_name: str | None = None) -> bool:
    return (sys.platform if platform_name is None
            else platform_name) == "darwin"


# --------------------------------------------------------------- capture
def screencapture_argv(path: str | Path) -> list[str]:
    """-x: no shutter sound. -t png: explicit format."""
    return ["screencapture", "-x", "-t", "png", str(path)]


def capture_png(runner=subprocess.run) -> bytes:
    """One main-display PNG via screencapture. Raises MacError."""
    from .screen import png_dimensions
    with tempfile.TemporaryDirectory(prefix="swoop-mac-") as tmp:
        path = Path(tmp) / "frame.png"
        try:
            proc = runner(screencapture_argv(path),
                          capture_output=True, text=True, timeout=20)
        except Exception as exc:
            raise MacError(f"screencapture failed to run: {exc}") from exc
        if proc.returncode != 0 or not path.exists() \
                or path.stat().st_size == 0:
            detail = (getattr(proc, "stderr", "") or "").strip()[:200]
            hint = ""
            if "could not create image" in detail.lower():
                hint = (" (over SSH this also happens when the SSH "
                        "session has no Screen Recording grant; run "
                        "Swoop from Terminal or Swoop.app on the Mac "
                        "itself)")
            raise MacError(
                "screencapture produced no frame"
                + (f" ({detail})" if detail else "")
                + hint + ". " + SCREEN_RECORDING_FIX)
        png = path.read_bytes()
    if png_dimensions(png) == (0, 0):
        raise MacError("screencapture returned a non-PNG frame. "
                       + SCREEN_RECORDING_FIX)
    return png


def parse_system_profiler_displays(text: str) -> tuple[int, int]:
    """Logical (points) size of the main display from
    `system_profiler SPDisplaysDataType` output.

    Prefers "UI Looks like: 2560 x 1440" (points); falls back to
    "Resolution: 5120 x 2880 Retina" halved when marked Retina.
    Returns (0, 0) when nothing parseable is found.
    """
    looks = re.search(r"UI Looks like:\s*(\d+)\s*x\s*(\d+)", text or "")
    if looks:
        return int(looks.group(1)), int(looks.group(2))
    res = re.search(r"Resolution:\s*(\d+)\s*x\s*(\d+)(\s*Retina)?",
                    text or "")
    if res:
        w, h = int(res.group(1)), int(res.group(2))
        if res.group(3):
            return w // 2, h // 2
        return w, h
    return (0, 0)


def _quartz():
    """The Quartz module (pyobjc), or None. Never raises."""
    try:
        import Quartz
        return Quartz
    except Exception:
        return None


def quartz_available(loader=_quartz) -> bool:
    return loader() is not None


_LOGICAL_CACHE: dict = {}


def logical_display_size(png_w: int, png_h: int,
                         runner=subprocess.run,
                         quartz_loader=_quartz) -> tuple[int, int]:
    """Screen size in points for a captured PNG of png_w x png_h.

    Quartz first (exact, fast), then system_profiler (cached --
    it is slow), then assume pixels == points (non-Retina).
    """
    if not png_w or not png_h:
        return (png_w, png_h)
    cached = _LOGICAL_CACHE.get((png_w, png_h))
    if cached:
        return cached
    size = (0, 0)
    quartz = quartz_loader()
    if quartz is not None:
        try:
            bounds = quartz.CGDisplayBounds(quartz.CGMainDisplayID())
            # pyobjc returns a CGRect-like with .size.width/height;
            # some bindings hand back nested tuples.
            try:
                size = (int(bounds.size.width), int(bounds.size.height))
            except AttributeError:
                size = (int(bounds[1][0]), int(bounds[1][1]))
        except Exception:
            size = (0, 0)
    if not size[0]:
        try:
            proc = runner(["system_profiler", "SPDisplaysDataType"],
                          capture_output=True, text=True, timeout=15)
            if proc.returncode == 0:
                size = parse_system_profiler_displays(proc.stdout)
        except Exception:
            size = (0, 0)
    if not size[0] or size[0] > png_w or size[1] > png_h:
        size = (png_w, png_h)
    _LOGICAL_CACHE[(png_w, png_h)] = size
    return size


def capture_frame(max_width: int = 1600, runner=subprocess.run):
    """A screen.Frame from screencapture, downscaled like Linux."""
    from .screen import Frame, downscale, png_dimensions
    png = capture_png(runner=runner)
    orig_w, orig_h = png_dimensions(png)
    logical = logical_display_size(orig_w, orig_h, runner=runner)
    png = downscale(png, max_width)
    w, h = png_dimensions(png)
    # displays carries the logical (points) size so screenshot
    # pixels map back to input points, Retina included.
    return Frame(png=png, width=w, height=h, backend="screencapture",
                 displays=[(0, 0, logical[0], logical[1])])


# ---------------------------------------------------------- app launching
def open_app_argv(name: str) -> list[str]:
    return ["open", "-a", name.strip()]


def launch_app(name: str, runner=subprocess.run) -> str:
    name = (name or "").strip()
    if not name:
        raise MacError("open needs an app name")
    proc = runner(open_app_argv(name), capture_output=True,
                  text=True, timeout=15)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        raise MacError(f"could not open {name!r}"
                       + (f": {detail}" if detail else
                          " (no such application?)"))
    return f"launched {name}"


def frontmost_app_name(runner=subprocess.run) -> str:
    """Focused app name for --exclude-app masking; '' when unknown."""
    script = ('tell application "System Events" to get name of '
              'first process whose frontmost is true')
    try:
        proc = runner(["osascript", "-e", script], capture_output=True,
                      text=True, timeout=5)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


# -------------------------------------------------------------- keyboard
# ANSI virtual key codes (Carbon kVK_*), subset the grammar can name.
MAC_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7,
    "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15,
    "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22,
    "5": 23, "9": 25, "7": 26, "8": 28, "0": 29, "o": 31, "u": 32,
    "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
    "return": 36, "enter": 36, "tab": 48, "space": 49,
    "backspace": 51, "escape": 53, "esc": 53,
    "delete": 117, "del": 117, "forwarddelete": 117,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103,
    "f12": 111,
    "command": 55, "cmd": 55, "super": 55, "meta": 55,
    "shift": 56, "option": 58, "alt": 58, "control": 59, "ctrl": 59,
}
MODIFIER_NAMES = {  # grammar name -> (AppleScript name, Quartz flag attr)
    "ctrl": ("control", "kCGEventFlagMaskControl"),
    "control": ("control", "kCGEventFlagMaskControl"),
    "alt": ("option", "kCGEventFlagMaskAlternate"),
    "option": ("option", "kCGEventFlagMaskAlternate"),
    "shift": ("shift", "kCGEventFlagMaskShift"),
    "cmd": ("command", "kCGEventFlagMaskCommand"),
    "command": ("command", "kCGEventFlagMaskCommand"),
    "super": ("command", "kCGEventFlagMaskCommand"),
    "meta": ("command", "kCGEventFlagMaskCommand"),
}


def mac_keycode(key: str) -> int | None:
    return MAC_KEYCODES.get((key or "").strip().lower())


def split_key_combo(key: str) -> tuple[list[str], str]:
    """'cmd+shift+l' -> (['cmd', 'shift'], 'l')."""
    parts = [p.strip() for p in (key or "").split("+") if p.strip()]
    if not parts:
        return [], ""
    return parts[:-1], parts[-1]


def applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def osascript_type_script(text: str) -> str:
    """System Events script typing text, with real Return/Tab."""
    lines = []
    chunks = re.split(r"([\n\t])", text)
    for chunk in chunks:
        if chunk == "\n":
            lines.append("key code 36")
        elif chunk == "\t":
            lines.append("key code 48")
        elif chunk:
            lines.append(f"keystroke {applescript_string(chunk)}")
    body = "\n".join(lines) or 'keystroke ""'
    return f'tell application "System Events"\n{body}\nend tell'


def osascript_press_script(key: str) -> str:
    modifiers, main = split_key_combo(key)
    using = ""
    if modifiers:
        names = []
        for mod in modifiers:
            entry = MODIFIER_NAMES.get(mod.lower())
            if entry is None:
                raise MacError(f"unknown modifier {mod!r} in {key!r}")
            names.append(f"{entry[0]} down")
        using = " using {" + ", ".join(names) + "}"
    low = main.lower()
    if len(main) == 1 and not modifiers:
        action = f"keystroke {applescript_string(main)}"
    elif len(main) == 1:
        action = f"keystroke {applescript_string(low)}{using}"
    else:
        code = mac_keycode(low)
        if code is None:
            raise MacError(f"unknown key {key!r}")
        action = f"key code {code}{using}"
    return f'tell application "System Events" to {action}'


def osascript_key_event_script(key: str, down: bool) -> str:
    """Hold/release: System Events only supports modifier key down/up."""
    entry = MODIFIER_NAMES.get((key or "").strip().lower())
    if entry is None:
        raise MacError(
            f"holding {key!r} needs Quartz (pyobjc); System Events "
            "can only hold modifier keys. " + MOUSE_FIX)
    verb = "key down" if down else "key up"
    return f'tell application "System Events" to {verb} {entry[0]}'


# ----------------------------------------------------------------- mouse
def cliclick_args(action: str, x: int, y: int,
                  button: str = "left", count: int = 1) -> list[str]:
    """cliclick command words for one mouse action at (x, y)."""
    point = f"{int(x)},{int(y)}"
    if action == "move":
        return [f"m:{point}"]
    if action == "down":
        return [f"dd:{point}"]
    if action == "up":
        return [f"du:{point}"]
    if action == "click":
        if button == "right":
            return [f"rc:{point}"] * max(1, count)
        if button == "middle":
            raise MacError("cliclick has no middle click; "
                           "Quartz (pyobjc) does. " + MOUSE_FIX)
        if count == 2:
            return [f"dc:{point}"]
        if count == 3:
            return [f"tc:{point}"]
        return [f"c:{point}"] * max(1, count)
    raise MacError(f"unknown cliclick action {action!r}")


class MacInput:
    """Drive-mode input on macOS.

    Mouse preference: cliclick > Quartz > System Events (left
    click only). Keyboard preference: Quartz > System Events.
    `runner`, `which` and `quartz_loader` are injectable for tests.
    """

    def __init__(self, runner=subprocess.run, which=shutil.which,
                 quartz_loader=_quartz) -> None:
        self._runner = runner
        self._which = which
        self._quartz_loader = quartz_loader
        self._quartz = None
        self._quartz_tried = False
        self.last_point: tuple[int, int] | None = None
        self._button_down = ""

    @property
    def cliclick(self) -> str:
        return self._which("cliclick") or ""

    def quartz(self):
        if not self._quartz_tried:
            self._quartz_tried = True
            self._quartz = self._quartz_loader()
        return self._quartz

    @property
    def mouse_route(self) -> str:
        if self.cliclick:
            return "cliclick"
        if self.quartz() is not None:
            return "quartz"
        return "system-events"

    def _run(self, argv: list[str]) -> None:
        proc = self._runner(argv, capture_output=True, text=True,
                            timeout=15)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            hint = ""
            if "assistive" in detail.lower() or "-1719" in detail \
                    or "not allowed" in detail.lower():
                hint = " " + ACCESSIBILITY_FIX
            raise MacError(f"{argv[0]} failed: {detail}{hint}")

    def _osascript(self, script: str) -> None:
        self._run(["osascript", "-e", script])

    def _cliclick(self, words: list[str]) -> None:
        self._run([self.cliclick, *words])

    def _quartz_mouse(self, event_type: str, x: int, y: int,
                      button: str = "left", click_count: int = 1) -> None:
        q = self.quartz()
        buttons = {"left": q.kCGMouseButtonLeft,
                   "right": q.kCGMouseButtonRight,
                   "middle": q.kCGMouseButtonCenter}
        event = q.CGEventCreateMouseEvent(
            None, getattr(q, event_type), (float(x), float(y)),
            buttons[button])
        if click_count > 1:
            q.CGEventSetIntegerValueField(
                event, q.kCGMouseEventClickState, click_count)
        q.CGEventPost(q.kCGHIDEventTap, event)

    def move(self, x: int, y: int) -> None:
        self.last_point = (int(x), int(y))
        if self.cliclick:
            self._cliclick(cliclick_args("move", x, y))
        elif self.quartz() is not None:
            kind = ("kCGEventLeftMouseDragged" if self._button_down
                    else "kCGEventMouseMoved")
            self._quartz_mouse(kind, x, y,
                               self._button_down or "left")
        else:
            raise MacError("moving the pointer needs cliclick or "
                           "Quartz. " + MOUSE_FIX)

    def mouse_button(self, button: str, down: bool) -> None:
        x, y = self.last_point or (0, 0)
        if self.cliclick:
            if button != "left":
                raise MacError(
                    f"holding the {button} button needs Quartz "
                    "(pyobjc); cliclick drags with the left button. "
                    + MOUSE_FIX)
            self._cliclick(cliclick_args("down" if down else "up", x, y))
        elif self.quartz() is not None:
            kind = {"left": ("kCGEventLeftMouseDown",
                             "kCGEventLeftMouseUp"),
                    "right": ("kCGEventRightMouseDown",
                              "kCGEventRightMouseUp"),
                    "middle": ("kCGEventOtherMouseDown",
                               "kCGEventOtherMouseUp")}[button]
            self._quartz_mouse(kind[0] if down else kind[1], x, y, button)
        else:
            raise MacError("holding a mouse button needs cliclick or "
                           "Quartz. " + MOUSE_FIX)
        self._button_down = button if down else ""

    def click(self, x: int, y: int, button: str = "left",
              count: int = 1) -> None:
        self.last_point = (int(x), int(y))
        count = max(1, int(count))
        if self.cliclick:
            self._cliclick(cliclick_args("click", x, y, button, count))
            return
        if self.quartz() is not None:
            self.move(x, y)
            time.sleep(0.03)
            kinds = {"left": ("kCGEventLeftMouseDown",
                              "kCGEventLeftMouseUp"),
                     "right": ("kCGEventRightMouseDown",
                               "kCGEventRightMouseUp"),
                     "middle": ("kCGEventOtherMouseDown",
                                "kCGEventOtherMouseUp")}[button]
            for i in range(1, count + 1):
                self._quartz_mouse(kinds[0], x, y, button, i)
                time.sleep(0.03)
                self._quartz_mouse(kinds[1], x, y, button, i)
                time.sleep(0.05)
            return
        if button != "left":
            raise MacError(f"{button} click needs cliclick or Quartz. "
                           + MOUSE_FIX)
        # System Events fallback: left click at a point. A repeated
        # click is the best double-click this route can offer.
        for _ in range(count):
            self._osascript(
                'tell application "System Events" to click at '
                f"{{{int(x)}, {int(y)}}}")
            time.sleep(0.05)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self.move(x1, y1)
        self.mouse_button("left", down=True)
        try:
            steps = 12
            for i in range(1, steps + 1):
                self.move(round(x1 + (x2 - x1) * i / steps),
                          round(y1 + (y2 - y1) * i / steps))
                time.sleep(0.02)
        finally:
            self.last_point = (int(x2), int(y2))
            self.mouse_button("left", down=False)

    def scroll(self, dx: int, dy: int) -> None:
        q = self.quartz()
        if q is None:
            raise MacError("scrolling needs Quartz (pyobjc); "
                           "cliclick and System Events cannot scroll. "
                           + MOUSE_FIX)
        # Grammar: dy > 0 scrolls down (xdotool button 5). Quartz
        # wheel 1 positive scrolls up, wheel 2 positive scrolls
        # left, so both axes flip sign.
        event = q.CGEventCreateScrollWheelEvent(
            None, q.kCGScrollEventUnitLine, 2, -int(dy), -int(dx))
        q.CGEventPost(q.kCGHIDEventTap, event)

    def pointer_position(self) -> tuple[int, int] | None:
        q = self.quartz()
        if q is None:
            return None
        try:
            point = q.CGEventGetLocation(q.CGEventCreate(None))
            try:
                return int(point.x), int(point.y)
            except AttributeError:
                return int(point[0]), int(point[1])
        except Exception:
            return None

    def type_text(self, text: str) -> None:
        q = self.quartz()
        if q is not None:
            for i in range(0, len(text), 20):
                chunk = text[i:i + 20]
                for down in (True, False):
                    event = q.CGEventCreateKeyboardEvent(None, 0, down)
                    q.CGEventKeyboardSetUnicodeString(
                        event, len(chunk), chunk)
                    q.CGEventPost(q.kCGHIDEventTap, event)
                time.sleep(0.01)
            return
        if text:
            self._osascript(osascript_type_script(text))

    def _quartz_key(self, code: int, down: bool,
                    modifiers: list[str]) -> None:
        q = self.quartz()
        event = q.CGEventCreateKeyboardEvent(None, code, down)
        flags = 0
        for mod in modifiers:
            entry = MODIFIER_NAMES.get(mod.lower())
            if entry is None:
                raise MacError(f"unknown modifier {mod!r}")
            flags |= getattr(q, entry[1])
        if flags:
            q.CGEventSetFlags(event, flags)
        q.CGEventPost(q.kCGHIDEventTap, event)

    def press(self, key: str) -> None:
        modifiers, main = split_key_combo(key)
        if self.quartz() is not None:
            code = mac_keycode(main.lower())
            if code is None:
                if len(main) == 1 and not modifiers:
                    self.type_text(main)
                    return
                raise MacError(f"unknown key {key!r}")
            self._quartz_key(code, True, modifiers)
            time.sleep(0.03)
            self._quartz_key(code, False, modifiers)
            return
        self._osascript(osascript_press_script(key))

    def key_event(self, key: str, down: bool) -> None:
        if self.quartz() is not None:
            code = mac_keycode(key.lower())
            if code is None:
                raise MacError(f"unknown key {key!r}")
            self._quartz_key(code, down, [])
            return
        self._osascript(osascript_key_event_script(key, down))


_MAC_INPUT: MacInput | None = None


def mac_input() -> MacInput:
    global _MAC_INPUT
    if _MAC_INPUT is None:
        _MAC_INPUT = MacInput()
    return _MAC_INPUT


# -------------------------------------------------------- permission probes
ACCESSIBILITY_PROBE_SCRIPT = (
    'tell application "System Events" to tell '
    '(first process whose frontmost is true) to return count of windows')


def probe_screen_recording(runner=subprocess.run) -> tuple[bool, str]:
    """Actually capture one frame to a temp file and check it.

    The frame is deleted unread beyond its PNG header -- doctor
    never keeps or shows it. Note the wallpaper-only caveat: a
    frame can exist while the permission is still missing.
    """
    from .screen import png_dimensions
    try:
        png = capture_png(runner=runner)
    except MacError as exc:
        return False, str(exc)
    w, h = png_dimensions(png)
    return True, (f"screencapture returned a {w}x{h} frame "
                  "(if Swoop's frames show only the wallpaper, "
                  "Screen Recording is still not granted)")


def probe_accessibility(runner=subprocess.run,
                        quartz_loader=_quartz) -> tuple[bool, str]:
    """AXIsProcessTrusted when pyobjc is present, else a System
    Events UI-elements query that fails without the permission."""
    quartz = quartz_loader()
    if quartz is not None:
        try:
            from ApplicationServices import AXIsProcessTrusted
            if AXIsProcessTrusted():
                return True, "Accessibility trusted (AXIsProcessTrusted)"
            return False, "not trusted for Accessibility. " \
                + ACCESSIBILITY_FIX
        except Exception:
            pass  # fall through to the osascript probe
    try:
        proc = runner(["osascript", "-e", ACCESSIBILITY_PROBE_SCRIPT],
                      capture_output=True, text=True, timeout=10)
    except Exception as exc:
        return False, f"osascript probe failed to run: {exc}"
    if proc.returncode == 0:
        return True, "System Events UI query answered (Accessibility ok)"
    detail = (proc.stderr or proc.stdout or "").strip()[:300]
    return False, (f"System Events UI query refused: {detail}. "
                   + ACCESSIBILITY_FIX + " " + AUTOMATION_FIX)


def doctor_checks(runner=subprocess.run, which=shutil.which,
                  quartz_loader=_quartz) -> list[tuple[str, bool, str, str]]:
    """(name, ok, detail, fix) rows for `swoop doctor` on macOS."""
    checks: list[tuple[str, bool, str, str]] = []
    has_cliclick = bool(which("cliclick"))
    has_quartz = quartz_loader() is not None
    mouse = ("cliclick" if has_cliclick else
             "Quartz (pyobjc)" if has_quartz else
             "System Events (left click + keyboard only)")
    checks.append((
        "input", True,
        f"backend: mac (mouse via {mouse}; keyboard via "
        + ("Quartz" if has_quartz else "System Events") + ")",
        "" if (has_cliclick or has_quartz) else MOUSE_FIX))
    if not has_quartz:
        checks.append((
            "scroll / drag / right-click", has_cliclick,
            "drag + right-click via cliclick; scroll needs Quartz"
            if has_cliclick else
            "unavailable without cliclick or Quartz",
            MOUSE_FIX))
    ok, detail = probe_screen_recording(runner=runner)
    checks.append(("screen recording", ok, detail,
                   "" if ok else SCREEN_RECORDING_FIX))
    ok, detail = probe_accessibility(runner=runner,
                                     quartz_loader=quartz_loader)
    checks.append(("accessibility", ok, detail,
                   "" if ok else ACCESSIBILITY_FIX))
    checks.append((
        "background mode", True,
        "unavailable on macOS (no AT-SPI) -- Drive and dry-run only",
        ""))
    return checks
