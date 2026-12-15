"""MCP server: let other agents observe and drive Swoop, safely.

stdio transport by default. HTTP only when SWOOP_MCP_TOKEN is set, and
then loopback-only with bearer auth. Every action goes through the same
safety gate and mode rules as the GUI/CLI; Dry-run stays the default.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading

from .agent import build_agent
from .backends import choose_backends, probe_env
from .config import Settings
from .decider import Decider
from .executor import Executor
from .grammar import parse_line
from .providers import Provider, ProviderSpec
from .safety import StopControl, assess
from .screen import Screen, synthetic_frame

TOOLS = [
    {"name": "swoop_observe",
     "description": "Capture the current screen; returns size, backend, "
                    "masked flag, and optionally the PNG (base64).",
     "inputSchema": {"type": "object", "properties": {
         "include_image": {"type": "boolean", "default": False}}}},
    {"name": "swoop_run_task",
     "description": "Run a task from a text request. Dry-run unless mode "
                    "is background/drive (drive needs the settings "
                    "opt-in). Returns the summary and run log path.",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string"},
         "mode": {"type": "string",
                  "enum": ["dry-run", "background", "drive"],
                  "default": "dry-run"},
         "provider": {"type": "string"}},
         "required": ["text"]}},
    {"name": "swoop_task_status",
     "description": "Status of the current/last task.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "swoop_tasks",
     "description": "List the current task breakdown.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "swoop_act",
     "description": "Execute ONE grammar command line through the safety "
                    "gate (e.g. 'click 640 360'). Risky commands are "
                    "refused over MCP; confirm them in the GUI.",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string"},
         "mode": {"type": "string",
                  "enum": ["dry-run", "background", "drive"],
                  "default": "dry-run"}},
         "required": ["command"]}},
    {"name": "swoop_decide",
     "description": "Fast typed decision check: for_me, complete, done, "
                    "risky, stale, or pick (with options).",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string"},
         "text": {"type": "string"},
         "options": {"type": "array", "items": {"type": "string"}}},
         "required": ["kind", "text"]}},
    {"name": "swoop_point",
     "description": "Pointer lane: move/click at screenshot coordinates. "
                    "Only when SWOOP_MCP_POINTER=1; same gate as Drive.",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "action": {"type": "string", "enum": ["move", "click"],
                    "default": "move"}},
         "required": ["x", "y"]}},
    {"name": "swoop_stop",
     "description": "Stop the running task and release held input.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "swoop_set_mode",
     "description": "Set the default mode (dry-run/background/drive). "
                    "Drive still needs the settings opt-in.",
     "inputSchema": {"type": "object", "properties": {
         "mode": {"type": "string",
                  "enum": ["dry-run", "background", "drive"]}},
         "required": ["mode"]}},
]


class SwoopMCP:
    def __init__(self) -> None:
        self.settings = Settings.load()
        self.control = StopControl()
        self.last_state = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ dispatch
    def call_tool(self, name: str, args: dict) -> dict:
        handler = getattr(self, f"tool_{name.removeprefix('swoop_')}", None)
        if handler is None:
            raise ValueError(f"unknown tool {name}")
        return handler(args or {})

    def _mode_or_refuse(self, mode: str) -> str:
        if mode == "drive" and not self.settings.allow_drive:
            raise ValueError("Drive is off in settings; enable it there "
                             "first (swoop gui -> Settings)")
        return mode

    # --------------------------------------------------------------- tools
    def tool_observe(self, args: dict) -> dict:
        env = probe_env()
        choice = choose_backends(env, capture_pref=self.settings.capture_backend)
        if choice.capture == "none":
            frame = synthetic_frame()
            note = "no capture backend; synthetic frame"
        else:
            frame = Screen(choice.capture,
                           exclude_apps=self.settings.exclude_apps).capture()
            note = ""
        out = {"width": frame.width, "height": frame.height,
               "backend": frame.backend, "masked": frame.masked,
               "size_kb": round(frame.size_kb, 1), "note": note}
        if args.get("include_image"):
            out["png_b64"] = base64.b64encode(frame.png).decode()
        return out

    def tool_run_task(self, args: dict) -> dict:
        mode = self._mode_or_refuse(args.get("mode", "dry-run"))
        self.control = StopControl()
        events: list[dict] = []

        def confirm(cmd, risk):
            return False  # risky actions are confirmed in the GUI only

        agent = build_agent(
            self.settings, mode, confirm,
            on_event=lambda kind, payload: events.append(
                {"type": kind, **payload}),
            provider_text=args.get("provider") or None,
            control=self.control)
        state = agent.run(str(args.get("text", "")))
        self.last_state = state
        return {"done": state.done, "summary": state.summary,
                "events": events[-40:]}

    def tool_task_status(self, args: dict) -> dict:
        if self.last_state is None:
            return {"status": "idle", "summary": ""}
        return {"status": "done" if self.last_state.done else "stopped",
                "summary": self.last_state.summary,
                "request": self.last_state.request}

    def tool_tasks(self, args: dict) -> dict:
        if self.last_state is None:
            return {"tasks": []}
        return {"tasks": [{"title": t.title, "status": t.status}
                          for t in self.last_state.tasks]}

    def tool_act(self, args: dict) -> dict:
        mode = self._mode_or_refuse(args.get("mode", "dry-run"))
        cmd = parse_line(str(args.get("command", "")))
        if cmd is None:
            raise ValueError("empty command")
        risk = assess(cmd, context_text="")
        if risk.level != "ok" and mode != "dry-run":
            return {"ok": False, "refused": risk.reason,
                    "hint": "confirm risky actions in the GUI"}
        env = probe_env()
        choice = choose_backends(env, capture_pref=self.settings.capture_backend)
        executor = Executor(mode=mode, backend=choice.input,
                            target_app=self.settings.target_app)
        if cmd.verb == "wait" and mode != "dry-run" \
                and choice.capture != "none":
            from .screen import Screen
            executor.screen = Screen(
                choice.capture,
                exclude_apps=self.settings.exclude_apps)
            try:
                executor.screen.capture()   # baseline for the diff
            except Exception:
                executor.screen = None
        result = executor.execute(cmd)
        return {"ok": result.ok, "detail": result.detail,
                "injected": result.injected}

    def tool_decide(self, args: dict) -> dict:
        spec_text = self.settings.decider or self.settings.provider
        try:
            provider = Provider(ProviderSpec.parse(spec_text))
        except Exception:
            provider = None
        try:
            decision = Decider(provider).ask(
                str(args.get("kind", "")), str(args.get("text", "")),
                args.get("options"))
        finally:
            if provider is not None:
                provider.close()
        return {"answer": decision.answer, "source": decision.source,
                "detail": decision.detail}

    def tool_point(self, args: dict) -> dict:
        if os.environ.get("SWOOP_MCP_POINTER") != "1":
            return {"ok": False,
                    "refused": "pointer lane not configured "
                               "(set SWOOP_MCP_POINTER=1)"}
        self._mode_or_refuse("drive")
        action = args.get("action", "move")
        line = f"{action} {int(args['x'])} {int(args['y'])}"
        return self.tool_act({"command": line, "mode": "drive"})

    def tool_stop(self, args: dict) -> dict:
        self.control.request_stop("stopped via MCP")
        return {"ok": True}

    def tool_set_mode(self, args: dict) -> dict:
        mode = self._mode_or_refuse(str(args.get("mode", "dry-run")))
        self.settings.mode = mode
        self.settings.save()
        return {"ok": True, "mode": mode}

    # ------------------------------------------------------------ protocol
    def handle_rpc(self, message: dict) -> dict | None:
        method = message.get("method", "")
        msg_id = message.get("id")
        params = message.get("params") or {}
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get(
                        "protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "swoop", "version": "0.2.5"}}
            elif method == "notifications/initialized":
                return None
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                output = self.call_tool(params.get("name", ""),
                                        params.get("arguments") or {})
                result = {"content": [{"type": "text",
                                       "text": json.dumps(output)}],
                          "isError": False}
            elif method == "ping":
                result = {}
            else:
                return {"jsonrpc": "2.0", "id": msg_id,
                        "error": {"code": -32601,
                                  "message": f"unknown method {method}"}}
        except Exception as exc:
            result = {"content": [{"type": "text", "text": str(exc)}],
                      "isError": True}
        if msg_id is None:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve_stdio() -> int:
    server = SwoopMCP()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        reply = server.handle_rpc(message)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


def serve_http(port: int = 8766) -> int:
    token = os.environ.get("SWOOP_MCP_TOKEN", "")
    if not token:
        print("swoop mcp --http needs SWOOP_MCP_TOKEN set (bearer auth); "
              "refusing to serve unauthenticated", file=sys.stderr)
        return 2
    from http.server import BaseHTTPRequestHandler, HTTPServer
    server = SwoopMCP()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep quiet; never log headers
            pass

        def do_POST(self):
            if self.headers.get("Authorization", "") != f"Bearer {token}":
                self.send_response(401)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", 0))
            try:
                message = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self.send_response(400)
                self.end_headers()
                return
            reply = server.handle_rpc(message)
            body = json.dumps(reply or {}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = HTTPServer(("127.0.0.1", port), Handler)
    print(f"swoop mcp http on http://127.0.0.1:{port} (bearer required)",
          flush=True)
    httpd.serve_forever()
    return 0
