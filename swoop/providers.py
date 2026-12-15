"""Planner model providers: thin HTTP clients, no vendor SDKs.

Address a model as `vendor:model`, e.g.
  openai:gpt-5-mini            anthropic:claude-sonnet-5-5
  gemini:gemini-2.5-flash      openrouter:openai/gpt-5-mini
  ollama:qwen2.5vl             lmstudio:local-model
  vllm:Qwen/Qwen2.5-VL-7B      openai-compatible:my-model
  claude-session:sonnet        (your Claude login, via the Claude Code
                                CLI subprocess; no API key needed)
  muse-agent:default           (whole-task delegation to a Muse
                                agent over MCP; model = thread alias/id)
  demo:scripted                (offline, scripted, no key, no network)

Responses stream; the agent dispatches each command line as it completes.
Base URLs can be overridden per vendor with SWOOP_<VENDOR>_BASE_URL.

The claude-session vendor never reads or stores login secrets: the
official Claude Code CLI owns the session, Swoop only invokes it.
"""
from __future__ import annotations

import base64
import json
import os
import select
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .config import get_key, state_dir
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
    # Local muse-mcp over stdio by default (no endpoint/token of
    # anyone else's): bare "stdio" runs `muse-mcp` from PATH;
    # `swoop setup-muse` installs one and saves
    # "stdio:<venv>/bin/muse-mcp". A streamable-HTTP MCP URL still
    # works. Override with SWOOP_MUSE_AGENT_BASE_URL or the
    # Providers tab endpoint field.
    "muse-agent": "stdio",
}
VENDORS = tuple(DEFAULT_BASE) + ("claude-session", "demo")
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
    image_media_type: str = "image/png"
    history: list | None = None      # [(role, text), ...] prior turns


# --------------------------------------------------------------------------
# Request shaping (pure functions; unit-tested with mocked transport)
# --------------------------------------------------------------------------

def shape_openai(spec: ProviderSpec, turn: Turn) -> dict:
    content: list = [{"type": "text", "text": turn.user_text}]
    if turn.image_png:
        b64 = base64.b64encode(turn.image_png).decode()
        content.append({"type": "image_url",
                        "image_url": {"url": "data:" + turn.image_media_type
                                      + f";base64,{b64}"}})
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
            "type": "base64", "media_type": turn.image_media_type,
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
            "mime_type": turn.image_media_type,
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
# Muse agent provider: whole-task delegation over MCP.
#
# This is NOT a planner model and NOT a model API. A muse-mcp server
# exposes the Muse agent itself (muse_status / muse_threads /
# muse_send / muse_history) over MCP: locally over stdio (endpoint
# "stdio" or "stdio:<command...>", no token -- the default; see
# swoop/muse_setup.py) or remotely over streamable HTTP (endpoint
# URL + bearer token). muse_send is text
# only -- there is no way to attach a screenshot frame -- so Swoop
# cannot drive it turn by turn. Instead Swoop hands the WHOLE task
# to the agent in one muse_send; the agent controls this machine
# with its own tools (SSH, capture, Swoop's own MCP server, ...)
# and replies with a summary. Swoop injects nothing itself.
# The bearer token (HTTP only) comes from the keyring /
# SWOOP_MUSE_AGENT_TOKEN and is never logged. In stdio mode Swoop
# spawns the local muse-mcp subprocess; muse-mcp owns its own auth
# cookies -- Swoop never reads or prints them.
# --------------------------------------------------------------------------

MUSE_AGENT_WAIT_S = 600.0


def parse_mcp_response(body: str, content_type: str = "") -> dict:
    """One streamable-HTTP MCP response body -> JSON-RPC dict.

    Servers answer either plain JSON or an SSE stream of
    `data: {...}` lines; for SSE the last JSON-RPC message carrying
    a result/error wins."""
    text = (body or "").strip()
    if not text:
        return {}
    if "text/event-stream" in content_type or \
            text.startswith(("data:", "event:", ":")):
        found: dict = {}
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                message = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and (
                    "result" in message or "error" in message):
                found = message
        return found
    try:
        message = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return message if isinstance(message, dict) else {}


def mcp_result_value(message: dict, token: str = ""):
    """JSON-RPC tools/call message -> the tool's return value.

    Prefers structuredContent; else joins text content blocks and
    JSON-decodes when the text is JSON. Raises ProviderError with
    plain words on JSON-RPC or tool errors."""
    if not isinstance(message, dict) or not message:
        raise ProviderError("Muse agent endpoint returned no MCP "
                            "response; check the endpoint URL")
    error = message.get("error")
    if isinstance(error, dict) and error:
        detail = str(error.get("message") or error)[:300]
        raise ProviderError(scrub(
            f"Muse agent MCP error: {detail}", [token]))
    result = message.get("result")
    if not isinstance(result, dict):
        return result
    texts = []
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
    joined = "\n".join(t for t in texts if t).strip()
    if result.get("isError"):
        raise ProviderError(scrub(
            f"Muse agent tool failed: {joined[:300] or 'no detail'}",
            [token]))
    if isinstance(result.get("structuredContent"), (dict, list)):
        return result["structuredContent"]
    if joined:
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return joined
    return result


