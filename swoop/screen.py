"""Screen capture: continuous, change-gated, downscaled, timestamped.

Backends (chosen in backends.py): Mutter ScreenCast (GNOME, permanent
-- no consent prompt), portal ScreenCast (persistent restore token,
approve once), grim, gnome-screenshot,
mss, scrot, ImageMagick import, and screencapture on macOS (main
display; see mac.py). Multi-display aware where the tool allows
(grim/mss enumerate outputs; others capture the whole desktop and the
frame records that). Excluded apps: when the active app title matches an
--exclude-app entry and we can read it (X11 via xdotool, AT-SPI focused
app), the frame is blanked rather than sent — never faked silently: the
Frame says masked=True.
"""
from __future__ import annotations

import hashlib
import io
import os
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Frame:
    png: bytes
    width: int
    height: int
    captured_at: float = field(default_factory=time.time)
    backend: str = ""
    masked: bool = False
    displays: list = field(default_factory=list)  # [(x,y,w,h), ...]
    origin: tuple = (0, 0)  # desktop coords of frame top-left (crop)

    @property
    def size_kb(self) -> float:
        return len(self.png) / 1024


def png_dimensions(png: bytes) -> tuple[int, int]:
    if len(png) >= 24 and png[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", png[16:24])
        return w, h
    return (0, 0)


def _blank_png(width: int = 1280, height: int = 720) -> bytes:
    """Solid near-black PNG built with the stdlib (for masked frames)."""
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes((10, 10, 15)) * width
    idat = zlib.compress(row * height, 6)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def downscale(png: bytes, max_width: int = 1600) -> bytes:
    """Downscale with Pillow when present; otherwise return as-is."""
    w, _ = png_dimensions(png)
    if not w or w <= max_width:
        return png
    try:
        from PIL import Image
    except Exception:
        return png
    img = Image.open(io.BytesIO(png)).convert("RGB")
    ratio = max_width / img.width
    # BILINEAR + low compression: this runs every turn on multi-MP
    # frames; LANCZOS + optimize cost ~1s for no planner benefit.
    img = img.resize((max_width, max(1, int(img.height * ratio))),
                     Image.BILINEAR)
    out = io.BytesIO()
    img.save(out, format="PNG", compress_level=1)
    return out.getvalue()


def jpeg_encode(png: bytes, max_width: int = 1280,
                quality: int = 72) -> tuple[bytes, int, int]:
    """Frame -> smaller JPEG for the planner (bytes, width, height).

    A 1600px PNG screenshot is ~200KB+ of base64 the model must ingest
    every turn; 1280px JPEG q72 is a fraction of that and UI text
    stays readable. Falls back to the PNG unchanged without Pillow.
    """
    w, h = png_dimensions(png)
    try:
        from PIL import Image
    except Exception:
        return png, w, h
    try:
        img = Image.open(io.BytesIO(png)).convert("RGB")
        if img.width > max_width:
            ratio = max_width / img.width
            img = img.resize(
                (max_width, max(1, int(img.height * ratio))),
                Image.BILINEAR)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue(), img.width, img.height
    except Exception:
        return png, w, h


def crop(png: bytes, x: int, y: int, w: int, h: int) -> bytes:
    try:
        from PIL import Image
    except Exception:
        return png
    img = Image.open(io.BytesIO(png))
    box = (max(0, x), max(0, y), min(img.width, x + w),
           min(img.height, y + h))
    out = io.BytesIO()
    img.crop(box).save(out, format="PNG")
    return out.getvalue()


class CaptureError(RuntimeError):
    pass


class PortalCaptureError(CaptureError):
    """Portal failure with the response code kept for error mapping.

    code: 0 ok, 1 user cancelled/declined, 2 ended, None = timeout
    or transport failure before any response.
    """

    def __init__(self, message: str, code=None) -> None:
        super().__init__(message)
        self.code = code


# ------------------------------------------------- portal restore token
# The token is a portal capability: state dir, 0600, never logged.
# It deliberately does NOT live in config.json, so saving settings
# can never wipe a granted permission. A legacy copy in the data dir
# (written by older builds' portal input) is migrated on first read.

def portal_token_path():
    from .config import state_dir
    return state_dir() / "portal-restore-token"


def _legacy_token_path():
    from .config import data_dir
    return data_dir() / "portal-restore-token"


def load_portal_token() -> str:
    try:
        token = portal_token_path().read_text().strip()
        if token:
            return token
    except Exception:
        pass
    try:
        token = _legacy_token_path().read_text().strip()
    except Exception:
        return ""
    if token:
        save_portal_token(token)  # migrate to the state dir
    return token


def save_portal_token(token: str) -> None:
    if not token:
        return
    try:
        path = portal_token_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token)
        path.chmod(0o600)
    except Exception:
        pass


