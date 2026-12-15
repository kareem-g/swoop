"""Desktop app: GTK4 + libadwaita preferred, GTK3 fallback.

No desktop environment is required: tray (StatusNotifier/AppIndicator)
and layer-shell overlay are used when present and skipped quietly when
not; the plain window always works. The GUI talks to the local brain
server over WebSocket, auto-starting it from this same Python (venv)
when nothing answers, and stopping the one it started on quit. Keys
reach the brain only through the child process environment.

Push-to-talk: hold Ctrl+Space in the app window, or hold the Talk
button. A global shortcut is requested from the desktop portal on
Wayland (best-effort); `swoop doctor` reports what is actually live.
Esc twice stops the running task.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

from .backends import choose_backends, probe_env
from .brain import DEFAULT_PORT, brain_alive, decode_frame
from .config import Settings, store_key
from .safety import StopControl

STATES = ("idle", "listening", "thinking", "working", "paused",
          "error", "done")
STATE_COLORS = {
    "idle": (0.55, 0.55, 0.65), "listening": (0.2, 0.85, 0.55),
    "thinking": (0.49, 0.36, 1.0), "working": (0.49, 0.36, 1.0),
    "paused": (1.0, 0.72, 0.2), "error": (1.0, 0.35, 0.35),
    "done": (0.2, 0.85, 0.55),
}


class BrainClient:
    """Minimal WebSocket client for the local brain."""

    def __init__(self, on_message, port: int = DEFAULT_PORT) -> None:
        self.on_message = on_message
        self.port = port
        self.sock: socket.socket | None = None
        self._lock = threading.Lock()

    def connect(self) -> bool:
        try:
            self.sock = socket.create_connection(
                ("127.0.0.1", self.port), timeout=3)
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            response = b""
            while b"\r\n\r\n" not in response:
                chunk = self.sock.recv(4096)
                if not chunk:
                    return False
                response += chunk
            if b"101" not in response.split(b"\r\n")[0]:
                return False
            self._initial = response.partition(b"\r\n\r\n")[2]
            threading.Thread(target=self._reader, daemon=True).start()
            return True
        except OSError:
            return False

    def _reader(self) -> None:
        buffer = getattr(self, "_initial", b"")
        while self.sock is not None:
            decoded = decode_frame(buffer)
            if decoded is None:
                try:
                    chunk = self.sock.recv(65536)
                except OSError:
                    break
                if not chunk:
                    break
                buffer += chunk
                continue
            opcode, payload, used = decoded
            buffer = buffer[used:]
            if opcode == 0x8:
                break
            if opcode in (0x1, 0x2):
                try:
                    self.on_message(json.loads(payload.decode()))
                except Exception:
                    pass

    def send(self, obj: dict) -> None:
        if self.sock is None:
            return
        payload = json.dumps(obj).encode()
        mask = os.urandom(4)
        header = bytes([0x81])
        if len(payload) < 126:
            header += bytes([0x80 | len(payload)])
        elif len(payload) < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", len(payload))
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", len(payload))
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._lock:
            try:
                self.sock.sendall(header + mask + masked)
            except OSError:
                pass

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def ensure_brain(settings: Settings) -> subprocess.Popen | None:
    """Start the brain from this interpreter/venv if nothing answers."""
    if brain_alive():
        return None
    if not settings.autostart_brain:
        return None
    env = dict(os.environ)  # keys travel via environment only
    proc = subprocess.Popen(
        [sys.executable, "-m", "swoop", "serve",
         "--port", str(DEFAULT_PORT)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        if brain_alive():
            break
        time.sleep(0.1)
    return proc


def main() -> int:
    try:
        import gi
        gi.require_version("GLib", "2.0")
        from gi.repository import GLib
        GLib.set_prgname("swoop")
        GLib.set_application_name("Swoop")
    except Exception:
        pass
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        return _main_gtk4()
    except Exception:
        pass
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        return _main_gtk3()
    except Exception:
        print("No GTK available. The CLI, brain and MCP work headless:\n"
              "  swoop doctor   (shows the exact install command)\n"
              "  swoop demo", file=sys.stderr)
        return 1


# --------------------------------------------------------------------- GTK4
def _main_gtk4() -> int:
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk
    try:
        gi.require_version("Adw", "1")
        from gi.repository import Adw
        AppBase, WindowBase = Adw.Application, Adw.ApplicationWindow
        has_adw = True
    except Exception:
        AppBase, WindowBase = Gtk.Application, Gtk.ApplicationWindow
        has_adw = False

    settings = Settings.load()
    env = probe_env()
    layer_ok = False
    try:
        gi.require_version("Gtk4LayerShell", "1.0")
        layer_ok = True
    except Exception:
        pass
    choice = choose_backends(env, has_layer_shell=layer_ok)
    control = StopControl()

    class Companion(Gtk.Window):
        """Always-on-top companion; flies to the target before acting."""

        def __init__(self, app):
            super().__init__(application=app, title="Swoop companion")
            self.set_decorated(False)
            self.set_default_size(120, 44)
            self.state = "idle"
            self._pos = (80, 80)
            self._target = (80, 80)
            label = Gtk.Label(label="● idle")
            label.set_margin_top(10)
            label.set_margin_bottom(10)
            label.set_margin_start(14)
            label.set_margin_end(14)
            self.label = label
            self.set_child(label)
            if layer_ok and env.is_wayland:
                try:
                    from gi.repository import Gtk4LayerShell as LayerShell
                    LayerShell.init_for_window(self)
                    LayerShell.set_layer(self, LayerShell.Layer.OVERLAY)
                    LayerShell.set_anchor(
                        self, LayerShell.Edge.LEFT, True)
                    LayerShell.set_anchor(
                        self, LayerShell.Edge.TOP, True)
                    self._layer = LayerShell
                except Exception:
                    self._layer = None
            else:
                self._layer = None
            GLib.timeout_add(33, self._tick)

        def set_state(self, state: str) -> None:
            self.state = state if state in STATES else "idle"
            self.label.set_text(f"● {self.state}")

        def fly_to(self, x: int, y: int) -> None:
            self._target = (max(0, x - 20), max(0, y - 20))
            self.present()

        def _tick(self) -> bool:
            x, y = self._pos
            tx, ty = self._target
            # Smooth ease toward the target.
            nx = x + (tx - x) * 0.18
            ny = y + (ty - y) * 0.18
            if abs(nx - x) > 0.5 or abs(ny - y) > 0.5:
                self._pos = (nx, ny)
                if self._layer is not None:
                    try:
                        self._layer.set_margin(
                            self, self._layer.Edge.LEFT, int(nx))
                        self._layer.set_margin(
                            self, self._layer.Edge.TOP, int(ny))
                    except Exception:
                        pass
                # On plain Wayland a client cannot position its own
                # surface; the companion then stays where the
                # compositor put it (doctor explains this).
            return True

    class SwoopWindow(WindowBase):
        def __init__(self, app):
            super().__init__(application=app, title="Swoop")
            self.set_default_size(460, 640)
            self.settings = settings
            self.brain_proc = ensure_brain(settings)
            self.companion = Companion(app)
            self.client = BrainClient(
                lambda msg: GLib.idle_add(self._on_brain, msg))
            self._recorder = None
            self._confirm_timer = None

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            box.set_margin_top(16)
            box.set_margin_bottom(16)
            box.set_margin_start(16)
            box.set_margin_end(16)

            title = Gtk.Label(label="Swoop")
            title.add_css_class("title-1")
            tagline = Gtk.Label(label="Talk, it clicks.")
            tagline.add_css_class("dim-label")
            box.append(title)
            box.append(tagline)

            self.status = Gtk.Label(label="idle")
            self.status.set_xalign(0)
            box.append(self.status)

            self.entry = Gtk.Entry()
            self.entry.set_placeholder_text(
                "Type a request, e.g. open the notes app and type my list")
            self.entry.connect("activate", lambda *_: self._send_text())
            box.append(self.entry)

            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.talk = Gtk.Button(label="Hold to talk (Ctrl+Space)")
            press = Gtk.GestureClick()
            press.connect("pressed", lambda *_: self._talk_start())
            press.connect("released", lambda *_: self._talk_stop())
            self.talk.add_controller(press)
            row.append(self.talk)
            go = Gtk.Button(label="Go")
            go.add_css_class("suggested-action")
            go.connect("clicked", lambda *_: self._send_text())
            row.append(go)
            stop = Gtk.Button(label="Stop")
            stop.add_css_class("destructive-action")
            stop.connect("clicked", lambda *_: self._stop())
            row.append(stop)
            box.append(row)

            self.mode = Gtk.DropDown.new_from_strings(
                ["Dry-run", "Background", "Drive"])
            self.mode.set_selected(
                {"dry-run": 0, "background": 1, "drive": 2}.get(
                    settings.mode, 0))
            box.append(Gtk.Label(label="Mode", xalign=0))
            box.append(self.mode)

            box.append(Gtk.Label(label="Model (vendor:model)", xalign=0))
            self.provider = Gtk.Entry(text=settings.provider)
            box.append(self.provider)
            box.append(Gtk.Label(
                label="API key (stored in the keyring, never in a file; "
                      "not needed for claude-session models)",
                xalign=0))
            self.key_entry = Gtk.PasswordEntry()
            self.key_entry.set_show_peek_icon(True)
            box.append(self.key_entry)
            save_key = Gtk.Button(label="Save key to keyring")
            save_key.connect("clicked", lambda *_: self._save_key())
            box.append(save_key)

            self.allow_drive = Gtk.CheckButton(
                label="Allow Drive (real pointer/keyboard)")
            self.allow_drive.set_active(settings.allow_drive)
            box.append(self.allow_drive)
            self.autostart = Gtk.CheckButton(
                label="Start the brain automatically")
            self.autostart.set_active(settings.autostart_brain)
            box.append(self.autostart)
            box.append(Gtk.Label(label="Accent colour (#rrggbb)", xalign=0))
            self.accent = Gtk.Entry(text=settings.accent)
            box.append(self.accent)
            save = Gtk.Button(label="Save settings")
            save.connect("clicked", lambda *_: self._save_settings())
            box.append(save)

            box.append(Gtk.Label(label="Setup checklist", xalign=0))
            from .doctor import run_checks
            checks, _info = run_checks()
            checklist = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                spacing=2)
            for check in checks:
                mark = "✓" if check.ok else "✗"
                text = f"{mark} {check.name}: {check.detail}"
                if check.fix:
                    text += f"\n    fix: {check.fix}"
                label = Gtk.Label(label=text, xalign=0, wrap=True)
                checklist.append(label)
            scroller = Gtk.ScrolledWindow()
            scroller.set_child(checklist)
            scroller.set_min_content_height(150)
            scroller.set_vexpand(True)
            box.append(scroller)

            self.log = Gtk.Label(label="", xalign=0, wrap=True)
            box.append(self.log)

            if has_adw:
                view = Adw.ToolbarView()
                view.add_top_bar(Adw.HeaderBar())
                view.set_content(box)
                self.set_content(view)
            else:
                self.set_child(box)

            keys = Gtk.EventControllerKey()
            keys.connect("key-pressed", self._key_pressed)
            keys.connect("key-released", self._key_released)
            self.add_controller(keys)
            self.connect("close-request", self._on_close)

            if self.client.connect():
                self._set_status("idle — brain connected")
            else:
                self._set_status(
                    "brain not reachable; run `swoop serve` or enable "
                    "auto-start")
            self.companion.present()

        # ------------------------------------------------------------ ui
        def _set_status(self, text: str) -> None:
            self.status.set_text(text)

        def _append_log(self, text: str) -> None:
            lines = (self.log.get_text() + "\n" + text).strip().splitlines()
            self.log.set_text("\n".join(lines[-8:]))

        def _mode_value(self) -> str:
            return ["dry-run", "background", "drive"][
                self.mode.get_selected()]

        def _save_settings(self) -> None:
            self.settings.mode = self._mode_value()
            self.settings.provider = self.provider.get_text().strip()
            self.settings.allow_drive = self.allow_drive.get_active()
            self.settings.autostart_brain = self.autostart.get_active()
            self.settings.accent = self.accent.get_text().strip() \
                or self.settings.accent
            self.settings.save()
            self._append_log("settings saved")

        def _save_key(self) -> None:
            key = self.key_entry.get_text().strip()
            vendor = self.provider.get_text().split(":", 1)[0].strip()
            if vendor == "claude-session":
                self.key_entry.set_text("")
                self._append_log(
                    "no API key needed: claude-session uses your "
                    "Claude Code login (run `claude` once to log in)")
                return
            if key and vendor and store_key(vendor, key):
                self.key_entry.set_text("")
                self._append_log(f"key saved to keyring for {vendor}")
            else:
                self._append_log(
                    "could not save key (secret-tool missing?); use an "
                    "environment variable instead")

        def _send_text(self) -> None:
            text = self.entry.get_text().strip()
            if not text:
                return
            self._save_settings()
            self.companion.set_state("thinking")
            self.client.send({"type": "run", "text": text,
                              "mode": self._mode_value(),
                              "provider": self.provider.get_text().strip()})

        def _talk_start(self) -> None:
            from .voice import Recorder
            self.companion.set_state("listening")
            self._set_status("listening… release to send")
            self._recorder = Recorder(choice.audio)
            try:
                self._recorder.start()
            except Exception as exc:
                self._append_log(str(exc))
                self._recorder = None

        def _talk_stop(self) -> None:
            if self._recorder is None:
                return
            try:
                wav = self._recorder.stop()
            except Exception as exc:
                self._append_log(str(exc))
                self.companion.set_state("error")
                return
            finally:
                self._recorder = None
            self.companion.set_state("thinking")
            self._save_settings()
            self.client.send({
                "type": "run", "mode": self._mode_value(),
                "provider": self.provider.get_text().strip(),
                "audio_b64": base64.b64encode(
                    wav.read_bytes()).decode()})

        def _stop(self) -> None:
            self.client.send({"type": "stop"})
            self.companion.set_state("idle")
            self._set_status("stopped")

        def _key_pressed(self, _c, keyval, _code, state):
            from gi.repository import Gdk
            name = Gdk.keyval_name(keyval) or ""
            if name == "Escape":
                if control.note_escape():
                    self._stop()
            if name == "space" and state & Gdk.ModifierType.CONTROL_MASK:
                if self._recorder is None:
                    self._talk_start()
            return False

        def _key_released(self, _c, keyval, _code, _state):
            from gi.repository import Gdk
            if (Gdk.keyval_name(keyval) or "") == "space" \
                    and self._recorder is not None:
                self._talk_stop()
            return False

        # --------------------------------------------------------- brain
        def _on_brain(self, msg: dict) -> bool:
            kind = msg.get("type")
            if kind == "state":
                state = msg.get("state", "idle")
                self.companion.set_state(state)
                self._set_status(state + (
                    f" — {msg['summary']}" if msg.get("summary") else ""))
            elif kind == "say":
                self._append_log(f"swoop: {msg.get('text', '')}")
            elif kind == "transcript":
                self._append_log(f"heard: {msg.get('text', '')}")
            elif kind == "command":
                self.companion.set_state("working")
                point = msg.get("point")
                if point:
                    self.companion.fly_to(int(point[0]), int(point[1]))
                self._append_log(f"-> {msg.get('command', '')}")
            elif kind == "confirm":
                self._confirm_pill(msg.get("command", ""),
                                   msg.get("reason", ""))
            elif kind == "result":
                self.companion.set_state("done" if msg.get("done")
                                         else "idle")
                self._append_log(msg.get("summary", ""))
            elif kind == "error":
                self.companion.set_state("error")
                self._append_log(f"error: {msg.get('error', '')}")
            return False

        def _confirm_pill(self, command: str, reason: str) -> None:
            """Confirmation pill with countdown; default is Cancel."""
            countdown = max(1, self.settings.confirm_countdown_s)
            dialog = Gtk.Window(title="Confirm", transient_for=self,
                                modal=True)
            dialog.set_decorated(False)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            for margin in ("top", "bottom", "start", "end"):
                getattr(box, f"set_margin_{margin}")(16)
            label = Gtk.Label(
                label=f"Risky action:\n{command}\n({reason})", wrap=True)
            box.append(label)
            timer_label = Gtk.Label(
                label=f"Cancelling in {countdown}s unless you choose Now")
            box.append(timer_label)
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            cancel = Gtk.Button(label="Cancel")
            now = Gtk.Button(label="Now")
            now.add_css_class("destructive-action")
            row.append(cancel)
            row.append(now)
            box.append(row)
            dialog.set_child(box)

            state = {"left": countdown, "done": False}

            def answer(allow: bool):
                if state["done"]:
                    return
                state["done"] = True
                self.client.send({"type": "confirm_answer",
                                  "allow": allow})
                dialog.close()

            cancel.connect("clicked", lambda *_: answer(False))
            now.connect("clicked", lambda *_: answer(True))

            def tick() -> bool:
                if state["done"]:
                    return False
                state["left"] -= 1
                if state["left"] <= 0:
                    answer(False)
                    return False
                timer_label.set_text(
                    f"Cancelling in {state['left']}s unless you choose Now")
                return True

            GLib.timeout_add_seconds(1, tick)
            dialog.present()

        def _on_close(self, *_):
            self.client.send({"type": "stop"})
            self.client.close()
            if self.brain_proc is not None:
                self.brain_proc.terminate()
            return False

    class App(AppBase):
        def do_activate(self):
            window = SwoopWindow(self)
            window.present()
            _try_tray(window)

    app = App(application_id="si.minicode.swoop")
    return app.run(sys.argv[:1])


def _try_tray(window) -> None:
    """StatusNotifier/AppIndicator tray where the desktop provides one."""
    try:
        import gi
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as Indicator
        from gi.repository import Gtk
        indicator = Indicator.Indicator.new(
            "swoop", "swoop", Indicator.IndicatorCategory.APPLICATION_STATUS)
        indicator.set_status(Indicator.IndicatorStatus.ACTIVE)
        menu = Gtk.Menu()
        show = Gtk.MenuItem(label="Show Swoop")
        show.connect("activate", lambda *_: window.present())
        menu.append(show)
        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda *_: window.close())
        menu.append(quit_item)
        menu.show_all()
        indicator.set_menu(menu)
        window._tray_indicator = indicator  # keep alive
    except Exception:
        pass  # plain window fallback; doctor reports tray availability


# --------------------------------------------------------------------- GTK3
def _main_gtk3() -> int:
    """Fallback window for systems without GTK4. Same brain protocol."""
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    settings = Settings.load()
    brain_proc = ensure_brain(settings)
    window = Gtk.Window(title="Swoop — Talk, it clicks.")
    window.set_default_size(440, 420)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_border_width(16)
    status = Gtk.Label(label="idle (GTK3 fallback window)", xalign=0)
    entry = Gtk.Entry()
    entry.set_placeholder_text("Type a request and press Enter")
    mode = Gtk.ComboBoxText()
    for name in ("Dry-run", "Background", "Drive"):
        mode.append_text(name)
    mode.set_active(0)
    log = Gtk.Label(label="", xalign=0, wrap=True)

    def on_brain(msg):
        if msg.get("type") in ("say", "result", "error"):
            log.set_text(msg.get("text") or msg.get("summary")
                         or msg.get("error", ""))
        if msg.get("type") == "state":
            status.set_text(msg.get("state", "idle"))
        if msg.get("type") == "confirm":
            client.send({"type": "confirm_answer", "allow": False})
            log.set_text("risky action declined (confirm in GTK4 app)")
        return False

    client = BrainClient(lambda msg: GLib.idle_add(on_brain, msg))

    def send(*_):
        text = entry.get_text().strip()
        if text:
            client.send({"type": "run", "text": text,
                         "mode": ["dry-run", "background", "drive"][
                             mode.get_active()],
                         "provider": settings.provider})

    entry.connect("activate", send)
    talk = Gtk.Button(label="Hold to talk")
    recorder = {"rec": None}

    def talk_start(*_):
        from .voice import Recorder
        choice = choose_backends(probe_env())
        recorder["rec"] = Recorder(choice.audio)
        recorder["rec"].start()
        status.set_text("listening…")

    def talk_stop(*_):
        rec = recorder["rec"]
        if rec is None:
            return
        recorder["rec"] = None
        try:
            wav = rec.stop()
            client.send({"type": "run", "mode": "dry-run",
                         "provider": settings.provider,
                         "audio_b64": base64.b64encode(
                             wav.read_bytes()).decode()})
        except Exception as exc:
            log.set_text(str(exc))

    talk.connect("pressed", talk_start)
    talk.connect("released", talk_stop)
    stop = Gtk.Button(label="Stop")
    stop.connect("clicked", lambda *_: client.send({"type": "stop"}))
    for widget in (status, entry, talk, mode, stop, log):
        box.pack_start(widget, False, False, 0)
    window.add(box)
    window.connect("destroy", lambda *_: (
        client.send({"type": "stop"}), client.close(),
        brain_proc.terminate() if brain_proc else None,
        Gtk.main_quit()))
    if client.connect():
        status.set_text("idle — brain connected (GTK3 fallback)")
    window.show_all()
    Gtk.main()
    return 0
