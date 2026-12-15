"""Safety gate: risk assessment, stop/pause control, key scrubbing.

Rules enforced here and in the agent loop:
- Dry-run is the default; live input needs explicit opt-in.
- Irreversible-looking actions (send / delete / buy / pay / submit ...)
  need confirmation before they run.
- Esc twice within one second stops everything and releases held input.
- The user's own mouse/keyboard activity pauses Drive and Dry-run.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass

from .grammar import Command

RISKY_WORDS = (
    "send", "delete", "remove", "trash", "buy", "purchase", "pay",
    "checkout", "submit", "confirm order", "place order", "transfer",
    "withdraw", "publish", "post now", "erase", "format", "uninstall",
    "shut down", "restart now", "discard", "empty trash",
)
_RISKY_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in RISKY_WORDS) + r")\b",
                       re.IGNORECASE)
# Pressing Enter right after typing in a chat/mail context is how messages
# get sent; the loop flags press-enter when the recent context mentions it.
_SEND_CONTEXT = re.compile(r"\b(message|mail|email|chat|reply|comment)\b",
                           re.IGNORECASE)


@dataclass
class Risk:
    level: str          # "ok" | "confirm" | "block"
    reason: str = ""


def assess(cmd: Command, context_text: str = "",
           frame_size: tuple[int, int] | None = None,
           element_label: str = "") -> Risk:
    """Assess one command. `context_text` is recent say/note/task text plus
    the user's request; `element_label` is the AT-SPI label for #N verbs."""
    if frame_size and cmd.point is not None:
        x, y = cmd.point
        w, h = frame_size
        if not (0 <= x < w and 0 <= y < h):
            return Risk("block",
                        f"coordinates {x},{y} outside frame {w}x{h}")
    haystacks = [element_label]
    if cmd.verb in ("type", "type_elem", "say", "note", "open"):
        haystacks.append(str(cmd.args[-1]))
    for text in haystacks:
        m = _RISKY_RE.search(text or "")
        if m and cmd.verb in ("click", "double", "press_elem", "press"):
            return Risk("confirm", f"looks irreversible: '{m.group(0)}'")
        if m and element_label:
            return Risk("confirm", f"element looks irreversible: '{m.group(0)}'")
    if cmd.verb == "press" and str(cmd.args[0]).lower() in ("enter", "return"):
        if _SEND_CONTEXT.search(context_text or ""):
            return Risk("confirm", "Enter may send a message")
    if cmd.verb in ("click", "double", "press_elem"):
        m = _RISKY_RE.search(context_text or "")
        # Only escalate on context when the command itself is a commit-like
        # click and the context names the irreversible act as the goal.
        if m and re.search(r"\b(click|press|tap|hit)\b[^.]{0,40}\b"
                           + re.escape(m.group(0)) + r"\b",
                           context_text, re.IGNORECASE):
            return Risk("confirm", f"context says click '{m.group(0)}'")
    return Risk("ok")


_KEY_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"AIza[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(api[_-]?key|authorization|bearer)\s*[:=]?\s*\S+"),
    # Cookie/session material (e.g. muse-mcp auth): never surface it.
    re.compile(r"(?i)hatch_sess\S*"),
    re.compile(r"(?i)\b(cookie|set-cookie|token|password)"
               r"\s*[:=]\s*\S+"),
]


def scrub(text: str, known_keys: list[str] | None = None) -> str:
    """Remove anything that looks like a credential from an error/log line."""
    out = text or ""
    for key in known_keys or []:
        if key:
            out = out.replace(key, "***")
    for pat in _KEY_PATTERNS:
        out = pat.sub("***", out)
    return out


class StopControl:
    """Shared stop/pause state. Esc-Esc (two Esc within 1s) = full stop."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._last_esc = 0.0
        self._lock = threading.Lock()
        self.reason = ""

    def request_stop(self, reason: str = "stopped by user") -> None:
        self.reason = reason
        self._stop.set()

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def note_escape(self, now: float | None = None) -> bool:
        """Feed an Esc press; returns True when this completes Esc-Esc."""
        now = time.monotonic() if now is None else now
        with self._lock:
            double = (now - self._last_esc) <= 1.0
            self._last_esc = now
        if double:
            self.request_stop("Esc pressed twice")
        return double

    def wait_if_paused(self, timeout: float = 0.1) -> bool:
        """Block while paused; False if stopped meanwhile."""
        while self._paused.is_set() and not self._stop.is_set():
            time.sleep(timeout)
        return not self._stop.is_set()


class EscListener:
    """Best-effort global Esc watcher.

    Paths, in order: evdev (Linux, if installed and /dev/input
    readable), pynput (if installed; on macOS it needs the
    Accessibility/Input Monitoring permission). The GUI registers
    its own key handler instead.
    `available` tells the caller whether live mode may start at all.
    """

    def __init__(self, control: StopControl) -> None:
        self.control = control
        self.method = ""
        self._thread: threading.Thread | None = None
        self._alive = threading.Event()

    def probe(self) -> str:
        try:
            import evdev  # noqa: F401
            import glob
            import os
            for path in glob.glob("/dev/input/event*"):
                if os.access(path, os.R_OK):
                    return "evdev"
        except Exception:
            pass
        try:
            import pynput  # noqa: F401
            return "pynput"
        except Exception:
            pass
        return ""

    @property
    def available(self) -> bool:
        return bool(self.method or self.probe())

    def start(self) -> bool:
        self.method = self.probe()
        if not self.method:
            return False
        self._alive.set()
        target = self._run_evdev if self.method == "evdev" else self._run_pynput
        self._thread = threading.Thread(target=target, daemon=True,
                                        name="swoop-esc")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._alive.clear()

    def _run_evdev(self) -> None:
        import glob
        import selectors

        import evdev
        devices = []
        for path in glob.glob("/dev/input/event*"):
            try:
                dev = evdev.InputDevice(path)
                if evdev.ecodes.KEY_ESC in dev.capabilities().get(
                        evdev.ecodes.EV_KEY, []):
                    devices.append(dev)
            except Exception:
                continue
        sel = selectors.DefaultSelector()
        for dev in devices:
            sel.register(dev, selectors.EVENT_READ)
        while self._alive.is_set() and not self.control.stopped:
            for key, _ in sel.select(timeout=0.5):
                try:
                    for event in key.fileobj.read():
                        if (event.type == evdev.ecodes.EV_KEY
                                and event.code == evdev.ecodes.KEY_ESC
                                and event.value == 1):
                            self.control.note_escape()
                except Exception:
                    pass

    def _run_pynput(self) -> None:
        from pynput import keyboard

        def on_press(key):
            if key == keyboard.Key.esc:
                self.control.note_escape()
            if not self._alive.is_set():
                return False
            return None

        with keyboard.Listener(on_press=on_press) as listener:
            while self._alive.is_set() and not self.control.stopped:
                time.sleep(0.2)
            listener.stop()