def muse_reply_text(value) -> tuple[str, str]:
    """muse_send return value -> (reply_text, error_text).

    Shape: {"ok": true, "reply": {"text": ...}} on success;
    {"ok": false, "error": {"code": "TIMEOUT", ...}} when the task
    was dispatched but no reply arrived inside wait_seconds."""
    if isinstance(value, str):
        return value.strip(), ""
    if not isinstance(value, dict):
        return "", "Muse agent returned an unexpected reply shape"
    reply = value.get("reply")
    if isinstance(reply, dict) and str(reply.get("text") or "").strip():
        return str(reply["text"]).strip(), ""
    if isinstance(reply, str) and reply.strip():
        return reply.strip(), ""
    for field in ("text", "message", "response"):
        if str(value.get(field) or "").strip():
            return str(value[field]).strip(), ""
    error = value.get("error")
    if isinstance(error, dict) and error:
        return "", str(error.get("message") or error.get("code")
                       or "Muse agent reported an error")
    if value.get("sent"):
        return "", ("task dispatched to the Muse agent but no reply "
                    "arrived before the wait ended; it may still be "
                    "working -- check the Muse thread")
    return "", "Muse agent reply had no text"


def is_stdio_endpoint(endpoint: str) -> bool:
    """True for the local transport: "stdio" or "stdio:<command...>"."""
    text = (endpoint or "").strip()
    return text == "stdio" or text.startswith("stdio:")


def stdio_command(endpoint: str) -> list[str]:
    """Endpoint -> argv for the local muse-mcp subprocess.

    Bare "stdio" (or "stdio:") runs `muse-mcp` from PATH;
    "stdio:<command...>" is split shell-style, so
    "stdio:/path/to/venv/bin/muse-mcp" and extra args both work."""
    text = (endpoint or "").strip()
    rest = text[len("stdio:"):].strip() if text.startswith("stdio:") \
        else ""
    if not rest:
        return ["muse-mcp"]
    try:
        argv = shlex.split(rest)
    except ValueError as exc:
        raise ProviderError(
            f"bad stdio Muse agent command {rest!r}: {exc}") from None
    if not argv:
        return ["muse-mcp"]
    return argv


