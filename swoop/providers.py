"""Planner model providers: thin HTTP clients, no vendor SDKs.

Address a model as `vendor:model`, e.g.
  openai:gpt-5-mini            anthropic:sonnet-latest
  gemini:gemini-2.5-flash      openrouter:openai/gpt-5-mini
  ollama:qwen2.5vl             lmstudio:local-model
  vllm:Qwen/Qwen2.5-VL-7B      openai-compatible:my-model
  demo:scripted                (offline, scripted, no key, no network)

Responses stream; the agent dispatches each command line as it completes.
Base URLs can be overridden per vendor with SWOOP_<VENDOR>_BASE_URL.
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Iterator

from .config import get_key
from .safety import scrub

DEFAULT_BASE = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://127.0.0.1:11434",
    "lmstudio": "http://127.0.0.1:1234/v1",
    "vllm": "http://127.0.0.1:8000/v1",
    "openai-compatible": "http://127.0.0.1:8080/v1",
}
VENDORS = tuple(DEFAULT_BASE) + ("demo",)
# Vendors speaking the OpenAI chat-completions dialect.
OPENAI_DIALECT = {"openai", "openrouter", "lmstudio", "vllm",
                  "openai-compatible"}


@dataclass
class ProviderSpec:
    vendor: str
    model: str

    @classmethod
    def parse(cls, text: str) -> "ProviderSpec":
        text = (text or "").strip()
        if ":" not in text:
            raise ValueError(f"provider must be vendor:model, got {text!r}; "
                             f"vendors: {', '.join(VENDORS)}")
        vendor, model = text.split(":", 1)
        vendor = vendor.strip().lower()
        if vendor not in VENDORS:
            raise ValueError(f"unknown vendor {vendor!r}; "
                             f"vendors: {', '.join(VENDORS)}")
        return cls(vendor, model.strip())

    def __str__(self) -> str:
        return f"{self.vendor}:{self.model}"

    @property
    def base_url(self) -> str:
        env = f"SWOOP_{self.vendor.upper().replace('-', '_')}_BASE_URL"
        return os.environ.get(env) or DEFAULT_BASE.get(self.vendor, "")


class ProviderError(RuntimeError):
    pass


@dataclass
class Turn:
    """One planner turn: system prompt, user text, optional frame image."""
    system: str
    user_text: str
    image_png: bytes | None = None
    history: list | None = None      # [(role, text), ...] prior turns


# --------------------------------------------------------------------------
# Request shaping (pure functions; unit-tested with mocked transport)
# --------------------------------------------------------------------------

def shape_openai(spec: ProviderSpec, turn: Turn) -> dict:
    content: list = [{"type": "text", "text": turn.user_text}]
    if turn.image_png:
        b64 = base64.b64encode(turn.image_png).decode()
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"}})
    messages = [{"role": "system", "content": turn.system}]
    for role, text in turn.history or []:
        messages.append({"role": role, "content": text})
    messages.append({"role": "user", "content": content})
    return {"model": spec.model, "messages": messages, "stream": True,
            "temperature": 0.2}


def shape_anthropic(spec: ProviderSpec, turn: Turn) -> dict:
    content: list = []
    if turn.image_png:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/png",
            "data": base64.b64encode(turn.image_png).decode()}})
    content.append({"type": "text", "text": turn.user_text})
    messages = [{"role": r, "content": t} for r, t in (turn.history or [])]
    messages.append({"role": "user", "content": content})
    return {"model": spec.model, "system": turn.system, "messages": messages,
            "max_tokens": 1024, "stream": True, "temperature": 0.2}


def shape_gemini(spec: ProviderSpec, turn: Turn) -> dict:
    parts: list = [{"text": turn.user_text}]
    if turn.image_png:
        parts.append({"inline_data": {
            "mime_type": "image/png",
            "data": base64.b64encode(turn.image_png).decode()}})
    contents = [{"role": "user" if r == "user" else "model",
                 "parts": [{"text": t}]} for r, t in (turn.history or [])]
    contents.append({"role": "user", "parts": parts})
    return {"system_instruction": {"parts": [{"text": turn.system}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.2}}


def shape_ollama(spec: ProviderSpec, turn: Turn) -> dict:
    messages = [{"role": "system", "content": turn.system}]
    for role, text in turn.history or []:
        messages.append({"role": role, "content": text})
    msg: dict = {"role": "user", "content": turn.user_text}
    if turn.image_png:
        msg["images"] = [base64.b64encode(turn.image_png).decode()]
    messages.append(msg)
    return {"model": spec.model, "messages": messages, "stream": True,
            "options": {"temperature": 0.2}}


def build_request(spec: ProviderSpec, turn: Turn,
                  key: str) -> tuple[str, dict, dict]:
    """Return (url, headers, json_body) for a streaming planner call."""
    base = spec.base_url.rstrip("/")
    if spec.vendor in OPENAI_DIALECT:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return f"{base}/chat/completions", headers, shape_openai(spec, turn)
    if spec.vendor == "anthropic":
        headers = {"Content-Type": "application/json", "x-api-key": key,
                   "anthropic-version": "2023-06-01"}
        return f"{base}/messages", headers, shape_anthropic(spec, turn)
    if spec.vendor == "gemini":
        headers = {"Content-Type": "application/json",
                   "x-goog-api-key": key}
        url = f"{base}/models/{spec.model}:streamGenerateContent?alt=sse"
        return url, headers, shape_gemini(spec, turn)
    if spec.vendor == "ollama":
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return f"{base}/api/chat", headers, shape_ollama(spec, turn)
    raise ProviderError(f"no transport for vendor {spec.vendor}")


# --------------------------------------------------------------------------
# Stream parsing (pure functions over decoded JSON events)
# --------------------------------------------------------------------------

def delta_text(vendor: str, event: dict) -> str:
    try:
        if vendor in OPENAI_DIALECT:
            return event["choices"][0]["delta"].get("content") or ""
        if vendor == "anthropic":
            if event.get("type") == "content_block_delta":
                return event["delta"].get("text") or ""
            return ""
        if vendor == "gemini":
            parts = event["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts)
        if vendor == "ollama":
            return event.get("message", {}).get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    return ""


def _http_stream(url: str, headers: dict, body: dict,
                 key: str, timeout: float = 120.0) -> Iterator[dict]:
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                    if line == "[DONE]":
                        break
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        raise ProviderError(scrub(
            f"provider HTTP {exc.code}: {detail}", [key])) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(scrub(f"provider unreachable: {exc}",
                                  [key])) from None


# --------------------------------------------------------------------------
# Demo provider: scripted, offline, deterministic
# --------------------------------------------------------------------------

DEMO_SCRIPT: list[list[str]] = [
    ['say "Opening the notes app for you."',
     "move 640 360",
     "click 640 360",
     "wait 400"],
    ['type "Groceries: oat milk, eggs, basil"',
     "press enter",
     'note "typed the list"'],
    ['say "List is in. Anything else?"',
     'done "Typed your grocery list into the notes app (dry-run demo)."'],
]


class Provider:
    def __init__(self, spec: ProviderSpec, key: str | None = None) -> None:
        self.spec = spec
        self.key = get_key(spec.vendor) if key is None else key
        self._demo_turn = 0
        self.last_transport_ms = 0.0

    def stream(self, turn: Turn) -> Iterator[str]:
        """Yield text chunks as the model produces them."""
        if self.spec.vendor == "demo":
            yield from self._demo_stream()
            return
        url, headers, body = build_request(self.spec, turn, self.key)
        started = time.monotonic()
        first = True
        for event in _http_stream(url, headers, body, self.key):
            if first:
                self.last_transport_ms = (time.monotonic() - started) * 1000
                first = False
            text = delta_text(self.spec.vendor, event)
            if text:
                yield text

    def complete(self, system: str, user_text: str) -> str:
        """Non-streaming convenience (decider questions)."""
        turn = Turn(system=system, user_text=user_text)
        return "".join(self.stream(turn)).strip()

    def _demo_stream(self) -> Iterator[str]:
        idx = min(self._demo_turn, len(DEMO_SCRIPT) - 1)
        self._demo_turn += 1
        self.last_transport_ms = 1.0
        for line in DEMO_SCRIPT[idx]:
            # Emit in small chunks so line-by-line dispatch is exercised.
            for i in range(0, len(line), 9):
                yield line[i:i + 9]
                time.sleep(0.01)
            yield "\n"