def clear_portal_token() -> None:
    for path in (portal_token_path(), _legacy_token_path()):
        try:
            path.unlink()
        except Exception:
            pass


def capture_permission_status(backend: str) -> tuple[bool, str]:
    """(permanent?, plain-words status) for doctor/GUI."""
    if backend == "mutter":
        return True, ("permanent \u2713 "
                      "(Mutter ScreenCast, no prompt)")
    if backend == "portal":
        if load_portal_token():
            return True, ("persistent \u2713 "
                          "(restore token saved)")
        return False, ("will prompt once, then "
                       "the restore token makes it permanent")
    if backend == "none":
        return False, "no capture backend"
    if backend == "screencapture":
        # Doctor probes this for real; the status alone cannot know.
        return False, ("needs the Screen Recording permission "
                       "(System Settings -> Privacy & Security -> "
                       "Screen Recording); `swoop doctor` probes it")
    return True, f"permanent \u2713 ({backend})"


def _gst_grab_node(node_id: int, thumb: bool = False) -> bytes:
    """One PNG frame from a PipeWire node via gst-launch pipewiresrc."""
    # A stray DISPLAY (SSH sessions often export :0 without X auth)
    # makes gst-launch fail with X authorization noise; PipeWire
    # needs only XDG_RUNTIME_DIR. Drop DISPLAY for the grab.
    env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
    last = ""
    for attempt in range(3):
        with tempfile.TemporaryDirectory(prefix="swoop-") as tmp:
            path = Path(tmp) / "frame.png"
            pipeline = ["gst-launch-1.0", "-q", "pipewiresrc",
                        f"path={int(node_id)}", "num-buffers=1", "!",
                        "videoconvert", "!"]
            if thumb:
                # Scale in-pipeline: a 64x36 PNG encodes/transfers
                # far faster than a full monitor frame -- this is
                # what makes smart waits near-instant.
                pipeline += ["videoscale", "!",
                             "video/x-raw,width=64,height=36", "!"]
            pipeline += ["pngenc", "!", "filesink",
                         f"location={path}"]
            proc = subprocess.run(
                pipeline,
                capture_output=True, text=True, timeout=20, env=env)
            if proc.returncode == 0 and path.exists() \
                    and path.stat().st_size > 0:
                return path.read_bytes()
            last = (proc.stderr or proc.stdout)[:200]
        # Node may not be registered with PipeWire in the first
        # instants after the session starts; brief retry wins.
        time.sleep(0.3)
    raise CaptureError(f"PipeWire frame grab failed: {last}")


def _composite(parts: list) -> bytes:
    """parts: [(x, y, w, h, png)] in logical desktop coords -> PNG.

    Each monitor frame is resized to its logical size (HiDPI-safe)
    and pasted at its logical position, so screenshot pixels map
    1:1 to the executor's screen points.
    """
    if len(parts) == 1 and parts[0][0] == 0 and parts[0][1] == 0:
        return parts[0][4]
    try:
        from PIL import Image
    except Exception as exc:
        raise CaptureError(
            "multi-monitor capture needs Pillow to composite") from exc
    min_x = min(p[0] for p in parts)
    min_y = min(p[1] for p in parts)
    width = max(p[0] + p[2] for p in parts) - min_x
    height = max(p[1] + p[3] for p in parts) - min_y
    canvas = Image.new("RGB", (width, height), (10, 10, 15))
    for x, y, w, h, png in parts:
        img = Image.open(io.BytesIO(png)).convert("RGB")
        if img.size != (w, h):
            img = img.resize((w, h), Image.BILINEAR)
        canvas.paste(img, (x - min_x, y - min_y))
    out = io.BytesIO()
    canvas.save(out, format="PNG", compress_level=1)
    return out.getvalue()



