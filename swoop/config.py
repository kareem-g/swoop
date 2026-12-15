"""Config + secret handling.

Settings live in ~/.config/swoop/config.json on Linux,
~/Library/Application Support/Swoop/config.json on macOS (no secrets
in it, ever). API keys come from the environment first, then the
Secret Service via `secret-tool` (Linux) or the login Keychain via
`security` (macOS, read-only here). Keys are never written to files
or logs by Swoop.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

ENV_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "ollama": "OLLAMA_API_KEY",
    "lmstudio": "LMSTUDIO_API_KEY",
    "vllm": "VLLM_API_KEY",
    "openai-compatible": "SWOOP_COMPAT_API_KEY",
    "muse-agent": "SWOOP_MUSE_AGENT_TOKEN",
}
LOCAL_VENDORS = {"ollama", "lmstudio", "vllm", "demo", "claude-session"}


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _mac_support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "Swoop"


def config_dir() -> Path:
    if os.environ.get("XDG_CONFIG_HOME"):
        return Path(os.environ["XDG_CONFIG_HOME"]) / "swoop"
    if _is_macos():
        return _mac_support_dir()
    return Path.home() / ".config" / "swoop"


def data_dir() -> Path:
    if os.environ.get("XDG_DATA_HOME"):
        return Path(os.environ["XDG_DATA_HOME"]) / "swoop"
    if _is_macos():
        return _mac_support_dir()
    return Path.home() / ".local" / "share" / "swoop"


def state_dir() -> Path:
    """Persistent state that must survive settings saves/restarts.

    Portal restore tokens live here (0600), NOT in config.json, so
    saving settings can never wipe a granted capture permission.
    """
    if os.environ.get("XDG_STATE_HOME"):
        return Path(os.environ["XDG_STATE_HOME"]) / "swoop"
    if _is_macos():
        return _mac_support_dir() / "state"
    return Path.home() / ".local" / "state" / "swoop"


def runs_dir() -> Path:
    override = os.environ.get("SWOOP_RUNS_DIR")
    return Path(override) if override else data_dir() / "runs"


@dataclass
class Settings:
    provider: str = "demo:scripted"       # vendor:model
    provider_base_urls: dict = field(default_factory=dict)  # vendor->url
    decider: str = ""                     # empty = same as provider
    mode: str = "dry-run"                 # dry-run | background | drive
    allow_drive: bool = False             # separate opt-in for real pointer
    autostart_brain: bool = True
    floating_companion: bool = False  # opt-in overlay; thinking lives in-app
    capture_backend: str = "auto"  # auto|mutter|portal|grim|gnome-screenshot|mss|scrot|import|screencapture
    accent: str = "#7c5cff"
    target_app: str = ""                  # AT-SPI app name for Background
    exclude_apps: list = field(default_factory=list)
    max_turns: int = 40
    max_commands_per_turn: int = 40
    max_run_seconds: float = 180.0   # overall wall-clock budget per run
    max_actions: int = 40            # overall injected-action budget
    confirm_countdown_s: int = 5

    @classmethod
    def load(cls) -> "Settings":
        path = config_dir() / "config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            known = {f for f in cls.__dataclass_fields__}
            return cls(**{k: v for k, v in data.items() if k in known})
        except Exception:
            return cls()

    @staticmethod
    def config_path() -> Path:
        return config_dir() / "config.json"

    @classmethod
    def mtime(cls) -> float:
        try:
            return cls.config_path().stat().st_mtime
        except Exception:
            return 0.0

    def adopt_external(self, fresh: "Settings",
                       gui_provider: str) -> bool:
        """Adopt provider fields changed on disk (external edit)
        when the GUI has not itself changed them since load.
        Returns True when anything was adopted. Prevents a stale
        GUI from overwriting e.g. a muse-agent thread set in
        config.json back to the old value on the next save."""
        changed = False
        if fresh.provider != self.provider \
                and gui_provider.strip() == self.provider:
            self.provider = fresh.provider
            changed = True
        if fresh.provider_base_urls != self.provider_base_urls:
            merged = dict(fresh.provider_base_urls)
            merged.update({k: v for k, v in
                           self.provider_base_urls.items()
                           if k not in merged})
            if merged != self.provider_base_urls:
                self.provider_base_urls = merged
                changed = True
        if fresh.decider != self.decider:
            self.decider = fresh.decider
            changed = True
        return changed

    def save(self) -> Path:
        config_dir().mkdir(parents=True, exist_ok=True)
        path = config_dir() / "config.json"
        path.write_text(json.dumps(asdict(self), indent=2) + "\n",
                        encoding="utf-8")
        return path


def get_key(vendor: str) -> str:
    """Environment first, then Secret Service. Never logged."""
    env_name = ENV_KEYS.get(vendor, "")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    if shutil.which("secret-tool"):
        try:
            out = subprocess.run(
                ["secret-tool", "lookup", "application", "swoop",
                 "vendor", vendor],
                capture_output=True, text=True, timeout=5)
            if out.returncode == 0:
                return out.stdout.strip()
        except Exception:
            pass
    if _is_macos() and shutil.which("security"):
        # Login Keychain, read-only: service "swoop-<vendor>",
        # account "swoop". Add items in Keychain Access; Swoop
        # never writes keys (the CLI would need the secret in argv).
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-a", "swoop",
                 "-s", f"swoop-{vendor}", "-w"],
                capture_output=True, text=True, timeout=5)
            if out.returncode == 0:
                return out.stdout.strip()
        except Exception:
            pass
    return ""


def store_key(vendor: str, key: str) -> bool:
    """Store in the Secret Service via secret-tool (stdin, not argv)."""
    if not shutil.which("secret-tool"):
        return False
    try:
        proc = subprocess.run(
            ["secret-tool", "store", "--label", f"Swoop {vendor} key",
             "application", "swoop", "vendor", vendor],
            input=key, capture_output=True, text=True, timeout=10)
        return proc.returncode == 0
    except Exception:
        return False


def key_source(vendor: str, endpoint: str = "") -> str:
    if vendor == "claude-session":
        return "not needed (Claude login via Claude Code CLI)"
    if vendor == "muse-agent":
        endpoint = endpoint or os.environ.get(
            "SWOOP_MUSE_AGENT_BASE_URL", "")
        if endpoint == "stdio" or endpoint.startswith("stdio:"):
            return "not needed (local muse-mcp over stdio)"
        env_name = ENV_KEYS[vendor]
        if os.environ.get(env_name):
            return f"bearer token from environment ({env_name})"
        if get_key(vendor):
            return ("bearer token in Keychain" if _is_macos()
                    else "bearer token in Secret Service")
        return "missing for a remote endpoint (set " \
               "SWOOP_MUSE_AGENT_TOKEN, save it in the Providers " \
               "tab, or run `swoop setup-muse` for local stdio, " \
               "which needs no token)"
    env_name = ENV_KEYS.get(vendor, "")
    if env_name and os.environ.get(env_name):
        return f"environment ({env_name})"
    if vendor in LOCAL_VENDORS:
        return "not needed (local)"
    if get_key(vendor):
        return "Keychain" if _is_macos() else "Secret Service"
    return "missing"
