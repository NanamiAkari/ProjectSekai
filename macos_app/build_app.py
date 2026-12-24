#!/usr/bin/env python3
"""Build script that compiles PJSK Auto.app (native arm64 macOS app + custom .icns icon)."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "PJSK Auto.app"
SWIFT_SRC = ROOT / "macos_app" / "main.swift"


def generate_icon_icns(dest_icns: Path) -> None:
    """Draw a clean 1024x1024 Project Sekai inspired icon and convert to .icns."""
    size = 1024
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded macOS icon background with Miku-teal -> indigo -> deep-navy gradient
    pad = 84
    rad = 210
    bg = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    bpx = bg.load()
    for y in range(size):
        ty = y / size
        for x in range(size):
            tx = x / size
            r = int(14 + 34 * tx + 52 * ty)
            g = int(22 + 128 * (1 - ty * 0.75) * (0.4 + 0.6 * (1 - tx)))
            b = int(42 + 145 * (0.5 + 0.5 * tx))
            bpx[x, y] = (min(255, r), min(255, g), min(255, b), 255)

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [pad, pad, size - pad, size - pad], radius=rad, fill=255
    )
    img.paste(bg, (0, 0), mask)
    draw = ImageDraw.Draw(img)

    # Perspective rhythm highway lines
    cx = size // 2
    top_y, bot_y = 220, 820
    for i in range(-3, 4):
        tx = cx + i * 42
        bx = cx + i * 105
        draw.line([(tx, top_y), (bx, bot_y)], fill=(255, 255, 255, 55), width=4)

    # Glowing pink/magenta judgment bar
    jy = 735
    draw.rounded_rectangle([195, jy - 16, size - 195, jy + 16], radius=16, fill=(244, 114, 182, 235))
    draw.rounded_rectangle([205, jy - 8, size - 205, jy + 8], radius=8, fill=(255, 228, 242, 255))

    # Falling notes (cyan tap, gold critical, pink flick)
    draw.rounded_rectangle([290, 520, 480, 565], radius=16, fill=(57, 197, 187, 255))
    draw.rounded_rectangle([545, 420, 745, 465], radius=16, fill=(251, 191, 36, 255))
    draw.rounded_rectangle([410, 290, 610, 335], radius=16, fill=(244, 114, 182, 255))
    # Flick upward chevron above top pink note
    draw.polygon([(cx, 218), (cx - 56, 278), (cx - 28, 278), (cx, 248), (cx + 28, 278), (cx + 56, 278)],
                 fill=(255, 240, 248, 245))

    # Subtle outer border
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad], radius=rad, outline=(255, 255, 255, 55), width=6
    )

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        base_png = td_p / "icon_1024.png"
        img.save(base_png, "PNG")
        iconset = td_p / "AppIcon.iconset"
        iconset.mkdir()
        specs = [
            (16, "icon_16x16.png"),
            (32, "icon_16x16@2x.png"),
            (32, "icon_32x32.png"),
            (64, "icon_32x32@2x.png"),
            (128, "icon_128x128.png"),
            (256, "icon_128x128@2x.png"),
            (256, "icon_256x256.png"),
            (512, "icon_256x256@2x.png"),
            (512, "icon_512x512.png"),
            (1024, "icon_512x512@2x.png"),
        ]
        for sz, fname in specs:
            subprocess.run(
                ["sips", "-z", str(sz), str(sz), str(base_png), "--out", str(iconset / fname)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        dest_icns.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(dest_icns)],
            check=True,
        )


def build() -> None:
    if APP_DIR.exists():
        shutil.rmtree(APP_DIR)

    macos_dir = APP_DIR / "Contents" / "MacOS"
    res_dir = APP_DIR / "Contents" / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    # 1. Generate custom .icns icon
    icns_path = res_dir / "AppIcon.icns"
    generate_icon_icns(icns_path)
    print(f"Generated icon: {icns_path}")

    # 2. Compile native Swift binary
    bin_path = macos_dir / "PJSKAuto"
    subprocess.run(
        [
            "swiftc",
            "-O",
            str(SWIFT_SRC),
            "-o",
            str(bin_path),
            "-framework",
            "Cocoa",
            "-framework",
            "WebKit",
        ],
        check=True,
    )
    print(f"Compiled native arm64 binary: {bin_path}")

    # 3. Write Info.plist
    app_version = os.environ.get("PJSK_APP_VERSION", "1.1.0").lstrip("v") or "1.1.0"
    info = {
        "CFBundleName": "PJSK Auto",
        "CFBundleDisplayName": "PJSK Auto",
        "CFBundleIdentifier": "com.projectsekai.auto",
        "CFBundleVersion": app_version,
        "CFBundleShortVersionString": app_version,
        "CFBundlePackageType": "APPL",
        "CFBundleExecutable": "PJSKAuto",
        "CFBundleIconFile": "AppIcon",
        "LSMinimumSystemVersion": "14.0",
        "NSHighResolutionCapable": True,
        "NSAppTransportSecurity": {
            "NSAllowsLocalNetworking": True,
        },
    }
    with (APP_DIR / "Contents" / "Info.plist").open("wb") as fp:
        plistlib.dump(info, fp)

    # 4. Ad-hoc sign bundle
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(APP_DIR)], check=True)
    print(f"Successfully built & signed: {APP_DIR}")


if __name__ == "__main__":
    build()
