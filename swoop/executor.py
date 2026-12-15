"""Executor: turn parsed commands into input, per mode and backend.

Modes:
  dry-run    plan only; companion shows the target, nothing is injected
  background AT-SPI press/focus/insert inside the target app; the pointer
             never moves. Pointer commands are refused (with a clear
             message) unless an element equivalent exists.
  drive      real pointer/keyboard via portal RemoteDesktop, ydotool,
             xdotool, or the macOS layer (mac.py). Separate opt-in;
             user input = takeover (the agent loop watches for it
             and pauses). Background has no macOS equivalent.

Coordinates arrive in screenshot pixels and are mapped to screen points
via the frame->display scale.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from pathlib import Path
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
    backend: str = "none"       # mutter|portal|ydotool|xdotool|mac|none
    target_app: str = ""
    frame_size: tuple = (1280, 720)
    display_size: tuple = (1280, 720)
    frame_origin: tuple = (0, 0)  # desktop coords of frame top-left
    elements: list = field(default_factory=list)
    on_point: object = None     # callable(x, y, verb) for the companion
    screen: object = None       # Screen for smart waits (wait_changed)
    _held_keys: set = field(default_factory=set)
    _held_mouse: bool = False
    last_point: tuple | None = None

    # ------------------------------------------------------------ mapping
    def map_point(self, x: int, y: int) -> tuple[int, int]:
        fw, fh = self.frame_size
        dw, dh = self.display_size
        if not fw or not fh:
            return (x, y)
        ox, oy = self.frame_origin
        return (ox + round(x * dw / fw), oy + round(y * dh / fh))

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
            return ExecResult(True, self._smart_wait(int(cmd.args[0])))
        if cmd.point is not None and self.on_point is not None:
            try:
                self.on_point(*self.map_point(*cmd.point), verb)
            except Exception:
                pass
        if self.mode == "dry-run":
            return ExecResult(True, f"[dry-run] {cmd.describe()}")
        if verb == "open":
            try:
                return ExecResult(True, self._launch_app(str(cmd.args[0])),
                                  injected=True)
            except Exception as exc:
                return ExecResult(False, str(exc))
        if self.mode == "background":
            return self._execute_background(cmd)
        return self._execute_drive(cmd)

    def _smart_wait(self, ms: int) -> str:
        """Wait UP TO ms, returning early when the screen changes.

        `wait 1500` after opening an app used to sleep the full
        1500ms even when the window appeared in 300ms. Now the cap
        is a deadline: poll the thumbnail diff (baseline = the
        screenshot the planner saw this turn, so an app that has
        already appeared counts as changed), then a short settle so
        the next screenshot is not mid-animation. A floor avoids
        busy-looping on instant diffs (cursor blink, clock); the
        floor/settle are ~50ms each, so a responsive app costs
        roughly one thumbnail grab, not the cap.
        """
        cap_ms = max(0, min(int(ms), 5000))
        if self.mode == "dry-run":
            return f"waited 0ms (dry-run, cap {cap_ms}ms)"
        started = time.monotonic()
        floor_ms = min(50, cap_ms)
        if floor_ms:
            time.sleep(floor_ms / 1000)
        changed = False
        reason = "timeout"
        screen = self.screen
        if screen is not None and cap_ms > floor_ms:
            remaining_s = (cap_ms - floor_ms) / 1000
            try:
                try:
                    changed = bool(screen.wait_changed(
                        timeout_s=remaining_s, patient=True))
                except TypeError:
                    changed = bool(screen.wait_changed(
                        timeout_s=remaining_s))
            except Exception:
                changed = False
            if changed:
                reason = "screen changed"
                time.sleep(0.05)  # settle, not mid-animation
        elif screen is None:
            # No capture to watch: fall back to the plain sleep.
            reason = "timeout, no capture"
            remaining_ms = cap_ms - (time.monotonic() - started) * 1000
            if remaining_ms > 0:
                time.sleep(remaining_ms / 1000)
        actual_ms = round((time.monotonic() - started) * 1000)
        return f"waited {actual_ms}ms ({reason}, cap {cap_ms}ms)"

    def _launch_app(self, name: str) -> str:
        """Launch a desktop app by (fuzzy) display name or desktop id.

        Scans desktop files directly in every standard location --
        including snap/flatpak export dirs that are missing from
        XDG_DATA_DIRS in SSH/non-desktop sessions, which is how
        open "Chromium" used to miss "Chromium Web Browser".
        """
        from . import mac
        if mac.is_macos():
            return mac.launch_app(name)
        entry = find_desktop_app(name)
        if entry is not None:
            return launch_desktop_entry(entry)
        # Fallback: Gio (covers anything the scan cannot see).
        wanted = name.strip().lower()
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio
            scored = []
            for app in Gio.AppInfo.get_all():
                score = app_match_score(
                    name, app.get_display_name() or "",
                    app.get_id() or "", "", "")
                if score > 0:
                    if not app.should_show():
                        score -= 25
                    scored.append((score, app))
            for _score, app in sorted(scored, key=lambda t: -t[0]):
                if app.launch([], None):
                    return f"launched {app.get_display_name()}"
        except Exception:
            pass
        for candidate in (wanted.replace(" ", "-"),
                          "org.gnome." + wanted.replace(" ", "")):
            try:
                self._run(["gtk-launch", candidate])
                return f"launched {candidate} via gtk-launch"
            except Exception:
                continue
        raise RuntimeError(f"no desktop app matching {name!r}")

    # ---------------------------------------------------------- background
    def _element(self, n: int):
        for el in self.elements:
            if el.index == n:
                return el
        return None

    def _execute_background(self, cmd: Command) -> ExecResult:
        from . import mac
        if mac.is_macos():
            return ExecResult(False, mac.BACKGROUND_UNAVAILABLE)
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
            if self.backend == "mac":
                self._mac().drag(x1, y1, x2, y2)
                self.last_point = (x2, y2)
                return f"dragged {x1},{y1} -> {x2},{y2}"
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

    def _mac(self):
        from . import mac
        return mac.mac_input()

    def _remote(self):
        return mutter_input() if self.backend == "mutter" \
            else portal_input()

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
        elif self.backend in ("portal", "mutter"):
            self._remote().move(x, y)
        elif self.backend == "mac":
            self._mac().move(x, y)
        else:
            raise RuntimeError("no input backend")

    def _click(self, x: int, y: int, button: str, count: int) -> None:
        if self.backend == "mac":
            # Native click: cliclick/Quartz/System Events each move
            # and click in one step (double-click state included).
            self.last_point = (x, y)
            self._mac().click(x, y, button, count)
            return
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
        elif self.backend in ("portal", "mutter"):
            self._remote().button(button, down)
        elif self.backend == "mac":
            if self.last_point is not None:
                self._mac().last_point = self.last_point
            self._mac().mouse_button(button, down)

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
        elif self.backend in ("portal", "mutter"):
            self._remote().scroll(dx, dy)
        elif self.backend == "mac":
            self._mac().scroll(dx, dy)

    def _type_text(self, text: str) -> None:
        if self.backend == "xdotool":
            self._run(["xdotool", "type", "--delay", "12", "--", text])
        elif self.backend == "ydotool":
            self._run(["ydotool", "type", "--key-delay", "12", "--", text])
        elif self.backend in ("portal", "mutter"):
            self._remote().type_text(text)
        elif self.backend == "mac":
            self._mac().type_text(text)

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
        elif self.backend in ("portal", "mutter"):
            self._remote().press(key)
        elif self.backend == "mac":
            self._mac().press(key)

    def _key_event(self, key: str, down: bool) -> None:
        if self.backend == "xdotool":
            self._run(["xdotool", "keydown" if down else "keyup",
                       xdotool_key(key)])
        elif self.backend == "ydotool":
            code = evdev_code(key)
            if code is None:
                raise RuntimeError(f"unknown key {key!r}")
            self._run(["ydotool", "key", f"{code}:{1 if down else 0}"])
        elif self.backend in ("portal", "mutter"):
            self._remote().key_event(key, down)
        elif self.backend == "mac":
            self._mac().key_event(key, down)


def pointer_position(backend: str) -> tuple[int, int] | None:
    """Current pointer location where readable (X11, macOS+Quartz)."""
    if backend == "mac":
        from . import mac
        return mac.mac_input().pointer_position()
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



# ------------------------------------------------------------ app launching
def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def app_match_score(wanted: str, name: str, app_id: str,
                    keywords: str = "", exec_cmd: str = "") -> int:
    """Fuzzy score for open "X" against a desktop entry. 0 = no match.

    Exact name/id wins, then name prefix, then token containment
    ("Chromium" -> "Chromium Web Browser"), then substring, then
    keyword / executable basename matches.
    """
    want = _norm(wanted)
    if not want:
        return 0
    name_n = _norm(name)
    id_n = _norm(app_id.replace(".desktop", ""))
    want_tokens = want.split()
    if want == name_n or want == id_n:
        return 100
    if name_n.startswith(want + " ") or id_n.startswith(want + " "):
        return 85
    name_tokens = name_n.split()
    if all(t in name_tokens for t in want_tokens):
        return 75
    if want in name_n or want in id_n:
        return 65
    if all(t in id_n.split() for t in want_tokens):
        return 60
    kw_tokens = _norm(keywords).split()
    if all(t in kw_tokens for t in want_tokens):
        return 45
    exe = _norm(Path(shlex.split(exec_cmd)[0]).name) if exec_cmd.strip() else ""
    if want == exe or all(t in exe.split() for t in want_tokens):
        return 40
    return 0


@dataclass
class DesktopEntry:
    name: str
    app_id: str
    exec_cmd: str = ""
    keywords: str = ""
    no_display: bool = False
    path: str = ""


def desktop_app_dirs(environ: dict | None = None) -> list[Path]:
    env = os.environ if environ is None else environ
    dirs: list[Path] = []
    home = Path(env.get("HOME") or Path.home())
    data_home = env.get("XDG_DATA_HOME")
    dirs.append(Path(data_home) / "applications" if data_home
                else home / ".local/share/applications")
    for base in (env.get("XDG_DATA_DIRS") or "").split(":"):
        if base:
            dirs.append(Path(base) / "applications")
    # Standard locations that must be searched even when the session
    # environment is incomplete (SSH, systemd user, cron).
    dirs += [
        home / ".local/share/flatpak/exports/share/applications",
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
        Path("/var/lib/flatpak/exports/share/applications"),
    ]
    seen, out = set(), []
    for d in dirs:
        if str(d) not in seen:
            seen.add(str(d)); out.append(d)
    return out


def parse_desktop_file(path: Path) -> DesktopEntry | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    fields: dict[str, str] = {}
    in_entry = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            in_entry = line == "[Desktop Entry]"
            continue
        if in_entry and "=" in line:
            key, value = line.split("=", 1)
            fields.setdefault(key.strip(), value.strip())
    if fields.get("Type", "Application") != "Application":
        return None
    if fields.get("Hidden", "").lower() == "true":
        return None
    if not fields.get("Name") or not fields.get("Exec"):
        return None
    return DesktopEntry(
        name=fields["Name"], app_id=path.name,
        exec_cmd=fields["Exec"], keywords=fields.get("Keywords", ""),
        no_display=fields.get("NoDisplay", "").lower() == "true",
        path=str(path))


def find_desktop_app(name: str, dirs: list[Path] | None = None,
                     ) -> DesktopEntry | None:
    best: tuple[int, DesktopEntry] | None = None
    for directory in (dirs if dirs is not None else desktop_app_dirs()):
        try:
            files = sorted(directory.glob("*.desktop"))
        except Exception:
            continue
        for path in files:
            entry = parse_desktop_file(path)
            if entry is None:
                continue
            score = app_match_score(name, entry.name, entry.app_id,
                                    entry.keywords, entry.exec_cmd)
            if score <= 0:
                continue
            if entry.no_display:
                score -= 25
            if best is None or score > best[0]:
                best = (score, entry)
    return best[1] if best and best[0] > 0 else None


def launch_desktop_entry(entry: DesktopEntry) -> str:
    # Prefer Gio with the exact file (handles snap/flatpak Exec
    # wrappers and activation properly).
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio
        app = Gio.DesktopAppInfo.new_from_filename(entry.path)
        if app is not None and app.launch([], None):
            return f"launched {entry.name}"
    except Exception:
        pass
    argv = [a for a in shlex.split(entry.exec_cmd)
            if not re.fullmatch(r"%[a-zA-Z]", a)]
    if not argv:
        raise RuntimeError(f"desktop entry {entry.app_id} has no Exec")
    env = dict(os.environ)
    # Snap/flatpak desktop dirs may be absent in this session; the
    # launched app should still see a complete data path.
    extra = "/var/lib/snapd/desktop:/var/lib/flatpak/exports/share"
    env["XDG_DATA_DIRS"] = (env.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
                            + ":" + extra)
    subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return f"launched {entry.name}"


def clamp_to_stream(streams: list, stream_id, lx: int, ly: int):
    for sid, _px, _py, w, h in streams:
        if sid == stream_id:
            return (min(max(lx, 0), max(w - 1, 0)),
                    min(max(ly, 0), max(h - 1, 0)))
    return lx, ly


# --------------------------------------------------------------- portal input
def pick_stream(streams: list, x: int, y: int):
    """Choose the portal stream containing desktop point (x, y).

    streams: [(stream_id, pos_x, pos_y, width, height), ...]
    Returns (stream_id, local_x, local_y) or None when no streams.
    """
    if not streams:
        return None
    for sid, px, py, w, h in streams:
        if px <= x < px + w and py <= y < py + h:
            return sid, x - px, y - py
    sid, px, py, w, h = streams[0]
    return sid, min(max(x - px, 0), max(w - 1, 0)), \
        min(max(y - py, 0), max(h - 1, 0))


KEYSYMS = {"\n": 0xFF0D, "\r": 0xFF0D, "\t": 0xFF09, "\x1b": 0xFF1B,
           "\x7f": 0xFFFF}


def keysym_for(ch: str) -> int:
    return KEYSYMS.get(ch, ord(ch))


class PortalInput:
    """xdg-desktop-portal RemoteDesktop session (Wayland GNOME/KDE).

    Creating the session shows the compositor's consent prompt once;
    a restore token (persist_mode) makes later sessions silent where
    the portal supports it. ScreenCast sources are selected on the
    same session so absolute pointer motion has a stream to address.
    The session is kept for the process lifetime.
    """

    def __init__(self) -> None:
        self._bus = None
        self._session = None
        self._streams: list = []
        self._error = ""

    # restore token: shared with capture, 0600 in the state dir
    # (screen.py owns it; settings saves can never wipe the grant)
    def _load_token(self) -> str:
        from .screen import load_portal_token
        return load_portal_token()

    def _save_token(self, token: str) -> None:
        from .screen import save_portal_token
        save_portal_token(token)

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

        def request(interface: str, method: str, variant,
                    timeout_s: int = 60) -> dict:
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
                    interface, method,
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

        rd = "org.freedesktop.portal.RemoteDesktop"
        created = request(rd, "CreateSession", lambda token: GLib.Variant(
            "(a{sv})", ({"handle_token": GLib.Variant("s", token),
                         "session_handle_token": GLib.Variant(
                             "s", token + "s")},)))
        session = created.get("session_handle", "")
        if not session:
            raise RuntimeError("portal did not return a session")
        restore = self._load_token()

        def persist_opts(token):
            opts = {"handle_token": GLib.Variant("s", token),
                    "persist_mode": GLib.Variant("u", 2)}
            if restore:
                opts["restore_token"] = GLib.Variant("s", restore)
            return opts

        def select_devices(token):
            opts = persist_opts(token)
            opts["types"] = GLib.Variant("u", 3)  # keyboard | pointer
            return GLib.Variant("(oa{sv})", (session, opts))

        request(rd, "SelectDevices", select_devices)
        # ScreenCast sources on the same session: absolute motion is
        # addressed per stream. Best-effort — keyboard/button still
        # work without it, and move() falls back to stream 0.
        try:
            def select_sources(token):
                opts = persist_opts(token)
                opts["types"] = GLib.Variant("u", 1)      # monitor
                opts["multiple"] = GLib.Variant("b", True)
                opts["cursor_mode"] = GLib.Variant("u", 2)  # embedded
                return GLib.Variant("(oa{sv})", (session, opts))

            request("org.freedesktop.portal.ScreenCast",
                    "SelectSources", select_sources)
        except Exception:
            pass
        started = request(rd, "Start", lambda token: GLib.Variant(
            "(osa{sv})", (session, "", {
                "handle_token": GLib.Variant("s", token)})))
        self._save_token(started.get("restore_token", ""))
        streams = []
        for entry in started.get("streams", []) or []:
            try:
                sid, props = entry
                pos = props.get("position", (0, 0))
                size = props.get("size", (0, 0))
                streams.append((int(sid), int(pos[0]), int(pos[1]),
                                int(size[0]), int(size[1])))
            except Exception:
                continue
        self._streams = streams
        self._session = session

    def _call(self, method: str, variant) -> None:
        self._ensure()
        self._bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.RemoteDesktop", method, variant,
            None, self._Gio.DBusCallFlags.NONE, 5000, None)

    def move(self, x: int, y: int) -> None:
        self._ensure()
        picked = pick_stream(self._streams, x, y)
        if picked is None:
            raise RuntimeError(
                "portal session has no screen streams, so absolute "
                "pointer motion cannot be addressed (stream 0 is "
                "invalid); re-run and approve the screen-share "
                "consent, or use the Mutter backend on GNOME")
        sid, lx, ly = picked
        self._call("NotifyPointerMotionAbsolute", self._GLib.Variant(
            "(oa{sv}udd)", (self._session, {}, sid,
                            float(lx), float(ly))))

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
        # Keysyms are layout-independent for printable text.
        self._ensure()
        for ch in text:
            keysym = keysym_for(ch)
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


# --------------------------------------------------------------- mutter input
class MutterInput:
    """GNOME Mutter RemoteDesktop + ScreenCast over D-Bus.

    Native GNOME path: no consent prompt, absolute pointer motion
    addressed per monitor stream, keyboard by keycode/keysym. Works
    on any GNOME Wayland session where the Mutter interfaces answer.
    """

    def __init__(self) -> None:
        self._bus = None
        self._rd = None          # remote-desktop session path
        self._streams: list = []  # [(stream_path, x, y, w, h)]
        self._error = ""

    def _ensure(self) -> None:
        if self._rd:
            return
        if self._error:
            raise RuntimeError(self._error)
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as exc:
            self._error = "mutter input needs PyGObject (gi)"
            raise RuntimeError(self._error) from exc
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._bus, self._Gio, self._GLib = bus, Gio, GLib

        def call(dest, path, iface, method, variant=None):
            return bus.call_sync(dest, path, iface, method, variant,
                                 None, Gio.DBusCallFlags.NONE, 10000, None)

        self._call_raw = call
        # Logical monitors: position + size + connector names.
        state = call("org.gnome.Mutter.DisplayConfig",
                     "/org/gnome/Mutter/DisplayConfig",
                     "org.gnome.Mutter.DisplayConfig",
                     "GetCurrentState").unpack()
        _serial, monitors, logical, _props = state
        mode_size = {}
        for mon in monitors:
            connector = mon[0][0]
            for mode in mon[1]:
                if mode[6].get("is-current"):
                    mode_size[connector] = (mode[1], mode[2])
        rd = call("org.gnome.Mutter.RemoteDesktop",
                  "/org/gnome/Mutter/RemoteDesktop",
                  "org.gnome.Mutter.RemoteDesktop",
                  "CreateSession").unpack()[0]
        sid = call("org.gnome.Mutter.RemoteDesktop", rd,
                   "org.freedesktop.DBus.Properties", "Get",
                   GLib.Variant(
                       "(ss)",
                       ("org.gnome.Mutter.RemoteDesktop.Session",
                        "SessionId"))).unpack()[0]
        sc = call("org.gnome.Mutter.ScreenCast",
                  "/org/gnome/Mutter/ScreenCast",
                  "org.gnome.Mutter.ScreenCast", "CreateSession",
                  GLib.Variant("(a{sv})", (
                      {"remote-desktop-session-id":
                       GLib.Variant("s", sid)},))).unpack()[0]
        streams = []
        for entry in logical:
            x, y, scale = entry[0], entry[1], entry[2] or 1.0
            for mon in entry[5]:
                connector = mon[0]
                stream = call("org.gnome.Mutter.ScreenCast", sc,
                              "org.gnome.Mutter.ScreenCast.Session",
                              "RecordMonitor",
                              GLib.Variant("(sa{sv})",
                                           (connector, {}))).unpack()[0]
                w, h = mode_size.get(connector, (1920, 1080))
                streams.append((stream, int(x), int(y),
                                int(w / scale), int(h / scale)))
        # Starting the remote-desktop session starts the linked
        # screencast session with it.
        call("org.gnome.Mutter.RemoteDesktop", rd,
             "org.gnome.Mutter.RemoteDesktop.Session", "Start")
        self._streams = streams
        self._rd = rd

    def _notify(self, method: str, variant) -> None:
        self._ensure()
        self._call_raw("org.gnome.Mutter.RemoteDesktop", self._rd,
                       "org.gnome.Mutter.RemoteDesktop.Session",
                       method, variant)

    def move(self, x: int, y: int) -> None:
        self._ensure()
        picked = pick_stream(self._streams, x, y)
        if picked is None:
            raise RuntimeError("mutter: no monitor streams")
        stream, lx, ly = picked
        lx, ly = clamp_to_stream(self._streams, stream, lx, ly)
        self._notify("NotifyPointerMotionAbsolute",
                     self._GLib.Variant("(sdd)",
                                        (stream, float(lx), float(ly))))

    def button(self, button: str, down: bool) -> None:
        self._ensure()
        code = {"left": 272, "right": 273, "middle": 274}[button]
        self._notify("NotifyPointerButton",
                     self._GLib.Variant("(ib)", (code, down)))

    def scroll(self, dx: int, dy: int) -> None:
        self._ensure()
        # Mutter axis flags: 0 = continuous. Scale steps to pixels.
        self._notify("NotifyPointerAxis",
                     self._GLib.Variant("(ddu)", (float(dx * 10),
                                                  float(dy * 10), 0)))

    def key_event(self, key: str, down: bool) -> None:
        self._ensure()
        code = evdev_code(key)
        if code is None:
            raise RuntimeError(f"unknown key {key!r}")
        self._notify("NotifyKeyboardKeycode",
                     self._GLib.Variant("(ub)", (code, down)))

    def press(self, key: str) -> None:
        parts = key.split("+")
        for part in parts:
            self.key_event(part.strip(), True)
        for part in reversed(parts):
            self.key_event(part.strip(), False)

    def type_text(self, text: str) -> None:
        self._ensure()
        for ch in text:
            keysym = keysym_for(ch)
            for state in (True, False):
                self._notify("NotifyKeyboardKeysym",
                             self._GLib.Variant("(ub)", (keysym, state)))
            time.sleep(0.01)


_MUTTER: MutterInput | None = None


def mutter_input() -> MutterInput:
    global _MUTTER
    if _MUTTER is None:
        _MUTTER = MutterInput()
    return _MUTTER
