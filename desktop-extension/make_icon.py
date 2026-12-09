"""Draws icon.png (512x512), the extension's icon in Claude Desktop: the website's favicon mark (three stacked
layers) in white on a rounded green square. Rebuild it with

    uv run --no-project --with pillow python desktop-extension/make_icon.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 512
SCALE = 4  # drawn 4x larger, then shrunk, for smooth edges
GREEN = (52, 89, 79, 255)  # #34594f, the favicon's colour (docs/*.html)
WHITE = (255, 255, 255, 255)
OUT = Path(__file__).resolve().parent / "icon.png"


def main() -> None:
    big = SIZE * SCALE
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, big - 1, big - 1], radius=big * 0.22, fill=GREEN)

    # The favicon's path on its 32x32 grid: a diamond on top, then two open chevrons below it.
    unit = big * 0.62 / 32
    left = (big - 32 * unit) / 2
    top = (big - 28 * unit) / 2 - 2 * unit  # the mark spans y 2..30; centre it

    def at(x, y):
        return (left + x * unit, top + y * unit)

    width = round(2.3 * unit)
    layers = [
        [(16, 2), (29, 9), (16, 16), (3, 9), (16, 2)],
        [(3, 16), (16, 23), (29, 16)],
        [(3, 23), (16, 30), (29, 23)],
    ]
    for points in layers:
        draw.line([at(x, y) for x, y in points], fill=WHITE, width=width, joint="curve")
        for x, y in (points[0], points[-1]):  # round the open ends
            cx, cy = at(x, y)
            draw.ellipse([cx - width / 2, cy - width / 2, cx + width / 2, cy + width / 2], fill=WHITE)

    img.resize((SIZE, SIZE), Image.LANCZOS).save(OUT, optimize=True)
    print(f"wrote {OUT.name} ({SIZE}x{SIZE})")


if __name__ == "__main__":
    main()