def _thumb_composite(streams: list) -> bytes:
    """64x36 thumbnail of the whole desktop from per-monitor thumbs.

    Grabs monitors in parallel, scaled in the gst pipeline, and
    pastes them proportionally -- comparable to _thumb(full frame).
    """
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, len(streams))) as pool:
        pngs = list(pool.map(
            lambda st: _gst_grab_node(st[0], thumb=True), streams))
    if len(streams) == 1:
        return pngs[0]
    from PIL import Image
    min_x = min(st[1] for st in streams)
    min_y = min(st[2] for st in streams)
    total_w = max(st[1] + st[3] for st in streams) - min_x
    total_h = max(st[2] + st[4] for st in streams) - min_y
    canvas = Image.new("RGB", (64, 36), (10, 10, 15))
    for (_node, x, y, w, h), png in zip(streams, pngs):
        img = Image.open(io.BytesIO(png)).convert("RGB")
        tw = max(1, round(w * 64 / total_w))
        th = max(1, round(h * 36 / total_h))
        canvas.paste(img.resize((tw, th)),
                     (round((x - min_x) * 64 / total_w),
                      round((y - min_y) * 36 / total_h)))
    out = io.BytesIO()
    canvas.save(out, format="PNG", compress_level=1)
    return out.getvalue()

class _MutterCapture:
    """GNOME Mutter ScreenCast session, kept for the process lifetime.

    RecordMonitor per logical monitor + PipeWire node frame grabs.
    This is the compositor's own interface (same family as the
    Mutter RemoteDesktop input backend): no portal, no consent
    prompt, nothing to re-approve -- permanent by construction.
    """

    def __init__(self) -> None:
        self._streams: list = []  # [(node, x, y, w, h)]
        self._session = ""
        self._bus = None  # MUST stay referenced: dropping the bus
        # connection closes the session and its PipeWire nodes vanish

    def reset(self) -> None:
        self._streams = []
        self._session = ""
        self._bus = None

    def _ensure(self) -> None:
        if self._streams:
            return
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as exc:
            raise CaptureError(
                "mutter capture needs PyGObject (gi); "
                "run `swoop doctor`") from exc
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._bus = bus

        def call(dest, path, iface, method, variant=None):
            return bus.call_sync(dest, path, iface, method, variant,
                                 None, Gio.DBusCallFlags.NONE,
                                 10000, None)

        state = call("org.gnome.Mutter.DisplayConfig",
                     "/org/gnome/Mutter/DisplayConfig",
                     "org.gnome.Mutter.DisplayConfig",
                     "GetCurrentState").unpack()
        _serial, monitors, logical, _props = state
        mode_size = {}
        for mon in monitors:
            connector = mon[0][0]
            for mode in mon[1]:
                if mode[6].get("is-current"):
                    mode_size[connector] = (mode[1], mode[2])
        nodes: dict = {}

        def on_node(_c, _s, path, _i, _sig, params):
            nodes[path] = params.unpack()[0]

        sub = bus.signal_subscribe(
            "org.gnome.Mutter.ScreenCast",
            "org.gnome.Mutter.ScreenCast.Stream",
            "PipeWireStreamAdded", None, None,
            Gio.DBusSignalFlags.NONE, on_node)
        try:
            session = call("org.gnome.Mutter.ScreenCast",
                           "/org/gnome/Mutter/ScreenCast",
                           "org.gnome.Mutter.ScreenCast",
                           "CreateSession",
                           GLib.Variant("(a{sv})", ({},))).unpack()[0]
            pending = []
            for entry in logical:
                x, y, scale = entry[0], entry[1], entry[2] or 1.0
                for mon in entry[5]:
                    connector = mon[0]
                    stream = call(
                        "org.gnome.Mutter.ScreenCast", session,
                        "org.gnome.Mutter.ScreenCast.Session",
                        "RecordMonitor",
                        GLib.Variant("(sa{sv})", (connector, {
                            "cursor-mode": GLib.Variant("u", 2)}))
                    ).unpack()[0]
                    w, h = mode_size.get(connector, (1920, 1080))
                    pending.append((stream, int(x), int(y),
                                    int(w / scale), int(h / scale)))
            call("org.gnome.Mutter.ScreenCast", session,
                 "org.gnome.Mutter.ScreenCast.Session", "Start")
            ctx = GLib.MainContext.default()
            deadline = time.monotonic() + 5
            while len(nodes) < len(pending) \
                    and time.monotonic() < deadline:
                while ctx.pending():
                    ctx.iteration(False)
                time.sleep(0.02)
        finally:
            bus.signal_unsubscribe(sub)
        streams = [(int(nodes[stream]), x, y, w, h)
                   for stream, x, y, w, h in pending
                   if stream in nodes]
        if not streams:
            raise CaptureError(
                "Mutter ScreenCast gave no PipeWire streams")
        self._session = session
        self._streams = streams

    def grab(self) -> bytes:
        try:
            self._ensure()
            return _composite([(x, y, w, h, _gst_grab_node(node))
                               for node, x, y, w, h in self._streams])
        except CaptureError:
            raise
        except Exception as exc:
            raise CaptureError(f"mutter capture failed: {exc}") from exc

    def grab_thumb(self) -> bytes:
        self._ensure()
        return _thumb_composite(self._streams)


