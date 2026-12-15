"""Provider catalog for the GUI Providers tab: choose + link + test.

Pure logic (catalog, config strings, field-visibility rules, result
mapping) is separate from the GTK widgets so it is unit-testable.
Keys are never returned, logged, or shown by anything here.
"""
from __future__ import annotations

import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from .config import get_key
from .providers import (DEFAULT_BASE, ProviderError,
                        claude_session_status, is_stdio_endpoint,
                        muse_agent_status)


@dataclass(frozen=True)
class ProviderInfo:
    vendor: str
    label: str
    description: str
    models: tuple          # preset examples, first is the default
    kind: str              # session | api-key | local | offline | agent
    base_url_field: bool = False

    @property
    def key_required(self) -> bool:
        return self.kind in ("api-key", "agent")

    @property
    def key_field_visible(self) -> bool:
        # Local servers may optionally take a key; session/demo never.
        # The agent kind takes a bearer token in the same field.
        return self.kind in ("api-key", "local", "agent")


CATALOG = (
    ProviderInfo("claude-session", "Claude (session)",
                 "Your Claude Code login — no API key needed",
                 ("sonnet", "haiku", "opus"), "session"),
    ProviderInfo("anthropic", "Anthropic",
                 "Claude via API key",
                 ("claude-sonnet-5-5", "claude-haiku-5-5"),
                 "api-key", base_url_field=True),
    ProviderInfo("openai", "OpenAI", "GPT models via API key",
                 ("gpt-5-mini", "gpt-5"), "api-key"),
    ProviderInfo("gemini", "Gemini", "Google Gemini via API key",
                 ("gemini-2.5-flash", "gemini-2.5-pro"), "api-key"),
    ProviderInfo("openrouter", "OpenRouter",
                 "Many models, one API key",
                 ("openai/gpt-5-mini", "anthropic/claude-haiku-5.5"),
                 "api-key"),
    ProviderInfo("ollama", "Ollama", "Local models, no key",
                 ("qwen2.5vl", "llama3.2-vision"), "local",
                 base_url_field=True),
    ProviderInfo("lmstudio", "LM Studio", "Local server, no key",
                 ("local-model",), "local", base_url_field=True),
    ProviderInfo("vllm", "vLLM", "Self-hosted server, no key",
                 ("Qwen/Qwen2.5-VL-7B",), "local", base_url_field=True),
    ProviderInfo("openai-compatible", "OpenAI-compatible",
                 "Any compatible endpoint (base URL + optional key)",
                 ("my-model",), "local", base_url_field=True),
    ProviderInfo("muse-agent", "Muse (agent)",
                 "Delegate the whole task to your Muse agent over "
                 "MCP — local muse-mcp over stdio (one-click setup, "
                 "no token) or a remote endpoint + bearer token",
                 ("default",), "agent", base_url_field=True),
    ProviderInfo("demo", "Demo", "Offline scripted model, no key",
                 ("scripted",), "offline"),
)
BY_VENDOR = {info.vendor: info for info in CATALOG}


def info_for(vendor: str) -> ProviderInfo:
    return BY_VENDOR.get(vendor, CATALOG[-1])


def provider_config_string(vendor: str, model: str) -> str:
    model = (model or "").strip() or info_for(vendor).models[0]
    return f"{vendor}:{model}"


def split_config_string(text: str) -> tuple[str, str]:
    vendor, _, model = (text or "").partition(":")
    vendor = vendor.strip().lower()
    if vendor not in BY_VENDOR:
        return "demo", "scripted"
    return vendor, model.strip() or BY_VENDOR[vendor].models[0]


def preset_options(vendor: str, model: str) -> tuple:
    """Preset dropdown options, always including the configured
    model/thread even when it is not a preset (e.g. a Muse
    thread id) so the field shows it instead of resetting it."""
    models = list(info_for(vendor).models)
    model = (model or "").strip()
    if model and model not in models:
        models.append(model)
    return tuple(models)


def remembered_model(vendor: str, remembered: dict,
                     configured_provider: str) -> str:
    """Model/thread to show for a vendor: what the user last typed
    for it, else the configured one when it is the active vendor,
    else the first preset. Never silently resets a configured
    custom model/thread to a preset."""
    if remembered.get(vendor):
        return remembered[vendor]
    active_vendor, active_model = split_config_string(
        configured_provider)
    if vendor == active_vendor and active_model:
        return active_model
    return info_for(vendor).models[0]