class MuseAgentClient:
    """Minimal MCP client (stdlib only), two transports.

    HTTP endpoint: streamable-HTTP POSTs, carrying the
    Mcp-Session-Id header when the server issues one; `opener` is
    injectable for tests. Stdio endpoint ("stdio[:<command...>]"):
    spawns the local muse-mcp subprocess and speaks newline-
    delimited JSON-RPC over its stdin/stdout; no token is used or
    sent. Either way: initialize -> notifications/initialized ->
    tools/call. `popen_factory` is injectable for stdio tests.
    Call close() to end a stdio subprocess."""

    def __init__(self, endpoint: str, token: str = "",
                 timeout: float = 30.0, opener=None,
                 popen_factory=None) -> None:
        self.endpoint = (endpoint or "").strip()
        # Stdio is a local subprocess: a token is never needed and
        # must never be passed to it.
        self.token = "" if is_stdio_endpoint(self.endpoint) \
            else (token or "")
        self.timeout = timeout
        self._opener = opener
        self._popen_factory = popen_factory
        self._session_id = ""
        self._next_id = 0
        self._initialized = False
        self._proc: subprocess.Popen | None = None
        self._stdio_buffer = b""
        self._stderr_file = None

    @property
    def stdio(self) -> bool:
        return is_stdio_endpoint(self.endpoint)

    def close(self) -> None:
        """End the stdio subprocess (no-op for HTTP)."""
        proc, self._proc = self._proc, None
        self._initialized = False
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None

    # ------------------------------------------------------ HTTP
    def _post(self, payload: dict, timeout: float) -> dict:
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        request = urllib.request.Request(
            self.endpoint, data=json.dumps(payload).encode(),
            headers=headers, method="POST")
        open_fn = self._opener or (
            lambda req, t: urllib.request.urlopen(req, timeout=t))
        try:
            with open_fn(request, timeout) as response:
                session = ""
                try:
                    session = response.headers.get(
                        "Mcp-Session-Id", "") or ""
                except Exception:
                    session = ""
                if session:
                    self._session_id = session
                body = response.read().decode("utf-8", "replace")
                content_type = ""
                try:
                    content_type = response.headers.get(
                        "Content-Type", "") or ""
                except Exception:
                    pass
                return parse_mcp_response(body, content_type)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ProviderError(
                    "Muse agent endpoint rejected the bearer token "
                    f"(HTTP {exc.code}); check the token in the "
                    "Providers tab / SWOOP_MUSE_AGENT_TOKEN") from None
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise ProviderError(scrub(
                f"Muse agent endpoint HTTP {exc.code}: {detail}",
                [self.token])) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError(scrub(
                f"Muse agent endpoint unreachable: {exc}",
                [self.token])) from None

    # ------------------------------------------------------ stdio
    def _ensure_proc(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        argv = stdio_command(self.endpoint)
        # stderr to a temp file: a pipe nobody drains would fill
        # and deadlock a chatty server; the tail is useful (scrubbed)
        # when the server dies.
        self._stderr_file = tempfile.TemporaryFile()
        factory = self._popen_factory or subprocess.Popen
        try:
            self._proc = factory(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self._stderr_file)
        except FileNotFoundError:
            self.close()
            raise ProviderError(
                f"local muse-mcp command not found: {argv[0]}; run "
                "`swoop setup-muse` (or the Providers tab setup "
                "button) to install it locally") from None
        except OSError as exc:
            self.close()
            raise ProviderError(scrub(
                f"could not start local muse-mcp ({argv[0]}): {exc}",
                [self.token])) from None
        self._stdio_buffer = b""
        return self._proc

    def _stderr_tail(self) -> str:
        try:
            if self._stderr_file is None:
                return ""
            self._stderr_file.seek(0, os.SEEK_END)
            size = self._stderr_file.tell()
            self._stderr_file.seek(max(0, size - 2000))
            text = self._stderr_file.read().decode("utf-8", "replace")
            lines = [ln.strip() for ln in text.splitlines()
                     if ln.strip()]
            return scrub(lines[-1][:300], [self.token]) if lines else ""
        except Exception:
            return ""

    def _stdio_send(self, payload: dict) -> None:
        proc = self._ensure_proc()
        assert proc.stdin is not None
        try:
            proc.stdin.write((json.dumps(payload) + "\n").encode())
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            tail = self._stderr_tail()
            raise ProviderError(
                "local muse-mcp exited while Swoop was talking to it"
                + (f": {tail}" if tail else
                   "; run `swoop setup-muse` to check the local "
                   "install and login")) from None

    def _stdio_read_message(self, deadline: float) -> dict:
        """Next JSON-RPC message from the subprocess, by deadline."""
        proc = self._ensure_proc()
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            newline = self._stdio_buffer.find(b"\n")
            if newline >= 0:
                line = self._stdio_buffer[:newline]
                self._stdio_buffer = self._stdio_buffer[newline + 1:]
                if not line.strip():
                    continue
                try:
                    message = json.loads(
                        line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue    # stray non-JSON stdout noise
                if isinstance(message, dict):
                    return message
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise ProviderError(
                    "local muse-mcp did not answer in time; it may "
                    "still be working -- check the Muse thread, or "
                    "run `swoop setup-muse` to verify the login")
            ready, _w, _x = select.select([fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:       # EOF: server exited
                tail = self._stderr_tail()
                code = proc.poll()
                self.close()
                raise ProviderError(
                    "local muse-mcp exited"
                    + (f" (code {code})" if code is not None else "")
                    + (f": {tail}" if tail else
                       " without answering; run `swoop setup-muse` "
                       "to check the local install and login"))
            self._stdio_buffer += chunk

    def _stdio_rpc(self, payload: dict, timeout: float) -> dict:
        self._stdio_send(payload)
        deadline = time.monotonic() + timeout
        while True:
            message = self._stdio_read_message(deadline)
            if message.get("id") == payload.get("id") and (
                    "result" in message or "error" in message):
                return message
            if "method" in message and "id" in message:
                # Server -> client request (e.g. ping): answer
                # minimally so the server is not left waiting.
                reply = {"jsonrpc": "2.0", "id": message["id"],
                         "result": {}}
                if message.get("method") != "ping":
                    reply = {"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32601,
                                       "message": "not supported "
                                                  "by swoop"}}
                self._stdio_send(reply)
            # Notifications and other ids: keep reading.

    # ------------------------------------------------------ shared
    def _rpc(self, method: str, params: dict,
             timeout: float | None = None) -> dict:
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": self._next_id,
                   "method": method, "params": params}
        limit = self.timeout if timeout is None else timeout
        if self.stdio:
            return self._stdio_rpc(payload, limit)
        return self._post(payload, limit)

    def _notify(self, method: str) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if self.stdio:
            self._stdio_send(payload)
        else:
            self._post(payload, self.timeout)

    def initialize(self) -> dict:
        message = self._rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "swoop", "version": "1"},
        })
        result = message.get("result")
        if not isinstance(result, dict):
            # Surface the real error instead of marching on.
            mcp_result_value(message, self.token)
            raise ProviderError("Muse agent endpoint did not "
                                "complete MCP initialize")
        try:
            self._notify("notifications/initialized")
        except ProviderError:
            if self.stdio:
                raise
            pass    # some HTTP servers 202/404 the notification; fine
        self._initialized = True
        return result

    def call_tool(self, name: str, arguments: dict | None = None,
                  timeout: float | None = None):
        if not self.endpoint:
            raise ProviderError("no Muse agent endpoint set; add "
                                "one in the Providers tab, or run "
                                "`swoop setup-muse` for a local one")
        if not self._initialized:
            self.initialize()
        message = self._rpc(
            "tools/call",
            {"name": name, "arguments": arguments or {}}, timeout)
        return mcp_result_value(message, self.token)

def muse_agent_status(endpoint: str, token: str = "",
                      opener=None) -> str:
    """Link/Test: one muse_status call -> plain summary (no secrets)."""
    # muse_status talks to the agent gateway; it can take a while.
    client = MuseAgentClient(endpoint, token, timeout=90.0,
                              opener=opener)
    try:
        value = client.call_tool("muse_status")
    finally:
        client.close()
    if isinstance(value, dict):
        identity = value.get("identity") or value.get("name") or ""
        if isinstance(identity, dict):
            identity = identity.get("name") or ""
        sessions = value.get("sessions")
        count = len(sessions) if isinstance(sessions, list) else None
        bits = [str(identity)] if identity else []
        if count is not None:
            bits.append(f"{count} session(s)")
        return "Muse agent reachable" + (
            f" ({', '.join(bits)})" if bits else "")
    return "Muse agent reachable"


