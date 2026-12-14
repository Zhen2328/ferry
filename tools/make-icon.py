"""Generate ferry.ico from the same painter the tray uses.

Keeps the repository free of binary assets: run this before packaging, or let
build.cmd call it automatically.
"""
import os
import sys

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ferry.tray import icon_image  # noqa: E402

SIZES = [256, 128, 64, 48, 40, 32, 24, 20, 16]


def main() -> int:
    base = icon_image("ok", 256)
    images = [base.resize((s, s), Image.LANCZOS) for s in SIZES]
    out = os.path.join(ROOT, "ferry.ico")
    images[0].save(out, format="ICO", append_images=images[1:])
    print("wrote %s (%d sizes)" % (out, len(images)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
