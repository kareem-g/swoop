"""Executor: turn parsed commands into input, per mode and backend.

Modes:
  dry-run    plan only; companion shows the target, nothing is injected
  background AT-SPI press/focus/insert inside the target app; the pointer
             never moves. Pointer commands are refused (with a clear
             message) unless an element equivalent exists.
  drive      real pointer/keyboard via portal RemoteDesktop, ydotool,
             or xdotool. Separate opt-in; user input = takeover (the
             agent loop watches for it and pauses).

Coordinates arrive in screenshot pixels and are mapped to screen points
via the frame->display scale.
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field

from .grammar import Command

MODES = ("dry-run", "background", "drive")

KEY_ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape",
    "escape": "Escape", "tab": "Tab", "space": "space",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift",
    "super": "super", "meta": "super",
}
# Linux input event codes for ydotool (subset; letters/digits computed).
EVDEV_KEYS = {
    "esc": 1, "escape": 1, "backspace": 14, "tab": 15, "enter": 28,
    "return": 28, "ctrl": 29, "control": 29, "shift": 42, "alt": 56,
    "space": 57, "home": 102, "up": 103, "pageup": 104, "left": 105,
    "right": 106, "end": 107, "down": 108, "pagedown": 109,
    "delete": 111, "super": 125, "meta": 125,
}
_LETTER_CODES = dict(zip(
    "qwertyuiop", range(16, 26))) | dict(zip(
    "asdfghjkl", range(30, 39))) | dict(zip("zxcvbnm", range(44, 51)))
_DIGIT_CODES = dict(zip("1234567890", list(range(2, 11)) + [11]))


def evdev_code(key: str) -> int | None:
    low = key.lower()
    if low in EVDEV_KEYS:
        return EVDEV_KEYS[low]
    if low in _LETTER_CODES:
        return _LETTER_CODES[low]
    if low in _DIGIT_CODES:
        return _DIGIT_CODES[low]
    if low.startswith("f") and low[1:].isdigit():
        n = int(low[1:])
        return 58 + n if 1 <= n <= 10 else (87 if n == 11 else 88)
    return None


def xdotool_key(key: str) -> str:
    parts = []
    for part in key.split("+"):
        low = part.strip().lower()
        parts.append(KEY_ALIASES.get(low, part.strip()))
    return "+".join(parts)


@dataclass
class ExecResult:
    ok: bool
    detail: str
    injected: bool = False      # True only when real input happened


@dataclass
class Executor:
    mode: str = "dry-run"
    backend: str = "none"       # portal|ydotool|xdotool|none
    target_app: str = ""
    frame_size: tuple = (1280, 720)
    display_size: tuple = (1280, 720)
    elements: list = field(default_factory=list)
    on_point: object = None     # callable(x, y, verb) for the companion
    _held_keys: set = field(default_factory=set)
    _held_mouse: bool = False
    last_point: tuple | None = None

    # ------------------------------------------------------------ mapping
    def map_point(self, x: int, y: int) -> tuple[int, int]:
        fw, fh = self.frame_size
        dw, dh = self.display_size
        if not fw or not fh:
            return (x, y)
        return (round(x * dw / fw), round(y * dh / fh))

    def release_all(self) -> None:
        """Stop path: release every held key/button, whatever the mode."""
        if self.mode != "drive":
            self._held_keys.clear()
            self._held_mouse = False
            return
        for key in list(self._held_keys):
            try:
                self._key_event(key, down=False)
            except Exception:
                pass
        self._held_keys.clear()
        if self._held_mouse:
            try:
                self._mouse_button("left", down=False)
            except Exception:
                pass
            self._held_mouse = False

    # ------------------------------------------------------------- execute
    def execute(self, cmd: Command) -> ExecResult:
        verb = cmd.verb
        if verb in ("say", "note", "done", "task_add", "task_activate",
                    "task_done", "inspect"):
            return ExecResult(True, cmd.describe())
        if verb == "wait":
            if self.mode != "dry-run":
                time.sleep(min(cmd.args[0], 5000) / 1000)
            return ExecResult(True, f"waited {cmd.args[0]}ms")
        if cmd.point is not None and self.on_point is not None:
            try:
                self.on_point(*self.map_point(*cmd.point), verb)
            except Exception:
                pass
        if self.mode == "dry-run":
            return ExecResult(True, f"[dry-run] {cmd.describe()}")
        if self.mode == "background":
            return self._execute_background(cmd)
        return self._execute_drive(cmd)

    # ---------------------------------------------------------- background
    def _element(self, n: int):
        for el in self.elements:
            if el.index == n:
                return el
        return None

    def _execute_background(self, cmd: Command) -> ExecResult:
        from . import atspi
        if cmd.verb in ("press_elem", "focus_elem", "type_elem"):
            el = self._element(int(cmd.args[0]))
            if el is None:
                return ExecResult(False,
                                  f"no element #{cmd.args[0]} this turn")
            try:
                if cmd.verb == "press_elem":
                    detail = atspi.press_element(el, self.target_app)
                elif cmd.verb == "focus_elem":
                    detail = atspi.focus_element(el, self.target_app)
                else:
                    detail = atspi.insert_text(el, str(cmd.args[1]),
                                               self.target_app)
                return ExecResult(True, detail, injected=True)
            except Exception as exc:
                return ExecResult(False, str(exc))
        if cmd.verb in ("move", "click", "double", "drag", "scroll",
                        "type", "press", "hold", "release"):
            return ExecResult(
                False,
                "Background mode never moves the pointer; use press #N / "
                "type #N / focus #N, or switch to Drive")
        return ExecResult(False, f"unsupported in Background: {cmd.verb}")

    # --------------------------------------------------------------- drive
    def _execute_drive(self, cmd: Command) -> ExecResult:
        if self.backend == "none":
            return ExecResult(False, "no input backend; run `swoop doctor`")
        try:
            detail = self._drive(cmd)
            return ExecResult(True, detail, injected=True)
        except Exception as exc:
            return ExecResult(False, f"{type(exc).__name__}: {exc}")

    def _drive(self, cmd: Command) -> str:
        verb = cmd.verb
        if verb in ("press_elem", "focus_elem", "type_elem"):
            # In Drive, element verbs still go through AT-SPI when possible.
            result = self._execute_background(cmd)
            if result.ok:
                return result.detail
            el = self._element(int(cmd.args[0]))
            if el is None:
                raise RuntimeError(result.detail)
            cx, cy = el.x + el.w // 2, el.y + el.h // 2
            if verb == "type_elem":
                self._click(cx, cy, "left", 1)
                self._type_text(str(cmd.args[1]))
                return f"clicked element and typed"
            self._click(cx, cy, "left", 1)
            return f"clicked element #{el.index} centre"
        if verb == "move":
            x, y = self.map_point(*cmd.args[:2])
            self._move(x, y)
            return f"moved to {x},{y}"
        if verb == "click":
            x, y = self.map_point(*cmd.args[:2])
            self._click(x, y, cmd.args[2], int(cmd.args[3]))
            return f"clicked {x},{y} {cmd.args[2]} x{cmd.args[3]}"
        if verb == "double":
            x, y = self.map_point(*cmd.args[:2])
            self._click(x, y, "left", 2)
            return f"double-clicked {x},{y}"
        if verb == "drag":
            x1, y1 = self.map_point(cmd.args[0], cmd.args[1])
            x2, y2 = self.map_point(cmd.args[2], cmd.args[3])
            self._move(x1, y1)
            self._mouse_button("left", down=True)
            self._held_mouse = True
            try:
                steps = 12
                for i in range(1, steps + 1):
                    self._move(round(x1 + (x2 - x1) * i / steps),
                               round(y1 + (y2 - y1) * i / steps))
                    time.sleep(0.02)
            finally:
                self._mouse_button("left", down=False)
                self._held_mouse = False
            return f"dragged {x1},{y1} -> {x2},{y2}"
        if verb == "scroll":
            x, y = self.map_point(cmd.args[0], cmd.args[1])
            self._move(x, y)
            self._scroll(int(cmd.args[2]), int(cmd.args[3]))
            return f"scrolled {cmd.args[2]},{cmd.args[3]} at {x},{y}"
        if verb == "type":
            self._type_text(str(cmd.args[0]))
            return f"typed {len(str(cmd.args[0]))} chars"
        if verb == "press":
            self._press(str(cmd.args[0]))
            return f"pressed {cmd.args[0]}"
        if verb == "hold":
            if str(cmd.args[0]).lower() == "mouse":
                self._mouse_button("left", down=True)
                self._held_mouse = True
            else:
                self._key_event(str(cmd.args[0]), down=True)
                self._held_keys.add(str(cmd.args[0]))
            return f"holding {cmd.args[0]}"
        if verb == "release":
            if str(cmd.args[0]).lower() == "mouse":
                self._mouse_button("left", down=False)
                self._held_mouse = False
            else:
                self._key_event(str(cmd.args[0]), down=False)
                self._held_keys.discard(str(cmd.args[0]))
            return f"released {cmd.args[0]}"
        raise RuntimeError(f"unsupported verb {verb}")

    # ----------------------------------------------------- backend primitives
    def _run(self, argv: list[str]) -> None:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=10)
        if proc.returncode != 0:
            raise RuntimeError(
                f"{argv[0]} failed: {(proc.stderr or proc.stdout)[:200]}")

    def _move(self, x: int, y: int) -> None:
        self.last_point = (x, y)
        if self.backend == "xdotool":
            self._run(["xdotool", "mousemove", str(x), str(y)])
        elif self.backend == "ydotool":
            self._run(["ydotool", "mousemove", "--absolute",
                       "-x", str(x), "-y", str(y)])
        elif self.backend == "portal":
            portal_input().move(x, y)
        else:
            raise RuntimeError("no input backend")

    def _click(self, x: int, y: int, button: str, count: int) -> None:
        self._move(x, y)
        time.sleep(0.05)
        for _ in range(count):
            self._mouse_button(button, down=True)
            time.sleep(0.04)
            self._mouse_button(button, down=False)
            time.sleep(0.06)

    def _mouse_button(self, button: str, down: bool) -> None:
        if self.backend == "xdotool":
            num = {"left": "1", "middle": "2", "right": "3"}[button]
            self._run(["xdotool", "mousedown" if down else "mouseup", num])
        elif self.backend == "ydotool":
            code = {"left": 272, "right": 273, "middle": 274}[button]
            self._run(["ydotool", "key", f"{code}:{1 if down else 0}"])
        elif self.backend == "portal":
            portal_input().button(button, down)

    def _scroll(self, dx: int, dy: int) -> None:
        if self.backend == "xdotool":
            if dy:
                btn = "5" if dy > 0 else "4"
                self._run(["xdotool", "click", "--repeat",
                           str(min(abs(dy), 20)), btn])
            if dx:
                btn = "7" if dx > 0 else "6"
                self._run(["xdotool", "click", "--repeat",
                           str(min(abs(dx), 20)), btn])
        elif self.backend == "ydotool":
            self._run(["ydotool", "mousemove", "--wheel",
                       "-x", str(dx), "-y", str(dy)])
        elif self.backend == "portal":
            portal_input().scroll(dx, dy)

    def _type_text(self, text: str) -> None:
        if self.backend == "xdotool":
            self._run(["xdotool", "type", "--delay", "12", "--", text])
        elif self.backend == "ydotool":
            self._run(["ydotool", "type", "--key-delay", "12", "--", text])
        elif self.backend == "portal":
            portal_input().type_text(text)

    def _press(self, key: str) -> None:
        if self.backend == "xdotool":
            self._run(["xdotool", "key", xdotool_key(key)])
        elif self.backend == "ydotool":
            codes = [evdev_code(p) for p in key.split("+")]
            if any(c is None for c in codes):
                raise RuntimeError(f"unknown key {key!r} for ydotool")
            seq = [f"{c}:1" for c in codes] + \
                  [f"{c}:0" for c in reversed(codes)]
            self._run(["ydotool", "key", *seq])
        elif self.backend == "portal":
            portal_input().press(key)

    def _key_event(self, key: str, down: bool) -> None:
        if self.backend == "xdotool":
            self._run(["xdotool", "keydown" if down else "keyup",
                       xdotool_key(key)])
        elif self.backend == "ydotool":
            code = evdev_code(key)
            if code is None:
                raise RuntimeError(f"unknown key {key!r}")
            self._run(["ydotool", "key", f"{code}:{1 if down else 0}"])
        elif self.backend == "portal":
            portal_input().key_event(key, down)


def pointer_position(backend: str) -> tuple[int, int] | None:
    """Current pointer location where readable (X11); None elsewhere."""
    if backend == "xdotool":
        try:
            out = subprocess.run(["xdotool", "getmouselocation", "--shell"],
                                 capture_output=True, text=True, timeout=3)
            vals = dict(line.split("=", 1) for line in
                        out.stdout.strip().splitlines() if "=" in line)
            return int(vals["X"]), int(vals["Y"])
        except Exception:
            return None
    return None


# --------------------------------------------------------------- portal input
class PortalInput:
    """xdg-desktop-portal RemoteDesktop session (Wayland GNOME/KDE).

    Creating the session shows the compositor's consent prompt once.
    The session is kept for the process lifetime.
    """

    def __init__(self) -> None:
        self._bus = None
        self._session = None
        self._error = ""

    def _ensure(self) -> None:
        if self._session:
            return
        if self._error:
            raise RuntimeError(self._error)
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as exc:
            self._error = "portal input needs PyGObject (gi)"
            raise RuntimeError(self._error) from exc
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._bus, self._Gio, self._GLib = bus, Gio, GLib

        def request(method: str, variant, timeout_s: int = 30) -> dict:
            token = f"swoop{int(time.time() * 1000) % 10_000_000}"
            sender = bus.get_unique_name().lstrip(":").replace(".", "_")
            handle = (f"/org/freedesktop/portal/desktop/request/"
                      f"{sender}/{token}")
            result: dict = {}
            loop = GLib.MainLoop()

            def on_response(_c, _s, _p, _i, _sig, params):
                code, results = params.unpack()
                result["code"], result["results"] = code, results
                loop.quit()

            sub = bus.signal_subscribe(
                "org.freedesktop.portal.Desktop",
                "org.freedesktop.portal.Request", "Response", handle,
                None, Gio.DBusSignalFlags.NONE, on_response)
            try:
                bus.call_sync(
                    "org.freedesktop.portal.Desktop",
                    "/org/freedesktop/portal/desktop",
                    "org.freedesktop.portal.RemoteDesktop", method,
                    variant(token), None, Gio.DBusCallFlags.NONE,
                    15000, None)
                GLib.timeout_add(timeout_s * 1000, loop.quit)
                loop.run()
            finally:
                bus.signal_unsubscribe(sub)
            if result.get("code") != 0:
                raise RuntimeError(
                    "remote-desktop consent was declined or timed out — "
                    "approve the system prompt once, then retry")
            return result.get("results", {})

        created = request("CreateSession", lambda token: GLib.Variant(
            "(a{sv})", ({"handle_token": GLib.Variant("s", token),
                         "session_handle_token": GLib.Variant(
                             "s", token + "s")},)))
        session = created.get("session_handle", "")
        if not session:
            raise RuntimeError("portal did not return a session")
        request("SelectDevices", lambda token: GLib.Variant(
            "(oa{sv})", (session, {
                "handle_token": GLib.Variant("s", token),
                "types": GLib.Variant("u", 3),  # keyboard | pointer
            })))
        request("Start", lambda token: GLib.Variant(
            "(osa{sv})", (session, "", {
                "handle_token": GLib.Variant("s", token)})))
        self._session = session

    def _call(self, method: str, variant) -> None:
        self._ensure()
        self._bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.RemoteDesktop", method, variant,
            None, self._Gio.DBusCallFlags.NONE, 5000, None)

    def move(self, x: int, y: int) -> None:
        GLib = self._GLib if self._session else None
        self._ensure()
        GLib = self._GLib
        self._call("NotifyPointerMotionAbsolute", GLib.Variant(
            "(oa{sv}udd)", (self._session, {}, 0, float(x), float(y))))

    def button(self, button: str, down: bool) -> None:
        self._ensure()
        code = {"left": 272, "right": 273, "middle": 274}[button]
        self._call("NotifyPointerButton", self._GLib.Variant(
            "(oa{sv}iu)", (self._session, {}, code, 1 if down else 0)))

    def scroll(self, dx: int, dy: int) -> None:
        self._ensure()
        self._call("NotifyPointerAxis", self._GLib.Variant(
            "(oa{sv}dd)", (self._session, {}, float(dx), float(dy))))

    def key_event(self, key: str, down: bool) -> None:
        self._ensure()
        code = evdev_code(key)
        if code is None:
            raise RuntimeError(f"unknown key {key!r}")
        self._call("NotifyKeyboardKeycode", self._GLib.Variant(
            "(oa{sv}iu)", (self._session, {}, code, 1 if down else 0)))

    def press(self, key: str) -> None:
        parts = key.split("+")
        for part in parts:
            self.key_event(part.strip(), True)
        for part in reversed(parts):
            self.key_event(part.strip(), False)

    def type_text(self, text: str) -> None:
        # Keysight via keycode is layout-dependent; use keysyms instead.
        self._ensure()
        for ch in text:
            keysym = ord(ch)
            for state in (1, 0):
                self._call("NotifyKeyboardKeysym", self._GLib.Variant(
                    "(oa{sv}iu)", (self._session, {}, keysym, state)))
            time.sleep(0.01)


_PORTAL: PortalInput | None = None


def portal_input() -> PortalInput:
    global _PORTAL
    if _PORTAL is None:
        _PORTAL = PortalInput()
    return _PORTAL
