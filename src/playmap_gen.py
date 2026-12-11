"""PlayCover 4.0 native .playmap / default.plist generator and keycode table.

Maps Project Sekai's 12 lanes (0..11) to:
- 12 ButtonModels (Row 1: 1 2 3 4 5 6 7 8 9 0 - =) for zero-latency Tap/Hold/Slide
- 12 FLOATING JoystickModels (Row 2: Q..], Row 3: A..\, Row 4: Z../+F1+F2) for
  native PlayTools swipe/flick synthesis (began at center -> moved after 40ms).
"""
from __future__ import annotations

import plistlib
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

from .config import AppConfig, BUNDLE_ID_JP, PLAYCOVER_KEYMAP_DIR


@dataclass(frozen=True)
class KeySpec:
    name: str       # PlayCover KeyCodeNames display string
    hid_code: int   # USB HID usage ID used in PlayCover .playmap
    cg_code: int    # macOS CGKeyCode (HIToolbox Events.h) used in CGEvent


# 12 lanes: Tap / Hold / Slide buttons (Row 1)
TAP_KEYS: List[KeySpec] = [
    KeySpec("1", 30, 18),
    KeySpec("2", 31, 19),
    KeySpec("3", 32, 20),
    KeySpec("4", 33, 21),
    KeySpec("5", 34, 23),
    KeySpec("6", 35, 22),
    KeySpec("7", 36, 26),
    KeySpec("8", 37, 28),
    KeySpec("9", 38, 25),
    KeySpec("0", 39, 29),
    KeySpec("-", 45, 27),
    KeySpec("=", 46, 24),
]

# 12 lanes: Joystick UP keys (Row 2)
FLICK_UP_KEYS: List[KeySpec] = [
    KeySpec("Q", 20, 12),
    KeySpec("W", 26, 13),
    KeySpec("E", 8, 14),
    KeySpec("R", 21, 15),
    KeySpec("T", 23, 17),
    KeySpec("Y", 28, 16),
    KeySpec("U", 24, 32),
    KeySpec("I", 12, 34),
    KeySpec("O", 18, 31),
    KeySpec("P", 19, 35),
    KeySpec("[", 47, 33),
    KeySpec("]", 48, 30),
]

# 12 lanes: Joystick LEFT keys (Row 3)
FLICK_LEFT_KEYS: List[KeySpec] = [
    KeySpec("A", 4, 0),
    KeySpec("S", 22, 1),
    KeySpec("D", 7, 2),
    KeySpec("F", 9, 3),
    KeySpec("G", 10, 5),
    KeySpec("H", 11, 4),
    KeySpec("J", 13, 38),
    KeySpec("K", 14, 40),
    KeySpec("L", 15, 37),
    KeySpec(";", 51, 41),
    KeySpec("'", 52, 39),
    KeySpec("\\", 49, 42),
]

# 12 lanes: Joystick RIGHT keys (Row 4 + F1/F2)
FLICK_RIGHT_KEYS: List[KeySpec] = [
    KeySpec("Z", 29, 6),
    KeySpec("X", 27, 7),
    KeySpec("C", 6, 8),
    KeySpec("V", 25, 9),
    KeySpec("B", 5, 11),
    KeySpec("N", 17, 45),
    KeySpec("M", 16, 46),
    KeySpec(",", 54, 43),
    KeySpec(".", 55, 47),
    KeySpec("/", 56, 44),
    KeySpec("F1", 58, 122),
    KeySpec("F2", 59, 120),
]

# Unused dummy DOWN key shared by all joysticks (never pressed)
FLICK_DOWN_DUMMY = KeySpec("F12", 69, 111)

# Control hotkeys (disjoint from all playmap keys)
HOTKEY_SYNC_CG = 100      # F8
HOTKEY_SYNC_ALT_CG = 50   # ` (grave/tilde - works without Fn on MacBook keyboards)
HOTKEY_STOP_CG = 101      # F9
HOTKEY_ESC_CG = 53        # Escape

KEY_BY_NAME: Dict[str, KeySpec] = {
    k.name: k
    for k in (TAP_KEYS + FLICK_UP_KEYS + FLICK_LEFT_KEYS + FLICK_RIGHT_KEYS + [FLICK_DOWN_DUMMY])
}