class _PortalCapture:
    """Portal ScreenCast capture with a persistent restore token.

    NOT the Screenshot portal (no persistent grant -- it can prompt
    every time). ScreenCast + persist_mode=2 + restore_token means:
    approve once ever; the token is saved 0600 in the state dir,
    reused across sessions/restarts/settings saves, and updated
    whenever the portal rotates it.
    """

    def __init__(self) -> None:
        self._streams: list = []  # [(node, x, y, w, h)]
        self._session = ""
        self._bus = None  # keep referenced or the session dies

    def reset(self) -> None:
        self._streams = []
        self._session = ""
        self._bus = None

    def _ensure(self) -> None:
        if self._streams:
            return
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as exc:
            raise CaptureError(
                "portal capture needs PyGObject (gi); "
                "run `swoop doctor`") from exc
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._bus = bus
        counter = [0]

        def request(interface, method, make_variant, timeout_s=60):
            counter[0] += 1
            token = (f"swoop{int(time.time() * 1000) % 10_000_000}"
                     f"x{counter[0]}")
            sender = bus.get_unique_name().lstrip(":").replace(".", "_")
            handle = (f"/org/freedesktop/portal/desktop/request/"
                      f"{sender}/{token}")
            result: dict = {}
            loop = GLib.MainLoop()

            def on_response(_c, _s, _p, _i, _sig, params):
                code, results = params.unpack()
                result["code"], result["results"] = code, results
                loop.quit()

            sub = bus.signal_subscribe(
                "org.freedesktop.portal.Desktop",
                "org.freedesktop.portal.Request", "Response", handle,
                None, Gio.DBusSignalFlags.NONE, on_response)
            try:
                bus.call_sync(
                    "org.freedesktop.portal.Desktop",
                    "/org/freedesktop/portal/desktop",
                    interface, method, make_variant(token), None,
                    Gio.DBusCallFlags.NONE, 15000, None)
                GLib.timeout_add(timeout_s * 1000, loop.quit)
                loop.run()
            finally:
                bus.signal_unsubscribe(sub)
            if "code" not in result:
                raise PortalCaptureError(
                    "screen-share request timed out", code=None)
            if result["code"] != 0:
                raise PortalCaptureError(
                    "screen-share was declined", code=result["code"])
            return result.get("results", {})

        sc = "org.freedesktop.portal.ScreenCast"
        created = request(sc, "CreateSession", lambda token:
                          GLib.Variant("(a{sv})", ({
                              "handle_token": GLib.Variant("s", token),
                              "session_handle_token": GLib.Variant(
                                  "s", token + "s")},)))
        session = created.get("session_handle", "")
        if not session:
            raise PortalCaptureError("portal did not return a session")
        restore = load_portal_token()

        def select_sources(token):
            opts = {"handle_token": GLib.Variant("s", token),
                    "types": GLib.Variant("u", 1),       # monitor
                    "multiple": GLib.Variant("b", True),
                    "cursor_mode": GLib.Variant("u", 2),  # embedded
                    "persist_mode": GLib.Variant("u", 2)}  # persistent
            if restore:
                opts["restore_token"] = GLib.Variant("s", restore)
            return GLib.Variant("(oa{sv})", (session, opts))

        request(sc, "SelectSources", select_sources)
        started = request(sc, "Start", lambda token: GLib.Variant(
            "(osa{sv})", (session, "", {
                "handle_token": GLib.Variant("s", token)})))
        # Save the (possibly rotated) token before anything can fail.
        save_portal_token(started.get("restore_token", ""))
        streams = []
        for entry in started.get("streams", []) or []:
            try:
                node, props = entry
                pos = props.get("position", (0, 0))
                size = props.get("size", (0, 0))
                streams.append((int(node), int(pos[0]), int(pos[1]),
                                int(size[0]), int(size[1])))
            except Exception:
                continue
        if not streams:
            raise PortalCaptureError(
                "portal ScreenCast returned no streams")
        self._session = session
        self._streams = streams

    def grab(self) -> bytes:
        had_token = bool(load_portal_token())
        last: Exception | None = None
        for attempt in range(2):  # one automatic retry, same token
            try:
                self._ensure()
                return _composite(
                    [(x, y, w, h, _gst_grab_node(node))
                     for node, x, y, w, h in self._streams])
            except PortalCaptureError as exc:
                last = exc
                self.reset()
                if exc.code == 1 and had_token:
                    # Explicit decline with a saved token: the grant
                    # is gone. Clear it so the next attempt prompts
                    # once and re-saves a fresh permanent token.
                    clear_portal_token()
                    raise CaptureError(
                        "screen-share permission was declined and the "
                        "saved grant is no longer valid — approve the "
                        "prompt once on the next try and it becomes "
                        "permanent again") from exc
                if attempt == 0:
                    continue
                if exc.code == 1:
                    raise CaptureError(
                        "screen-share was declined — approve the "
                        "prompt once and Swoop saves a permanent "
                        "grant, so it never asks again") from exc
                raise CaptureError(
                    "screen-share request timed out after a retry — "
                    "if a prompt is on screen, approve it once; the "
                    "grant is then permanent") from exc
            except CaptureError:
                self.reset()
                if attempt == 1:
                    raise
        raise CaptureError(str(last) if last else "portal capture failed")

    def grab_thumb(self) -> bytes:
        self._ensure()
        return _thumb_composite(self._streams)