def muse_delegation_message(task: str, mode: str) -> str:
    return (
        "Swoop on this Linux machine is delegating a task to you, "
        "the Muse agent. You control the machine yourself with your "
        "own tools (SSH to it, screen capture, Swoop's MCP server, "
        "shell -- whatever you have); Swoop injects no input itself "
        "in this mode and sends no screenshots.\n"
        f"Swoop mode: {mode} (the user enabled this mode in the app; "
        "background = no pointer movement expected, drive = real "
        "pointer/keyboard control is allowed).\n"
        f"Task: {task}\n"
        "Do the task, verify the result, then reply with a short "
        "summary of what you did and what is now on screen. If you "
        "are blocked on sign-in, verification, a password, payment, "
        "or anything only the user can do, stop and say exactly "
        "what the user must do.")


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


# --------------------------------------------------------------------------
# Claude session provider: official Claude Code CLI as a subprocess.
# The CLI owns the login session; Swoop never reads, copies, or stores
# any session secret. It only runs `claude -p` and parses its stream.
# --------------------------------------------------------------------------

SESSION_ALIASES = {"sonnet": "sonnet", "haiku": "haiku", "opus": "opus",
                   "default": "sonnet", "": "sonnet"}


def session_model(model: str) -> str:
    """Map friendly aliases to CLI --model values; pass ids through."""
    return SESSION_ALIASES.get((model or "").strip().lower(),
                               (model or "").strip())


def find_claude_cli() -> str:
    """Locate the Claude Code CLI (PATH, then its usual install spots)."""
    override = os.environ.get("SWOOP_CLAUDE_CLI", "").strip()
    if override:
        return override if os.access(override, os.X_OK) else ""
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (Path.home() / ".local" / "bin" / "claude",
                      Path.home() / ".claude" / "local" / "claude"):
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


@dataclass
class SessionStatus:
    state: str          # ready | logged-out | missing | unknown
    detail: str
    version: str = ""
    plan: str = ""


def claude_session_status(cli: str | None = None, probe: bool = False,
                          runner=subprocess.run) -> SessionStatus:
    """Non-secret login check via the CLI itself.

    Uses `claude auth status` and reads only its loggedIn/plan fields.
    Older CLIs without that subcommand report "unknown"; a harmless
    one-word probe is only run when probe=True (doctor, on request).
    """
    cli = find_claude_cli() if cli is None else cli
    if not cli:
        return SessionStatus(
            "missing",
            "Claude Code CLI not found; install it, run `claude` once "
            "and log in, then set the model to claude-session:sonnet")
    version = ""
    try:
        out = runner([cli, "--version"], capture_output=True, text=True,
                     timeout=15)
        version = (out.stdout or "").strip().splitlines()[0] \
            if (out.stdout or "").strip() else ""
    except Exception:
        pass
    try:
        out = runner([cli, "auth", "status"], capture_output=True,
                     text=True, timeout=15)
        data = json.loads(out.stdout or "{}")
        if isinstance(data, dict) and "loggedIn" in data:
            if data.get("loggedIn"):
                plan = str(data.get("subscriptionType") or "")
                return SessionStatus(
                    "ready",
                    "logged in via Claude Code"
                    + (f" ({plan} plan)" if plan else "")
                    + "; set the model to claude-session:sonnet",
                    version=version, plan=plan)
            return SessionStatus(
                "logged-out",
                "Claude Code is installed but not logged in; run "
                "`claude` in a terminal, log in once, then Swoop "
                "picks the session up automatically",
                version=version)
    except Exception:
        pass
    if probe:
        try:
            out = runner([cli, "-p", "Reply with the single word: ok",
                          "--model", "haiku"],
                         capture_output=True, text=True, timeout=60)
            text = ((out.stdout or "") + (out.stderr or "")).lower()
            if out.returncode == 0 and "ok" in text:
                return SessionStatus("ready",
                                     "logged in via Claude Code",
                                     version=version)
            if "login" in text or "logged in" in text or \
                    "authenticate" in text:
                return SessionStatus(
                    "logged-out",
                    "Claude Code is installed but not logged in; run "
                    "`claude` in a terminal and log in once",
                    version=version)
        except Exception:
            pass
    return SessionStatus(
        "unknown",
        "Claude Code CLI found, but its login state could not be "
        "checked; run `claude` once to make sure you are logged in",
        version=version)


def session_prompt(turn: Turn, frame_name: str = "") -> str:
    """Prompt text for one session turn (system goes via --system-prompt)."""
    parts: list[str] = []
    for role, text in turn.history or []:
        parts.append(f"[{role}]\n{text}")
    parts.append(turn.user_text)
    if frame_name:
        parts.append(
            f"The current screenshot is saved as ./{frame_name} in the "
            "working directory. View it with the Read tool exactly "
            "once before answering. Coordinates in your commands are pixels of "
            "that image.")
    parts.append(
        "Reply with ONLY command lines, one per line, exactly as the "
        "grammar in the system prompt defines. No explanations, no "
        "markdown fences, no tool calls other than reading the "
        "screenshot.")
    return "\n\n".join(parts)