def base_url_env(vendor: str) -> str:
    return f"SWOOP_{vendor.upper().replace('-', '_')}_BASE_URL"


def default_base_url(vendor: str, saved: dict | None = None) -> str:
    if saved and saved.get(vendor):
        return saved[vendor]
    return os.environ.get(base_url_env(vendor)) or \
        DEFAULT_BASE.get(vendor, "")


def apply_base_urls(saved: dict | None) -> None:
    """Expose saved base URLs to provider code via its env override."""
    for vendor, url in (saved or {}).items():
        if vendor in BY_VENDOR and url:
            os.environ[base_url_env(vendor)] = url


# --------------------------------------------------------------- link check
@dataclass
class LinkResult:
    ok: bool
    text: str              # plain words, never contains a key


def _models_url(vendor: str, base: str) -> str:
    base = base.rstrip("/")
    if vendor == "ollama":
        return base + "/api/tags"
    return base + "/models"


def _check_headers(vendor: str, key: str) -> dict:
    if vendor == "anthropic":
        return {"x-api-key": key, "anthropic-version": "2023-06-01"}
    if vendor == "gemini":
        return {"x-goog-api-key": key}
    return {"Authorization": f"Bearer {key}"} if key else {}


def map_http_result(vendor: str, status: int | None,
                    error: str = "") -> LinkResult:
    label = info_for(vendor).label
    if status is not None and 200 <= status < 300:
        return LinkResult(True, f"linked ✓ — {label} answered")
    if status in (401, 403):
        return LinkResult(False, "key rejected — check the API key "
                                 "and that it has access/billing")
    if status == 404:
        return LinkResult(False, "unreachable — endpoint answered 404; "
                                 "check the base URL")
    if status is not None:
        return LinkResult(False, f"{label} answered HTTP {status}; "
                                 "not linked yet")
    return LinkResult(False, f"unreachable — {error or 'no answer'}; "
                             "check the base URL / server is running")


def check_provider(vendor: str, model: str = "", key: str = "",
                   base_url: str = "", opener=None,
                   session_status=None, agent_status=None) -> LinkResult:
    """Real lightweight link check. Never echoes key material."""
    info = info_for(vendor)
    if vendor == "demo":
        return LinkResult(True, "linked ✓ — offline demo, always ready")
    if vendor == "claude-session":
        status = (session_status or claude_session_status)()
        if status.state == "ready":
            return LinkResult(True, f"linked ✓ — {status.detail}")
        if status.state == "logged-out":
            return LinkResult(False, "not logged in — run `claude` in "
                                     "a terminal and log in once")
        return LinkResult(False, status.detail)
    if vendor == "muse-agent":
        base = base_url or default_base_url(vendor)
        if not base:
            return LinkResult(False, "no MCP endpoint set — run "
                                     "`swoop setup-muse` for a "
                                     "local one")
        if is_stdio_endpoint(base):
            # Local muse-mcp subprocess: no token, and never look
            # one up in the keyring.
            key = ""
        else:
            key = key or get_key(vendor)
            if not key:
                return LinkResult(
                    False, "no bearer token yet — paste one above "
                           "(stored in the keyring, never a file), "
                           "set SWOOP_MUSE_AGENT_TOKEN, or use "
                           "\"Set up Muse agent locally\" / "
                           "`swoop setup-muse` (no token needed)")
        try:
            detail = (agent_status or muse_agent_status)(base, key)
        except ProviderError as exc:
            return LinkResult(False, str(exc))
        except Exception as exc:
            return LinkResult(
                False, f"unreachable — {type(exc).__name__}; check "
                       "the MCP endpoint")
        return LinkResult(True, f"linked ✓ — {detail}")
    key = key or get_key(vendor)
    if info.key_required and not key:
        return LinkResult(False, "no API key yet — paste one above "
                                 "(stored in the keyring, never a file)")
    base = base_url or default_base_url(vendor)
    if not base:
        return LinkResult(False, "no base URL set for this provider")
    request = urllib.request.Request(
        _models_url(vendor, base),
        headers=_check_headers(vendor, key), method="GET")
    open_fn = opener or (lambda req: urllib.request.urlopen(req,
                                                             timeout=6))
    try:
        with open_fn(request) as response:
            return map_http_result(vendor, response.status)
    except urllib.error.HTTPError as exc:
        return map_http_result(vendor, exc.code)
    except Exception as exc:
        return map_http_result(vendor, None, type(exc).__name__)