class Screen:
    def __init__(self, backend: str, exclude_apps: list[str] | None = None,
                 max_width: int = 1600,
                 crop_rect: tuple | None = None) -> None:
        self.backend = backend
        self.exclude_apps = [a.lower() for a in (exclude_apps or [])]
        self.max_width = max_width
        # Optional capture region "x,y,w,h" (desktop pixels), e.g. one
        # monitor of a multi-monitor desktop: SWOOP_CAPTURE_CROP.
        if crop_rect is None and os.environ.get("SWOOP_CAPTURE_CROP"):
            try:
                crop_rect = tuple(int(v) for v in
                                  os.environ["SWOOP_CAPTURE_CROP"].split(","))
                assert len(crop_rect) == 4
            except Exception:
                crop_rect = None
        self.crop_rect = crop_rect
        self._mutter = _MutterCapture()
        self._portal = _PortalCapture()
        self._last_hash = ""
        self._last_frame: Frame | None = None

    # ------------------------------------------------------------- public
    def capture(self) -> Frame:
        if self.backend == "none":
            raise CaptureError(
                "no capture backend available; run `swoop doctor`")
        started = time.monotonic()
        png = self._grab()
        origin = (0, 0)
        if self.crop_rect:
            cx, cy, cw, ch = self.crop_rect
            png = crop(png, cx, cy, cw, ch)
            origin = (cx, cy)
        orig_w, orig_h = png_dimensions(png)
        png = downscale(png, self.max_width)
        w, h = png_dimensions(png)
        masked = self._should_mask()
        if masked:
            png = _blank_png(w or 1280, h or 720)
        # displays carries the REAL desktop size (pre-downscale) so the
        # executor can map screenshot pixels back to screen points.
        frame = Frame(png=png, width=w, height=h, backend=self.backend,
                      masked=masked,
                      displays=self._displays(orig_w or w, orig_h or h),
                      origin=origin)
        frame.capture_ms = (time.monotonic() - started) * 1000  # type: ignore
        self._last_frame = frame
        return frame

    def capture_if_changed(self, threshold: float = 0.001) -> Frame | None:
        """Change gate: None when the screen is (nearly) identical."""
        previous = self._last_frame
        frame = self.capture()
        digest = hashlib.sha256(frame.png).hexdigest()
        if digest == self._last_hash:
            return None
        # Compare against the PREVIOUS frame. (This used to read
        # self._last_frame after capture() had already replaced it,
        # so the diff was always zero and every feedback wait ran
        # to its deadline.)
        if previous is not None and not frame.masked:
            diff = self._thumb_diff(previous.png, frame.png)
            if diff is not None and diff < threshold:
                return None
        self._last_hash = digest
        return frame

    def wait_changed(self, timeout_s: float = 0.9,
                     patient: bool = False) -> bool:
        """Wait until the screen visibly changes, fast path.

        Polls raw grabs reduced straight to a 64x36 thumbnail -- no
        full downscale/PNG-encode per poll -- and returns as soon as
        the thumbnail moves. Used for the post-action feedback clock;
        patient=True (smart `wait`) polls until the full deadline
        instead of giving up after one slow unchanged grab.
        """
        started = time.monotonic()
        baseline = None
        if self._last_frame is not None:
            baseline = self._thumb(self._last_frame.png)
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                thumb = self._thumb(self._grab_thumb())
            except Exception:
                return False
            if thumb is None:
                # No Pillow: one full change-gated capture.
                try:
                    return self.capture_if_changed() is not None
                except Exception:
                    return False
            if baseline is None:
                baseline = thumb
            elif self._thumb_bytes_diff(baseline, thumb) >= 0.001:
                return True
            # A portal grab alone can take ~0.8s; one unchanged grab
            # that long after the action is verdict enough. Polling
            # again just doubles the feedback clock.
            if not patient and \
                    time.monotonic() - started >= min(timeout_s, 0.5):
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    @staticmethod
    def _thumb(png: bytes) -> bytes | None:
        try:
            from PIL import Image
        except Exception:
            return None
        try:
            img = Image.open(io.BytesIO(png)).convert("L").resize((64, 36))
            return img.tobytes()
        except Exception:
            return None

    @staticmethod
    def _thumb_bytes_diff(a: bytes, b: bytes) -> float:
        if len(a) != len(b) or not a:
            return 1.0
        return sum(abs(x - y) for x, y in zip(a, b)) / (len(a) * 255)

    @staticmethod
    def _thumb_diff(a: bytes, b: bytes) -> float | None:
        try:
            from PIL import Image
        except Exception:
            return None
        try:
            ia = Image.open(io.BytesIO(a)).convert("L").resize((64, 36))
            ib = Image.open(io.BytesIO(b)).convert("L").resize((64, 36))
            pa, pb = list(ia.getdata()), list(ib.getdata())
            return sum(abs(x - y) for x, y in zip(pa, pb)) / (len(pa) * 255)
        except Exception:
            return None

    def _should_mask(self) -> bool:
        if not self.exclude_apps:
            return False
        title = active_app_title().lower()
        return any(app in title for app in self.exclude_apps if app)

    def _displays(self, w: int, h: int) -> list:
        if self.backend == "screencapture":
            # Retina PNGs are physical pixels; input uses points.
            # Report the logical size so mapping stays 1:1 in points.
            from . import mac
            logical_w, logical_h = mac.logical_display_size(w, h)
            return [(0, 0, logical_w, logical_h)] if logical_w else []
        if self.backend == "mss":
            try:
                import mss
                with mss.mss() as sct:
                    return [(m["left"], m["top"], m["width"], m["height"])
                            for m in sct.monitors[1:]]
            except Exception:
                pass
        return [(0, 0, w, h)] if w else []

    # ------------------------------------------------------------ backends
    def _grab(self) -> bytes:
        fn = {"mutter": self._grab_mutter,
              "portal": self._grab_portal, "grim": self._grab_grim,
              "gnome-screenshot": self._grab_gnome, "mss": self._grab_mss,
              "scrot": self._grab_scrot, "import": self._grab_import,
              "screencapture": self._grab_screencapture,
              }.get(self.backend)
        if fn is None:
            raise CaptureError(f"unknown capture backend {self.backend}")
        return fn()

    def _run_to_file(self, argv: list[str]) -> bytes:
        with tempfile.TemporaryDirectory(prefix="swoop-") as tmp:
            path = Path(tmp) / "frame.png"
            proc = subprocess.run([*argv, str(path)], capture_output=True,
                                  text=True, timeout=20)
            if proc.returncode != 0 or not path.exists():
                raise CaptureError(
                    f"{argv[0]} failed: {(proc.stderr or proc.stdout)[:200]}")
            return path.read_bytes()

    def _grab_grim(self) -> bytes:
        return self._run_to_file(["grim"])

    def _grab_gnome(self) -> bytes:
        return self._run_to_file(["gnome-screenshot", "-f"])

    def _grab_scrot(self) -> bytes:
        return self._run_to_file(["scrot", "-o"])

    def _grab_import(self) -> bytes:
        return self._run_to_file(["import", "-window", "root"])

    def _grab_mss(self) -> bytes:
        import mss
        import mss.tools
        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[0])
            return mss.tools.to_png(shot.rgb, shot.size)

    def _grab_screencapture(self) -> bytes:
        from . import mac
        try:
            return mac.capture_png()
        except mac.MacError as exc:
            raise CaptureError(str(exc)) from exc

    def _grab_mutter(self) -> bytes:
        try:
            return self._mutter.grab()
        except CaptureError:
            # Stale session (monitor unplugged, compositor restart):
            # rebuild once before surfacing the error.
            self._mutter.reset()
            return self._mutter.grab()

    def _grab_portal(self) -> bytes:
        return self._portal.grab()

    def _grab_thumb(self) -> bytes:
        """Fast thumbnail grab for change polling (smart waits).

        Only when a PipeWire session already exists (a full capture
        established it); otherwise the plain grab.
        """
        if self.backend == "mutter" and self._mutter._streams:
            return self._mutter.grab_thumb()
        if self.backend == "portal" and self._portal._streams:
            return self._portal.grab_thumb()
        return self._grab()


