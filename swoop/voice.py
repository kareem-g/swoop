"""Voice in: mic capture (PipeWire > PulseAudio > ALSA; ffmpeg
avfoundation on macOS) + transcription.

Transcription routes, probed in order:
  1. local whisper.cpp binary (`whisper-cli` / `whisper-cpp` / `main`)
     with a model from SWOOP_WHISPER_MODEL
  2. faster-whisper Python package, if installed
  3. an OpenAI-compatible transcription endpoint (SWOOP_STT_BASE_URL,
     default the OpenAI API) using the openai key
Partial transcripts: capture runs in short chunks; each chunk can be
transcribed as a partial while recording continues, and the decider's
"complete" check decides when the request looks finished so planning
can start without waiting for a button release.
"""
from __future__ import annotations

import json
import mimetypes
import os
import shutil
import subprocess
import tempfile
import urllib.request
import uuid
from pathlib import Path

from .config import get_key
from .safety import scrub


class VoiceError(RuntimeError):
    pass


def capture_command(audio_backend: str, wav_path: str,
                    seconds: float | None = None) -> list[str]:
    if audio_backend == "pipewire":
        cmd = ["pw-record", "--rate", "16000", "--channels", "1", wav_path]
    elif audio_backend == "pulse":
        cmd = ["parecord", "--rate=16000", "--channels=1",
               "--file-format=wav", wav_path]
    elif audio_backend == "avfoundation":
        # macOS: ffmpeg avfoundation audio device (index from
        # SWOOP_MAC_MIC_INDEX, default 0 = first microphone).
        # Needs the Microphone permission for the launching app.
        index = os.environ.get("SWOOP_MAC_MIC_INDEX", "0")
        cmd = ["ffmpeg", "-y", "-f", "avfoundation", "-i", f":{index}",
               "-ar", "16000", "-ac", "1"]
        if seconds:
            cmd += ["-t", str(max(1, round(seconds)))]
        cmd.append(wav_path)
        return cmd
    elif audio_backend == "alsa":
        cmd = ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1",
               wav_path]
        if seconds:
            cmd[1:1] = ["-d", str(max(1, round(seconds)))]
        return cmd
    else:
        raise VoiceError("no audio capture backend; run `swoop doctor`")
    return cmd


class Recorder:
    """Push-to-talk recorder: start() on press, stop() returns wav path."""

    def __init__(self, audio_backend: str) -> None:
        self.audio_backend = audio_backend
        self._proc: subprocess.Popen | None = None
        self._path: Path | None = None

    def start(self) -> None:
        fd, name = tempfile.mkstemp(prefix="swoop-voice-", suffix=".wav")
        os.close(fd)
        self._path = Path(name)
        cmd = capture_command(self.audio_backend, str(self._path))
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)

    def stop(self) -> Path:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
        if self._path is None or not self._path.exists() \
                or self._path.stat().st_size < 1000:
            raise VoiceError("recording was empty — check the microphone "
                             "in `swoop doctor`")
        return self._path


def record_seconds(audio_backend: str, seconds: float) -> Path:
    rec = Recorder(audio_backend)
    rec.start()
    try:
        import time
        time.sleep(seconds)
    finally:
        return rec.stop()


def stt_route() -> str:
    model = os.environ.get("SWOOP_WHISPER_MODEL", "")
    for binary in ("whisper-cli", "whisper-cpp"):
        if shutil.which(binary) and model:
            return f"whisper.cpp ({binary})"
    try:
        import faster_whisper  # noqa: F401
        return "faster-whisper"
    except Exception:
        pass
    if get_key("openai") or os.environ.get("SWOOP_STT_BASE_URL"):
        return "transcription endpoint"
    return "none"


def transcribe(wav_path: str | Path) -> str:
    wav_path = Path(wav_path)
    if not wav_path.exists():
        raise VoiceError(f"audio file not found: {wav_path}")
    route = stt_route()
    if route.startswith("whisper.cpp"):
        return _transcribe_whisper_cpp(wav_path)
    if route == "faster-whisper":
        return _transcribe_faster(wav_path)
    if route == "transcription endpoint":
        return _transcribe_endpoint(wav_path)
    raise VoiceError(
        "no transcription route: set OPENAI_API_KEY, or install "
        "whisper.cpp + SWOOP_WHISPER_MODEL, or `pip install "
        "faster-whisper` in the venv (see `swoop doctor`)")


def _transcribe_whisper_cpp(wav_path: Path) -> str:
    binary = shutil.which("whisper-cli") or shutil.which("whisper-cpp")
    model = os.environ["SWOOP_WHISPER_MODEL"]
    out = subprocess.run(
        [binary, "-m", model, "-f", str(wav_path), "-nt", "-np"],
        capture_output=True, text=True, timeout=180)
    if out.returncode != 0:
        raise VoiceError(scrub(f"whisper.cpp failed: {out.stderr[:200]}"))
    return " ".join(out.stdout.split())


def _transcribe_faster(wav_path: Path) -> str:
    from faster_whisper import WhisperModel
    model_name = os.environ.get("SWOOP_WHISPER_MODEL", "small")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, _info = model.transcribe(str(wav_path))
    return " ".join(seg.text.strip() for seg in segments).strip()


def _transcribe_endpoint(wav_path: Path) -> str:
    base = (os.environ.get("SWOOP_STT_BASE_URL")
            or "https://api.openai.com/v1").rstrip("/")
    key = get_key("openai")
    model = os.environ.get("SWOOP_STT_MODEL", "whisper-1")
    boundary = "swoop-" + uuid.uuid4().hex
    mime = mimetypes.guess_type(wav_path.name)[0] or "audio/wav"
    body = b""
    for name, value in (("model", model),):
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{name}"\r\n\r\n{value}\r\n').encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="file"; filename="{wav_path.name}"\r\n'
             f"Content-Type: {mime}\r\n\r\n").encode()
    body += wav_path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(f"{base}/audio/transcriptions",
                                 data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:
        raise VoiceError(scrub(f"transcription failed: {exc}",
                               [key])) from None
    return (data.get("text") or "").strip()
