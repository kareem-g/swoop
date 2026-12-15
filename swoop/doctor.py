"""`swoop doctor`: what works here, what is missing, exact fix commands.

Distro-agnostic on Linux: hints use the detected package manager. On
macOS it probes Screen Recording / Accessibility for real and prints
the exact System Settings paths. Nothing here installs anything or
needs elevated rights.
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass

from . import __version__, mac
from .backends import choose_backends, portal_available, probe_env
from .config import Settings, key_source
from .distro import detect_distro, has_systemd_user
from .providers import ProviderSpec


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""


def _gi_version(namespace: str, version: str) -> bool:
    try:
        import gi
        gi.require_version(namespace, version)
        __import__("gi.repository", fromlist=[namespace])
        return True
    except Exception:
        return False


def run_checks(probe_claude: bool = False) -> tuple[list[Check], dict]:
    if mac.is_macos():
        return _run_checks_mac(probe_claude)
    distro = detect_distro()
    env = probe_env()
    portal = portal_available(env)
    gtk4 = _gi_version("Gtk", "4.0")
    adw = _gi_version("Adw", "1")
    gtk3 = _gi_version("Gtk", "3.0")
    layer = _gi_version("Gtk4LayerShell", "1.0") or _gi_version(
        "GtkLayerShell", "0.1")
    indicator = _gi_version("AyatanaAppIndicator3", "0.1")
    atspi_ok = _gi_version("Atspi", "2.0")
    settings = Settings.load()
    choice = choose_backends(env, portal=portal, has_layer_shell=layer,
                             has_appindicator=indicator,
                             capture_pref=settings.capture_backend)
    checks: list[Check] = []

    def add(name, ok, detail, capability=""):
        fix = distro.install_hint(capability) if capability and not ok else ""
        checks.append(Check(name, ok, detail, fix))

    add("python", sys.version_info >= (3, 11),
        f"Python {sys.version.split()[0]} (need 3.11+)", "python")
    add("distro", True,
        f"{distro.name} (family: {distro.family}, manager: "
        f"{distro.manager or 'unknown'})")
    add("session", env.has_display,
        f"{env.session_type or 'headless'}"
        + (f", desktop: {env.desktop or '?'}, compositor: {env.compositor}"
           if env.has_display else " — CLI/brain/MCP work, GUI/capture do not"))
    add("capture", choice.capture != "none",
        f"backend: {choice.capture} ({choice.capture_why})",
        "portal" if env.is_wayland else "scrot")
    from .screen import capture_permission_status
    perm_ok, perm_text = capture_permission_status(choice.capture)
    checks.append(Check("capture permission", perm_ok, perm_text))
    if env.is_wayland and not portal:
        checks.append(Check(
            "portal", False,
            "xdg-desktop-portal not answering; capture/input/consent "
            "prompts need it on GNOME/KDE Wayland",
            distro.install_hint("portal")
            + "  # plus your desktop's backend, e.g. "
              "xdg-desktop-portal-gnome / -kde / -wlr"))
    add("input", choice.input != "none",
        f"backend: {choice.input} ({choice.input_why})",
        "ydotool" if env.is_wayland else "xdotool")
    if choice.input == "ydotool":
        uinput_ok = os.access("/dev/uinput", os.W_OK)
        checks.append(Check(
            "uinput", uinput_ok,
            "/dev/uinput writable" if uinput_ok else
            "ydotool needs write access to /dev/uinput: add yourself to "
            "the 'input' group (sudo usermod -aG input $USER), log back "
            "in, and make sure ydotoold is running"))
    add("accessibility (AT-SPI)", atspi_ok,
        "element press/focus/insert available (Background mode)"
        if atspi_ok else
        "not available; Background mode and #N elements are off",
        "atspi")
    add("gui gtk4", gtk4,
        ("GTK4 available" + (" + libadwaita" if adw else
                             " (no libadwaita; plain GTK4 styling)"))
        if gtk4 else "GTK4 not available",
        "gtk4")
    if not gtk4:
        add("gui gtk3 fallback", gtk3,
            "GTK3 available; GUI uses the fallback window" if gtk3
            else "no GTK at all; CLI/brain/MCP still work headless", "gtk3")
    add("tray", indicator,
        "StatusNotifier/AppIndicator tray available" if indicator else
        "no tray host library; Swoop uses a plain window (fine on "
        "desktops without a tray)", "tray")
    add("overlay", True,
        "layer-shell overlay" if choice.overlay == "layer-shell" else
        "always-on-top overlay window (layer-shell not present; on some "
        "Wayland compositors it may sit behind other surfaces)",
        "layer-shell")
    add("global shortcut", choice.shortcut != "in-app",
        {"portal": "portal GlobalShortcuts (Ctrl+Space push-to-talk)",
         "x11-grab": "X11 key grab (Ctrl+Space push-to-talk)",
         "in-app": "no global grab here; push-to-talk button in the "
                   "Swoop window only"}[choice.shortcut])
    add("audio capture", choice.audio != "none",
        f"backend: {choice.audio}" if choice.audio != "none" else
        "no pw-record/parecord/arecord found",
        "pipewire")
    from .voice import stt_route
    route = stt_route()
    add("transcription", route != "none",
        f"route: {route}" if route != "none" else
        "set OPENAI_API_KEY, or SWOOP_WHISPER_MODEL + whisper.cpp, or "
        "pip install faster-whisper in the venv")
    add("secret service", bool(shutil.which("secret-tool")),
        "secret-tool present; keys can live in the keyring"
        if shutil.which("secret-tool") else
        "no secret-tool; keys come from environment variables only",
        "secret")
    try:
        from .safety import EscListener, StopControl
        esc = EscListener(StopControl())
        method = esc.probe()
    except Exception:
        method = ""
    add("esc-esc stop (CLI live)", bool(method),
        f"global Esc watcher via {method}" if method else
        "no evdev/pynput path; the GUI provides Esc-Esc, and CLI --live "
        "refuses to start without it (pip install evdev in the venv, "
        "with /dev/input readable, to enable)")
    checks.extend(_common_checks(settings, probe_claude))
    info = {"distro": distro, "env": env, "choice": choice,
            "portal": portal, "gtk4": gtk4, "adw": adw, "gtk3": gtk3,
            "atspi": atspi_ok, "settings": settings}
    return checks, info


def _common_checks(settings, probe_claude: bool) -> list[Check]:
    """Provider / session / delegation / Drive checks, all platforms."""
    checks: list[Check] = []
    try:
        spec = ProviderSpec.parse(settings.provider)
        checks.append(Check(
            "provider", True,
            f"{spec} — key: {key_source(spec.vendor, settings.provider_base_urls.get(spec.vendor, ''))}"))
    except Exception as exc:
        checks.append(Check("provider", False, str(exc)))
    from .providers import claude_session_status
    session = claude_session_status(probe=probe_claude)
    checks.append(Check(
        "claude session", session.state == "ready",
        (f"{session.version} — " if session.version else "")
        + session.detail
        + " (optional: only needed for claude-session models)",
        "" if session.state == "ready" else
        "install Claude Code, run `claude`, log in once, then set "
        "the model to claude-session:sonnet — no API key needed"))
    # Muse (agent) delegation: endpoint + token presence only --
    # doctor never prints the token and does not call the agent.
    # Local stdio needs no token (muse-mcp owns its login).
    try:
        from .config import get_key
        from .provider_catalog import default_base_url
        from .providers import is_stdio_endpoint, stdio_command
        endpoint = default_base_url("muse-agent",
                                    settings.provider_base_urls)
        if is_stdio_endpoint(endpoint):
            argv = stdio_command(endpoint)
            found = bool(shutil.which(argv[0])
                         or os.access(argv[0], os.X_OK))
            checks.append(Check(
                "muse agent", found,
                f"endpoint: {endpoint} (local, no token needed); "
                f"muse-mcp command: "
                + ("found" if found else "not found")
                + " (optional: only needed for muse-agent "
                  "delegation)",
                "" if found else
                "run `swoop setup-muse` to install muse-mcp "
                "locally and check your Muse login"))
        else:
            has_token = bool(get_key("muse-agent"))
            checks.append(Check(
                "muse agent", bool(endpoint and has_token),
                f"endpoint: {endpoint or 'not set'}; bearer token: "
                + ("present" if has_token else "missing")
                + " (optional: only needed for muse-agent "
                  "delegation)",
                "" if has_token else
                "save the muse-mcp bearer token in the Providers "
                "tab (keyring), set SWOOP_MUSE_AGENT_TOKEN, or "
                "run `swoop setup-muse` for a local stdio setup "
                "(no token)"))
    except Exception as exc:
        checks.append(Check("muse agent", False, str(exc)))
    if not mac.is_macos():
        checks.append(Check(
            "init", True,
            "systemd user session present (optional unit available)"
            if has_systemd_user() else
            "no systemd user session; autostart .desktop fallback "
            "is used"))
    checks.append(Check(
        "drive opt-in", True,
        "Drive allowed in settings" if settings.allow_drive else
        "Drive is OFF in settings (default); enable it there before "
        "real pointer/keyboard control"))
    return checks


def _run_checks_mac(probe_claude: bool) -> tuple[list[Check], dict]:
    import platform as _platform

    from .distro import Distro

    settings = Settings.load()
    env = probe_env()
    choice = choose_backends(env, capture_pref=settings.capture_backend)
    checks: list[Check] = []

    def add(name, ok, detail, fix=""):
        checks.append(Check(name, ok, detail, "" if ok else fix))

    add("python", sys.version_info >= (3, 11),
        f"Python {sys.version.split()[0]} (need 3.11+)",
        "install Python 3.11+ (python.org or `brew install python`)")
    add("platform", True,
        f"macOS {_platform.mac_ver()[0] or '?'} "
        f"({_platform.machine() or 'unknown arch'})")
    add("session", True, "macos, compositor: quartz (main display)")
    add("capture", choice.capture != "none",
        f"backend: {choice.capture} ({choice.capture_why})",
        "set capture_backend to screencapture in settings"
        if choice.capture == "none" else "")
    for name, ok, detail, fix in mac.doctor_checks():
        add(name, ok, detail, fix)
    try:
        import tkinter  # noqa: F401
        tk_ok = True
    except Exception:
        tk_ok = False
    add("gui tkinter", tk_ok,
        "Tkinter available (`swoop gui` opens the mac window)"
        if tk_ok else "Tkinter missing; CLI still works",
        "use a Python build with Tk (python.org installer, or "
        "`brew install python-tk`)")
    add("audio capture", choice.audio != "none",
        "backend: avfoundation (ffmpeg; needs the Microphone "
        "permission for the launching app)"
        if choice.audio != "none" else
        "no ffmpeg found; voice recording is off (typing still works)",
        "brew install ffmpeg")
    from .voice import stt_route
    route = stt_route()
    add("transcription", route != "none",
        f"route: {route}" if route != "none" else
        "set OPENAI_API_KEY, or SWOOP_WHISPER_MODEL + whisper.cpp, or "
        "pip install faster-whisper in the venv")
    add("keychain", bool(shutil.which("security")),
        "login Keychain readable via `security` (service "
        "swoop-<vendor>, account swoop; environment variables win)"
        if shutil.which("security") else
        "no `security` tool; keys come from environment variables only")
    try:
        from .safety import EscListener, StopControl
        method = EscListener(StopControl()).probe()
    except Exception:
        method = ""
    add("esc-esc stop (CLI live)", bool(method),
        f"global Esc watcher via {method}" if method else
        "no pynput path; the GUI provides Esc-Esc + Stop, and CLI "
        "--live refuses to start without it (`pip install pynput` "
        "in the venv, plus Accessibility/Input Monitoring, to enable)")
    checks.extend(_common_checks(settings, probe_claude))
    info = {"distro": Distro(id="macos", name="macOS", family="macos",
                             manager="brew"),
            "env": env, "choice": choice, "portal": False,
            "gtk4": False, "adw": False, "gtk3": False,
            "atspi": False, "settings": settings, "mac": True}
    return checks, info


def doctor_text() -> str:
    checks, info = run_checks(probe_claude=True)
    lines = [f"Swoop {__version__} doctor — Talk, it clicks.", ""]
    for check in checks:
        mark = "ok  " if check.ok else "MISS"
        lines.append(f"[{mark}] {check.name}: {check.detail}")
        if check.fix:
            lines.append(f"       fix: {check.fix}")
    missing = [c for c in checks if not c.ok]
    lines.append("")
    if missing:
        lines.append(f"{len(missing)} item(s) need attention; Swoop "
                     "degrades gracefully around each one. "
                     "Try `swoop demo` — it needs no key and no network.")
    else:
        lines.append("Everything checks out. Try `swoop demo`, then "
                     "`swoop gui`.")
    return "\n".join(lines)
