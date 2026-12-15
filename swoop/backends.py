"""Runtime probing: which display server, compositor, capture and input
backends are actually available on this machine, and why we picked them.

Works across GNOME/KDE/wlroots Wayland sessions, any X11 session, and
macOS (screencapture + the mac input layer in mac.py); headless is a
first-class result (CLI/brain/MCP still run).
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field

WLROOTS_DESKTOPS = {"sway", "hyprland", "river", "wayfire", "labwc", "niri"}


@dataclass
class Environment:
    session_type: str = ""       # wayland | x11 | macos | tty | ""
    desktop: str = ""            # lowercased XDG_CURRENT_DESKTOP
    compositor: str = ""         # gnome|kde|wlroots|x11|quartz|unknown
    has_display: bool = False
    tools: dict = field(default_factory=dict)   # name -> path or ""
    platform: str = ""           # sys.platform ("darwin", "linux", ...)

    @property
    def is_wayland(self) -> bool:
        return self.session_type == "wayland"

    @property
    def is_x11(self) -> bool:
        return self.session_type == "x11"

    @property
    def is_macos(self) -> bool:
        return self.platform == "darwin"


TOOL_NAMES = ("grim", "gnome-screenshot", "scrot", "import", "xdotool",
              "ydotool", "ffmpeg", "arecord", "parecord", "pw-record",
              "secret-tool", "gdbus", "wmctrl", "wlr-randr", "kscreen-doctor",
              "gst-launch-1.0",
              # macOS
              "screencapture", "osascript", "open", "cliclick", "sips",
              "iconutil", "system_profiler", "security")


def probe_env(environ: dict | None = None, which=shutil.which,
              platform_name: str | None = None) -> Environment:
    env = os.environ if environ is None else environ
    platform = sys.platform if platform_name is None else platform_name
    tools = {name: (which(name) or "") for name in TOOL_NAMES}
    if platform == "darwin":
        # A GUI session is assumed; `swoop doctor` probes capture and
        # Accessibility for real, which is where SSH/no-console-user
        # setups show up. XDG/DISPLAY (XQuartz) must not reroute this.
        return Environment(session_type="macos", desktop="macos",
                           compositor="quartz", has_display=True,
                           tools=tools, platform=platform)
    session = (env.get("XDG_SESSION_TYPE") or "").lower()
    if not session:
        if env.get("WAYLAND_DISPLAY"):
            session = "wayland"
        elif env.get("DISPLAY"):
            session = "x11"
    # SSH / systemd-user / cron sessions often lack XDG_CURRENT_DESKTOP
    # even though they attach to a GNOME desktop; fall back to the
    # other session variables before giving up on compositor identity.
    desktop = (env.get("XDG_CURRENT_DESKTOP")
               or env.get("XDG_SESSION_DESKTOP")
               or env.get("DESKTOP_SESSION")
               or env.get("GDMSESSION") or "").lower()
    has_display = bool(env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"))
    if session == "wayland":
        if "gnome" in desktop:
            compositor = "gnome"
        elif "kde" in desktop or "plasma" in desktop:
            compositor = "kde"
        elif any(name in desktop for name in WLROOTS_DESKTOPS) or which("grim"):
            compositor = "wlroots"
        else:
            compositor = "unknown"
    elif session == "x11":
        compositor = "x11"
    else:
        compositor = "unknown"
    return Environment(session_type=session, desktop=desktop,
                       compositor=compositor, has_display=has_display,
                       tools=tools, platform=platform)


def portal_available(env: Environment, which=shutil.which) -> bool:
    """xdg-desktop-portal reachable over the session bus (best-effort)."""
    if not env.is_wayland:
        return False
    if not which("gdbus"):
        return False
    try:
        import subprocess
        out = subprocess.run(
            ["gdbus", "introspect", "--session",
             "--dest", "org.freedesktop.portal.Desktop",
             "--object-path", "/org/freedesktop/portal/desktop"],
            capture_output=True, text=True, timeout=4)
        return out.returncode == 0 and "Screenshot" in out.stdout
    except Exception:
        return False


@dataclass
class BackendChoice:
    capture: str = "none"     # mutter|portal|grim|gnome-screenshot|mss|scrot|import|screencapture|none
    capture_why: str = ""
    input: str = "none"       # mutter|portal|ydotool|xdotool|mac|none
    input_why: str = ""
    audio: str = "none"       # pipewire|pulse|alsa|none
    shortcut: str = "none"    # portal|x11-grab|in-app
    overlay: str = "window"   # layer-shell|window
    tray: str = "none"        # appindicator|none


def mutter_available(env: Environment, which=shutil.which) -> bool:
    """GNOME Mutter RemoteDesktop reachable on the session bus."""
    # Do not gate on the desktop name string: if Mutter answers on
    # the session bus, it is GNOME whatever the environment claims.
    # (Gating on it sent SSH-launched runs to the portal backend,
    # whose stream-less sessions reject absolute pointer motion.)
    if not env.is_wayland:
        return False
    if not which("gdbus"):
        return False
    try:
        import subprocess
        out = subprocess.run(
            ["gdbus", "introspect", "--session",
             "--dest", "org.gnome.Mutter.RemoteDesktop",
             "--object-path", "/org/gnome/Mutter/RemoteDesktop"],
            capture_output=True, text=True, timeout=4)
        return out.returncode == 0 and "CreateSession" in out.stdout
    except Exception:
        return False


def mutter_capture_available(env: Environment,
                             which=shutil.which) -> bool:
    """Mutter ScreenCast + PipeWire frame grab (GNOME, no prompt).

    Direct org.gnome.Mutter.ScreenCast RecordMonitor streams read via
    gst-launch pipewiresrc: the compositor's own interface, so there
    is no portal consent prompt at all -- permission is permanent by
    construction, not by a token that can expire.
    """
    if not env.is_wayland or not which("gdbus") \
            or not which("gst-launch-1.0"):
        return False
    try:
        import subprocess
        out = subprocess.run(
            ["gdbus", "introspect", "--session",
             "--dest", "org.gnome.Mutter.ScreenCast",
             "--object-path", "/org/gnome/Mutter/ScreenCast"],
            capture_output=True, text=True, timeout=4)
        return out.returncode == 0 and "CreateSession" in out.stdout
    except Exception:
        return False


CAPTURE_BACKENDS = ("auto", "mutter", "portal", "grim",
                    "gnome-screenshot", "mss", "scrot", "import",
                    "screencapture")


def choose_backends(env: Environment, portal: bool | None = None,
                    mutter: bool | None = None,
                    mutter_capture: bool | None = None,
                    capture_pref: str = "auto",
                    has_mss: bool | None = None,
                    has_layer_shell: bool = False,
                    has_appindicator: bool = False) -> BackendChoice:
    """Pure selection logic (unit-tested with mocked environments)."""
    if env.is_macos:
        return _choose_macos(env, capture_pref)
    if portal is None:
        portal = portal_available(env)
    if mutter is None:
        mutter = mutter_available(env)
    if mutter_capture is None:
        mutter_capture = mutter_capture_available(env)
    if has_mss is None:
        try:
            import mss  # noqa: F401
            has_mss = True
        except Exception:
            has_mss = False
    choice = BackendChoice()

    # --- capture, priority: Mutter ScreenCast (GNOME, permanent --
    #     no consent prompt ever) > portal ScreenCast (persistent
    #     restore token, approve once) > grim (wlroots) >
    #     gnome-screenshot > mss/scrot/import (X11).
    #     The Screenshot portal is deliberately NOT used: it has no
    #     persistent grant, so it can prompt on every capture.
    pref = (capture_pref or "auto").lower()
    if pref not in CAPTURE_BACKENDS:
        pref = "auto"
    available = {
        "mutter": bool(env.is_wayland and mutter_capture),
        "portal": bool(env.is_wayland and portal),
        "grim": bool(env.tools.get("grim")),
        "gnome-screenshot": bool(env.tools.get("gnome-screenshot")),
        "mss": bool(env.is_x11 and has_mss),
        "scrot": bool(env.is_x11 and env.tools.get("scrot")),
        "import": bool(env.is_x11 and env.tools.get("import")),
        "screencapture": False,  # macOS only; handled in _choose_macos
    }
    if not env.has_display:
        choice.capture, choice.capture_why = "none", "no display (headless)"
    elif pref != "auto" and available.get(pref):
        choice.capture = pref
        choice.capture_why = f"chosen in settings ({pref})"
    elif env.is_wayland and mutter_capture:
        choice.capture = "mutter"
        choice.capture_why = ("Mutter ScreenCast + PipeWire "
                              "(GNOME native, no consent prompt)")
    elif env.is_wayland and portal:
        choice.capture = "portal"
        choice.capture_why = (f"{env.compositor} Wayland, portal "
                              "ScreenCast with persistent restore token "
                              "(approve once)")
    elif env.is_wayland and env.tools.get("grim"):
        choice.capture = "grim"
        choice.capture_why = "wlroots compositor, grim present"
    elif env.tools.get("gnome-screenshot"):
        choice.capture = "gnome-screenshot"
        choice.capture_why = "gnome-screenshot present (fallback)"
    elif env.is_x11 and has_mss:
        choice.capture, choice.capture_why = "mss", "X11 with mss installed"
    elif env.is_x11 and env.tools.get("scrot"):
        choice.capture, choice.capture_why = "scrot", "X11 with scrot"
    elif env.is_x11 and env.tools.get("import"):
        choice.capture = "import"
        choice.capture_why = "X11 with ImageMagick import"
    else:
        choice.capture = "none"
        choice.capture_why = ("Wayland without portal/grim"
                              if env.is_wayland else "no capture tool found")

    # --- input, priority: Mutter RemoteDesktop (GNOME, no consent
    #     prompt) > portal RemoteDesktop > ydotool > xdotool (X11)
    if env.is_wayland and mutter:
        choice.input = "mutter"
        choice.input_why = "Mutter RemoteDesktop (GNOME native)"
    elif env.is_wayland and portal:
        choice.input = "portal"
        choice.input_why = "portal RemoteDesktop (asks consent once)"
    elif env.tools.get("ydotool"):
        choice.input = "ydotool"
        choice.input_why = "ydotool/uinput (needs ydotoold + uinput access)"
    elif env.is_x11 and env.tools.get("xdotool"):
        choice.input, choice.input_why = "xdotool", "X11 with xdotool"
    elif env.is_x11:
        choice.input, choice.input_why = "none", "X11 but xdotool missing"
    elif not env.has_display:
        choice.input, choice.input_why = "none", "no display (headless)"
    else:
        choice.input = "none"
        choice.input_why = "no portal and no ydotool on Wayland"

    # --- audio capture: PipeWire > PulseAudio > ALSA
    if env.tools.get("pw-record"):
        choice.audio = "pipewire"
    elif env.tools.get("parecord"):
        choice.audio = "pulse"
    elif env.tools.get("arecord"):
        choice.audio = "alsa"

    # --- global shortcut + overlay + tray
    if env.is_wayland and portal:
        choice.shortcut = "portal"
    elif env.is_x11:
        choice.shortcut = "x11-grab"
    else:
        choice.shortcut = "in-app"
    choice.overlay = "layer-shell" if (env.is_wayland and has_layer_shell) \
        else "window"
    choice.tray = "appindicator" if has_appindicator else "none"
    return choice


def _choose_macos(env: Environment, capture_pref: str) -> BackendChoice:
    """macOS: screencapture for frames, the mac.py input layer for
    Drive. Background mode has no backend here (no AT-SPI)."""
    choice = BackendChoice()
    pref = (capture_pref or "auto").lower()
    if pref in ("auto", "screencapture") and env.tools.get("screencapture"):
        choice.capture = "screencapture"
        choice.capture_why = ("screencapture (main display; needs the "
                              "Screen Recording permission)")
    elif pref not in ("auto", "screencapture"):
        choice.capture = "none"
        choice.capture_why = (f"capture backend {pref!r} is not "
                              "available on macOS; use screencapture")
    else:
        choice.capture = "none"
        choice.capture_why = "screencapture tool not found"
    if env.tools.get("osascript"):
        route = "cliclick" if env.tools.get("cliclick") else \
            "Quartz/System Events"
        choice.input = "mac"
        choice.input_why = (f"macOS input via {route} "
                            "(needs the Accessibility permission)")
    else:
        choice.input = "none"
        choice.input_why = "osascript not found"
    # Voice capture: ffmpeg's avfoundation input, when present.
    choice.audio = "avfoundation" if env.tools.get("ffmpeg") else "none"
    choice.shortcut = "in-app"
    choice.overlay = "window"
    choice.tray = "none"
    return choice
