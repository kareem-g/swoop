"""Screen capture: continuous, change-gated, downscaled, timestamped.

Backends (chosen in backends.py): desktop portal, grim, gnome-screenshot,
mss, scrot, ImageMagick import. Multi-display aware where the tool allows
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

    def wait_changed(self, timeout_s: float = 0.9) -> bool:
        """Wait until the screen visibly changes, fast path.

        Polls raw grabs reduced straight to a 64x36 thumbnail -- no
        full downscale/PNG-encode per poll -- and returns as soon as
        the thumbnail moves. Used for the post-action feedback clock.
        """
        started = time.monotonic()
        baseline = None
        if self._last_frame is not None:
            baseline = self._thumb(self._last_frame.png)
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                thumb = self._thumb(self._grab())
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
            if time.monotonic() - started >= min(timeout_s, 0.5):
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
        fn = {"portal": self._grab_portal, "grim": self._grab_grim,
              "gnome-screenshot": self._grab_gnome, "mss": self._grab_mss,
              "scrot": self._grab_scrot, "import": self._grab_import,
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

    def _grab_portal(self) -> bytes:
        """xdg-desktop-portal Screenshot via Gio (GNOME/KDE Wayland).

        The first call may show a consent prompt from the compositor;
        that is the system asking, once, and doctor says so.
        """
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as exc:
            raise CaptureError(
                "portal capture needs PyGObject (gi); run `swoop doctor`"
            ) from exc
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        token = f"swoop{int(time.time() * 1000) % 10_000_000}"
        sender = bus.get_unique_name().lstrip(":").replace(".", "_")
        handle_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        result: dict = {}
        loop = GLib.MainLoop()

        def on_response(_conn, _sender, _path, _iface, _signal, params):
            code, results = params.unpack()
            result["code"] = code
            result["uri"] = results.get("uri", "")
            loop.quit()

        sub = bus.signal_subscribe(
            "org.freedesktop.portal.Desktop",
            "org.freedesktop.portal.Request", "Response",
            handle_path, None, Gio.DBusSignalFlags.NONE, on_response)
        try:
            bus.call_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.portal.Screenshot", "Screenshot",
                GLib.Variant("(sa{sv})", ("", {
                    "handle_token": GLib.Variant("s", token),
                    "interactive": GLib.Variant("b", False),
                })), None, Gio.DBusCallFlags.NONE, 15000, None)
            GLib.timeout_add(20000, loop.quit)
            loop.run()
        finally:
            bus.signal_unsubscribe(sub)
        if result.get("code") != 0 or not result.get("uri"):
            raise CaptureError(
                "portal screenshot was declined or timed out — approve "
                "the screen-share prompt once, then retry")
        uri = result["uri"]
        path = uri[7:] if uri.startswith("file://") else uri
        from urllib.parse import unquote
        data = Path(unquote(path)).read_bytes()
        try:
            os.unlink(unquote(path))
        except OSError:
            pass
        return data


def active_app_title() -> str:
    """Best-effort focused app/window title (for --exclude-app masking)."""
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
