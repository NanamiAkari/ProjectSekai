"""Configuration management and PlayCover environment detection."""
from __future__ import annotations

import json
import plistlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Tuple, Union

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
CHARTS_DIR = DATA_DIR / "charts"
CONFIG_PATH = PROJECT_ROOT / "config.json"

PLAYCOVER_ROOT = Path.home() / "Library" / "Containers" / "io.playcover.PlayCover"
BUNDLE_ID_JP = "com.sega.pjsekai"
PLAYCOVER_APP_SETTINGS = PLAYCOVER_ROOT / "App Settings" / f"{BUNDLE_ID_JP}.plist"
PLAYCOVER_KEYMAP_DIR = PLAYCOVER_ROOT / "Keymapping" / BUNDLE_ID_JP


@dataclass
class AppConfig:
    # Timing parameters (milliseconds)
    # Positive lead_ms fires events EARLIER (compensating for display/input pipeline lag).
    lead_ms: float = 6.0
    # PlayTools FLOATING joystick fires touch.began immediately, then touch.moved after 40ms.
    # Starting the flick ~38ms before note time puts the swipe right at note time.
    flick_lead_ms: float = 38.0
    flick_hold_ms: float = 65.0
    tap_hold_ms: float = 32.0
    min_gap_ms: float = 12.0
    slide_handoff_overlap_ms: float = 42.0
    slide_sample_hz: float = 120.0

    # Sync / trigger settings
    # Modes: "visual_first_note", "manual_first_note"
    sync_mode: str = "visual_first_note"
    # Vertical normalized position (0..1 from top of game content) where visual detector watches
    # for the first note entering before judgment line.
    visual_watch_y: float = 0.68
    visual_trigger_lead_ms: float = 14.0
    visual_diff_threshold: float = 140.0

    # PlayCover normalized lane geometry (0..1 within PlayCover game viewport)
    # Aligned with Project Sekai's 16:9 stage projection (1.15875 * 1420/1176 / (16/9) = 0.7870).
    lane_left: float = 0.1000
    lane_right: float = 0.9000
    judge_y: float = 0.795
    joystick_size: float = 28.0

    # Remember last selected song/difficulty
    last_music_id: int = 1
    last_difficulty: str = "master"
    # Auto-AP max level filter (0 = unlimited; int like 30 or '+' string like '30+' = stop when lowest un-AP song exceeds this level)
    auto_ap_max_level: Union[int, str] = 0

    # Debug / safety
    use_native_bridge: bool = True
    use_mouse_slide: bool = True
    auto_focus_game: bool = True
    verbose_log: bool = False


def detect_playcover_resolution() -> Optional[Tuple[int, int]]:
    """Read PlayCover's configured windowWidth / windowHeight for com.sega.pjsekai."""
    if not PLAYCOVER_APP_SETTINGS.exists():
        return None
    try:
        with PLAYCOVER_APP_SETTINGS.open("rb") as fp:
            data = plistlib.load(fp)
        w = int(data.get("windowWidth", 0))
        h = int(data.get("windowHeight", 0))
        if w > 0 and h > 0:
            return (w, h)
    except Exception:
        return None
    return None


def recommended_lane_geometry(width: int, height: int) -> Tuple[float, float, float]:
    """Return recommended (lane_left, lane_right, judge_y) for Project Sekai's 3D camera.

    Project Sekai uses a fixed vertical FOV in landscape mode, so the 12-lane judgment bar
    spans a wider normalized horizontal fraction on 4:3 iPad windows than on 16:9 windows.
    """
    aspect = width / max(1, height)
    # Official Project Sekai / sonolus-pjsekai-engine stage projection:
    # 12 playable lanes span 1.15875 * (1420 / 1176) / aspect of the screen width (~0.7870 at 16:9).
    ref_half_span = 0.5 * (1.15875 * (1420.0 / 1176.0)) / max(1.25, aspect)
    half_span = max(0.30, min(0.46, ref_half_span))
    lane_left = round(0.5 - half_span, 4)
    lane_right = round(0.5 + half_span, 4)
    # Official judgment line y = 0.5 + 1.15875 * (803 / 1176) - 0.5 ≈ 0.7912 on 16:9
    judge_y = 0.795 if aspect >= 1.55 else 0.785
    return lane_left, lane_right, judge_y


def load_config() -> AppConfig:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)

    cfg = AppConfig()
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            for key, val in raw.items():
                if hasattr(cfg, key):
                    setattr(cfg, key, val)
            if cfg.sync_mode not in ("visual_first_note", "manual_first_note"):
                cfg.sync_mode = "visual_first_note"
        except Exception:
            pass
    else:
        res = detect_playcover_resolution()
        if res is not None:
            cfg.lane_left, cfg.lane_right, cfg.judge_y = recommended_lane_geometry(*res)
        save_config(cfg)
    return cfg


def save_config(cfg: AppConfig) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
