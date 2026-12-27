"""Riva's visual identity, drawn as vector art with Cairo (no AI service needed).

The mark is a warm, glowing speech orb holding a five-bar voice waveform,
floating on a midnight-indigo tile with two sound-wave arcs and a few sparks.
Everything is rendered at the requested size so icons stay crisp.

    python -m riva.art            # renders assets/riva-logo.png (1024 px)
    python -m riva.art --all      # renders every icon size under assets/icons
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import cairo

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ICON_SIZES = (32, 48, 64, 128, 256, 512)
MASTER_SIZE = 1024


def _rounded_rect(ctx: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()


def _radial(
    ctx: cairo.Context,
    cx: float,
    cy: float,
    r0: float,
    r1: float,
    stops: list[tuple[float, tuple[float, float, float, float]]],
) -> cairo.RadialGradient:
    grad = cairo.RadialGradient(cx, cy, r0, cx, cy, r1)
    for offset, r, g, b, a in stops:
        grad.add_color_stop_rgba(offset, r, g, b, a)
    return grad


def _linear(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    stops: list[tuple[float, tuple[float, float, float, float]]],
) -> cairo.LinearGradient:
    grad = cairo.LinearGradient(x0, y0, x1, y1)
    for offset, r, g, b, a in stops:
        grad.add_color_stop_rgba(offset, r, g, b, a)
    return grad


def draw_logo(ctx: cairo.Context, size: float = 1024.0) -> None:
    """Draw the full Riva icon into a size x size box at the current origin."""
    ctx.save()
    ctx.scale(size / 1024.0, size / 1024.0)

    # ---- rounded tile ----------------------------------------------------
    pad = 36.0
    tile = 1024.0 - 2 * pad
    radius = 232.0
    _rounded_rect(ctx, pad, pad, tile, tile, radius)
    ctx.clip()

    # Base indigo gradient (top-left lighter to bottom-right deep midnight).
    base = _linear(
        pad, pad, 1024 - pad, 1024 - pad,
        [
            (0.0, 0.20, 0.12, 0.52, 1.0),
            (0.48, 0.12, 0.08, 0.36, 1.0),
            (1.0, 0.055, 0.04, 0.17, 1.0),
        ],
    )
    ctx.set_source(base)
    ctx.paint()

    # Colour blooms: violet upper right, warm rose lower left, teal hint.
    ctx.set_source(
        _radial(ctx, 780, 190, 0, 620, [
            (0.0, 0.55, 0.30, 0.98, 0.62),
            (0.45, 0.42, 0.24, 0.85, 0.28),
            (1.0, 0.20, 0.10, 0.50, 0.0),
        ])
    )
    ctx.paint()
    ctx.set_source(
        _radial(ctx, 190, 850, 0, 640, [
            (0.0, 1.0, 0.42, 0.44, 0.48),
            (0.42, 0.86, 0.22, 0.56, 0.22),
            (1.0, 0.40, 0.10, 0.50, 0.0),
        ])
    )
    ctx.paint()
    ctx.set_source(
        _radial(ctx, 275, 250, 0, 380, [
            (0.0, 0.28, 0.72, 0.98, 0.16),
            (1.0, 0.20, 0.50, 0.90, 0.0),
        ])
    )
    ctx.paint()

    # Tiny star specks (background texture, subtle).
    for sx, sy, sr, sa in (
        (186, 224, 4.0, 0.55), (262, 160, 2.6, 0.38), (830, 300, 3.2, 0.40),
        (868, 690, 3.8, 0.30), (160, 560, 2.8, 0.34), (720, 120, 2.4, 0.45),
        (340, 820, 2.4, 0.32), (806, 842, 2.8, 0.28),
    ):
        ctx.set_source_rgba(1.0, 0.93, 0.85, sa)
        ctx.arc(sx, sy, sr, 0, 2 * math.pi)
        ctx.fill()

    # ---- central orb geometry -------------------------------------------
    cx, cy, r = 516.0, 478.0, 224.0

    # wide ambient halo
    ctx.set_source(
        _radial(ctx, cx, cy + 8, r * 0.55, r * 2.15, [
            (0.0, 1.0, 0.62, 0.36, 0.50),
            (0.42, 1.0, 0.46, 0.34, 0.24),
            (0.72, 0.72, 0.38, 0.95, 0.10),
            (1.0, 0.50, 0.25, 0.90, 0.0),
        ])
    )
    ctx.paint()

    # deeper drop shadow under the orb for depth
    ctx.save()
    ctx.translate(cx + 18, cy + 42)
    ctx.scale(1.0, 0.92)
    ctx.set_source(
        _radial(ctx, 0, 0, r * 0.6, r * 1.25, [
            (0.0, 0.03, 0.01, 0.12, 0.45),
            (1.0, 0.03, 0.01, 0.12, 0.0),
        ])
    )
    ctx.arc(0, 0, r * 1.3, 0, 2 * math.pi)
    ctx.fill()
    ctx.restore()

    # ---- speech-bubble shape: circle + curved tail ----------------------
    tail_ax, tail_ay = 329.0, 654.0   # attach on lower-left rim
    tail_bx, tail_by = 446.0, 699.0   # attach nearer the bottom
    tail_tx, tail_ty = 248.0, 842.0   # tail tip
    tail_c1x, tail_c1y = 286.0, 720.0
    tail_c2x, tail_c2y = 322.0, 800.0

    def orb_path() -> None:
        ctx.new_path()
        ctx.arc(cx, cy, r, 0, 2 * math.pi)
        ctx.new_sub_path()
        ctx.move_to(tail_ax, tail_ay)
        ctx.curve_to(tail_c1x, tail_c1y, tail_c1x - 18, tail_c1y + 40, tail_tx, tail_ty)
        ctx.curve_to(tail_c2x, tail_c2y, tail_bx - 40, tail_by + 26, tail_bx, tail_by)
        ctx.close_path()

    # orb body gradient: luminous cream centre -> apricot -> coral rim
    body = _radial(ctx, cx - 46, cy - 62, 18, r * 1.28, [
        (0.0, 1.0, 0.985, 0.94, 1.0),
        (0.34, 1.0, 0.90, 0.76, 1.0),
        (0.68, 1.0, 0.72, 0.52, 1.0),
        (0.90, 1.0, 0.56, 0.39, 1.0),
        (1.0, 0.96, 0.42, 0.36, 1.0),
    ])
    orb_path()
    ctx.set_source(body)
    ctx.fill()

    # Clip to the bubble for inner shading & highlight.
    ctx.save()
    orb_path()
    ctx.clip()

    # warm bottom-left inner shade (gives volume)
    ctx.set_source(
        _radial(ctx, cx - 150, cy + 250, 20, 430, [
            (0.0, 0.93, 0.24, 0.36, 0.34),
            (0.55, 0.88, 0.22, 0.42, 0.12),
            (1.0, 0.90, 0.30, 0.50, 0.0),
        ])
    )
    ctx.paint()

    # cool lavender bounce light from the upper right
    ctx.set_source(
        _radial(ctx, cx + 190, cy - 190, 10, 360, [
            (0.0, 0.72, 0.58, 1.0, 0.30),
            (0.6, 0.60, 0.45, 1.0, 0.08),
            (1.0, 0.60, 0.45, 1.0, 0.0),
        ])
    )
    ctx.paint()

    # glossy highlight cap, top-left
    ctx.save()
    ctx.translate(cx - 70, cy - 120)
    ctx.rotate(-0.42)
    ctx.scale(1.0, 0.52)
    ctx.set_source(
        _radial(ctx, 0, 0, 0, 170, [
            (0.0, 1.0, 1.0, 1.0, 0.75),
            (0.55, 1.0, 0.98, 0.95, 0.22),
            (1.0, 1.0, 0.98, 0.95, 0.0),
        ])
    )
    ctx.arc(0, 0, 170, 0, 2 * math.pi)
    ctx.fill()
    ctx.restore()

    # thin bright rim light along the upper-left edge
    ctx.set_line_width(10)
    ctx.set_source(
        _linear(cx - r, cy - r, cx + r, cy + r, [
            (0.0, 1.0, 0.98, 0.92, 0.55),
            (0.45, 1.0, 0.95, 0.90, 0.06),
            (1.0, 1.0, 0.9, 0.8, 0.0),
        ])
    )
    ctx.arc(cx, cy, r - 7, math.radians(188), math.radians(292))
    ctx.stroke()

    # ---- voice waveform bars inside the orb ------------------------------
    bars = [
        (-132.0, 88.0),
        (-66.0, 156.0),
        (0.0, 236.0),
        (66.0, 156.0),
        (132.0, 88.0),
    ]
    bar_w = 42.0
    bar_r = 21.0
    base_y = cy + 8.0
    wave_grad = _linear(0, base_y - 124, 0, base_y + 124, [
        (0.0, 0.20, 0.11, 0.58, 1.0),
        (0.55, 0.35, 0.17, 0.80, 1.0),
        (1.0, 0.50, 0.23, 0.92, 1.0),
    ])

    # soft glow under the bars so they lift off the cream surface
    ctx.save()
    ctx.set_source_rgba(0.30, 0.14, 0.72, 0.22)
    for dx, h in bars:
        _rounded_rect(ctx, cx + dx - bar_w / 2 - 2, base_y - h / 2 - 2, bar_w + 4, h + 4, bar_r + 2)
    ctx.fill()
    ctx.restore()

    ctx.set_source(wave_grad)
    for dx, h in bars:
        _rounded_rect(ctx, cx + dx - bar_w / 2, base_y - h / 2, bar_w, h, bar_r)
        ctx.fill()

    # tiny highlight on each bar for a glossy, lively feel
    ctx.set_source_rgba(1.0, 1.0, 1.0, 0.20)
    for dx, h in bars:
        _rounded_rect(ctx, cx + dx - bar_w / 2 + 8, base_y - h / 2 + 9, 10, max(12.0, h - 18), 5)
        ctx.fill()

    ctx.restore()  # end clip to orb

    # ---- sound-wave arcs (top-right, radiating from the orb) -------------
    wave_colors = (1.0, 0.90, 0.78)
    for arc_r, alpha, width, start, end in (
        (r + 62.0, 0.78, 24.0, -64, -22),
        (r + 128.0, 0.42, 22.0, -58, -28),
        (r + 190.0, 0.22, 20.0, -52, -34),
    ):
        ctx.new_path()
        ctx.arc(cx, cy, arc_r, math.radians(start), math.radians(end))
        ctx.set_line_width(width)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_source_rgba(wave_colors[0], wave_colors[1], wave_colors[2], alpha)
        ctx.stroke()

    # ---- sparkle star, top-left ------------------------------------------
    def sparkle(sx: float, sy: float, outer: float, inner: float, alpha: float) -> None:
        ctx.new_path()
        for i in range(8):
            ang = i * math.pi / 4 - math.pi / 2
            rad = outer if i % 2 == 0 else inner
            px, py = sx + math.cos(ang) * rad, sy + math.sin(ang) * rad
            if i == 0:
                ctx.move_to(px, py)
            else:
                ctx.line_to(px, py)
        ctx.close_path()
        ctx.set_source_rgba(1.0, 0.90, 0.74, alpha)
        ctx.fill()

    sparkle(256, 274, 34, 8.5, 0.92)
    sparkle(322, 214, 15, 4.0, 0.60)
    sparkle(782, 700, 19, 5.0, 0.45)

    # ---- subtle inner tile border ----------------------------------------
    _rounded_rect(ctx, pad + 2, pad + 2, tile - 4, tile - 4, radius - 2)
    ctx.set_line_width(5)
    ctx.set_source(
        _linear(pad, pad, 1024 - pad, 1024 - pad, [
            (0.0, 1.0, 1.0, 1.0, 0.24),
            (0.5, 1.0, 1.0, 1.0, 0.04),
            (1.0, 0.05, 0.03, 0.15, 0.35),
        ])
    )
    ctx.stroke()
    ctx.restore()


def render_png(size: int, out: Path) -> None:
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    ctx = cairo.Context(surface)
    ctx.set_source_rgba(0, 0, 0, 0)
    ctx.paint()
    draw_logo(ctx, float(size))
    out.parent.mkdir(parents=True, exist_ok=True)
    surface.write_to_png(str(out))


def render_all(assets: Path = ASSETS) -> list[Path]:
    written: list[Path] = []
    master = assets / "riva-logo.png"
    render_png(MASTER_SIZE, master)
    written.append(master)
    for size in ICON_SIZES:
        out = assets / "icons" / f"riva-{size}.png"
        render_png(size, out)
        written.append(out)
    # Window / README banner copy at 256 px
    window = assets / "riva-logo-256.png"
    render_png(256, window)
    written.append(window)
    return written


if __name__ == "__main__":
    assets_dir = ASSETS
    if "--all" in sys.argv:
        for path in render_all(assets_dir):
            print("wrote", path)
    else:
        out = assets_dir / "riva-logo.png"
        render_png(MASTER_SIZE, out)
        print("wrote", out)