def session_argv(cli: str, spec: ProviderSpec, system: str) -> list[str]:
    """Warm persistent session: ONE CLI process per run, stream-json
    in AND out, screenshot inline as an image block (no Read-tool
    round-trip = no second model call per turn), minimal startup
    surface (safe mode, no tools/skills/MCP, low effort -- this is a
    click-planner, not a coding task). Measured on a real desktop:
    ~1.3s/turn sonnet vs 5-10s for a fresh process + frame Read."""
    return [cli, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--model", session_model(spec.model),
            "--system-prompt", system,
            "--safe-mode",
            "--tools=",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--effort", "low",
            "--no-session-persistence",
            "--prompt-suggestions", "false",
            # Hitting the turn cap exits 1 with empty stderr/result
            # -- the recurring "code 1 and no message" failure.
            "--max-turns", "10"]


def session_argv_legacy(cli: str, spec: ProviderSpec,
                        system: str) -> list[str]:
    """One-shot fallback for CLIs without stream-json input / safe
    mode: fresh process, frame file + Read tool."""
    return [cli, "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--model", session_model(spec.model),
            "--system-prompt", system,
            "--allowedTools", "Read",
            "--disallowedTools",
            "Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Task",
            "--strict-mcp-config",
            "--max-turns", "10"]


def session_user_message(turn: Turn, include_history: bool) -> dict:
    """One stream-json user message: inline image + text."""
    content: list = []
    if turn.image_png:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": turn.image_media_type,
            "data": base64.b64encode(turn.image_png).decode()}})
    parts: list[str] = []
    if include_history:
        for role, text in turn.history or []:
            parts.append(f"[{role}]\n{text}")
    parts.append(turn.user_text)
    if turn.image_png:
        parts.append(
            "The attached image is the current screenshot. Coordinates "
            "in your commands are pixels of that image.")
    parts.append(
        "Reply with ONLY command lines, one per line, exactly as the "
        "grammar in the system prompt defines. No explanations, no "
        "markdown fences, no tool calls.")
    content.append({"type": "text", "text": "\n\n".join(parts)})
    return {"type": "user",
            "message": {"role": "user", "content": content}}


def session_delta(event: dict) -> tuple[str, bool]:
    """(text, is_partial) from one stream-json event."""
    try:
        if event.get("type") == "stream_event":
            inner = event.get("event") or {}
            if inner.get("type") == "content_block_delta":
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta":
                    return delta.get("text") or "", True
            return "", True
        if event.get("type") == "assistant":
            content = (event.get("message") or {}).get("content") or []
            text = "".join(block.get("text", "") for block in content
                           if isinstance(block, dict)
                           and block.get("type") == "text")
            return text, False
    except (TypeError, AttributeError):
        return "", False
    return "", False


def plain_session_error(raw: str) -> str:
    """Map CLI failure text to plain words; never echo secret material."""
    low = (raw or "").lower()
    if "not logged in" in low or "please log in" in low or \
            "login required" in low or "/login" in low or \
            "authenticate" in low:
        return ("Claude session is not logged in. Run `claude` in a "
                "terminal, log in once, then try again — Swoop uses "
                "that session automatically.")
    if "usage limit" in low or "rate limit" in low or \
            "limit reached" in low or "quota" in low:
        return ("Claude plan limit reached for now. Wait for the "
                "limit to reset, or switch the model to an API-key "
                "provider (anthropic:claude-sonnet-5-5).")
    if "model" in low and ("not found" in low or "invalid" in low
                           or "unknown" in low):
        return ("That Claude model name was rejected. Use "
                "claude-session:sonnet, claude-session:haiku, or "
                "claude-session:opus.")
    detail = scrub((raw or "").strip().splitlines()[-1][:200]
                   if (raw or "").strip() else "", [])
    return f"Claude session call failed. {detail}".strip()


def _acquire_session_lock(stop_check=None, status=None):
    """Cross-process lock serializing Claude Code CLI invocations.

    GUI brain and CLI runs are separate processes; concurrent
    `claude -p` calls collide (shared session/config state) and one
    dies with exit code 1 and no message -- the recurring failure
    users saw. Queue instead: flock a state-dir file, plain status
    while waiting. Returns the open lock file (close to release),
    or None where flock is unavailable.
    """
    try:
        import fcntl
    except Exception:
        return None
    try:
        directory = state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        handle = open(directory / "claude-session.lock", "a+")
    except Exception:
        return None
    waited = False
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            if stop_check is not None and stop_check():
                handle.close()
                return None
            if not waited and status is not None:
                status("waiting for the previous Claude call to finish…")
                waited = True
            time.sleep(0.25)


