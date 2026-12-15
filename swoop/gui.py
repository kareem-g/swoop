"""Desktop app: GTK4 + libadwaita preferred, GTK3 fallback.

No desktop environment is required: tray (StatusNotifier/AppIndicator)
and layer-shell overlay are used when present and skipped quietly when
not; the plain window always works. The GUI talks to the local brain
server over WebSocket, auto-starting it from this same Python (venv)
when nothing answers, and stopping the one it started on quit. Keys
reach the brain only through the child process environment.

The thinking/status panel lives INSIDE the main window (state,
streamed commands, current target, inline confirmation). A separate
floating companion overlay exists only as an opt-in setting
(floating_companion, off by default).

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
from .config import Settings, get_key, store_key
from .config import key_source
from .provider_catalog import (CATALOG, check_provider,
                               default_base_url, info_for,
                               preset_options, provider_config_string,
                               remembered_model, split_config_string)
from .safety import StopControl

STATES = ("idle", "listening", "thinking", "working", "paused",
          "error", "done")
STATE_COLORS = {
    "idle": (0.55, 0.55, 0.65), "listening": (0.2, 0.85, 0.55),
    "thinking": (0.49, 0.36, 1.0), "working": (0.49, 0.36, 1.0),
    "paused": (1.0, 0.72, 0.2), "error": (1.0, 0.35, 0.35),
    "done": (0.2, 0.85, 0.55),
}


class ThinkingPanel:
    """In-app thinking state: pure logic, rendered by the window.

    Everything the separate companion used to show -- state, the
    streamed command lines, current target, confirmation -- is
    tracked here and displayed inside the main Swoop window.
    """

    def __init__(self, max_lines: int = 12) -> None:
        self.state = "idle"
        self.lines: list[str] = []
        self.target = ""
        self.confirm_text = ""
        self.max_lines = max_lines

    def set_state(self, state: str) -> None:
        self.state = state if state in STATES else "idle"

    def add_line(self, text: str) -> None:
        for line in str(text).splitlines():
            if line.strip() and (not self.lines
                                 or self.lines[-1] != line):
                self.lines.append(line)
        self.lines = self.lines[-self.max_lines:]

    def add_command(self, command: str, point=None) -> None:
        self.set_state("working")
        self.add_line(f"-> {command}")
        if point:
            self.target = f"target {int(point[0])},{int(point[1])}"

    def set_confirm(self, command: str, reason: str) -> None:
        self.confirm_text = f"Risky action: {command} ({reason})"

    def clear_confirm(self) -> None:
        self.confirm_text = ""

    @property
    def state_text(self) -> str:
        return f"● {self.state}"

    @property
    def body_text(self) -> str:
        return "\n".join(self.lines)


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
            # The connect timeout must not stay on the socket: with
            # it, the reader thread died after 3s idle and the GUI
            # silently stopped receiving brain events (thinking
            # panel stuck, no command lines).
            self.sock.settimeout(None)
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
    choice = choose_backends(env, has_layer_shell=layer_ok,
                             capture_pref=settings.capture_backend)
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
            self.panel = ThinkingPanel()
            # Floating companion is opt-in; default is in-app only.
            self.companion = Companion(app) \
                if settings.floating_companion else None
            self.client = BrainClient(
                lambda msg: GLib.idle_add(self._on_brain, msg))
            self._recorder = None
            self._confirm_timer = None
            self._refreshing = False
            self._model_by_vendor = {}
            self._config_mtime = Settings.mtime()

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
            self.provider_summary = Gtk.Label(label="", xalign=0)
            self.provider_summary.set_name("swoop-provider-summary")
            box.append(self.provider_summary)

            # Tabs inside the one main window: Main (thinking),
            # Providers (choose + link), Settings.
            notebook = Gtk.Notebook()
            notebook.set_name("swoop-tabs")
            box.append(notebook)
            main_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                spacing=10)
            providers_page = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=8)
            settings_page = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=8)
            for page in (main_page, providers_page, settings_page):
                for margin in ("top", "bottom", "start", "end"):
                    getattr(page, f"set_margin_{margin}")(10)
            notebook.append_page(main_page, Gtk.Label(label="Main"))
            notebook.append_page(providers_page,
                                 Gtk.Label(label="Providers"))
            notebook.append_page(settings_page,
                                 Gtk.Label(label="Settings"))
            self.notebook = notebook
            notebook.connect("switch-page",
                             lambda *_: self._reload_config())

            # Thinking panel, inside the app: state, target, the
            # streamed command lines, and inline confirmation.
            thinking_frame = Gtk.Frame(label="Thinking")
            thinking_box = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=6)
            for margin in ("top", "bottom", "start", "end"):
                getattr(thinking_box, f"set_margin_{margin}")(10)
            self.thinking_state = Gtk.Label(label="● idle", xalign=0)
            self.thinking_state.set_name("swoop-thinking-state")
            thinking_box.append(self.thinking_state)
            self.thinking_target = Gtk.Label(label="", xalign=0)
            self.thinking_target.set_name("swoop-thinking-target")
            thinking_box.append(self.thinking_target)
            self.thinking_log = Gtk.Label(label="", xalign=0, wrap=True)
            self.thinking_log.set_name("swoop-thinking-log")
            self.thinking_log.set_selectable(True)
            thinking_scroller = Gtk.ScrolledWindow()
            thinking_scroller.set_child(self.thinking_log)
            thinking_scroller.set_min_content_height(110)
            thinking_box.append(thinking_scroller)
            # Inline confirmation pill (no separate window).
            self.confirm_box = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.confirm_label = Gtk.Label(label="", xalign=0, wrap=True)
            self.confirm_box.append(self.confirm_label)
            self.confirm_timer = Gtk.Label(label="", xalign=0)
            self.confirm_box.append(self.confirm_timer)
            confirm_row = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.confirm_cancel = Gtk.Button(label="Cancel")
            self.confirm_now = Gtk.Button(label="Now")
            self.confirm_now.add_css_class("destructive-action")
            confirm_row.append(self.confirm_cancel)
            confirm_row.append(self.confirm_now)
            self.confirm_box.append(confirm_row)
            self.confirm_box.set_visible(False)
            thinking_box.append(self.confirm_box)
            thinking_frame.set_child(thinking_box)
            main_page.append(thinking_frame)

            self.entry = Gtk.Entry()
            self.entry.set_placeholder_text(
                "Type a request, e.g. open the notes app and type my list")
            self.entry.connect("activate", lambda *_: self._send_text())
            main_page.append(self.entry)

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
            main_page.append(row)

            self.mode = Gtk.DropDown.new_from_strings(
                ["Dry-run", "Background", "Drive"])
            self.mode.set_selected(
                {"dry-run": 0, "background": 1, "drive": 2}.get(
                    settings.mode, 0))
            main_page.append(Gtk.Label(label="Mode", xalign=0))
            main_page.append(self.mode)

            # ---- Providers tab: choose, link, test, activate ----
            self._selected_vendor, _model = split_config_string(
                settings.provider)
            providers_page.append(Gtk.Label(
                label="Choose a provider, link it, then Use it. "
                      "Keys go to the keyring, never a file.",
                xalign=0, wrap=True))
            self.provider_list = Gtk.ListBox()
            self.provider_list.set_name("swoop-provider-list")
            self._provider_rows = {}
            for info in CATALOG:
                row_label = Gtk.Label(
                    label=f"{info.label} \u2014 {info.description}",
                    xalign=0, wrap=True)
                row = Gtk.ListBoxRow()
                row.set_child(row_label)
                row.set_name(f"swoop-provider-{info.vendor}")
                self.provider_list.append(row)
                self._provider_rows[info.vendor] = (row, row_label)
            self.provider_list.connect(
                "row-selected", self._provider_row_selected)
            provider_scroller = Gtk.ScrolledWindow()
            provider_scroller.set_child(self.provider_list)
            provider_scroller.set_min_content_height(170)
            providers_page.append(provider_scroller)

            self.model_preset_label = Gtk.Label(label="Model preset",
                                                xalign=0)
            providers_page.append(self.model_preset_label)
            self.model_preset = Gtk.DropDown.new_from_strings(
                list(info_for(self._selected_vendor).models))
            self.model_preset.connect(
                "notify::selected", self._model_preset_changed)
            providers_page.append(self.model_preset)
            self.model_label = Gtk.Label(label="Model", xalign=0)
            providers_page.append(self.model_label)
            self.model_entry = Gtk.Entry(text=_model)
            self.model_entry.set_name("swoop-model-entry")
            providers_page.append(self.model_entry)

            self.key_label = Gtk.Label(
                label="API key (keyring only, never a file)", xalign=0)
            providers_page.append(self.key_label)
            self.key_entry = Gtk.PasswordEntry()
            self.key_entry.set_show_peek_icon(True)
            providers_page.append(self.key_entry)
            self.save_key_button = Gtk.Button(
                label="Save key to keyring")
            self.save_key_button.connect(
                "clicked", lambda *_: self._save_key())
            providers_page.append(self.save_key_button)
            self.key_note = Gtk.Label(label="", xalign=0, wrap=True)
            providers_page.append(self.key_note)

            self.base_label = Gtk.Label(label="Base URL", xalign=0)
            providers_page.append(self.base_label)
            self.base_entry = Gtk.Entry()
            self.base_entry.set_name("swoop-base-entry")
            providers_page.append(self.base_entry)
            # --- muse local setup (delimited; see muse_setup.py) ---
            self.muse_setup_button = Gtk.Button(
                label="Set up Muse agent locally")
            self.muse_setup_button.set_name("swoop-muse-setup")
            self.muse_setup_button.connect(
                "clicked", lambda *_: self._setup_muse_local())
            providers_page.append(self.muse_setup_button)
            # --- end muse local setup ---

            link_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                               spacing=8)
            self.link_button = Gtk.Button(label="Link / Test")
            self.link_button.connect(
                "clicked", lambda *_: self._link_provider())
            link_row.append(self.link_button)
            self.use_button = Gtk.Button(label="Use this provider")
            self.use_button.add_css_class("suggested-action")
            self.use_button.connect(
                "clicked", lambda *_: self._use_provider())
            link_row.append(self.use_button)
            providers_page.append(link_row)
            self.link_result = Gtk.Label(label="", xalign=0, wrap=True)
            self.link_result.set_name("swoop-link-result")
            providers_page.append(self.link_result)

            providers_page.append(Gtk.Label(
                label="Active provider (vendor:model)", xalign=0))
            self.provider = Gtk.Entry(text=settings.provider)
            self.provider.set_name("swoop-active-provider")
            providers_page.append(self.provider)
            providers_page.append(Gtk.Label(
                label="Decider (optional, blank = same provider)",
                xalign=0))
            self.decider_entry = Gtk.Entry(text=settings.decider)
            providers_page.append(self.decider_entry)
            self._refresh_providers()

            self.allow_drive = Gtk.CheckButton(
                label="Allow Drive (real pointer/keyboard)")
            self.allow_drive.set_active(settings.allow_drive)
            settings_page.append(self.allow_drive)
            self.autostart = Gtk.CheckButton(
                label="Start the brain automatically")
            self.autostart.set_active(settings.autostart_brain)
            settings_page.append(self.autostart)
            self.floating = Gtk.CheckButton(
                label="Floating companion overlay (off: thinking "
                      "stays inside this window)")
            self.floating.set_active(settings.floating_companion)
            settings_page.append(self.floating)
            settings_page.append(Gtk.Label(
                label="Screen capture (auto = permanent, no repeated "
                      "permission prompt)", xalign=0))
            from .backends import CAPTURE_BACKENDS
            self.capture_backends = list(CAPTURE_BACKENDS)
            self.capture_dropdown = Gtk.DropDown.new_from_strings(
                ["auto (recommended)", "mutter (GNOME, no prompt)",
                 "portal (approve once, permanent)", "grim",
                 "gnome-screenshot", "mss", "scrot", "import"])
            self.capture_dropdown.set_name("swoop-capture-backend")
            if settings.capture_backend in self.capture_backends:
                self.capture_dropdown.set_selected(
                    self.capture_backends.index(
                        settings.capture_backend))
            settings_page.append(self.capture_dropdown)
            settings_page.append(Gtk.Label(label="Accent colour (#rrggbb)", xalign=0))
            self.accent = Gtk.Entry(text=settings.accent)
            settings_page.append(self.accent)
            save = Gtk.Button(label="Save settings")
            save.connect("clicked", lambda *_: self._save_settings())
            settings_page.append(save)

            settings_page.append(Gtk.Label(label="Setup checklist", xalign=0))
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
            settings_page.append(scroller)

            self.log = Gtk.Label(label="", xalign=0, wrap=True)
            main_page.append(self.log)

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
            self.connect("notify::is-active",
                         lambda *_: self._reload_config())

            if self.client.connect():
                self._set_status("idle — brain connected")
            else:
                self._set_status(
                    "brain not reachable; run `swoop serve` or enable "
                    "auto-start")
            if self.companion is not None:
                self.companion.present()

        # ------------------------------------------------------------ ui
        def _set_status(self, text: str) -> None:
            self.status.set_text(text)

        def _set_thinking(self, state: str) -> None:
            self.panel.set_state(state)
            self.thinking_state.set_text(self.panel.state_text)
            if self.companion is not None:
                self.companion.set_state(state)

        def _append_log(self, text: str) -> None:
            self.panel.add_line(text)
            self.thinking_log.set_text(self.panel.body_text)
            self.thinking_target.set_text(self.panel.target)
            lines = (self.log.get_text() + "\n" + text).strip().splitlines()
            self.log.set_text("\n".join(lines[-8:]))

        def _mode_value(self) -> str:
            return ["dry-run", "background", "drive"][
                self.mode.get_selected()]

        def _reload_config(self) -> None:
            """Pick up config.json edits made outside the GUI
            (e.g. a muse-agent thread set by hand) instead of
            showing stale fields and overwriting them on save."""
            if Settings.mtime() <= self._config_mtime:
                return
            fresh = Settings.load()
            if self.settings.adopt_external(
                    fresh, self.provider.get_text()):
                self.provider.set_text(self.settings.provider)
                self.decider_entry.set_text(self.settings.decider)
                vendor, _model = split_config_string(
                    self.settings.provider)
                self._selected_vendor = vendor
                self._model_by_vendor.pop(vendor, None)
                self.model_entry.set_text(_model)
                self._refresh_providers()
                self._append_log(
                    f"config reloaded: {self.settings.provider}")
            self._config_mtime = Settings.mtime()

        def _save_settings(self) -> None:
            self._reload_config()
            self.settings.mode = self._mode_value()
            self.settings.provider = self.provider.get_text().strip()
            self.settings.decider = self.decider_entry.get_text().strip()
            info = info_for(self._selected_vendor)
            if info.base_url_field and self.base_entry.get_text().strip():
                self.settings.provider_base_urls[
                    self._selected_vendor] = \
                    self.base_entry.get_text().strip()
            self.settings.allow_drive = self.allow_drive.get_active()
            self.settings.autostart_brain = self.autostart.get_active()
            self.settings.floating_companion = self.floating.get_active()
            self.settings.capture_backend = self.capture_backends[
                self.capture_dropdown.get_selected()]
            self.settings.accent = self.accent.get_text().strip() \
                or self.settings.accent
            self.settings.save()
            self._config_mtime = Settings.mtime()
            self._append_log("settings saved")

        def _save_key(self) -> None:
            key = self.key_entry.get_text().strip()
            vendor = self._selected_vendor
            if not info_for(vendor).key_field_visible:
                self.key_entry.set_text("")
                self._append_log(
                    "no API key needed for this provider")
                return
            if key and vendor and store_key(vendor, key):
                self.key_entry.set_text("")
                self._append_log(f"key saved to keyring for {vendor}")
            else:
                self._append_log(
                    "could not save key (secret-tool missing?); use an "
                    "environment variable instead")

        # ------------------------------------------------------ providers
        def _refresh_providers(self) -> None:
            active_vendor, _ = split_config_string(
                self.settings.provider)
            for info in CATALOG:
                _row, label = self._provider_rows[info.vendor]
                mark = "\u25cf " if info.vendor == active_vendor else "\u25cb "
                suffix = "  (active)" if info.vendor == active_vendor \
                    else ""
                label.set_text(f"{mark}{info.label} \u2014 "
                               f"{info.description}{suffix}")
            row, _label = self._provider_rows[self._selected_vendor]
            self.provider_list.select_row(row)
            info = info_for(self._selected_vendor)
            model = remembered_model(
                self._selected_vendor, self._model_by_vendor,
                self.settings.provider) \
                if not self.model_entry.get_text().strip() else \
                self.model_entry.get_text().strip()
            # A configured custom model/thread (not a preset) is
            # shown as-is and added to the preset list; it must
            # never be reset to the first preset.
            options = preset_options(self._selected_vendor, model)
            self._refreshing = True
            try:
                self.model_preset.set_model(
                    Gtk.StringList.new(list(options)))
                self.model_entry.set_text(model)
                self.model_preset.set_selected(
                    options.index(model))
            finally:
                self._refreshing = False
            # Field names follow the provider kind: for Muse
            # (agent) the "model" is a thread alias/id, the "key"
            # is the MCP bearer token, the base URL is the endpoint.
            if info.kind == "agent":
                self.model_preset_label.set_text("Thread preset")
                self.model_label.set_text(
                    "Thread (alias or id; default = main chat)")
                self.key_label.set_text(
                    "Bearer token (keyring only, never a file)")
                self.base_label.set_text("MCP endpoint")
            else:
                self.model_preset_label.set_text("Model preset")
                self.model_label.set_text("Model")
                self.key_label.set_text(
                    "API key (keyring only, never a file)")
                self.base_label.set_text("Base URL")
            show_key = info.key_field_visible
            self.key_label.set_visible(show_key)
            self.key_entry.set_visible(show_key)
            self.save_key_button.set_visible(show_key)
            self.key_note.set_text(
                "Whole-task delegation: the Muse agent controls "
                "this machine with its own tools. Dry-run cannot "
                "preview it and sends nothing. Token: "
                + key_source(info.vendor, self.base_entry.get_text().strip()) + "."
                if info.kind == "agent" else
                "" if show_key else
                "No API key for this provider: " + (
                    "it uses your Claude Code login \u2014 run `claude` "
                    "once to log in, then Link / Test."
                    if info.kind == "session" else
                    "it runs offline."))
            self.base_label.set_visible(info.base_url_field)
            self.base_entry.set_visible(info.base_url_field)
            # muse local setup: only for the Muse (agent) provider
            self.muse_setup_button.set_visible(
                info.vendor == "muse-agent")
            if info.base_url_field:
                self.base_entry.set_text(default_base_url(
                    info.vendor, self.settings.provider_base_urls))
            self.provider_summary.set_text(
                f"Provider: {self.settings.provider}")

        def _provider_row_selected(self, _list, row) -> None:
            if row is None:
                return
            for vendor, (candidate, _label) in \
                    self._provider_rows.items():
                if candidate is row:
                    if vendor != self._selected_vendor:
                        current = self.model_entry.get_text().strip()
                        if current:
                            self._model_by_vendor[
                                self._selected_vendor] = current
                        self._selected_vendor = vendor
                        self.model_entry.set_text(remembered_model(
                            vendor, self._model_by_vendor,
                            self.settings.provider))
                        self.link_result.set_text("")
                        self._refresh_providers()
                    return

        def _model_preset_changed(self, dropdown, _param) -> None:
            if self._refreshing:
                return
            options = preset_options(
                self._selected_vendor,
                self.model_entry.get_text().strip())
            idx = dropdown.get_selected()
            if 0 <= idx < len(options):
                self.model_entry.set_text(options[idx])
                self._model_by_vendor[self._selected_vendor] = \
                    options[idx]

        def _link_provider(self) -> None:
            vendor = self._selected_vendor
            model = self.model_entry.get_text().strip()
            key = self.key_entry.get_text().strip()
            base = self.base_entry.get_text().strip()
            if key and info_for(vendor).key_field_visible:
                store_key(vendor, key)
                self.key_entry.set_text("")
            self.link_result.set_text("checking\u2026")

            def work():
                result = check_provider(vendor, model, key, base)
                GLib.idle_add(self._link_done, result)

            threading.Thread(target=work, daemon=True).start()

        def _link_done(self, result) -> bool:
            self.link_result.set_text(result.text)
            if result.ok:
                self.provider_summary.set_text(
                    f"Provider: {self.settings.provider} \u2014 linked \u2713")
            return False

        def _use_provider(self) -> None:
            config = provider_config_string(
                self._selected_vendor,
                self.model_entry.get_text().strip())
            self.provider.set_text(config)
            self.settings.provider = config
            self._save_settings()
            self._refresh_providers()
            self._append_log(f"active provider: {config}")
            self._link_provider()

        # --- muse local setup (delimited; see muse_setup.py) ---
        def _setup_muse_local(self) -> None:
            """Wizard in a thread: install local muse-mcp, check
            login, configure stdio endpoint (thread preserved)."""
            from .muse_setup import setup_muse_agent
            thread = self.model_entry.get_text().strip() or None
            self.muse_setup_button.set_sensitive(False)
            self.link_result.set_text(
                "setting up Muse agent locally…")

            def progress(text):
                GLib.idle_add(self._muse_setup_progress, text)

            def work():
                try:
                    result = setup_muse_agent(progress, thread=thread)
                except Exception as exc:  # never strand the button
                    GLib.idle_add(self._muse_setup_failed, str(exc))
                    return
                GLib.idle_add(self._muse_setup_done, result)

            threading.Thread(target=work, daemon=True).start()

        def _muse_setup_progress(self, text) -> bool:
            self.link_result.set_text(text)
            self._append_log(text)
            return False

        def _muse_setup_failed(self, detail) -> bool:
            self.muse_setup_button.set_sensitive(True)
            self.link_result.set_text(
                f"Muse local setup failed: {detail}")
            self._append_log(self.link_result.get_text())
            return False

        def _muse_setup_done(self, result) -> bool:
            self.muse_setup_button.set_sensitive(True)
            if result.ok:
                thread = result.provider.split(":", 1)[1] \
                    if ":" in result.provider else "default"
                self.settings.provider = result.provider
                self.settings.provider_base_urls["muse-agent"] = \
                    result.endpoint
                self._model_by_vendor["muse-agent"] = thread
                self.provider.set_text(result.provider)
                self._refresh_providers()
                # Re-apply after refresh: endpoint stdio…, thread
                # preserved even when it is not a preset.
                self.base_entry.set_text(result.endpoint)
                self.model_entry.set_text(thread)
                # Setup already saved config; do not treat that
                # write as an external change to reload.
                self._config_mtime = Settings.mtime()
                self.link_result.set_text(
                    f"linked ✓ — {result.message}")
                self.provider_summary.set_text(
                    f"Provider: {result.provider} — linked ✓")
                self._append_log(result.message)
            elif result.needs_auth:
                text = result.message + "\n" + "\n".join(
                    f"{i}. {step}" for i, step in
                    enumerate(result.next_steps, 1))
                self.link_result.set_text(text)
                self._append_log(result.message)
            else:
                self.link_result.set_text(result.message)
                self._append_log(result.message)
            return False
        # --- end muse local setup ---

        def _send_text(self) -> None:
            text = self.entry.get_text().strip()
            if not text:
                return
            self._save_settings()
            self._set_thinking("thinking")
            self.client.send({"type": "run", "text": text,
                              "mode": self._mode_value(),
                              "provider": self.provider.get_text().strip(),
                              "decider": self.decider_entry.get_text().strip(),
                              "base_url": self.base_entry.get_text().strip()})

        def _talk_start(self) -> None:
            from .voice import Recorder
            self._set_thinking("listening")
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
                self._set_thinking("error")
                return
            finally:
                self._recorder = None
            self._set_thinking("thinking")
            self._save_settings()
            self.client.send({
                "type": "run", "mode": self._mode_value(),
                "provider": self.provider.get_text().strip(),
                "decider": self.decider_entry.get_text().strip(),
                "base_url": self.base_entry.get_text().strip(),
                "audio_b64": base64.b64encode(
                    wav.read_bytes()).decode()})

        def _stop(self) -> None:
            self.client.send({"type": "stop"})
            self._set_thinking("idle")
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
                self._set_thinking(state)
                self._set_status(state + (
                    f" — {msg['summary']}" if msg.get("summary") else ""))
            elif kind == "say":
                self._append_log(f"swoop: {msg.get('text', '')}")
            elif kind == "transcript":
                self._append_log(f"heard: {msg.get('text', '')}")
            elif kind == "command":
                point = msg.get("point")
                self.panel.add_command(msg.get("command", ""), point)
                self._set_thinking("working")
                self.thinking_log.set_text(self.panel.body_text)
                self.thinking_target.set_text(self.panel.target)
                if point and self.companion is not None:
                    self.companion.fly_to(int(point[0]), int(point[1]))
            elif kind == "confirm":
                self._confirm_pill(msg.get("command", ""),
                                   msg.get("reason", ""))
            elif kind == "result":
                self._set_thinking("done" if msg.get("done")
                                         else "idle")
                self._append_log(msg.get("summary", ""))
            elif kind == "error":
                self._set_thinking("error")
                self._append_log(f"error: {msg.get('error', '')}")
            return False

        def _confirm_pill(self, command: str, reason: str) -> None:
            """Inline confirmation in the thinking panel; default Cancel."""
            countdown = max(1, self.settings.confirm_countdown_s)
            self.panel.set_confirm(command, reason)
            self.confirm_label.set_text(self.panel.confirm_text)
            self.confirm_timer.set_text(
                f"Cancelling in {countdown}s unless you choose Now")
            self.confirm_box.set_visible(True)
            state = {"left": countdown, "done": False}

            def answer(allow: bool):
                if state["done"]:
                    return
                state["done"] = True
                self.panel.clear_confirm()
                self.confirm_box.set_visible(False)
                self.client.send({"type": "confirm_answer",
                                  "allow": allow})

            # Rebind fresh handlers each time (disconnect old ids).
            for button, allow in ((self.confirm_cancel, False),
                                  (self.confirm_now, True)):
                old = getattr(button, "_swoop_handler", None)
                if old is not None:
                    button.disconnect(old)
                button._swoop_handler = button.connect(
                    "clicked", lambda *_a, a=allow: answer(a))

            def tick() -> bool:
                if state["done"]:
                    return False
                state["left"] -= 1
                if state["left"] <= 0:
                    answer(False)
                    return False
                self.confirm_timer.set_text(
                    f"Cancelling in {state['left']}s unless you "
                    "choose Now")
                return True

            GLib.timeout_add_seconds(1, tick)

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

    app = App(application_id="app.swoop.Swoop")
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

    panel = ThinkingPanel()

    def on_brain(msg):
        if msg.get("type") == "command":
            panel.add_command(msg.get("command", ""), msg.get("point"))
            status.set_text(panel.state_text)
            log.set_text(panel.body_text)
        if msg.get("type") in ("say", "result", "error"):
            panel.add_line(msg.get("text") or msg.get("summary")
                           or msg.get("error", ""))
            log.set_text(panel.body_text)
        if msg.get("type") == "state":
            panel.set_state(msg.get("state", "idle"))
            status.set_text(panel.state_text)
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
