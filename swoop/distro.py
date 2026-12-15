"""Distro detection (for doctor hints only) and per-family package hints.

Swoop's core never depends on a package manager. This module only answers:
"if a system tool is missing, what exact command can the user run on their
distro to get it?"
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

# family -> (package manager install prefix, {capability: package name(s)})
FAMILIES: dict[str, dict] = {
    "debian": {
        "manager": "apt",
        "install": "sudo apt install -y",
        "packages": {
            "gtk4": "python3-gi gir1.2-gtk-4.0 gir1.2-adw-1",
            "gtk3": "python3-gi gir1.2-gtk-3.0",
            "atspi": "gir1.2-atspi-2.0 at-spi2-core",
            "xdotool": "xdotool",
            "ydotool": "ydotool",
            "grim": "grim",
            "screenshot": "gnome-screenshot",
            "scrot": "scrot",
            "portal": "xdg-desktop-portal",
            "pipewire": "pipewire wireplumber",
            "pulse": "pulseaudio-utils",
            "alsa": "alsa-utils",
            "ffmpeg": "ffmpeg",
            "secret": "libsecret-tools",
            "layer-shell": "gir1.2-gtklayershell-0.1",
            "tray": "gir1.2-ayatanaappindicator3-0.1",
            "python": "python3 python3-venv",
        },
    },
    "fedora": {
        "manager": "dnf",
        "install": "sudo dnf install -y",
        "packages": {
            "gtk4": "python3-gobject gtk4 libadwaita",
            "gtk3": "python3-gobject gtk3",
            "atspi": "at-spi2-core",
            "xdotool": "xdotool",
            "ydotool": "ydotool",
            "grim": "grim",
            "screenshot": "gnome-screenshot",
            "scrot": "scrot",
            "portal": "xdg-desktop-portal",
            "pipewire": "pipewire wireplumber",
            "pulse": "pulseaudio-utils",
            "alsa": "alsa-utils",
            "ffmpeg": "ffmpeg",
            "secret": "libsecret",
            "layer-shell": "gtk-layer-shell",
            "tray": "libayatana-appindicator-gtk3",
            "python": "python3",
        },
    },
    "arch": {
        "manager": "pacman",
        "install": "sudo pacman -S --needed",
        "packages": {
            "gtk4": "python-gobject gtk4 libadwaita",
            "gtk3": "python-gobject gtk3",
            "atspi": "at-spi2-core",
            "xdotool": "xdotool",
            "ydotool": "ydotool",
            "grim": "grim",
            "screenshot": "gnome-screenshot",
            "scrot": "scrot",
            "portal": "xdg-desktop-portal",
            "pipewire": "pipewire wireplumber",
            "pulse": "libpulse",
            "alsa": "alsa-utils",
            "ffmpeg": "ffmpeg",
            "secret": "libsecret",
            "layer-shell": "gtk-layer-shell",
            "tray": "libayatana-appindicator",
            "python": "python",
        },
    },
    "suse": {
        "manager": "zypper",
        "install": "sudo zypper install -y",
        "packages": {
            "gtk4": "python3-gobject gtk4 libadwaita-1-0 typelib-1_0-Adw-1",
            "gtk3": "python3-gobject gtk3",
            "atspi": "at-spi2-core typelib-1_0-Atspi-2_0",
            "xdotool": "xdotool",
            "ydotool": "ydotool",
            "grim": "grim",
            "screenshot": "gnome-screenshot",
            "scrot": "scrot",
            "portal": "xdg-desktop-portal",
            "pipewire": "pipewire wireplumber",
            "pulse": "pulseaudio-utils",
            "alsa": "alsa-utils",
            "ffmpeg": "ffmpeg",
            "secret": "libsecret-tools",
            "layer-shell": "gtk-layer-shell",
            "tray": "libayatana-appindicator3-1",
            "python": "python3",
        },
    },
    "alpine": {
        "manager": "apk",
        "install": "sudo apk add",
        "packages": {
            "gtk4": "py3-gobject3 gtk4.0 libadwaita",
            "gtk3": "py3-gobject3 gtk+3.0",
            "atspi": "at-spi2-core",
            "xdotool": "xdotool",
            "ydotool": "ydotool",
            "grim": "grim",
            "screenshot": "gnome-screenshot",
            "scrot": "scrot",
            "portal": "xdg-desktop-portal",
            "pipewire": "pipewire wireplumber",
            "pulse": "pulseaudio-utils",
            "alsa": "alsa-utils",
            "ffmpeg": "ffmpeg",
            "secret": "libsecret",
            "layer-shell": "gtk-layer-shell",
            "tray": "libayatana-appindicator",
            "python": "python3 py3-pip",
        },
    },
}

_ID_TO_FAMILY = {
    "debian": "debian", "ubuntu": "debian", "linuxmint": "debian",
    "pop": "debian", "elementary": "debian", "raspbian": "debian",
    "kali": "debian", "mx": "debian", "zorin": "debian",
    "fedora": "fedora", "rhel": "fedora", "centos": "fedora",
    "rocky": "fedora", "almalinux": "fedora", "nobara": "fedora",
    "arch": "arch", "manjaro": "arch", "endeavouros": "arch",
    "garuda": "arch", "cachyos": "arch", "artix": "arch",
    "opensuse": "suse", "opensuse-tumbleweed": "suse",
    "opensuse-leap": "suse", "sles": "suse", "sled": "suse",
    "alpine": "alpine", "postmarketos": "alpine",
}
_LIKE_TO_FAMILY = {
    "debian": "debian", "ubuntu": "debian",
    "fedora": "fedora", "rhel": "fedora", "centos": "fedora",
    "arch": "arch", "suse": "suse", "opensuse": "suse",
    "alpine": "alpine",
}
_MANAGER_TO_FAMILY = {"apt": "debian", "dnf": "fedora", "pacman": "arch",
                      "zypper": "suse", "apk": "alpine"}


@dataclass
class Distro:
    id: str = "unknown"
    name: str = "Unknown Linux"
    family: str = "unknown"      # debian|fedora|arch|suse|alpine|unknown
    manager: str = ""            # apt|dnf|pacman|zypper|apk|""

    def install_hint(self, capability: str) -> str:
        fam = FAMILIES.get(self.family)
        if not fam:
            return (f"install the package providing '{capability}' with "
                    f"your distro's package manager")
        pkg = fam["packages"].get(capability, capability)
        return f"{fam['install']} {pkg}"


def parse_os_release(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out[key.strip()] = val.strip().strip('"').strip("'")
    return out


def detect_distro(os_release_text: str | None = None,
                  which=shutil.which) -> Distro:
    if os_release_text is None:
        for path in ("/etc/os-release", "/usr/lib/os-release"):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    os_release_text = fh.read()
                break
            except OSError:
                continue
    info = parse_os_release(os_release_text or "")
    distro_id = (info.get("ID") or "unknown").lower()
    name = info.get("PRETTY_NAME") or info.get("NAME") or "Unknown Linux"
    family = _ID_TO_FAMILY.get(distro_id, "")
    if not family:
        for like in (info.get("ID_LIKE") or "").lower().split():
            if like in _LIKE_TO_FAMILY:
                family = _LIKE_TO_FAMILY[like]
                break
    if not family:  # last resort: whichever package manager exists
        for mgr, fam in _MANAGER_TO_FAMILY.items():
            if which(mgr):
                family = fam
                break
    manager = FAMILIES[family]["manager"] if family in FAMILIES else ""
    return Distro(id=distro_id, name=name, family=family or "unknown",
                  manager=manager)


def has_systemd_user() -> bool:
    return os.path.isdir("/run/systemd/system") and bool(shutil.which("systemctl"))