class Provider:
    def __init__(self, spec: ProviderSpec, key: str | None = None) -> None:
        self.spec = spec
        # Session/local/demo vendors need no API key; never look one
        # up. Same for muse-agent over local stdio (no token).
        if key is None and (spec.vendor in ("demo", "claude-session")
                            or (spec.vendor == "muse-agent"
                                and is_stdio_endpoint(spec.base_url))):
            key = ""
        self._muse_client: MuseAgentClient | None = None
        self.key = get_key(spec.vendor) if key is None else key
        self._demo_turn = 0
        self.last_transport_ms = 0.0
        self._stop_check = None
        self._on_status = None
        self._proc: subprocess.Popen | None = None
        self._session_events: list[str] = []
        self._session_transient = False
        # Warm persistent session state (one CLI process per run).
        self._warm_proc: subprocess.Popen | None = None
        self._warm_lock = None
        self._warm_system = ""
        self._warm_turns = 0
        self._warm_stderr = None
        self._warm_tmp = None
        self._session_legacy = False
        # Per-turn provider timing for the run log / replay:
        # startup (process spawn, 0 when warm), first_chunk, total.
        self.last_timing: dict = {}

    def set_stop_check(self, check) -> None:
        """check() -> True means stop now (Esc-Esc); kills the CLI."""
        self._stop_check = check

    def set_status_callback(self, callback) -> None:
        """callback(text): plain progress (queueing / retrying)."""
        self._on_status = callback

    def _status(self, text: str) -> None:
        if self._on_status is not None:
            try:
                self._on_status(text)
            except Exception:
                pass

    def stop(self) -> None:
        if self._muse_client is not None:
            # Kill the local muse-mcp subprocess too; the agent may
            # keep working server-side, Swoop just stops waiting.
            self._muse_client.close()
        for proc in (self._proc, self._warm_proc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass

    def close(self) -> None:
        """End the warm session (run finished): close stdin so the
        CLI exits, release the cross-process lock."""
        proc = self._warm_proc
        self._warm_proc = None
        self._warm_turns = 0
        self._warm_system = ""
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if proc is not None and proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if self._warm_stderr is not None:
            try:
                self._warm_stderr.close()
            except Exception:
                pass
            self._warm_stderr = None
        if self._warm_tmp is not None:
            self._warm_tmp.cleanup()
            self._warm_tmp = None
        if self._warm_lock is not None:
            try:
                self._warm_lock.close()
            except Exception:
                pass
            self._warm_lock = None

    def __del__(self):  # warm process must not outlive its owner
        try:
            self.close()
        except Exception:
            pass

    def stream(self, turn: Turn) -> Iterator[str]:
        """Yield text chunks as the model produces them."""
        if self.spec.vendor == "demo":
            yield from self._demo_stream()
            return
        if self.spec.vendor == "claude-session":
            yield from self._session_stream(turn)
            return
        if self.spec.vendor == "muse-agent":
            # Whole-task delegation, not a planner turn: the agent
            # reply becomes one say + one done line.
            reply = self.delegate(turn.user_text, mode="drive")
            summary = " ".join(reply.split())[:600] or \
                "Muse agent finished without a summary."
            yield f"say {json.dumps('Muse agent: ' + summary[:240])}\n"
            yield f"done {json.dumps(summary)}\n"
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

    # ------------------------------------------------------ muse-agent
    @property
    def muse_thread(self) -> str | None:
        model = (self.spec.model or "").strip()
        return None if model in ("", "default", "main") else model

    def muse_client(self, timeout: float = 30.0) -> MuseAgentClient:
        client = MuseAgentClient(self.spec.base_url, self.key,
                                  timeout=timeout)
        self._muse_client = client
        return client

    def delegate(self, task: str, mode: str = "drive") -> str:
        """Hand the whole task to the Muse agent; return its reply.

        One muse_send, long wait, status lines while waiting. Esc /
        stop abandons the wait gracefully (the agent may keep
        working server-side; Swoop just stops waiting)."""
        import threading
        wait_s = float(os.environ.get("SWOOP_MUSE_AGENT_WAIT",
                                      MUSE_AGENT_WAIT_S))
        arguments: dict = {
            "message": muse_delegation_message(task, mode),
            "wait_seconds": wait_s,
        }
        if self.muse_thread:
            arguments["thread"] = self.muse_thread
        started = time.monotonic()
        self._status("delegating to the Muse agent…")
        outcome: dict = {}

        def work() -> None:
            client = self.muse_client(timeout=wait_s + 60)
            try:
                outcome["value"] = client.call_tool(
                    "muse_send", arguments, timeout=wait_s + 60)
            except BaseException as exc:  # surfaced on the main thread
                outcome["error"] = exc
            finally:
                client.close()

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        last_status = started
        while worker.is_alive():
            if self._stop_check is not None and self._stop_check():
                self.last_timing = {
                    "provider_total_ms": round(
                        (time.monotonic() - started) * 1000, 1),
                    "delegated": True, "abandoned": True}
                raise ProviderError(
                    "stopped waiting for the Muse agent (it may "
                    "still be working; check the Muse thread)")
            worker.join(timeout=0.5)
            now = time.monotonic()
            if worker.is_alive() and now - last_status >= 15:
                last_status = now
                self._status(
                    "Muse agent is working… "
                    f"({int(now - started)}s)")
        self.last_transport_ms = (time.monotonic() - started) * 1000
        self.last_timing = {
            "provider_total_ms": round(self.last_transport_ms, 1),
            "delegated": True}
        if "error" in outcome:
            error = outcome["error"]
            if isinstance(error, ProviderError):
                raise error
            raise ProviderError(scrub(
                f"Muse agent delegation failed: {error}",
                [self.key])) from None
        reply, error_text = muse_reply_text(outcome.get("value"))
        if error_text and "gateway connection failed" in error_text \
                and not getattr(self, "_delegate_retried", False):
            # Connection died before/at dispatch (server now tolerates
            # poll failures, so this is pre-dispatch): retry once.
            self._delegate_retried = True
            try:
                self._status("Muse gateway connection failed — "
                             "retrying once…")
                return self.delegate(task, mode=mode)
            finally:
                self._delegate_retried = False
        if error_text:
            raise ProviderError(scrub(error_text, [self.key]))
        return reply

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

    def _session_stream(self, turn: Turn) -> Iterator[str]:
        """One session turn on the WARM process, with ONE automatic
        retry (respawn) on transient failure before any text was
        yielded. Never retries after text -- that would duplicate
        commands already dispatched."""
        for attempt in (1, 2):
            self._session_transient = False
            try:
                if self._session_legacy:
                    yield from self._session_stream_once(turn)
                else:
                    yield from self._warm_stream_once(turn)
                return
            except ProviderError:
                if attempt == 1 and self._session_transient and \
                        not getattr(self, "_session_yielded", False):
                    self._status(
                        "Claude session hiccup — retrying once…")
                    self.close()
                    time.sleep(1)
                    continue
                raise

    def _spawn_warm(self, cli: str, system: str) -> float:
        """Start the warm CLI process; returns startup ms."""
        started = time.monotonic()
        self._warm_lock = _acquire_session_lock(self._stop_check,
                                                self._status)
        env = {k: v for k, v in os.environ.items()
               if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        self._warm_tmp = tempfile.TemporaryDirectory(
            prefix="swoop-session-")
        stderr_path = Path(self._warm_tmp.name) / "stderr.txt"
        self._warm_stderr = open(stderr_path, "wb")
        self._warm_stderr_path = stderr_path
        self._warm_proc = subprocess.Popen(
            session_argv(cli, self.spec, system),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._warm_stderr, cwd=self._warm_tmp.name, env=env)
        self._proc = self._warm_proc
        self._warm_system = system
        self._warm_turns = 0
        return (time.monotonic() - started) * 1000

    def _warm_stream_once(self, turn: Turn) -> Iterator[str]:
        cli = find_claude_cli()
        if not cli:
            raise ProviderError(
                "Claude Code CLI not found. Install it, run `claude` "
                "once and log in, then set the model to "
                "claude-session:sonnet (no API key needed).")
        timeout = float(os.environ.get("SWOOP_CLAUDE_SESSION_TIMEOUT",
                                       "240"))
        started = time.monotonic()
        startup_ms = 0.0
        if self._warm_proc is None or self._warm_proc.poll() is not None \
                or self._warm_system != turn.system:
            self.close()
            startup_ms = self._spawn_warm(cli, turn.system)
        proc = self._warm_proc
        assert proc is not None and proc.stdin is not None
        message = session_user_message(
            turn, include_history=self._warm_turns == 0)
        try:
            proc.stdin.write((json.dumps(message) + "\n").encode())
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self._session_transient = True
            self._session_yielded = False
            raise ProviderError(plain_session_error(
                "the Claude Code CLI exited with code 1 and no message"))
        self._warm_turns += 1
        yield from self._read_session(proc, started, timeout,
                                      warm=True)
        self.last_timing = {
            "startup_ms": round(startup_ms, 1),
            "first_chunk_ms": round(
                getattr(self, "_first_chunk_ms", 0.0), 1),
            "tool_read_ms": 0.0,
            "provider_total_ms": round(
                (time.monotonic() - started) * 1000, 1),
            "warm": startup_ms == 0.0,
        }
        if getattr(self, "_session_error", "") and \
                not getattr(self, "_session_yielded", False):
            detail = self._session_error
            # Old CLI without stream-json input / safe mode: fall
            # back to the one-shot path for the rest of the run.
            if "unknown option" in detail.lower():
                self._session_legacy = True
                self.close()
                self._session_transient = True
            raise ProviderError(plain_session_error(detail))
        if not getattr(self, "_session_result_seen", False):
            # EOF can arrive a beat before the exit status does.
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        if proc.poll() is not None and \
                not getattr(self, "_session_result_seen", False):
            # Warm process died mid-turn (crash): transient, respawn.
            raw = ""
            try:
                raw = self._warm_stderr_path.read_text(
                    encoding="utf-8", errors="replace")
            except Exception:
                pass
            if "unknown option" in raw.lower():
                self._session_legacy = True
            self._session_transient = True
            events = ", ".join(self._session_events[-5:])
            raise ProviderError(plain_session_error(
                raw or f"the Claude Code CLI exited with code "
                       f"{proc.returncode} and no message"
                       + (f" (last events: {events})" if events else "")))

    def _session_stream_once(self, turn: Turn) -> Iterator[str]:
        """Legacy one-shot path (old CLIs): fresh process, frame file."""
        cli = find_claude_cli()
        if not cli:
            raise ProviderError(
                "Claude Code CLI not found. Install it, run `claude` "
                "once and log in, then set the model to "
                "claude-session:sonnet (no API key needed).")
        timeout = float(os.environ.get("SWOOP_CLAUDE_SESSION_TIMEOUT",
                                       "240"))
        started = time.monotonic()
        with tempfile.TemporaryDirectory(
                prefix="swoop-frame-") as tmp:
            frame_name = ""
            if turn.image_png:
                frame_name = "frame.png"
                frame_path = Path(tmp) / frame_name
                frame_path.write_bytes(turn.image_png)
                os.chmod(frame_path, 0o600)
            prompt = session_prompt(turn, frame_name)
            env = {k: v for k, v in os.environ.items()
                   if k not in ("ANTHROPIC_API_KEY",
                                "ANTHROPIC_AUTH_TOKEN")}
            stderr_path = Path(tmp) / "stderr.txt"
            lock = _acquire_session_lock(self._stop_check,
                                         self._status)
            try:
                yield from self._run_session_cli(
                    cli, turn, tmp, prompt, env, stderr_path,
                    started, timeout)
            finally:
                if lock is not None:
                    lock.close()

    def _run_session_cli(self, cli, turn, tmp, prompt, env,
                         stderr_path, started, timeout):
        with open(stderr_path, "wb") as stderr_file:
            proc = subprocess.Popen(
                session_argv_legacy(cli, self.spec, turn.system),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=stderr_file, cwd=tmp, env=env)
            self._proc = proc
            try:
                assert proc.stdin is not None
                assert proc.stdout is not None
                proc.stdin.write(prompt.encode())
                proc.stdin.close()
                yield from self._read_session(proc, started, timeout)
            finally:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                self._proc = None
        if proc.returncode not in (0, None) and \
                not getattr(self, "_session_yielded", False):
            raw = ""
            try:
                raw = stderr_path.read_text(
                    encoding="utf-8", errors="replace")
            except Exception:
                pass
            detail = raw or getattr(self, "_session_error", "")
            if not detail.strip():
                self._session_transient = proc.returncode == 1
                events = ", ".join(
                    getattr(self, "_session_events", [])[-5:])
                detail = (f"the Claude Code CLI exited with code "
                          f"{proc.returncode} and no message"
                          + (f" (last events: {events})"
                             if events else ""))
            raise ProviderError(plain_session_error(detail))
        if getattr(self, "_session_error", "") and \
                not getattr(self, "_session_yielded", False):
            raise ProviderError(plain_session_error(
                self._session_error))

    def _read_session(self, proc: subprocess.Popen, started: float,
                      timeout: float,
                      warm: bool = False) -> Iterator[str]:
        """Parse stream-json lines as they arrive; kill on stop/timeout.
        Warm mode returns at the result event, process stays alive."""
        self._session_yielded = False
        self._session_error = ""
        self._session_events = []
        self._session_result_seen = False
        self._first_chunk_ms = 0.0
        saw_partial = False
        buffer = getattr(self, "_warm_buffer", b"") if warm else b""
        self._warm_buffer = b""
        fd = proc.stdout.fileno()  # type: ignore[union-attr]
        deadline = started + timeout
        while True:
            if self._stop_check is not None and self._stop_check():
                self.stop()
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.stop()
                raise ProviderError(
                    f"Claude session timed out after {timeout:.0f}s. "
                    "Try claude-session:haiku for faster replies.")
            if b"\n" not in buffer:
                ready, _, _ = select.select(
                    [fd], [], [], min(0.5, remaining))
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                if not self._first_chunk_ms:
                    self._first_chunk_ms = \
                        (time.monotonic() - started) * 1000
                buffer += chunk
            while b"\n" in buffer:
                raw_line, buffer = buffer.split(b"\n", 1)
                text, saw_partial = self._session_event(
                    raw_line, saw_partial)
                if text:
                    if not self._session_yielded:
                        self.last_transport_ms = \
                            (time.monotonic() - started) * 1000
                    self._session_yielded = True
                    yield text
                if warm and self._session_result_seen:
                    self._warm_buffer = buffer
                    return
        if buffer.strip():
            text, saw_partial = self._session_event(buffer, saw_partial)
            if text:
                self._session_yielded = True
                yield text

    def _session_event(self, raw_line: bytes,
                       saw_partial: bool) -> tuple[str, bool]:
        """One stream-json line -> (text to yield, partials seen)."""
        try:
            event = json.loads(raw_line.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return "", saw_partial
        if not isinstance(event, dict):
            return "", saw_partial
        summary = str(event.get("type") or "?")
        if event.get("subtype"):
            summary += ":" + str(event["subtype"])
        if event.get("is_error"):
            summary += ":error"
        if event.get("api_error_status"):
            summary += f":{event['api_error_status']}"
        self._session_events.append(summary)
        self._session_events = self._session_events[-20:]
        if event.get("type") == "result":
            self._session_result_seen = True
            if event.get("is_error"):
                self._session_error = str(event.get("result") or
                                          event.get("error") or "")
                return "", saw_partial
            if not self._session_yielded:
                return str(event.get("result") or ""), saw_partial
            return "", saw_partial
        text, is_partial = session_delta(event)
        if is_partial:
            return text, True
        # Full assistant message: only use it when no partials streamed,
        # otherwise it would duplicate what already dispatched.
        return ("" if saw_partial else text), saw_partial
