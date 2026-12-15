"""Draw Swoop's icon and README intro animation from scratch (PIL).

Original artwork only: near-black desktop scene, accent swoop trail,
companion dot, generic app labels. Renders assets/icon.png and frames
for assets/intro.mp4 / assets/intro.gif (encoded by the caller/ffmpeg).
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
W, H, FPS, SECONDS = 1280, 720, 30, 10
BG = (10, 10, 15)
PANEL = (22, 22, 32)
PANEL2 = (30, 30, 44)
ACCENT = (124, 92, 255)
ACCENT2 = (64, 224, 208)
TEXT = (240, 240, 245)
MUTED = (165, 165, 185)
FONT_DIR = "/usr/share/fonts/truetype/dejavu"


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(f"{FONT_DIR}/{name}", size)


def ease(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def clamp01(t: float) -> float:
    return max(0.0, min(1.0, t))


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def draw_mark(draw: ImageDraw.ImageDraw, cx: float, cy: float,
              scale: float, alpha: int = 255) -> None:
    """Swooping arc + cursor triangle + dot (the Swoop mark)."""
    pts = []
    for i in range(41):
        t = i / 40
        x = cx + (t - 0.5) * 2.4 * scale
        y = cy + math.sin(t * math.pi) * -0.75 * scale + (t - 0.5) * 0.5 * scale
        pts.append((x, y))
    for i in range(len(pts) - 1):
        width = max(2, int(scale * 0.16 * (0.4 + 0.6 * i / len(pts))))
        draw.line([pts[i], pts[i + 1]], fill=ACCENT + (alpha,), width=width)
    tip = pts[-1]
    tri = [(tip[0], tip[1]),
           (tip[0] - 0.55 * scale, tip[1] + 0.15 * scale),
           (tip[0] - 0.18 * scale, tip[1] + 0.55 * scale)]
    draw.polygon(tri, fill=TEXT + (alpha,))
    r = 0.16 * scale
    draw.ellipse([pts[0][0] - r, pts[0][1] - r, pts[0][0] + r,
                  pts[0][1] + r], fill=ACCENT2 + (alpha,))


def make_icon(size: int = 512) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([8, 8, size - 8, size - 8],
                           radius=size // 5, fill=BG + (255,),
                           outline=ACCENT + (255,), width=6)
    # faint accent glow, top-right only
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for r in range(size // 2, 0, -8):
        a = int(46 * (1 - r / (size / 2)))
        gd.ellipse([size - r, -r // 2, size + r, r], fill=ACCENT + (a,))
    img.alpha_composite(glow)
    draw = ImageDraw.Draw(img)
    draw_mark(draw, size / 2, size / 2, size * 0.30)
    return img


def desktop(t: float) -> Image.Image:
    """Generic desktop scene; t in seconds."""
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img, "RGBA")
    # top bar
    draw.rectangle([0, 0, W, 44], fill=(16, 16, 24))
    draw.ellipse([24, 14, 40, 30], fill=ACCENT)
    draw.text((52, 12), "Swoop", font=font(20, True), fill=TEXT)
    draw.text((W - 150, 13), "10:24", font=font(18), fill=MUTED)
    # dock
    draw.rounded_rectangle([18, 150, 78, 570], radius=18, fill=PANEL)
    for i, color in enumerate((ACCENT, ACCENT2, (255, 180, 84),
                               (120, 200, 255), (255, 120, 160))):
        y = 185 + i * 78
        draw.rounded_rectangle([32, y, 64, y + 32], radius=9, fill=color)
    # app window: Notes
    win_in = ease(clamp01((t - 0.2) / 0.8))
    wy = int(lerp(150, 105, win_in))
    draw.rounded_rectangle([300, wy, 1030, wy + 470], radius=20,
                           fill=PANEL, outline=(52, 52, 72), width=2)
    draw.rectangle([300, wy, 1030, wy + 56], fill=PANEL2)
    draw.ellipse([326, wy + 18, 346, wy + 38], fill=ACCENT)
    draw.text((362, wy + 14), "Notes", font=font(24, True), fill=TEXT)
    draw.text((968, wy + 14), "—  □  ×", font=font(22), fill=MUTED)
    draw.text((345, wy + 92), "Groceries", font=font(34, True), fill=TEXT)
    items = ["oat milk", "eggs", "basil", "sourdough"]
    typed = clamp01((t - 4.6) / 1.6)
    shown = int(typed * (len(items) + 0.99))
    for i, item in enumerate(items[:shown]):
        y = wy + 160 + i * 52
        draw.rounded_rectangle([345, y, 375, y + 30], radius=8,
                               outline=ACCENT2, width=3)
        draw.line([(352, y + 15), (359, y + 23), (370, y + 7)],
                  fill=ACCENT2, width=4)
        draw.text((395, y - 2), item, font=font(28), fill=TEXT)
    # Save button (the target)
    bx, by, bw, bh = 820, wy + 385, 165, 56
    pressed = 6.9 <= t <= 7.25
    saved = t > 7.25
    fill = ACCENT2 if saved else ACCENT
    if pressed:
        bx, by = bx + 2, by + 3
    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=14, fill=fill)
    label = "Saved ✓" if saved else "Save list"
    tw = draw.textlength(label, font=font(25, True))
    draw.text((bx + (bw - tw) / 2, by + 13), label,
              font=font(25, True), fill=(8, 8, 14) if saved else TEXT)
    return img, (bx + bw / 2, by + bh / 2)


def frame(t: float) -> Image.Image:
    img, target = desktop(t)
    draw = ImageDraw.Draw(img, "RGBA")

    # push-to-talk pill + speech bubble (0.8s - 4.4s)
    if 0.8 <= t <= 4.6:
        fade = int(255 * min(clamp01((t - 0.8) / 0.4),
                             clamp01((4.6 - t) / 0.4)))
        draw.rounded_rectangle([430, 612, 850, 672], radius=30,
                               fill=PANEL2 + (fade,),
                               outline=ACCENT + (fade,), width=2)
        pulse = 6 + 3 * math.sin(t * 8)
        draw.ellipse([462 - pulse / 2, 634 - pulse / 2,
                      462 + pulse / 2, 634 + pulse / 2],
                     fill=(255, 95, 86, fade))
        draw.text((488, 626), "Listening…  hold Ctrl+Space",
                  font=font(23), fill=TEXT + (fade,))
        request = "Type my grocery list and save it"
        chars = int(clamp01((t - 1.2) / 2.2) * len(request))
        shown = request[:chars]
        bw = max(240, draw.textlength(shown, font=font(27)) + 56)
        draw.rounded_rectangle([640 - bw / 2, 500, 640 + bw / 2, 566],
                               radius=18, fill=(245, 245, 250, fade))
        draw.polygon([(622, 566), (658, 566), (640, 592)],
                     fill=(245, 245, 250, fade))
        draw.text((640 - draw.textlength(shown, font=font(27)) / 2, 517),
                  shown, font=font(27), fill=(18, 18, 28, fade))

    # companion swoop (4.4s - 7.0s): arc from pill to Save button
    start = (640, 612)
    if 4.4 <= t <= 8.2:
        p = ease(clamp01((t - 4.4) / 2.4))
        # quadratic bezier with a high control point
        ctrl = (560, 240)
        def bez(u):
            x = (1 - u) ** 2 * start[0] + 2 * (1 - u) * u * ctrl[0] \
                + u ** 2 * target[0]
            y = (1 - u) ** 2 * start[1] + 2 * (1 - u) * u * ctrl[1] \
                + u ** 2 * target[1]
            return x, y
        trail = [bez(p * i / 28) for i in range(29)]
        for i in range(len(trail) - 1):
            a = int(200 * (i / len(trail)))
            draw.line([trail[i], trail[i + 1]],
                      fill=ACCENT + (a,), width=5)
        cx, cy = bez(p)
        r = 17
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=ACCENT)
        draw.ellipse([cx - 6, cy - 6, cx + 6, cy + 6], fill=TEXT)
        if t < 6.1:
            draw.text((cx + 26, cy - 14), "working…",
                      font=font(22), fill=MUTED)

    # click ripple (6.9s - 7.7s)
    if 6.9 <= t <= 7.8:
        rp = clamp01((t - 6.9) / 0.9)
        for ring in range(2):
            rr = 14 + rp * 70 - ring * 22
            if rr > 0:
                a = int(220 * (1 - rp))
                draw.ellipse([target[0] - rr, target[1] - rr,
                              target[0] + rr, target[1] + rr],
                             outline=ACCENT2 + (a,), width=4)

    # toast (7.4s - 8.6s)
    if 7.4 <= t <= 8.7:
        fade = int(255 * min(clamp01((t - 7.4) / 0.3),
                             clamp01((8.7 - t) / 0.3)))
        draw.rounded_rectangle([470, 120, 810, 176], radius=16,
                               fill=PANEL2 + (fade,),
                               outline=ACCENT2 + (fade,), width=2)
        draw.text((505, 135), "✓  Done — list saved",
                  font=font(25), fill=TEXT + (fade,))

    # end card (8.4s - 10s)
    if t >= 8.4:
        fade = clamp01((t - 8.4) / 0.7)
        overlay = Image.new("RGBA", (W, H), BG + (int(255 * fade),))
        img.paste(Image.alpha_composite(img.convert("RGBA"), overlay)
                  .convert("RGB"), (0, 0))
        draw = ImageDraw.Draw(img, "RGBA")
        a = int(255 * fade)
        mark_img = Image.new("RGBA", (420, 300), (0, 0, 0, 0))
        draw_mark(ImageDraw.Draw(mark_img), 210, 150, 120, alpha=a)
        img.paste(mark_img, (W // 2 - 210, 130), mark_img)
        draw = ImageDraw.Draw(img, "RGBA")
        for text, size, y, bold, color in (
                ("Swoop", 84, 430, True, TEXT),
                ("Talk, it clicks.", 40, 535, False, MUTED)):
            tw = draw.textlength(text, font=font(size, bold))
            draw.text(((W - tw) / 2, y), text, font=font(size, bold),
                      fill=color + (a,))
    return img


def main() -> None:
    ASSETS.mkdir(exist_ok=True)
    make_icon(512).save(ASSETS / "icon.png")
    frames_dir = ASSETS / "frames"
    frames_dir.mkdir(exist_ok=True)
    for i in range(FPS * SECONDS):
        frame(i / FPS).save(frames_dir / f"f{i:04d}.png")
    print(f"icon + {FPS * SECONDS} frames written")


if __name__ == "__main__":
    main()
