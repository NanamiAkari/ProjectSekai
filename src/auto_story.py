"""Automated story reading loop for Project Sekai (JP) with per-stage verification.

Explicit finite-state workflow (every stage verifies success before advancing):
1. PHASE_CHAPTER_SELECT (Fig. 2):
   Detect Chapter Select -> check empty unread list (2-frame confirm) -> tap `決定`
   -> PHASE_ENTERING_EPISODE_LIST (verify Episode List appears; retry tap if still on Chapter Select).
2. PHASE_FINDING_EPISODE (Fig. 3 / Fig. 4):
   Detect Episode List -> prioritize the bottom-most `SKIP` episode over `!` / `NEW` unread badges
   (if no `SKIP` is visible yet or lower `SKIP` episodes may exist below, swipe down and verify
   episodes actually moved, auto-falling back between bridge swipe and mouse drag; if the winning
   bottom-most `SKIP` scrolled above the viewport while checking lower episodes, swipe back up to it;
   fall back to bottom-most `!` / `NEW`, then `第1話` / bottom-most episode only when no `SKIP` exists)
   -> tap target episode -> PHASE_OPENING_VOICE_DIALOG (verify Voice Dialog opens; retry tap if still on list).
3. PHASE_VOICE_DIALOG (Fig. 1 / Fig. 5):
   Verify `次のストーリーを連続で読む。` checkbox is checked (pink checkmark pixel check; if unchecked,
   tap checkbox and re-verify up to 4x, alternating touch/mouse) -> tap middle `ボイスなし` button
   -> verify Voice Dialog closes (retry up to 5x if still visible) -> PHASE_READING.
4. PHASE_READING:
   Rapidly tap screen center to fast-forward dialogue (NEVER clicks SKIP so reading rewards are earned),
   detecting story completion reward popups (`detect_story_reward_popup`), handling safe network/download
   popups (and re-handling Voice Dialog if it reappears). When a reward popup appears, dismiss it and mark
   the chapter as finished; once Episode List reappears (after reward popup or >=4s reading, 2-frame confirm),
   advance to PHASE_VERIFYING_CHAPTER_COMPLETE (or finish directly if returned to Chapter Select).
5. PHASE_VERIFYING_CHAPTER_COMPLETE:
   On the chapter's Episode List, scan down to `第1話` / bottom to confirm NO unread (`!`/`NEW`) or `SKIP`
   episodes remain in the chapter. If any unread or `SKIP` episode still exists, loop back to
   PHASE_FINDING_EPISODE to read the remaining episodes; only when confirmed clean, advance to Step 6.
6. PHASE_RETURNING_TO_CHAPTER_SELECT:
   Tap top-left Back button on Episode List and verify Chapter Select appears (retry up to 5x, alternating
   touch/mouse) -> increment chapters_read -> loop back to Step 1.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

from .config import AppConfig, load_config
from .input_driver import PlaybackRunner, focus_pjsekai_window, get_driver
from .native_touch import (
    NativeTouchBridge,
    NativeTouchOp,
    PHASE_BEGAN,
    PHASE_ENDED,
    PHASE_MOVED,
)
from .playmap_gen import HOTKEY_ESC_CG, HOTKEY_STOP_CG
from .screen_ocr import (
    OCRBox,
    VisionOCR,
    capture_pjsekai_content,
    find_button_box,
)
from .sync_detector import WindowRect, _ScreenSampler, find_pjsekai_window

_EPISODE_NUM_RE = re.compile(r"第\s*(\d+)\s*話")

STORY_EMPTY_KEYWORDS = (
    "条件に一致する",
    "ストーリーがありません",
    "該当するストーリー",
    "表示できるストーリー",
    "未読のストーリーはありません",
)

STORY_SPEND_DANGEROUS_KEYWORDS = (
    "購入",
    "ショップ",
    "有償",
    "ガチャ",
    "消費",
    "ライブボーナス回復",
    "ボーナスを回復",
    "ボーナス回復",
)

STORY_DANGEROUS_KEYWORDS = ("クリスタル",) + STORY_SPEND_DANGEROUS_KEYWORDS

STORY_REWARD_KEYWORDS = (
    "読了報酬",
    "ストーリー読了",
    "全話読了",
    "初回読了",
    "完読報酬",
    "報酬を獲得",
    "報酬獲得",
    "アイテムを獲得",
    "を獲得しました",
    "ミュージックカード",
    "スタンプを獲得",
    "称号を獲得",
    "アフターライブが解放",
    "楽曲を獲得",
    "プレゼントに送られ",
)

# Explicit state machine phases
PHASE_DETECT = "detect"
PHASE_CHAPTER_SELECT = "chapter_select"
PHASE_ENTERING_EPISODE_LIST = "entering_episode_list"
PHASE_FINDING_EPISODE = "finding_episode"
PHASE_OPENING_VOICE_DIALOG = "opening_voice_dialog"
PHASE_VOICE_DIALOG = "voice_dialog"
PHASE_READING = "reading"
PHASE_VERIFYING_CHAPTER_COMPLETE = "verifying_chapter_complete"
PHASE_RETURNING_TO_CHAPTER_SELECT = "returning_to_chapter_select"


@dataclass
class StoryRewardPopupInfo:
    is_visible: bool
    tap_pos: Tuple[float, float]
    button_text: str
    label: str
    reason: str = ""


@dataclass
class StoryVoiceDialogInfo:
    is_visible: bool
    continuous_checked: bool
    checkbox_pos: Tuple[float, float]
    no_voice_pos: Tuple[float, float]
    pink_ratio: float = 0.0
    reason: str = ""


@dataclass
class StoryChapterSelectInfo:
    is_visible: bool
    is_empty: bool = False
    decide_pos: Optional[Tuple[float, float]] = None
    reason: str = ""


@dataclass
class EpisodeItem:
    number: int  # 0 for prologue/opening, 1..N for 第N話
    label: str
    tap_pos: Tuple[float, float]
    cy: float
    needs_read: bool = False  # True if marked with SKIP or NEW/! badge
    badge: str = ""           # "SKIP" | "NEW" | "!" | ""


@dataclass
class StoryEpisodeListInfo:
    is_visible: bool
    episodes: List[EpisodeItem] = field(default_factory=list)
    first_episode: Optional[EpisodeItem] = None
    lowest_episode: Optional[EpisodeItem] = None
    lowest_skip: Optional[EpisodeItem] = None
    lowest_other_unread: Optional[EpisodeItem] = None
    lowest_unread: Optional[EpisodeItem] = None
    should_scroll_down: bool = False
    back_pos: Tuple[float, float] = (0.028, 0.055)
    reason: str = ""


@dataclass
class AutoStoryConfig:
    max_chapters: int = 0            # 0 = unlimited until unread list is empty
    tap_interval_s: float = 0.18     # delay between consecutive dialogue acceleration taps
    tap_burst_count: int = 7         # taps per OCR check while reading dialogue
    tap_pos: Tuple[float, float] = (0.50, 0.55)
    click_mode: str = "auto"         # "auto" | "bridge" | "mouse"
    poll_interval_s: float = 0.45
    max_scroll_swipes: int = 10      # max downward scrolls when searching for 第1話
    stage_timeout_s: float = 12.0    # timeout per transition verification stage


@dataclass
class AutoStorySummary:
    finished_reason: str
    chapters_read: int = 0
    total_taps: int = 0
    total_elapsed_s: float = 0.0


def detect_story_voice_dialog(
    rgb: np.ndarray,
    boxes: Sequence[OCRBox],
) -> Optional[StoryVoiceDialogInfo]:
    """Detect the story voice download & continuous-read confirmation dialog (Fig. 1 / Fig. 5)."""
    all_text = "".join(b.text for b in boxes)
    has_title = (
        "ボイスデータをダウンロード" in all_text
        or "ストーリーを読みますか" in all_text
        or "次のストーリーを連続で読む" in all_text
        or "連続で読む" in all_text
    )
    has_voice_pair = ("ボイスなし" in all_text) and ("ボイスあり" in all_text)
    if not (has_title or has_voice_pair):
        return None

    # 1. Locate `次のストーリーを連続で読む。` text box
    cont_box: Optional[OCRBox] = None
    for b in boxes:
        t = b.text.strip()
        if "連続で読む" in t or "次のストーリー" in t:
            cont_box = b
            break

    h_px, w_px = rgb.shape[:2]
    aspect_inv = h_px / float(max(1, w_px))

    if cont_box is not None:
        box_w_norm = max(0.024, min(0.060, 1.55 * max(0.025, cont_box.h) * aspect_inv))
        cb_x1 = max(0.0, cont_box.x - 0.004)
        cb_x0 = max(0.0, cb_x1 - box_w_norm - 0.008)
        cb_y0 = max(0.0, cont_box.cy - max(0.030, cont_box.h * 0.90))
        cb_y1 = min(1.0, cont_box.cy + max(0.030, cont_box.h * 0.90))
        cb_cx = 0.5 * (cb_x0 + cb_x1)
        cb_cy = cont_box.cy
    else:
        cb_x0, cb_x1 = 0.350, 0.398
        cb_y0, cb_y1 = 0.650, 0.720
        cb_cx, cb_cy = 0.374, 0.686

    px0 = max(0, min(w_px - 1, int(cb_x0 * w_px)))
    px1 = max(px0 + 1, min(w_px, int(cb_x1 * w_px)))
    py0 = max(0, min(h_px - 1, int(cb_y0 * h_px)))
    py1 = max(py0 + 1, min(h_px, int(cb_y1 * h_px)))
    patch = rgb[py0:py1, px0:px1]

    # Checked state shows a vivid pink checkmark (RGB ≈ 250, 134, 179)
    r = patch[:, :, 0].astype(np.int16)
    g = patch[:, :, 1].astype(np.int16)
    b = patch[:, :, 2].astype(np.int16)
    pink_mask = (r > 185) & ((r - g) > 40) & (b > 80)
    pink_ratio = float(pink_mask.mean()) if patch.size > 0 else 0.0
    continuous_checked = pink_ratio >= 0.018

    # 2. Locate the middle `ボイスなし` button in the lower half of the dialog
    no_voice_btn: Optional[OCRBox] = None
    best_y = -1.0
    for bx in boxes:
        t = bx.text.strip()
        if "ボイスなし" in t and "ダウンロード" not in t and "およそ" not in t and "MB" not in t:
            if 0.32 <= bx.cx <= 0.68 and 0.68 <= bx.cy <= 0.95:
                if bx.cy > best_y:
                    best_y = bx.cy
                    no_voice_btn = bx

    if no_voice_btn is not None:
        no_voice_pos = (no_voice_btn.cx, no_voice_btn.cy)
    else:
        cancel_btn = find_button_box(boxes, ("キャンセル",), region=(0.15, 0.68, 0.45, 0.95))
        with_voice_btn = find_button_box(boxes, ("ボイスあり",), region=(0.55, 0.68, 0.85, 0.95))
        if cancel_btn is not None and with_voice_btn is not None:
            no_voice_pos = (
                0.5 * (cancel_btn.cx + with_voice_btn.cx),
                0.5 * (cancel_btn.cy + with_voice_btn.cy),
            )
        else:
            no_voice_pos = (0.502, 0.787)

    return StoryVoiceDialogInfo(
        is_visible=True,
        continuous_checked=continuous_checked,
        checkbox_pos=(cb_cx, cb_cy),
        no_voice_pos=no_voice_pos,
        pink_ratio=pink_ratio,
        reason=f"checked={continuous_checked} (pink={pink_ratio:.3f})",
    )


def detect_story_chapter_select(boxes: Sequence[OCRBox]) -> StoryChapterSelectInfo:
    """Detect the Story Chapter Select screen (Fig. 2) with position-anchored markers."""
    all_text = "".join(b.text for b in boxes)

    if "ボイスデータをダウンロード" in all_text or "次のストーリーを連続で読む" in all_text:
        return StoryChapterSelectInfo(is_visible=False)
    if "イベントストーリー" in all_text and "サイドストーリー" in all_text:
        return StoryChapterSelectInfo(is_visible=False)

    has_rate = any(
        ("ストーリー完読率" in b.text or "完読率" in b.text) and b.cy < 0.16
        for b in boxes
    )
    has_top_sort = any(
        any(k in b.text for k in ("開催順", "実装順", "追加順")) and b.cy < 0.16 and b.cx > 0.65
        for b in boxes
    )
    has_left_unit = any("ユニット" in b.text and b.cx < 0.12 for b in boxes)
    decide_btn = find_button_box(boxes, ("決定", "决定"), region=(0.74, 0.84, 0.99, 0.99))

    is_empty = any(k in all_text for k in STORY_EMPTY_KEYWORDS)

    if has_rate or has_top_sort or (has_left_unit and decide_btn is not None) or (is_empty and has_left_unit):
        return StoryChapterSelectInfo(
            is_visible=True,
            is_empty=is_empty,
            decide_pos=(decide_btn.cx, decide_btn.cy) if decide_btn is not None else None,
            reason="empty" if is_empty else ("ready" if decide_btn else "no_decide_button"),
        )

    return StoryChapterSelectInfo(is_visible=False)


def detect_story_episode_list(
    boxes: Sequence[OCRBox],
    rgb: Optional[np.ndarray] = None,
) -> StoryEpisodeListInfo:
    """Detect the Chapter Episode List screen (Fig. 3 / Fig. 4) and parse visible episodes.

    Recognizes both:
      - `SKIP` badge (OCR text on card top-right)
      - `!` unread badge (vivid pink/rose circle at card top-right, detected via RGB pixels)
    """
    all_text = "".join(b.text for b in boxes)
    if "ボイスデータをダウンロード" in all_text or "次のストーリーを連続で読む" in all_text:
        return StoryEpisodeListInfo(is_visible=False)
    if detect_story_reward_popup(boxes) is not None:
        return StoryEpisodeListInfo(is_visible=False)

    has_top_tab = any(
        any(k in b.text for k in ("イベントストーリー", "サイドストーリー", "メインストーリー", "全話読む", "早送りなしで"))
        and b.cy < 0.24
        for b in boxes
    )
    has_bottom_bar = any(
        any(k in b.text for k in ("書き下ろし楽曲", "アフターライブ", "アフターライフ"))
        and b.cy > 0.85
        for b in boxes
    )

    # Collect SKIP / NEW / 未読 badges on the right edge of episode cards (x≈0.80..0.98)
    unread_badges: List[Tuple[float, str]] = []
    info_icon_xs: List[float] = []
    for b in boxes:
        t_clean = b.text.strip()
        if 0.80 <= b.cx <= 0.98 and 0.16 <= b.cy <= 0.95:
            up = re.sub(r"\s+", "", t_clean.upper())
            if any(k in up for k in ("SKIP", "SK1P", "5KIP", "SK|P", "SKLP", "スキップ")):
                unread_badges.append((b.cy, "SKIP"))
            elif "NEW" in up or "未読" in up:
                unread_badges.append((b.cy, "NEW"))
        # Locate right-hand info `i` / `①` icons to anchor the card right edge across aspect ratios
        if b.cx >= 0.88 and 0.20 <= b.cy <= 0.96 and t_clean in ("i", "I", "①", "1", "l"):
            info_icon_xs.append(b.x)

    # Horizontal band for the pink `!` circle at the top-right corner of each episode card
    if info_icon_xs:
        info_x = float(np.median(info_icon_xs))
        excl_x0 = max(0.0, info_x - 0.065)
        excl_x1 = max(excl_x0 + 0.02, info_x - 0.006)
    else:
        excl_x0, excl_x1 = 0.895, 0.948

    episodes: List[EpisodeItem] = []
    seen_nums = set()
    for b in boxes:
        if b.cx < 0.45 or b.cy < 0.18 or b.cy > 0.96:
            continue
        t = b.text.strip()
        m = _EPISODE_NUM_RE.search(t)
        ep_num: Optional[int] = None
        ep_label = ""
        if m:
            ep_num = int(m.group(1))
            ep_label = f"第{ep_num}話"
        elif "プロローグ" in t or "オープニング" in t:
            ep_num = 0
            ep_label = t
        if ep_num is None or ep_num in seen_nums:
            continue

        seen_nums.add(ep_num)
        # 1. Check OCR-detected SKIP / NEW badge (badge.cy ≈ ep.cy - 0.035)
        matched_badge = ""
        best_dy = 999.0
        for by, blabel in unread_badges:
            dy = b.cy - by
            if -0.025 <= dy <= 0.085 and abs(dy - 0.035) < best_dy:
                best_dy = abs(dy - 0.035)
                matched_badge = blabel

        # 2. If no SKIP/NEW text badge, check for the vivid pink/rose `!` unread circle via pixels
        if not matched_badge and rgb is not None and rgb.ndim == 3 and rgb.shape[2] >= 3:
            h_px, w_px = rgb.shape[:2]
            px0 = max(0, min(w_px - 1, int(excl_x0 * w_px)))
            px1 = max(px0 + 1, min(w_px, int(excl_x1 * w_px)))
            py0 = max(0, min(h_px - 1, int((b.cy - 0.085) * h_px)))
            py1 = max(py0 + 1, min(h_px, int((b.cy - 0.015) * h_px)))
            patch = rgb[py0:py1, px0:px1]
            if patch.size > 0:
                pr = patch[:, :, 0].astype(np.int16)
                pg = patch[:, :, 1].astype(np.int16)
                pb = patch[:, :, 2].astype(np.int16)
                pink_excl = (pr > 205) & ((pr - pg) > 95) & (pg < 130) & (pb > 60) & (pb < 185)
                if float(pink_excl.mean()) >= 0.04:
                    matched_badge = "!"

        tap_y = max(0.24, min(0.92, b.cy + 0.015))
        episodes.append(
            EpisodeItem(
                number=ep_num,
                label=ep_label,
                tap_pos=(0.68, tap_y),
                cy=b.cy,
                needs_read=bool(matched_badge),
                badge=matched_badge,
            )
        )

    if not (has_top_tab or has_bottom_bar) and len(episodes) < 2:
        return StoryEpisodeListInfo(is_visible=False)

    episodes.sort(key=lambda e: (e.number, -e.cy))

    clickable = [e for e in episodes if 0.22 <= e.cy <= 0.94]
    first_ep: Optional[EpisodeItem] = None
    for e in clickable:
        if e.number in (0, 1):
            first_ep = e
            break

    lowest_ep: Optional[EpisodeItem] = None
    if clickable:
        lowest_ep = min(clickable, key=lambda e: (e.number, -e.cy))
    elif episodes:
        lowest_ep = min(episodes, key=lambda e: (e.number, -e.cy))

    skip_clickable = [e for e in clickable if e.badge == "SKIP"]
    lowest_skip: Optional[EpisodeItem] = (
        min(skip_clickable, key=lambda e: (e.number, -e.cy)) if skip_clickable else None
    )
    other_unread_clickable = [e for e in clickable if e.needs_read and e.badge != "SKIP"]
    lowest_other_unread: Optional[EpisodeItem] = (
        min(other_unread_clickable, key=lambda e: (e.number, -e.cy)) if other_unread_clickable else None
    )
    # Prioritize bottom-most SKIP over `!` / `NEW` unread badges.
    lowest_unread: Optional[EpisodeItem] = lowest_skip if lowest_skip is not None else lowest_other_unread

    # Decide whether to scroll down further:
    # - If we found a SKIP episode AND (第1話/プロローグ is visible OR it is 第1話/プロローグ OR there is
    #   already a fully-read episode strictly below it) -> we found the bottom-most SKIP, NO scroll needed!
    # - If we found a SKIP episode and only `!`/`NEW` episodes are below it (with 第1話 not visible yet),
    #   keep scrolling down to make sure no lower SKIP exists below (runner can scroll back up if needed).
    # - If no SKIP is visible yet, scroll down until 第1話/プロローグ is visible so lower SKIP episodes aren't missed.
    if lowest_skip is not None:
        has_read_below = any((not e.needs_read) and e.number < lowest_skip.number for e in clickable)
        should_scroll_down = (first_ep is None) and (lowest_skip.number > 1) and (not has_read_below)
    else:
        should_scroll_down = first_ep is None

    return StoryEpisodeListInfo(
        is_visible=True,
        episodes=episodes,
        first_episode=first_ep,
        lowest_episode=lowest_ep,
        lowest_skip=lowest_skip,
        lowest_other_unread=lowest_other_unread,
        lowest_unread=lowest_unread,
        should_scroll_down=should_scroll_down,
        reason=(
            f"episodes={[f'{e.number}({e.badge})' if e.badge else str(e.number) for e in episodes]}, "
            f"lowest_skip={lowest_skip.label if lowest_skip else None}, "
            f"lowest_unread={lowest_unread.label if lowest_unread else None}, scroll={should_scroll_down}"
        ),
    )


def detect_story_reward_popup(boxes: Sequence[OCRBox]) -> Optional[StoryRewardPopupInfo]:
    """Detect a story completion / reading reward popup (never matches spend/purchase dialogs)."""
    all_text = "".join(b.text for b in boxes)
    if not all_text:
        return None

    if "ボイスデータをダウンロード" in all_text or "次のストーリーを連続で読む" in all_text:
        return None
    if any(k in all_text for k in STORY_SPEND_DANGEROUS_KEYWORDS):
        return None

    matched_kw = next((k for k in STORY_REWARD_KEYWORDS if k in all_text), None)
    if matched_kw is None:
        return None

    for labels, region in (
        (("閉じる", "とじる"), (0.15, 0.50, 0.95, 0.98)),
        (("ストーリー選択へ", "イベントストーリーへ", "一覧へ"), (0.15, 0.50, 0.95, 0.98)),
        (("次へ", "OK", "確認"), (0.20, 0.50, 0.95, 0.98)),
    ):
        btn = find_button_box(boxes, labels, region=region)
        if btn is not None:
            return StoryRewardPopupInfo(
                is_visible=True,
                tap_pos=(btn.cx, btn.cy),
                button_text=btn.text,
                label=f"reward:{btn.text}",
                reason=matched_kw,
            )

    if "タップ" in all_text:
        return StoryRewardPopupInfo(
            is_visible=True,
            tap_pos=(0.50, 0.80),
            button_text="タップ",
            label="reward:tap",
            reason=matched_kw,
        )

    return None


def find_story_safe_popup_button(boxes: Sequence[OCRBox]) -> Optional[Tuple[float, float, str]]:
    """Detect popups during story reading (never clicks SKIP, guards against crystal/shop dialogs)."""
    all_text = "".join(b.text for b in boxes)

    if any(k in all_text for k in STORY_SPEND_DANGEROUS_KEYWORDS):
        cancel_btn = find_button_box(boxes, ("キャンセル", "閉じる", "とじる", "いいえ", "あとで"))
        if cancel_btn is not None:
            return (cancel_btn.cx, cancel_btn.cy, f"safe_cancel:{cancel_btn.text}")
        return None

    reward = detect_story_reward_popup(boxes)
    if reward is not None:
        return (reward.tap_pos[0], reward.tap_pos[1], reward.label)

    if any(k in all_text for k in STORY_DANGEROUS_KEYWORDS):
        cancel_btn = find_button_box(boxes, ("キャンセル", "閉じる", "とじる", "いいえ", "あとで"))
        if cancel_btn is not None:
            return (cancel_btn.cx, cancel_btn.cy, f"safe_cancel:{cancel_btn.text}")
        return None

    if "通信エラー" in all_text or "リトライ" in all_text:
        retry_btn = find_button_box(boxes, ("リトライ", "再試行", "OK"), region=(0.30, 0.50, 0.90, 0.90))
        if retry_btn is not None:
            return (retry_btn.cx, retry_btn.cy, f"net_retry:{retry_btn.text}")

    if "ダウンロード" in all_text and "ボイスなし" not in all_text:
        dl_btn = find_button_box(boxes, ("ダウンロード", "OK", "はい"), region=(0.45, 0.50, 0.90, 0.90))
        if dl_btn is not None:
            return (dl_btn.cx, dl_btn.cy, f"download:{dl_btn.text}")

    for labels, region in (
        (("ストーリー選択へ", "イベントストーリーへ", "一覧へ"), (0.20, 0.55, 0.95, 0.98)),
        (("閉じる", "とじる"), (0.20, 0.55, 0.95, 0.98)),
        (("次へ", "OK", "確認"), (0.25, 0.60, 0.92, 0.96)),
    ):
        btn = find_button_box(boxes, labels, region=region)
        if btn is not None:
            return (btn.cx, btn.cy, f"popup:{btn.text}")

    return None


class AutoStoryRunner:
    """Orchestrates continuous Story Chapter Select -> Episode 1 -> No-Voice Continuous Read -> Loop."""

    def __init__(
        self,
        app_cfg: Optional[AppConfig] = None,
        story_cfg: Optional[AutoStoryConfig] = None,
        log_fn: Optional[Callable[[str, str], None]] = None,
        status_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.app_cfg = app_cfg or load_config()
        self.story_cfg = story_cfg or AutoStoryConfig()
        self._log_cb = log_fn
        self._status_cb = status_fn

        self.driver = get_driver()
        self.runner = PlaybackRunner(log_fn=lambda msg: self.log(msg, "info"))
        self._stop_event = threading.Event()
        self._ocr: Optional[VisionOCR] = None
        self._bridge: Optional[NativeTouchBridge] = None
        self._bridge_ok: bool = False
        self._last_tap_key: str = ""
        self._same_tap_streak: int = 0

    def log(self, msg: str, level: str = "info") -> None:
        if self._log_cb is not None:
            self._log_cb(msg, level)
        else:
            ts = time.strftime("%H:%M:%S")
            prefix = {"ok": "[OK]", "warn": "[WARN]", "error": "[ERR]"}.get(level, "[INFO]")
            print(f"{ts} {prefix} {msg}", flush=True)

    def _set_status(self, status: str, label: str) -> None:
        if self._status_cb is not None:
            self._status_cb(status, label)

    def request_stop(self) -> None:
        self._stop_event.set()
        self.runner.request_stop()
        self.runner.release_all()

    def is_stopped(self) -> bool:
        if self._stop_event.is_set() or self.runner.is_stopped():
            return True
        if self.driver.is_key_down(HOTKEY_STOP_CG) or self.driver.is_key_down(HOTKEY_ESC_CG):
            self.log("检测到 F9 / Esc 急停按键，立即停止自动阅读剧情。", "warn")
            self.request_stop()
            return True
        return False

    def _sleep(self, seconds: float) -> bool:
        deadline = time.perf_counter() + max(0.0, seconds)
        while time.perf_counter() < deadline:
            if self.is_stopped():
                return False
            time.sleep(min(0.035, max(0.005, deadline - time.perf_counter())))
        return not self.is_stopped()

    def _ensure_bridge(self) -> bool:
        if not self.app_cfg.use_native_bridge:
            self._bridge_ok = False
            return False
        if self._bridge is None:
            self._bridge = NativeTouchBridge()
        info = self._bridge.ping(timeout=0.25)
        self._bridge_ok = info is not None
        if not self._bridge_ok:
            self._bridge.close()
            self._bridge = None
        return self._bridge_ok

    def _reset_tap_streak(self) -> None:
        self._last_tap_key = ""
        self._same_tap_streak = 0

    def _tap_norm(
        self,
        norm_x: float,
        norm_y: float,
        label: str = "",
        hold_s: float = 0.06,
        force_mouse: bool = False,
    ) -> bool:
        if self.is_stopped():
            return False
        nx = max(0.01, min(0.99, float(norm_x)))
        ny = max(0.01, min(0.99, float(norm_y)))

        tap_key = f"{label}:{nx:.2f},{ny:.2f}"
        if label != "story_tap":
            if tap_key == self._last_tap_key:
                self._same_tap_streak += 1
            else:
                self._last_tap_key = tap_key
                self._same_tap_streak = 1

        use_mouse = force_mouse or (self.story_cfg.click_mode == "mouse")
        if not use_mouse and self.story_cfg.click_mode == "auto":
            if not self._bridge_ok or self._bridge is None:
                use_mouse = True
            elif label != "story_tap" and self._same_tap_streak >= 2 and (self._same_tap_streak % 2 == 0):
                # Alternate to real mouse click on the 2nd, 4th, ... retry of the same UI button
                use_mouse = True

        if not use_mouse and self._bridge is not None and self._bridge_ok:
            self._bridge.send_batch([NativeTouchOp(0.0, 0, PHASE_BEGAN, nx, ny, kind="ui_tap")])
            if not self._sleep(hold_s):
                self._bridge.clear_all()
                return False
            self._bridge.send_batch([NativeTouchOp(hold_s, 0, PHASE_ENDED, nx, ny, kind="ui_tap")])
            return True

        win = find_pjsekai_window()
        if win is None:
            focus_pjsekai_window()
            if not self._sleep(0.25):
                return False
            win = find_pjsekai_window()
        if win is None:
            self.log("无法定位游戏窗口以执行鼠标点击。", "error")
            return False
        cx, cy, cw, ch = win.content_rect()
        px = cx + nx * cw
        py = cy + ny * ch
        self.driver.send_mouse("mouse_move", px, py)
        time.sleep(0.02)
        self.driver.send_mouse("mouse_down", px, py)
        time.sleep(hold_s)
        self.driver.send_mouse("mouse_up", px, py)
        return True

    def _swipe_norm(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        steps: int = 16,
        duration_s: float = 0.34,
        force_mouse: bool = False,
    ) -> bool:
        """Perform a smooth drag/swipe gesture to scroll Unity ScrollRect lists."""
        if self.is_stopped():
            return False
        x1 = max(0.02, min(0.98, float(x1)))
        y1 = max(0.02, min(0.98, float(y1)))
        x2 = max(0.02, min(0.98, float(x2)))
        y2 = max(0.02, min(0.98, float(y2)))
        step_dt = max(0.012, duration_s / max(1, steps))

        use_mouse = force_mouse or self.story_cfg.click_mode == "mouse" or (not self._bridge_ok or self._bridge is None)
        if not use_mouse and self._bridge is not None:
            self._bridge.send_batch([NativeTouchOp(0.0, 0, PHASE_BEGAN, x1, y1, kind="ui_swipe")])
            if not self._sleep(0.03):
                self._bridge.clear_all()
                return False
            for i in range(1, steps + 1):
                t = i / float(steps)
                nx = x1 + (x2 - x1) * t
                ny = y1 + (y2 - y1) * t
                self._bridge.send_batch([NativeTouchOp(i * step_dt, 0, PHASE_MOVED, nx, ny, kind="ui_swipe")])
                if not self._sleep(step_dt):
                    self._bridge.clear_all()
                    return False
            if not self._sleep(0.05):
                self._bridge.clear_all()
                return False
            self._bridge.send_batch([NativeTouchOp(duration_s + 0.05, 0, PHASE_ENDED, x2, y2, kind="ui_swipe")])
            return True

        win = find_pjsekai_window()
        if win is None:
            focus_pjsekai_window()
            if not self._sleep(0.25):
                return False
            win = find_pjsekai_window()
        if win is None:
            self.log("无法定位游戏窗口以执行滑动。", "error")
            return False
        cx, cy, cw, ch = win.content_rect()
        px_prev = cx + x1 * cw
        py_prev = cy + y1 * ch
        self.driver.send_mouse("mouse_move", px_prev, py_prev)
        time.sleep(0.025)
        self.driver.send_mouse("mouse_down", px_prev, py_prev)
        if not self._sleep(0.03):
            self.driver.send_mouse("mouse_up", px_prev, py_prev)
            return False
        for i in range(1, steps + 1):
            t = i / float(steps)
            px = cx + (x1 + (x2 - x1) * t) * cw
            py = cy + (y1 + (y2 - y1) * t) * ch
            self.driver.send_mouse("mouse_drag", px, py, dx=int(round(px - px_prev)), dy=int(round(py - py_prev)))
            px_prev, py_prev = px, py
            if not self._sleep(step_dt):
                self.driver.send_mouse("mouse_up", px_prev, py_prev)
                return False
        time.sleep(0.05)
        self.driver.send_mouse("mouse_up", px_prev, py_prev)
        return True

    def _capture_and_ocr(self) -> Tuple[Optional[WindowRect], Optional[np.ndarray], List[OCRBox]]:
        assert self._ocr is not None
        win, rgb = capture_pjsekai_content(include_offscreen=False)
        if win is None or rgb is None:
            return None, None, []
        boxes = self._ocr.recognize_rgb(rgb)
        return win, rgb, boxes

    def run(self) -> AutoStorySummary:
        """Run the verified multi-stage story reading loop until unread stories are finished or stopped."""
        t_start = time.perf_counter()
        summary = AutoStorySummary(finished_reason="unknown")

        if not self.driver.is_accessibility_trusted():
            msg = "未授予 macOS 辅助功能（Accessibility）权限，无法运行自动阅读剧情。"
            self.log(msg, "error")
            summary.finished_reason = msg
            return summary

        if not _ScreenSampler().has_permission():
            msg = "未授予 macOS 录屏（Screen Recording）权限，无法识别剧情界面。"
            self.log(msg, "error")
            summary.finished_reason = msg
            return summary

        if self.app_cfg.auto_focus_game:
            focus_pjsekai_window()
            if not self._sleep(0.35):
                summary.finished_reason = "用户取消"
                return summary

        win = find_pjsekai_window()
        if win is None:
            msg = "未检测到运行中的 Project Sekai 窗口，请先打开游戏并进入剧情选择页面。"
            self.log(msg, "error")
            summary.finished_reason = msg
            return summary

        if self._ensure_bridge():
            self.log("已连接 PlayTools 原生触控桥，启动自动阅读剧情（按 F9 / Esc 随时急停）。", "ok")
        else:
            self.log("未检测到 PlayTools 原生触控桥，将使用鼠标点击/拖拽模式运行自动阅读剧情（按 F9 / Esc 随时急停）。", "warn")

        self._ocr = VisionOCR()

        phase = PHASE_DETECT
        phase_entered_at = time.perf_counter()
        reading_started_at = 0.0

        capture_fail_streak = 0
        empty_confirm_streak = 0
        no_decide_streak = 0

        # Episode list scrolling verification state
        scroll_swipes = 0
        last_ep_sig: Optional[Tuple[int, ...]] = None
        same_ep_sig_streak = 0
        prefer_mouse_swipe = False
        best_skip_seen_num: Optional[int] = None
        best_other_unread_num: Optional[int] = None
        scroll_back_target_num: Optional[int] = None
        scroll_back_swipes = 0
        last_tapped_episode_pos: Optional[Tuple[float, float]] = None
        last_tapped_episode_label: str = ""
        last_tapped_episode_num: Optional[int] = None

        # Voice dialog verification state
        checkbox_tries = 0
        no_voice_clicked = False
        no_voice_tries = 0

        # Reading exit 2-frame confirmation & chapter completion verification state
        exit_to_chap_streak = 0
        exit_to_ep_streak = 0
        reward_popup_seen = False
        chapter_recheck_reads = 0
        verify_scroll_swipes = 0

        # Transition retry counters
        stage_retries = 0
        last_stage_tap_at = 0.0
        unknown_screen_streak = 0

        def _enter_phase(new_phase: str) -> None:
            nonlocal phase, phase_entered_at, stage_retries, last_stage_tap_at
            nonlocal exit_to_chap_streak, exit_to_ep_streak, unknown_screen_streak
            phase = new_phase
            phase_entered_at = time.perf_counter()
            stage_retries = 0
            last_stage_tap_at = 0.0
            exit_to_chap_streak = 0
            exit_to_ep_streak = 0
            unknown_screen_streak = 0
            self._reset_tap_streak()

        def _reset_episode_scan() -> None:
            nonlocal scroll_swipes, last_ep_sig, same_ep_sig_streak
            nonlocal best_skip_seen_num, best_other_unread_num
            nonlocal scroll_back_target_num, scroll_back_swipes
            scroll_swipes = 0
            last_ep_sig = None
            same_ep_sig_streak = 0
            best_skip_seen_num = None
            best_other_unread_num = None
            scroll_back_target_num = None
            scroll_back_swipes = 0

        def _tap_episode_and_open_dialog(ep: EpisodeItem, log_msg: str) -> bool:
            nonlocal last_tapped_episode_pos, last_tapped_episode_label, last_tapped_episode_num
            nonlocal last_stage_tap_at, scroll_back_target_num
            self.log(log_msg, "ok")
            last_tapped_episode_pos = ep.tap_pos
            last_tapped_episode_label = ep.label
            last_tapped_episode_num = ep.number
            scroll_back_target_num = None
            if not self._tap_norm(ep.tap_pos[0], ep.tap_pos[1], label=f"ep_{ep.number}"):
                return False
            _enter_phase(PHASE_OPENING_VOICE_DIALOG)
            last_stage_tap_at = time.perf_counter()
            return True

        try:
            self._set_status("waiting", "自动阅读剧情 · 识别当前界面")
            while not self.is_stopped():
                now = time.perf_counter()
                _, rgb, boxes = self._capture_and_ocr()
                if rgb is None:
                    capture_fail_streak += 1
                    if capture_fail_streak >= 8:
                        summary.finished_reason = "连续截屏失败，停止自动阅读剧情"
                        self.log(summary.finished_reason, "error")
                        break
                    if not self._sleep(0.5):
                        summary.finished_reason = "用户停止"
                        break
                    continue
                capture_fail_streak = 0

                dialog = detect_story_voice_dialog(rgb, boxes)
                reward_popup = detect_story_reward_popup(boxes)
                chap = detect_story_chapter_select(boxes)
                ep_list = detect_story_episode_list(boxes, rgb=rgb)

                # ============================================================
                # PHASE 0: Initial screen detection
                # ============================================================
                if phase == PHASE_DETECT:
                    if dialog is not None:
                        self.log("初始识别：当前处于剧情语音确认弹窗。", "info")
                        no_voice_clicked = False
                        no_voice_tries = 0
                        checkbox_tries = 0
                        _enter_phase(PHASE_VOICE_DIALOG)
                        continue
                    if reward_popup is not None:
                        self.log(
                            f"初始识别：当前处于剧情奖励弹窗（{reward_popup.reason}），点击「{reward_popup.button_text}」后检查话数列表...",
                            "ok",
                        )
                        reward_popup_seen = True
                        reading_started_at = time.perf_counter()
                        if not self._tap_norm(
                            reward_popup.tap_pos[0], reward_popup.tap_pos[1], label=reward_popup.label
                        ):
                            summary.finished_reason = "用户停止"
                            break
                        _enter_phase(PHASE_READING)
                        if not self._sleep(0.65):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    if chap.is_visible:
                        self.log("初始识别：当前处于剧情选择页（图二）。", "info")
                        chapter_recheck_reads = 0
                        reward_popup_seen = False
                        _enter_phase(PHASE_CHAPTER_SELECT)
                        continue
                    if ep_list.is_visible:
                        self.log("初始识别：当前处于章节话数列表页（图三/图四）。", "info")
                        _reset_episode_scan()
                        _enter_phase(PHASE_FINDING_EPISODE)
                        continue

                    unknown_screen_streak += 1
                    if unknown_screen_streak >= 2:
                        self.log("初始识别：当前已处于剧情阅读画面，直接进入连点加速模式。", "info")
                        reading_started_at = time.perf_counter()
                        reward_popup_seen = False
                        _enter_phase(PHASE_READING)
                        continue
                    if not self._sleep(0.45):
                        summary.finished_reason = "用户停止"
                        break
                    continue

                # ============================================================
                # PHASE 1: Chapter Select (Fig. 2) -> Click 決定
                # ============================================================
                if phase == PHASE_CHAPTER_SELECT:
                    if ep_list.is_visible:
                        _reset_episode_scan()
                        _enter_phase(PHASE_FINDING_EPISODE)
                        continue
                    if dialog is not None:
                        no_voice_clicked = False
                        no_voice_tries = 0
                        checkbox_tries = 0
                        _enter_phase(PHASE_VOICE_DIALOG)
                        continue

                    if not chap.is_visible:
                        popup = find_story_safe_popup_button(boxes)
                        if popup is not None:
                            self.log(f"剧情选择页弹窗：点击「{popup[2]}」", "info")
                            self._tap_norm(popup[0], popup[1], label=popup[2])
                            if not self._sleep(0.7):
                                summary.finished_reason = "用户停止"
                                break
                            continue
                        unknown_screen_streak += 1
                        if unknown_screen_streak >= 6:
                            _enter_phase(PHASE_DETECT)
                            continue
                        if not self._sleep(0.45):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    unknown_screen_streak = 0
                    if chap.is_empty:
                        empty_confirm_streak += 1
                        self.log(f"检测到未读剧情列表为空 ({empty_confirm_streak}/2)...", "ok")
                        if empty_confirm_streak >= 2:
                            summary.finished_reason = "当前筛选的未读剧情已全部阅读完毕！"
                            self.log(f"🎉 {summary.finished_reason}", "ok")
                            break
                        if not self._sleep(0.75):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    empty_confirm_streak = 0

                    if chap.decide_pos is None:
                        no_decide_streak += 1
                        if no_decide_streak >= 5:
                            summary.finished_reason = "剧情选择页未找到「決定」按钮（可能已无未读剧情），自动停止。"
                            self.log(summary.finished_reason, "ok")
                            break
                        if not self._sleep(0.55):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    no_decide_streak = 0

                    self._set_status("waiting", f"进入下一章剧情 (已完成 {summary.chapters_read} 章)")
                    self.log(
                        f"阶段 1 [剧情选择页]：点击「決定」({chap.decide_pos[0]:.3f}, {chap.decide_pos[1]:.3f}) 并验证进入话数列表...",
                        "info",
                    )
                    if not self._tap_norm(chap.decide_pos[0], chap.decide_pos[1], label="story_decide"):
                        summary.finished_reason = "用户停止"
                        break
                    chapter_recheck_reads = 0
                    reward_popup_seen = False
                    _enter_phase(PHASE_ENTERING_EPISODE_LIST)
                    last_stage_tap_at = time.perf_counter()
                    if not self._sleep(0.75):
                        summary.finished_reason = "用户停止"
                        break
                    continue

                # ============================================================
                # PHASE 1b: Verify 決定 actually opened Episode List (no stray taps!)
                # ============================================================
                if phase == PHASE_ENTERING_EPISODE_LIST:
                    if ep_list.is_visible:
                        self.log("✓ 验证成功：已进入章节话数列表页。", "ok")
                        _reset_episode_scan()
                        _enter_phase(PHASE_FINDING_EPISODE)
                        continue
                    if dialog is not None:
                        no_voice_clicked = False
                        no_voice_tries = 0
                        checkbox_tries = 0
                        _enter_phase(PHASE_VOICE_DIALOG)
                        continue

                    # Still on Chapter Select -> 決定 tap didn't register; retry!
                    if chap.is_visible and chap.decide_pos is not None:
                        if (now - last_stage_tap_at) >= 1.2:
                            stage_retries += 1
                            if stage_retries > 5:
                                summary.finished_reason = "多次点击「決定」未能进入话数列表，已停止。"
                                self.log(summary.finished_reason, "error")
                                break
                            self.log(f"仍在剧情选择页，重试点击「決定」({stage_retries}/5)...", "warn")
                            if not self._tap_norm(
                                chap.decide_pos[0],
                                chap.decide_pos[1],
                                label="story_decide",
                                force_mouse=(stage_retries % 2 == 1),
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            last_stage_tap_at = time.perf_counter()
                    else:
                        # Loading screen between Fig. 2 and Fig. 3 -> wait patiently, DO NOT tap!
                        popup = find_story_safe_popup_button(boxes)
                        if popup is not None:
                            self.log(f"切换加载期弹窗：点击「{popup[2]}」", "info")
                            self._tap_norm(popup[0], popup[1], label=popup[2])
                            last_stage_tap_at = time.perf_counter()
                        elif (now - phase_entered_at) >= self.story_cfg.stage_timeout_s:
                            self.log("等待话数列表超时，重新识别当前画面...", "warn")
                            _enter_phase(PHASE_DETECT)
                            continue

                    if not self._sleep(self.story_cfg.poll_interval_s):
                        summary.finished_reason = "用户停止"
                        break
                    continue

                # ============================================================
                # PHASE 2: Episode List (Fig. 3 / Fig. 4) -> Find & Tap 第1話
                # ============================================================
                if phase == PHASE_FINDING_EPISODE:
                    if dialog is not None:
                        no_voice_clicked = False
                        no_voice_tries = 0
                        checkbox_tries = 0
                        _enter_phase(PHASE_VOICE_DIALOG)
                        continue
                    if chap.is_visible:
                        _enter_phase(PHASE_CHAPTER_SELECT)
                        continue

                    if not ep_list.is_visible:
                        unknown_screen_streak += 1
                        if unknown_screen_streak >= 6:
                            _enter_phase(PHASE_DETECT)
                            continue
                        if not self._sleep(0.45):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    unknown_screen_streak = 0

                    self._set_status("waiting", f"优先定位 SKIP 最下方话数 (已完成 {summary.chapters_read} 章)")

                    # Track the lowest-numbered SKIP and non-SKIP unread episodes seen across scroll positions
                    if ep_list.lowest_skip is not None:
                        if best_skip_seen_num is None or ep_list.lowest_skip.number < best_skip_seen_num:
                            best_skip_seen_num = ep_list.lowest_skip.number
                    if ep_list.lowest_other_unread is not None:
                        if best_other_unread_num is None or ep_list.lowest_other_unread.number < best_other_unread_num:
                            best_other_unread_num = ep_list.lowest_other_unread.number

                    clickable_eps = [e for e in ep_list.episodes if 0.22 <= e.cy <= 0.94]

                    # Scroll-back mode: we already scanned down to bottom and need to scroll UP to the winning target
                    if scroll_back_target_num is not None:
                        if (
                            best_skip_seen_num is not None
                            and ep_list.lowest_skip is not None
                            and ep_list.lowest_skip.number < scroll_back_target_num
                        ):
                            scroll_back_target_num = ep_list.lowest_skip.number
                        target_ep = next((e for e in clickable_eps if e.number == scroll_back_target_num), None)
                        if target_ep is not None:
                            tag = f"[{target_ep.badge}]" if target_ep.badge else ("[SKIP]" if best_skip_seen_num == target_ep.number else "[未读]")
                            if not _tap_episode_and_open_dialog(
                                target_ep,
                                f"阶段 2 [话数列表]：已回滚定位目标话数「{target_ep.label}」{tag} "
                                f"({target_ep.tap_pos[0]:.3f}, {target_ep.tap_pos[1]:.3f})，点击并验证弹窗打开...",
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            if not self._sleep(0.65):
                                summary.finished_reason = "用户停止"
                                break
                            continue

                        cur_sig = tuple(e.number for e in ep_list.episodes)
                        if last_ep_sig is not None and cur_sig == last_ep_sig:
                            same_ep_sig_streak += 1
                            if same_ep_sig_streak == 1 and self._bridge_ok and not prefer_mouse_swipe:
                                prefer_mouse_swipe = True
                                self.log("检测到触控桥回滚未移动话数列表，自动切换鼠标拖拽重试...", "warn")
                        else:
                            same_ep_sig_streak = 0
                        last_ep_sig = cur_sig

                        max_back_swipes = max(self.story_cfg.max_scroll_swipes, scroll_swipes + 4)
                        if same_ep_sig_streak >= 3 or scroll_back_swipes >= max_back_swipes:
                            fallback_ep = (
                                ep_list.lowest_skip
                                or ep_list.lowest_unread
                                or ep_list.first_episode
                                or ep_list.lowest_episode
                            )
                            if fallback_ep is not None:
                                tag = f"[{fallback_ep.badge}]" if fallback_ep.badge else ""
                                if not _tap_episode_and_open_dialog(
                                    fallback_ep,
                                    f"阶段 2 [话数列表]：回滚未找到「第{scroll_back_target_num}話」，改点当前话数「{fallback_ep.label}」{tag} "
                                    f"({fallback_ep.tap_pos[0]:.3f}, {fallback_ep.tap_pos[1]:.3f})...",
                                ):
                                    summary.finished_reason = "用户停止"
                                    break
                                if not self._sleep(0.65):
                                    summary.finished_reason = "用户停止"
                                    break
                                continue
                            scroll_back_target_num = None
                        else:
                            scroll_back_swipes += 1
                            overshot_up = bool(ep_list.episodes) and min(e.number for e in ep_list.episodes) > scroll_back_target_num
                            if overshot_up:
                                self.log(
                                    f"回滚略过「第{scroll_back_target_num}話」({ep_list.reason})，向下微调 ({scroll_back_swipes}/{max_back_swipes})...",
                                    "info",
                                )
                                sw_ok = self._swipe_norm(
                                    0.72, 0.70, 0.72, 0.34,
                                    steps=16,
                                    duration_s=0.34,
                                    force_mouse=prefer_mouse_swipe,
                                )
                            else:
                                self.log(
                                    f"向上回滚定位「第{scroll_back_target_num}話」({ep_list.reason}) ({scroll_back_swipes}/{max_back_swipes})...",
                                    "info",
                                )
                                sw_ok = self._swipe_norm(
                                    0.72, 0.28, 0.72, 0.72,
                                    steps=16,
                                    duration_s=0.34,
                                    force_mouse=prefer_mouse_swipe,
                                )
                            if not sw_ok:
                                summary.finished_reason = "用户停止"
                                break
                            if not self._sleep(0.75):
                                summary.finished_reason = "用户停止"
                                break
                            continue

                    # If we already found the bottom-most SKIP (or confirmed no SKIP exists anywhere in chapter), tap immediately!
                    if not ep_list.should_scroll_down:
                        if ep_list.lowest_skip is not None and (
                            best_skip_seen_num is None or ep_list.lowest_skip.number <= best_skip_seen_num
                        ):
                            ep = ep_list.lowest_skip
                            if not _tap_episode_and_open_dialog(
                                ep,
                                f"阶段 2 [话数列表]：优先定位到最下方 SKIP 话数「{ep.label}」[SKIP] "
                                f"({ep.tap_pos[0]:.3f}, {ep.tap_pos[1]:.3f})，点击并验证弹窗打开...",
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            if not self._sleep(0.65):
                                summary.finished_reason = "用户停止"
                                break
                            continue
                        if best_skip_seen_num is None and ep_list.lowest_unread is not None:
                            ep = ep_list.lowest_unread
                            tag = f"[{ep.badge}]" if ep.badge else "[未读]"
                            if not _tap_episode_and_open_dialog(
                                ep,
                                f"阶段 2 [话数列表]：本章无 SKIP，定位到最下方未读话数「{ep.label}」{tag} "
                                f"({ep.tap_pos[0]:.3f}, {ep.tap_pos[1]:.3f})，点击并验证弹窗打开...",
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            if not self._sleep(0.65):
                                summary.finished_reason = "用户停止"
                                break
                            continue

                    # Verify whether previous swipe actually moved the episode list
                    cur_sig = tuple(e.number for e in ep_list.episodes)
                    if last_ep_sig is not None and cur_sig == last_ep_sig:
                        same_ep_sig_streak += 1
                        if same_ep_sig_streak == 1 and self._bridge_ok and not prefer_mouse_swipe:
                            prefer_mouse_swipe = True
                            self.log("检测到触控桥滑动未移动话数列表，自动切换鼠标拖拽重试向下滑动...", "warn")
                    else:
                        same_ep_sig_streak = 0
                    last_ep_sig = cur_sig

                    reached_bottom = (
                        (not ep_list.should_scroll_down)
                        or same_ep_sig_streak >= 3
                        or scroll_swipes >= self.story_cfg.max_scroll_swipes
                    )
                    if reached_bottom:
                        # If a better SKIP (or fallback unread when no SKIP exists) scrolled above the viewport, scroll UP to it!
                        if best_skip_seen_num is not None and (
                            ep_list.lowest_skip is None or ep_list.lowest_skip.number > best_skip_seen_num
                        ):
                            scroll_back_target_num = best_skip_seen_num
                            scroll_back_swipes = 1
                            same_ep_sig_streak = 0
                            max_back_swipes = max(self.story_cfg.max_scroll_swipes, scroll_swipes + 4)
                            self.log(
                                f"阶段 2 [话数列表]：已扫至底部，最下方 SKIP 为「第{best_skip_seen_num}話」（在上方视野外），"
                                f"向上回滚定位 ({scroll_back_swipes}/{max_back_swipes})...",
                                "info",
                            )
                            if not self._swipe_norm(
                                0.72, 0.28, 0.72, 0.72,
                                steps=16,
                                duration_s=0.34,
                                force_mouse=prefer_mouse_swipe,
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            if not self._sleep(0.75):
                                summary.finished_reason = "用户停止"
                                break
                            continue

                        if (
                            best_skip_seen_num is None
                            and best_other_unread_num is not None
                            and (ep_list.lowest_other_unread is None or ep_list.lowest_other_unread.number > best_other_unread_num)
                        ):
                            scroll_back_target_num = best_other_unread_num
                            scroll_back_swipes = 1
                            same_ep_sig_streak = 0
                            max_back_swipes = max(self.story_cfg.max_scroll_swipes, scroll_swipes + 4)
                            self.log(
                                f"阶段 2 [话数列表]：已扫至底部且无 SKIP，最下方未读为「第{best_other_unread_num}話」（在上方视野外），"
                                f"向上回滚定位 ({scroll_back_swipes}/{max_back_swipes})...",
                                "info",
                            )
                            if not self._swipe_norm(
                                0.72, 0.28, 0.72, 0.72,
                                steps=16,
                                duration_s=0.34,
                                force_mouse=prefer_mouse_swipe,
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            if not self._sleep(0.75):
                                summary.finished_reason = "用户停止"
                                break
                            continue

                        ep = ep_list.lowest_skip or ep_list.lowest_unread or ep_list.first_episode or ep_list.lowest_episode
                        if ep is not None:
                            tag = f"[{ep.badge}]" if ep.badge else ""
                            if not _tap_episode_and_open_dialog(
                                ep,
                                f"阶段 2 [话数列表]：已确认滑至底部，点击「{ep.label}」{tag} ({ep.tap_pos[0]:.3f}, {ep.tap_pos[1]:.3f})...",
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            if not self._sleep(0.65):
                                summary.finished_reason = "用户停止"
                                break
                            continue

                    scroll_swipes += 1
                    self.log(
                        f"当前可见话数 ({ep_list.reason})，继续向下滑动寻找最下方 SKIP 话数 ({scroll_swipes}/{self.story_cfg.max_scroll_swipes})...",
                        "info",
                    )
                    if not self._swipe_norm(
                        0.72, 0.78, 0.72, 0.24,
                        steps=16,
                        duration_s=0.34,
                        force_mouse=prefer_mouse_swipe,
                    ):
                        summary.finished_reason = "用户停止"
                        break
                    if not self._sleep(0.75):
                        summary.finished_reason = "用户停止"
                        break
                    continue

                # ============================================================
                # PHASE 2b: Verify tapping episode opened Voice Dialog (no stray taps!)
                # ============================================================
                if phase == PHASE_OPENING_VOICE_DIALOG:
                    if dialog is not None:
                        self.log("✓ 验证成功：语音与连续阅读确认弹窗已打开。", "ok")
                        no_voice_clicked = False
                        no_voice_tries = 0
                        checkbox_tries = 0
                        _enter_phase(PHASE_VOICE_DIALOG)
                        continue

                    if ep_list.is_visible:
                        if (now - last_stage_tap_at) >= 1.2:
                            stage_retries += 1
                            if stage_retries > 5:
                                self.log("多次点击话数未弹出确认框，重新定位话数列表...", "warn")
                                _reset_episode_scan()
                                _enter_phase(PHASE_FINDING_EPISODE)
                                continue
                            # Re-locate the exact episode we tapped (in case list shifted slightly)
                            target_ep = (
                                next(
                                    (e for e in ep_list.episodes if e.number == last_tapped_episode_num and 0.22 <= e.cy <= 0.94),
                                    None,
                                )
                                if last_tapped_episode_num is not None
                                else None
                            )
                            if target_ep is None:
                                target_ep = (
                                    ep_list.lowest_skip
                                    or ep_list.lowest_unread
                                    or ep_list.first_episode
                                    or ep_list.lowest_episode
                                )
                            pos = target_ep.tap_pos if target_ep is not None else last_tapped_episode_pos
                            lbl = target_ep.label if target_ep is not None else last_tapped_episode_label
                            if pos is not None:
                                self.log(
                                    f"仍在话数列表页，重试点击「{lbl}」({stage_retries}/5)...",
                                    "warn",
                                )
                                if not self._tap_norm(
                                    pos[0], pos[1],
                                    label="ep_retry",
                                    force_mouse=(stage_retries % 2 == 1),
                                ):
                                    summary.finished_reason = "用户停止"
                                    break
                                last_stage_tap_at = time.perf_counter()
                    else:
                        # Episode list is gone and no voice dialog -> maybe entered story directly!
                        unknown_screen_streak += 1
                        if unknown_screen_streak >= 6 and (now - phase_entered_at) >= 3.5:
                            self.log("未弹出语音确认框但已离开话数列表，进入剧情连点阅读模式。", "info")
                            reading_started_at = time.perf_counter()
                            reward_popup_seen = False
                            _enter_phase(PHASE_READING)
                            continue

                    if not self._sleep(self.story_cfg.poll_interval_s):
                        summary.finished_reason = "用户停止"
                        break
                    continue

                # ============================================================
                # PHASE 3: Voice Dialog (Fig. 1 / Fig. 5) -> Verify Checkbox + Click ボイスなし + Verify Closed
                # ============================================================
                if phase == PHASE_VOICE_DIALOG:
                    if dialog is None:
                        if no_voice_clicked:
                            # Confirmed! Dialog closed after clicking ボイスなし!
                            self.log("✓ 验证成功：确认弹窗已关闭，开始剧情连点阅读！", "ok")
                            reading_started_at = time.perf_counter()
                            reward_popup_seen = False
                            _enter_phase(PHASE_READING)
                            continue
                        # Dialog disappeared unexpectedly (e.g. accidental cancel)
                        unknown_screen_streak += 1
                        if unknown_screen_streak >= 3:
                            _enter_phase(PHASE_DETECT)
                            continue
                        if not self._sleep(0.4):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    unknown_screen_streak = 0

                    # Step 3a: Verify `次のストーリーを連続で読む。` is checked
                    if not dialog.continuous_checked and checkbox_tries < 4:
                        checkbox_tries += 1
                        self.log(
                            f"阶段 3 [确认弹窗]：「次のストーリーを連続で読む」未勾选，点击勾选 ({checkbox_tries}/4) "
                            f"({dialog.checkbox_pos[0]:.3f}, {dialog.checkbox_pos[1]:.3f})...",
                            "info",
                        )
                        if not self._tap_norm(
                            dialog.checkbox_pos[0],
                            dialog.checkbox_pos[1],
                            label="story_cont_cb",
                            force_mouse=(checkbox_tries % 2 == 0),
                        ):
                            summary.finished_reason = "用户停止"
                            break
                        if not self._sleep(0.55):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    if not dialog.continuous_checked and checkbox_tries == 4:
                        self.log("多次点击连续阅读复选框未检测到粉色对勾，继续点击「ボイスなし」进入剧情。", "warn")

                    # Step 3b: Click middle `ボイスなし` and verify dialog closes on next poll
                    if not no_voice_clicked or (now - last_stage_tap_at) >= 1.3:
                        no_voice_tries += 1
                        if no_voice_tries > 5:
                            summary.finished_reason = "多次点击「ボイスなし」弹窗未关闭，已停止。"
                            self.log(summary.finished_reason, "error")
                            break
                        if no_voice_tries == 1:
                            self.log(
                                f"阶段 3 [确认弹窗]：已确认连续阅读勾选，点击中间「ボイスなし」"
                                f"({dialog.no_voice_pos[0]:.3f}, {dialog.no_voice_pos[1]:.3f})...",
                                "ok",
                            )
                        else:
                            self.log(f"确认弹窗仍在，重试点击「ボイスなし」({no_voice_tries}/5)...", "warn")
                        if not self._tap_norm(
                            dialog.no_voice_pos[0],
                            dialog.no_voice_pos[1],
                            label="story_no_voice",
                            force_mouse=(no_voice_tries % 2 == 0),
                        ):
                            summary.finished_reason = "用户停止"
                            break
                        no_voice_clicked = True
                        last_stage_tap_at = time.perf_counter()

                    if not self._sleep(0.65):
                        summary.finished_reason = "用户停止"
                        break
                    continue

                # ============================================================
                # PHASE 4: Reading Story -> Rapid Taps + Reward Popup & Exit Confirmation
                # ============================================================
                if phase == PHASE_READING:
                    # If voice dialog reappears (e.g. next episode requires confirmation), handle it cleanly!
                    if dialog is not None:
                        self.log("阅读中再次出现语音确认弹窗，自动处理勾选与「ボイスなし」...", "info")
                        no_voice_clicked = False
                        no_voice_tries = 0
                        checkbox_tries = 0
                        _enter_phase(PHASE_VOICE_DIALOG)
                        continue

                    # Detect story completion reward popup FIRST (even if Episode List is dimmed behind it!)
                    if reward_popup is not None:
                        reward_popup_seen = True
                        exit_to_chap_streak = 0
                        exit_to_ep_streak = 0
                        self.log(
                            f"🎉 检测到剧情奖励弹窗（{reward_popup.reason}），说明本章剧情已读完，"
                            f"点击「{reward_popup.button_text}」({reward_popup.tap_pos[0]:.2f}, {reward_popup.tap_pos[1]:.2f})...",
                            "ok",
                        )
                        if not self._tap_norm(
                            reward_popup.tap_pos[0], reward_popup.tap_pos[1], label=reward_popup.label
                        ):
                            summary.finished_reason = "用户停止"
                            break
                        if not self._sleep(0.65):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    # 2-frame confirmation for returning directly to Chapter Select (Fig. 2)
                    if chap.is_visible:
                        exit_to_chap_streak += 1
                        exit_to_ep_streak = 0
                        if exit_to_chap_streak >= 2:
                            summary.chapters_read += 1
                            chapter_recheck_reads = 0
                            reward_popup_seen = False
                            self.log(f"🎉 已确认读完第 {summary.chapters_read} 章剧情，返回剧情选择页！", "ok")
                            if self.story_cfg.max_chapters > 0 and summary.chapters_read >= self.story_cfg.max_chapters:
                                summary.finished_reason = f"已达到设定的最大阅读章节数 ({self.story_cfg.max_chapters} 章)"
                                self.log(summary.finished_reason, "ok")
                                break
                            _enter_phase(PHASE_CHAPTER_SELECT)
                            if not self._sleep(0.8):
                                summary.finished_reason = "用户停止"
                                break
                            continue
                        if not self._sleep(0.55):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    exit_to_chap_streak = 0

                    # 2-frame confirmation for returning to Episode List (immediately after reward popup, or >=4s reading)
                    if ep_list.is_visible and (reward_popup_seen or (now - reading_started_at) >= 4.0):
                        exit_to_ep_streak += 1
                        if exit_to_ep_streak >= 2:
                            src_note = (
                                "奖励弹窗关闭后已返回本章话数列表"
                                if reward_popup_seen
                                else "本章阅读结束并返回话数列表"
                            )
                            self.log(f"✓ {src_note}，开始校验是否还有未读或 SKIP 话数...", "ok")
                            verify_scroll_swipes = 0
                            last_ep_sig = None
                            same_ep_sig_streak = 0
                            _enter_phase(PHASE_VERIFYING_CHAPTER_COMPLETE)
                            continue
                        if not self._sleep(0.55):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    exit_to_ep_streak = 0

                    # Handle other safe unlock / network / download popups (never clicks SKIP!)
                    popup = find_story_safe_popup_button(boxes)
                    if popup is not None:
                        px, py, plabel = popup
                        self.log(f"剧情弹窗处理：点击「{plabel}」({px:.2f}, {py:.2f})", "info")
                        if not self._tap_norm(px, py, label=plabel):
                            summary.finished_reason = "用户停止"
                            break
                        if not self._sleep(0.65):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    # Rapidly tap center screen to accelerate dialogue
                    self._set_status("playing", f"剧情连点阅读中 (已完成 {summary.chapters_read} 章)")
                    tx, ty = self.story_cfg.tap_pos
                    for _ in range(max(1, self.story_cfg.tap_burst_count)):
                        if not self._tap_norm(tx, ty, label="story_tap", hold_s=0.035):
                            summary.finished_reason = "用户停止"
                            break
                        summary.total_taps += 1
                        if not self._sleep(self.story_cfg.tap_interval_s):
                            summary.finished_reason = "用户停止"
                            break
                    continue

                # ============================================================
                # PHASE 4b: Verify Episode List has NO remaining unread (`!`/`NEW`) or `SKIP`
                # ============================================================
                if phase == PHASE_VERIFYING_CHAPTER_COMPLETE:
                    if reward_popup is not None:
                        self.log(
                            f"章末校验期再次检测到奖励弹窗（{reward_popup.reason}），点击「{reward_popup.button_text}」...",
                            "ok",
                        )
                        if not self._tap_norm(
                            reward_popup.tap_pos[0], reward_popup.tap_pos[1], label=reward_popup.label
                        ):
                            summary.finished_reason = "用户停止"
                            break
                        if not self._sleep(0.65):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    if dialog is not None:
                        no_voice_clicked = False
                        no_voice_tries = 0
                        checkbox_tries = 0
                        _enter_phase(PHASE_VOICE_DIALOG)
                        continue
                    if chap.is_visible:
                        summary.chapters_read += 1
                        chapter_recheck_reads = 0
                        reward_popup_seen = False
                        self.log(f"🎉 已确认读完第 {summary.chapters_read} 章并返回剧情选择页！", "ok")
                        if self.story_cfg.max_chapters > 0 and summary.chapters_read >= self.story_cfg.max_chapters:
                            summary.finished_reason = f"已达到设定的最大阅读章节数 ({self.story_cfg.max_chapters} 章)"
                            self.log(summary.finished_reason, "ok")
                            break
                        _enter_phase(PHASE_CHAPTER_SELECT)
                        if not self._sleep(0.8):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    if not ep_list.is_visible:
                        popup = find_story_safe_popup_button(boxes)
                        if popup is not None:
                            self.log(f"章末校验期弹窗：点击「{popup[2]}」", "info")
                            self._tap_norm(popup[0], popup[1], label=popup[2])
                            if not self._sleep(0.65):
                                summary.finished_reason = "用户停止"
                                break
                            continue
                        unknown_screen_streak += 1
                        if unknown_screen_streak >= 6:
                            _enter_phase(PHASE_DETECT)
                            continue
                        if not self._sleep(0.45):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    unknown_screen_streak = 0

                    self._set_status("waiting", f"校验本章无未读/SKIP (已完成 {summary.chapters_read} 章)")

                    remaining_eps = [e for e in ep_list.episodes if e.needs_read]
                    if remaining_eps:
                        if chapter_recheck_reads < 3:
                            chapter_recheck_reads += 1
                            self.log(
                                f"阶段 4b [章末校验]：本章仍存在未读或 SKIP 话数 ({ep_list.reason})，"
                                f"继续阅读剩余话数 (补读 {chapter_recheck_reads}/3)...",
                                "warn",
                            )
                            _reset_episode_scan()
                            _enter_phase(PHASE_FINDING_EPISODE)
                            continue
                        self.log(
                            f"阶段 4b [章末校验]：本章已补读 {chapter_recheck_reads} 次仍检测到标记 ({ep_list.reason})，"
                            "为避免循环直接返回剧情选择页。",
                            "warn",
                        )
                        _enter_phase(PHASE_RETURNING_TO_CHAPTER_SELECT)
                        continue

                    cur_sig = tuple(e.number for e in ep_list.episodes)
                    if last_ep_sig is not None and cur_sig == last_ep_sig:
                        same_ep_sig_streak += 1
                        if same_ep_sig_streak == 1 and self._bridge_ok and not prefer_mouse_swipe:
                            prefer_mouse_swipe = True
                            self.log("检测到触控桥滑动未移动话数列表，自动切换鼠标拖拽继续校验...", "warn")
                    else:
                        same_ep_sig_streak = 0
                    last_ep_sig = cur_sig

                    verify_done = (
                        (ep_list.first_episode is not None)
                        or same_ep_sig_streak >= 3
                        or verify_scroll_swipes >= self.story_cfg.max_scroll_swipes
                    )
                    if verify_done:
                        self.log(
                            "✓ 阶段 4b [章末校验]：已确认本章全部话数均无未读或 SKIP，准备退回上一页选择下一章！",
                            "ok",
                        )
                        _enter_phase(PHASE_RETURNING_TO_CHAPTER_SELECT)
                        continue

                    verify_scroll_swipes += 1
                    self.log(
                        f"阶段 4b [章末校验]：当前页无未读/SKIP ({ep_list.reason})，"
                        f"向下滑动检查下方话数 ({verify_scroll_swipes}/{self.story_cfg.max_scroll_swipes})...",
                        "info",
                    )
                    if not self._swipe_norm(
                        0.72, 0.78, 0.72, 0.24,
                        steps=16,
                        duration_s=0.34,
                        force_mouse=prefer_mouse_swipe,
                    ):
                        summary.finished_reason = "用户停止"
                        break
                    if not self._sleep(0.75):
                        summary.finished_reason = "用户停止"
                        break
                    continue

                # ============================================================
                # PHASE 5: Returning from Episode List -> Back to Chapter Select (Fig. 2)
                # ============================================================
                if phase == PHASE_RETURNING_TO_CHAPTER_SELECT:
                    if reward_popup is not None:
                        self.log(
                            f"返回期检测到奖励弹窗（{reward_popup.reason}），点击「{reward_popup.button_text}」...",
                            "ok",
                        )
                        if not self._tap_norm(
                            reward_popup.tap_pos[0], reward_popup.tap_pos[1], label=reward_popup.label
                        ):
                            summary.finished_reason = "用户停止"
                            break
                        if not self._sleep(0.65):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    if chap.is_visible:
                        summary.chapters_read += 1
                        chapter_recheck_reads = 0
                        reward_popup_seen = False
                        self.log(f"🎉 已确认读完第 {summary.chapters_read} 章并返回剧情选择页！", "ok")
                        if self.story_cfg.max_chapters > 0 and summary.chapters_read >= self.story_cfg.max_chapters:
                            summary.finished_reason = f"已达到设定的最大阅读章节数 ({self.story_cfg.max_chapters} 章)"
                            self.log(summary.finished_reason, "ok")
                            break
                        _enter_phase(PHASE_CHAPTER_SELECT)
                        if not self._sleep(0.8):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    if ep_list.is_visible:
                        if stage_retries == 0 or (now - last_stage_tap_at) >= 1.25:
                            stage_retries += 1
                            if stage_retries > 5:
                                summary.finished_reason = "多次点击话数列表返回键未能回到剧情选择页，已停止。"
                                self.log(summary.finished_reason, "error")
                                break
                            self.log(
                                f"阶段 5 [返回选择页]：点击左上角返回 ({ep_list.back_pos[0]:.3f}, {ep_list.back_pos[1]:.3f}) "
                                f"({stage_retries}/5)...",
                                "info",
                            )
                            if not self._tap_norm(
                                ep_list.back_pos[0],
                                ep_list.back_pos[1],
                                label="story_ep_back",
                                force_mouse=(stage_retries % 2 == 0),
                            ):
                                summary.finished_reason = "用户停止"
                                break
                            last_stage_tap_at = time.perf_counter()
                    else:
                        popup = find_story_safe_popup_button(boxes)
                        if popup is not None:
                            self.log(f"返回加载期弹窗：点击「{popup[2]}」", "info")
                            self._tap_norm(popup[0], popup[1], label=popup[2])
                            last_stage_tap_at = time.perf_counter()
                        elif (now - phase_entered_at) >= self.story_cfg.stage_timeout_s:
                            self.log("等待返回剧情选择页超时，重新识别当前画面...", "warn")
                            _enter_phase(PHASE_DETECT)
                            continue

                    if not self._sleep(self.story_cfg.poll_interval_s):
                        summary.finished_reason = "用户停止"
                        break
                    continue

            if self.is_stopped() and summary.finished_reason == "unknown":
                summary.finished_reason = "用户停止"
        finally:
            self.runner.release_all()
            if self._bridge is not None:
                self._bridge.close()
                self._bridge = None
            if self._ocr is not None:
                self._ocr.close()
                self._ocr = None
            summary.total_elapsed_s = time.perf_counter() - t_start
            self._set_status("idle", "待命中")

        return summary
