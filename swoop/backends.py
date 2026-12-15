"""Runtime probing: which display server, compositor, capture and input
backends are actually available on this machine, and why we picked them.

Works across GNOME/KDE/wlroots Wayland sessions and any X11 session;
headless is a first-class result (CLI/brain/MCP still run).
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field

WLROOTS_DESKTOPS = {"sway", "hyprland", "river", "wayfire", "labwc", "niri"}


@dataclass
class Environment:
    session_type: str = ""       # wayland | x11 | tty | ""
    desktop: str = ""            # lowercased XDG_CURRENT_DESKTOP
    compositor: str = ""         # gnome | kde | wlroots | x11 | unknown
    has_display: bool = False
    tools: dict = field(default_factory=dict)   # name -> path or ""

    @property
    def is_wayland(self) -> bool:
        return self.session_type == "wayland"

    @property
    def is_x11(self) -> bool:
        return self.session_type == "x11"


TOOL_NAMES = ("grim", "gnome-screenshot", "scrot", "import", "xdotool",
              "ydotool", "ffmpeg", "arecord", "parecord", "pw-record",
              "secret-tool", "gdbus", "wmctrl", "wlr-randr", "kscreen-doctor")


def probe_env(environ: dict | None = None, which=shutil.which) -> Environment:
    env = os.environ if environ is None else environ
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
    tools = {name: (which(name) or "") for name in TOOL_NAMES}
    return Environment(session_type=session, desktop=desktop,
                       compositor=compositor, has_display=has_display,
                       tools=tools)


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
    capture: str = "none"     # portal|grim|gnome-screenshot|mss|scrot|import|none
    capture_why: str = ""
    input: str = "none"       # mutter|portal|ydotool|xdotool|none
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


def choose_backends(env: Environment, portal: bool | None = None,
                    mutter: bool | None = None,
                    has_mss: bool | None = None,
                    has_layer_shell: bool = False,
                    has_appindicator: bool = False) -> BackendChoice:
    """Pure selection logic (unit-tested with mocked environments)."""
    if portal is None:
        portal = portal_available(env)
    if mutter is None:
        mutter = mutter_available(env)
    if has_mss is None:
        try:
            import mss  # noqa: F401
            has_mss = True
        except Exception:
            has_mss = False
    choice = BackendChoice()

    # --- capture, priority: portal (Wayland) > grim (wlroots) >
    #     gnome-screenshot > mss/scrot/import (X11)
    if not env.has_display:
        choice.capture, choice.capture_why = "none", "no display (headless)"
    elif env.is_wayland and portal:
        choice.capture = "portal"
        choice.capture_why = f"{env.compositor} Wayland with desktop portal"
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