def active_app_title() -> str:
    """Best-effort focused app/window title (for --exclude-app masking)."""
    from . import mac
    if mac.is_macos():
        return mac.frontmost_app_name()
    if os.environ.get("DISPLAY"):
        try:
            out = subprocess.run(
                ["xdotool", "getactivewindow", "getwindowname"],
                capture_output=True, text=True, timeout=3)
            if out.returncode == 0:
                return out.stdout.strip()
        except Exception:
            pass
    try:
        from .atspi import focused_app_name
        return focused_app_name() or ""
    except Exception:
        return ""


def synthetic_frame(width: int = 1280, height: int = 720) -> Frame:
    """Offline frame for demo/headless runs (drawn, not captured)."""
    png = _blank_png(width, height)
    try:
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (width, height), (10, 10, 15))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([340, 180, 940, 540], radius=18,
                               fill=(22, 22, 32), outline=(124, 92, 255),
                               width=2)
        draw.text((380, 220), "Notes", fill=(240, 240, 245))
        draw.rounded_rectangle([380, 300, 900, 360], radius=10,
                               fill=(30, 30, 44))
        draw.text((400, 320), "Groceries", fill=(200, 200, 215))
        out = io.BytesIO()
        img.save(out, format="PNG")
        png = out.getvalue()
    except Exception:
        pass
    return Frame(png=png, width=width, height=height, backend="synthetic",
                 displays=[(0, 0, width, height)])
