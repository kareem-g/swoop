"""Planner model providers: thin HTTP clients, no vendor SDKs.

Address a model as `vendor:model`, e.g.
  openai:gpt-5-mini            anthropic:claude-sonnet-5-5
  gemini:gemini-2.5-flash      openrouter:openai/gpt-5-mini
  ollama:qwen2.5vl             lmstudio:local-model
  vllm:Qwen/Qwen2.5-VL-7B      openai-compatible:my-model
  claude-session:sonnet        (your Claude login, via the Claude Code
                                CLI subprocess; no API key needed)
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
            # Read(frame) + answer is 2 turns; a re-read or a
            # correction round must not exhaust the budget: hitting
            # the cap exits 1 with empty stderr/result -- the
            # recurring "code 1 and no message" failure.
            "--max-turns", "10"]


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
        # Session/local/demo vendors need no API key; never look one up.
        if key is None and spec.vendor in ("demo", "claude-session"):
            key = ""
        self.key = get_key(spec.vendor) if key is None else key
        self._demo_turn = 0
        self.last_transport_ms = 0.0
        self._stop_check = None
        self._on_status = None
        self._proc: subprocess.Popen | None = None
        self._session_events: list[str] = []
        self._session_transient = False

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
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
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

    def _session_stream(self, turn: Turn) -> Iterator[str]:
        """One session turn, with ONE automatic retry on the
        transient code-1/no-message failure (concurrent CLI calls
        colliding). Never retries after text was yielded -- that
        would duplicate commands already dispatched."""
        for attempt in (1, 2):
            self._session_transient = False
            try:
                yield from self._session_stream_once(turn)
                return
            except ProviderError:
                if attempt == 1 and self._session_transient and \
                        not getattr(self, "_session_yielded", False):
                    self._status(
                        "Claude session hiccup — retrying once…")
                    time.sleep(2)
                    continue
                raise

    def _session_stream_once(self, turn: Turn) -> Iterator[str]:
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
            # Session means session: drop API-key env so the CLI uses
            # the login, not key billing. Nothing secret is read here.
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
                session_argv(cli, self.spec, turn.system),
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
                # Code 1 + no message + no error event: the
                # concurrent-invocation collision signature.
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
                      timeout: float) -> Iterator[str]:
        """Parse stream-json lines as they arrive; kill on stop/timeout."""
        self._session_yielded = False
        self._session_error = ""
        self._session_events = []
        saw_partial = False
        buffer = b""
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
            ready, _, _ = select.select([fd], [], [], min(0.5, remaining))
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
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
