"""Brain server: local WebSocket session protocol on 127.0.0.1.

The GUI (or any local client) connects, sends a request (text, or audio
as base64 wav), and receives streamed events: state changes, say lines,
commands as they are dispatched, confirmation requests, and the final
summary. Frames are captured by the brain itself (same backends as the
CLI); a client may also push a frame with {"type":"frame","png_b64":...}
to override the next observation (used by tests and remote viewers).

Implemented with the stdlib only: a small RFC 6455 server. Loopback
bind only. Keys reach the brain via its environment, never over the wire.
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import time

from .agent import build_agent
from .config import Settings
from .grammar import Command
from .safety import Risk, StopControl

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DEFAULT_PORT = 8765


def ws_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    header = bytes([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header += bytes([length])
    elif length < 65536:
        header += bytes([126]) + struct.pack(">H", length)
    else:
        header += bytes([127]) + struct.pack(">Q", length)
    return header + payload


def decode_frame(data: bytes) -> tuple[int, bytes, int] | None:
    """Decode one client frame; returns (opcode, payload, bytes_used)."""
    if len(data) < 2:
        return None
    opcode = data[0] & 0x0F
    masked = bool(data[1] & 0x80)
    length = data[1] & 0x7F
    offset = 2
    if length == 126:
        if len(data) < offset + 2:
            return None
        length = struct.unpack(">H", data[offset:offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(data) < offset + 8:
            return None
        length = struct.unpack(">Q", data[offset:offset + 8])[0]
        offset += 8
    mask = b""
    if masked:
        if len(data) < offset + 4:
            return None
        mask = data[offset:offset + 4]
        offset += 4
    if len(data) < offset + length:
        return None
    payload = bytearray(data[offset:offset + length])
    if masked:
        for i in range(length):
            payload[i] ^= mask[i % 4]
    return opcode, bytes(payload), offset + length


class BrainSession:
    """One connected client; runs tasks, streams events back."""

    def __init__(self, send_json) -> None:
        self.send = send_json
        self.control = StopControl()
        self._confirm_event = threading.Event()
        self._confirm_answer = False
        self._task_thread: threading.Thread | None = None
        self.pushed_frame: bytes | None = None

    # ------------------------------------------------------------- confirm
    def _confirm(self, cmd: Command, risk: Risk) -> bool:
        self._confirm_event.clear()
        self.send({"type": "confirm", "command": cmd.raw,
                   "reason": risk.reason})
        # Countdown default is deny: no answer in 30s means no.
        if not self._confirm_event.wait(timeout=30):
            return False
        return self._confirm_answer

    # -------------------------------------------------------------- handle
    def handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "ping":
            self.send({"type": "pong"})
        elif kind == "stop":
            self.control.request_stop("stopped from client")
            self._confirm_answer = False
            self._confirm_event.set()
        elif kind == "pause":
            self.control.pause()
        elif kind == "resume":
            self.control.resume()
        elif kind == "confirm_answer":
            self._confirm_answer = bool(message.get("allow"))
            self._confirm_event.set()
        elif kind == "frame":
            try:
                self.pushed_frame = base64.b64decode(
                    message.get("png_b64", ""))
            except Exception:
                pass
        elif kind == "run":
            if self._task_thread and self._task_thread.is_alive():
                name = (getattr(self, "_task_name", "") or "task")[:60]
                elapsed = int(time.monotonic()
                              - getattr(self, "_task_started", 0))
                self.send({"type": "error",
                           "error": f"already running: {name!r} "
                                    f"({elapsed}s) — Stop it first, "
                                    "then run the new task"})
                return
            self._task_name = (message.get("text") or "task").strip()
            self._task_started = time.monotonic()
            self.control = StopControl()
            self._task_thread = threading.Thread(
                target=self._run_task, args=(message,), daemon=True,
                name="swoop-brain-task")
            self._task_thread.start()
        else:
            self.send({"type": "error", "error": f"unknown type {kind!r}"})

    def _run_task(self, message: dict) -> None:
        settings = Settings.load()
        mode = message.get("mode") or settings.mode
        if mode == "drive" and not settings.allow_drive:
            self.send({"type": "error",
                       "error": "Drive is off in settings; enable it "
                                "there first"})
            return
        request = (message.get("text") or "").strip()
        if not request and message.get("audio_b64"):
            try:
                import tempfile
                from pathlib import Path

                from .voice import transcribe
                with tempfile.NamedTemporaryFile(
                        suffix=".wav", delete=False) as fh:
                    fh.write(base64.b64decode(message["audio_b64"]))
                    path = fh.name
                request = transcribe(path)
                Path(path).unlink(missing_ok=True)
                self.send({"type": "transcript", "text": request})
            except Exception as exc:
                self.send({"type": "error", "error": str(exc)})
                return
        if not request:
            self.send({"type": "error", "error": "empty request"})
            return

        def on_event(kind: str, payload: dict) -> None:
            self.send({"type": kind, **payload})

        try:
            from .provider_catalog import apply_base_urls
            apply_base_urls(settings.provider_base_urls)
            if message.get("base_url") and message.get("provider"):
                vendor = str(message["provider"]).split(":", 1)[0]
                apply_base_urls({vendor: message["base_url"]})
            agent = build_agent(
                settings, mode, self._confirm, on_event,
                provider_text=message.get("provider") or None,
                decider_text=message.get("decider") or None,
                synthetic=bool(message.get("synthetic")),
                control=self.control)
            state = agent.run(request)
            self.send({"type": "result", "done": state.done,
                       "summary": state.summary})
        except Exception as exc:
            self.send({"type": "error", "error": str(exc)})


class BrainServer:
    def __init__(self, host: str = "127.0.0.1",
                 port: int = DEFAULT_PORT) -> None:
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("brain binds loopback only")
        self.host, self.port = host, port
        self._sock: socket.socket | None = None
        self._running = False

    def serve_forever(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.host, self.port))
        self._sock.listen(4)
        self._running = True
        print(f"swoop brain listening on ws://{self.host}:{self.port}",
              flush=True)
        while self._running:
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn,),
                             daemon=True).start()

    def stop(self) -> None:
        self._running = False
        if self._sock:
            self._sock.close()

    def _client(self, conn: socket.socket) -> None:
        send_lock = threading.Lock()

        def send_json(obj: dict) -> None:
            data = encode_frame(json.dumps(obj).encode())
            with send_lock:
                try:
                    conn.sendall(data)
                except OSError:
                    pass

        try:
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                request += chunk
            head, _, rest = request.partition(b"\r\n\r\n")
            headers = {}
            for line in head.decode("iso-8859-1").splitlines()[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            key = headers.get("sec-websocket-key", "")
            if not key:
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            conn.sendall((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {ws_accept_key(key)}\r\n\r\n"
            ).encode())
            session = BrainSession(send_json)
            send_json({"type": "hello", "app": "swoop"})
            buffer = rest
            while True:
                decoded = decode_frame(buffer)
                if decoded is None:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buffer += chunk
                    continue
                opcode, payload, used = decoded
                buffer = buffer[used:]
                if opcode == 0x8:      # close
                    break
                if opcode == 0x9:      # ping -> pong
                    with send_lock:
                        conn.sendall(encode_frame(payload, opcode=0xA))
                    continue
                if opcode in (0x1, 0x2):
                    try:
                        session.handle(json.loads(
                            payload.decode("utf-8", "replace")))
                    except Exception as exc:
                        send_json({"type": "error", "error": str(exc)})
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def brain_alive(port: int = DEFAULT_PORT, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False
