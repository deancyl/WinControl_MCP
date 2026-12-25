"""Generate multi-resolution brand icons for WinControl_MCP (ICO + PNG)."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

BASE_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = BASE_DIR / "assets"


def draw_brand_icon(size: int = 1024) -> Image.Image:
    """Render an anti-aliased 4x supersampled WinControl shield + control-grid icon."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    pad = int(size * 0.06)
    r = int(size * 0.20)
    # Outer dark slate rounded badge
    d.rounded_rectangle(
        (pad, pad, size - pad, size - pad),
        radius=r,
        fill="#0f172a",
        outline="#38bdf8",
        width=max(4, int(size * 0.045)),
    )

    # Inner subtle ring
    in_pad = int(size * 0.14)
    d.rounded_rectangle(
        (in_pad, in_pad, size - in_pad, size - in_pad),
        radius=int(size * 0.14),
        fill="#111c33",
        outline="#1e3a5f",
        width=max(2, int(size * 0.015)),
    )

    # 2x2 Windows-inspired control grid with central active node
    cx, cy = size // 2, size // 2
    gap = int(size * 0.04)
    tile = int(size * 0.19)
    tr = int(size * 0.045)

    tiles = [
        (cx - gap - tile, cy - gap - tile, cx - gap, cy - gap, "#38bdf8"),  # Top-left: bright cyan
        (cx + gap, cy - gap - tile, cx + gap + tile, cy - gap, "#0284c7"),  # Top-right: sky blue
        (cx - gap - tile, cy + gap, cx - gap, cy + gap + tile, "#0284c7"),  # Bottom-left: sky blue
        (cx + gap, cy + gap, cx + gap + tile, cy + gap + tile, "#22c55e"),  # Bottom-right: emerald active
    ]
    for x1, y1, x2, y2, color in tiles:
        d.rounded_rectangle((x1, y1, x2, y2), radius=tr, fill=color)

    # Central crisp white/cyan hub dot linking the 4 quadrants
    hub_r = int(size * 0.075)
    d.ellipse(
        (cx - hub_r, cy - hub_r, cx + hub_r, cy + hub_r),
        fill="#0f172a",
        outline="#e0f2fe",
        width=max(2, int(size * 0.025)),
    )
    dot_r = int(size * 0.032)
    d.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill="#38bdf8")

    return img


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    hi = draw_brand_icon(1024)

    png_path = ASSETS_DIR / "wincontrol.png"
    hi.resize((256, 256), Image.Resampling.LANCZOS).save(png_path, format="PNG")

    ico_path = ASSETS_DIR / "wincontrol.ico"
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    hi.save(ico_path, format="ICO", sizes=sizes)
    print(f"[OK] Generated {ico_path} and {png_path}")


if __name__ == "__main__":
    main()