def lane_center_x(lane: int, lane_left: float, lane_right: float) -> float:
    """Normalized x coordinate (0..1) of the center of lane 0..11."""
    span = lane_right - lane_left
    return lane_left + ((lane + 0.5) / 12.0) * span


def build_playmap_dict(cfg: AppConfig, bundle_id: str = BUNDLE_ID_JP) -> dict:
    """Construct a PlayCover 2.0.0 KeymappingData plist dictionary."""
    buttons = []
    joysticks = []

    for lane in range(12):
        x = round(lane_center_x(lane, cfg.lane_left, cfg.lane_right), 6)
        y = round(cfg.judge_y, 6)

        tap_key = TAP_KEYS[lane]
        buttons.append(
            {
                "keyCode": tap_key.hid_code,
                "keyName": tap_key.name,
                "transform": {
                    "size": 4.0,
                    "xCoord": x,
                    "yCoord": y,
                },
            }
        )

        joysticks.append(
            {
                "downKeyCode": FLICK_DOWN_DUMMY.hid_code,
                "keyName": "Keyboard",
                "leftKeyCode": FLICK_LEFT_KEYS[lane].hid_code,
                "mode": 1,  # JoystickMode.FLOATING -> touch.began at center, moved after 40ms
                "rightKeyCode": FLICK_RIGHT_KEYS[lane].hid_code,
                "transform": {
                    "size": float(cfg.joystick_size),
                    "xCoord": x,
                    "yCoord": y,
                },
                "upKeyCode": FLICK_UP_KEYS[lane].hid_code,
            }
        )

    return {
        "bundleIdentifier": bundle_id,
        "buttonModels": buttons,
        "draggableButtonModels": [],
        "joystickModel": joysticks,
        "mouseAreaModel": [],
        "version": "2.0.0",
    }


def export_playmap(cfg: AppConfig, dest_path: Path, bundle_id: str = BUNDLE_ID_JP) -> Path:
    """Write a standalone .playmap / .plist file."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = build_playmap_dict(cfg, bundle_id=bundle_id)
    with dest_path.open("wb") as fp:
        plistlib.dump(payload, fp, fmt=plistlib.FMT_XML, sort_keys=True)
    return dest_path


def install_to_playcover(cfg: AppConfig, bundle_id: str = BUNDLE_ID_JP) -> Tuple[Path, Path]:
    """Install the generated keymap as PlayCover's active default.plist (with safe backup).

    Backups are stored outside PlayCover's Keymapping directory so PlayCover never registers
    old/empty backup .plist files as selectable keymap profiles in .config.plist.
    Returns (installed_path, backup_path_or_empty).
    """
    km_dir = PLAYCOVER_KEYMAP_DIR if bundle_id == BUNDLE_ID_JP else (PLAYCOVER_KEYMAP_DIR.parent / bundle_id)
    km_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = Path(__file__).resolve().parent.parent / "data" / "playmap_backups" / bundle_id
    target = km_dir / "default.plist"
    backup = Path("")
    if target.exists():
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        backup = backup_dir / f"default.backup_{ts}.plist"
        shutil.copy2(target, backup)

    # Relocate any legacy *.backup_*.plist out of PlayCover's Keymapping dir so PlayCover can't switch to them
    for stale in list(km_dir.glob("*.backup_*.plist")):
        backup_dir.mkdir(parents=True, exist_ok=True)
        dest = backup_dir / stale.name
        if not dest.exists():
            shutil.move(str(stale), str(dest))
        else:
            stale.unlink(missing_ok=True)

    export_playmap(cfg, target, bundle_id=bundle_id)

    # Ensure PlayCover's .config.plist points solely to default.plist
    cfg_plist = km_dir / ".config.plist"
    default_url = {"relative": target.as_uri()}
    km_cfg = {"defaultKm": default_url, "keymapOrder": [default_url]}
    with cfg_plist.open("wb") as fp:
        plistlib.dump(km_cfg, fp, fmt=plistlib.FMT_XML, sort_keys=True)

    return target, backup
