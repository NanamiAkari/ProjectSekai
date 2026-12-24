"""Automated un-AP song list clearing loop built on top of PJSK Auto.

Workflow:
1. User is on the Solo Live Song Select screen with a difficulty's un-AP filter active.
2. Recognize the currently selected song & difficulty (and detect when the list becomes empty).
3. Pre-compile the chart, enter Live (`決定` -> `ライブ開始`), visually sync first note, and autoplay to AP.
4. After Live finishes, navigate settlement screens (detecting AP vs non-AP, guarding against crystal/shop
   dialogs) to click `もう一度` (optional retry on non-AP) or `次へ` / `楽曲選択へ` back to Song Select.
5. Repeat from step 2 until the filtered list is empty (or user presses F9 / Esc).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .catalog import MusicCatalog, MusicEntry, format_level_value, parse_level_value
from .config import AppConfig, load_config, save_config
from .contact_plan import ContactPlan, build_contact_plan
from .input_driver import PlaybackRunner, focus_pjsekai_window, get_driver
from .native_touch import (
    NativeTouchBridge,
    NativeTouchOp,
    NativeTouchPlan,
    PHASE_BEGAN,
    PHASE_ENDED,
    build_native_touch_plan,
)
from .playmap_gen import HOTKEY_ESC_CG, HOTKEY_STOP_CG
from .screen_ocr import (
    OCRBox,
    ResultJudgmentInfo,
    SongRecognitionResult,
    VisionOCR,
    capture_pjsekai_content,
    find_button_box,
    find_unit_confirm_play_button,
    has_dangerous_dialog,
    parse_result_judgments,
    recognize_song_select,
)
from .sus_parser import ParsedChart, parse_sus_file
from .sync_detector import (
    WindowRect,
    _ScreenSampler,
    compute_adjusted_watch_y,
    find_pjsekai_window,
    wait_for_visual_first_note,
)


@dataclass
class AutoAPConfig:
    difficulty: Optional[str] = None          # None = auto-detect highlighted difficulty circle
    max_level: Optional[Union[int, float, str]] = None  # None or 0 = unlimited; e.g. 30 or '30+' = stop when song level > max_level
    max_songs: int = 0                        # 0 = unlimited until list is empty
    max_retries_per_song: int = 3             # retries after first attempt fails AP
    retry_via_again: bool = True              # on non-AP result, click もう一度 instead of returning to Song Select
    auto_tune_visual_lead: bool = True        # adjust visual_trigger_lead_ms on small FAST/LATE errors
    many_late_threshold: int = 15             # >= this many LATE/FAST/MISS -> suspect trigger glitch, retry as-is
    save_tuned_lead_on_ap: bool = True        # persist tuned visual_trigger_lead_ms to config.json once AP succeeds
    click_mode: str = "auto"                  # "auto" | "bridge" | "mouse"
    enter_live_timeout_s: float = 35.0
    live_start_timeout_s: float = 55.0
    settlement_timeout_s: float = 110.0
    post_song_wait_s: float = 2.8
    poll_interval_s: float = 0.55
    # Neutral tap spot during settlement animations / tap-to-continue screens.
    # Placed in the upper-center safe margin (below the top header bar y<0.10,
    # well above center event/drop reward item icons y≈0.30..0.72 and bottom buttons y>0.75).
    neutral_skip_pos: Tuple[float, float] = (0.50, 0.15)


@dataclass
class TimingAdjustment:
    old_lead_ms: float
    new_lead_ms: float
    delta_ms: float
    adjusted: bool
    reason: str


def decide_retry_timing_adjustment(
    jinfo: Optional[ResultJudgmentInfo],
    current_lead_ms: float,
    baseline_lead_ms: float,
    last_delta_ms: float = 0.0,
    many_threshold: int = 15,
    consecutive_many_same_dir: int = 1,
    min_lead_ms: float = -50.0,
    max_lead_ms: float = 80.0,
    max_drift_from_baseline_ms: float = 40.0,
) -> TimingAdjustment:
    """Decide how to adjust `visual_trigger_lead_ms` before retrying a non-AP run.

    Timing sign convention (verified against PlaybackRunner):
      chart_t = first_t - visual_trigger_lead_ms / 1000
      rel_s   = (batch.time_s - first_t) + visual_trigger_lead_ms / 1000 - lead_ms / 1000
    Therefore:
      - Too LATE (hitting after the beat)  -> DECREASE visual_trigger_lead_ms (delta < 0, fires earlier)
      - Too FAST (hitting before the beat) -> INCREASE visual_trigger_lead_ms (delta > 0, fires later)
      - Single occurrence of many LATE/FAST (>= threshold) -> one-off visual trigger glitch; retry as-is.
      - Consecutive (>= 2) runs with many LATE/FAST in same direction -> systematic offset; step aggressively!
    """
    if jinfo is None or (jinfo.fast is None and jinfo.late is None):
        return TimingAdjustment(
            old_lead_ms=current_lead_ms,
            new_lead_ms=current_lead_ms,
            delta_ms=0.0,
            adjusted=False,
            reason="未读取到 FAST/LATE 细分数据，保持当前 visual_trigger_lead_ms 直接重试",
        )

    miss = int(jinfo.miss or 0)
    flick = int(jinfo.flick or 0)
    non_miss_err = int(jinfo.great or 0) + int(jinfo.good or 0) + int(jinfo.bad or 0)

    # If OCR read one side as 0 and missed the white digit inside the pink/blue bar, infer the
    # missing side whenever FLICK count was read cleanly (every non-FLICK GREAT/GOOD/BAD is FAST or LATE).
    if jinfo.late is None and jinfo.fast is not None:
        fast = int(jinfo.fast)
        can_infer = fast == 0 and (non_miss_err >= 5 or (non_miss_err >= 1 and jinfo.flick is not None))
        late = max(0, non_miss_err - fast - flick) if can_infer else 0
    elif jinfo.fast is None and jinfo.late is not None:
        late = int(jinfo.late)
        can_infer = late == 0 and (non_miss_err >= 5 or (non_miss_err >= 1 and jinfo.flick is not None))
        fast = max(0, non_miss_err - late - flick) if can_infer else 0
    else:
        late = int(jinfo.late or 0)
        fast = int(jinfo.fast or 0)

    lo = max(min_lead_ms, baseline_lead_ms - max_drift_from_baseline_ms)
    hi = min(max_lead_ms, baseline_lead_ms + max_drift_from_baseline_ms)

    if late >= many_threshold and late > fast:
        if consecutive_many_same_dir < 2:
            return TimingAdjustment(
                old_lead_ms=current_lead_ms,
                new_lead_ms=current_lead_ms,
                delta_ms=0.0,
                adjusted=False,
                reason=(
                    f"检测到大量 LATE ({late} ≥ {many_threshold}, FAST={fast})，首次疑似视觉首音捕获偶然偏慢，"
                    f"保持 visual_trigger_lead_ms={current_lead_ms:.1f}ms 不变直接重试"
                ),
            )
        # Consecutive massive LATE -> systematic offset (e.g. after changing note speed)
        step = -22.0 if late >= 100 else -12.0
        new_lead = round(max(lo, min(hi, current_lead_ms + step)) * 2.0) / 2.0
        actual_delta = round(new_lead - current_lead_ms, 2)
        return TimingAdjustment(
            old_lead_ms=current_lead_ms,
            new_lead_ms=new_lead,
            delta_ms=actual_delta,
            adjusted=abs(actual_delta) >= 0.1,
            reason=(
                f"连续 {consecutive_many_same_dir} 局出现大量 LATE ({late}, FAST={fast})，判定为系统性偏慢 → "
                f"大幅调整 visual_trigger_lead_ms: {current_lead_ms:.1f}ms → {new_lead:.1f}ms ({actual_delta:+.1f}ms)"
            ),
        )

    if fast >= many_threshold and fast > late:
        if consecutive_many_same_dir < 2:
            return TimingAdjustment(
                old_lead_ms=current_lead_ms,
                new_lead_ms=current_lead_ms,
                delta_ms=0.0,
                adjusted=False,
                reason=(
                    f"检测到大量 FAST ({fast} ≥ {many_threshold}, LATE={late})，首次疑似视觉首音偶然提前误触发，"
                    f"保持 visual_trigger_lead_ms={current_lead_ms:.1f}ms 不变直接重试"
                ),
            )
        step = 22.0 if fast >= 100 else 12.0
        new_lead = round(max(lo, min(hi, current_lead_ms + step)) * 2.0) / 2.0
        actual_delta = round(new_lead - current_lead_ms, 2)
        return TimingAdjustment(
            old_lead_ms=current_lead_ms,
            new_lead_ms=new_lead,
            delta_ms=actual_delta,
            adjusted=abs(actual_delta) >= 0.1,
            reason=(
                f"连续 {consecutive_many_same_dir} 局出现大量 FAST ({fast}, LATE={late})，判定为系统性偏快 → "
                f"大幅调整 visual_trigger_lead_ms: {current_lead_ms:.1f}ms → {new_lead:.1f}ms ({actual_delta:+.1f}ms)"
            ),
        )

    if miss >= many_threshold:
        return TimingAdjustment(
            old_lead_ms=current_lead_ms,
            new_lead_ms=current_lead_ms,
            delta_ms=0.0,
            adjusted=False,
            reason=(
                f"检测到大量 MISS ({miss} ≥ {many_threshold})，疑似开局同步异常或卡顿，"
                f"保持 visual_trigger_lead_ms={current_lead_ms:.1f}ms 不变直接重试"
            ),
        )

    net = late - fast
    if net == 0:
        return TimingAdjustment(
            old_lead_ms=current_lead_ms,
            new_lead_ms=current_lead_ms,
            delta_ms=0.0,
            adjusted=False,
            reason=(
                f"LATE={late} 与 FAST={fast} 持平（FLICK={flick}），"
                f"保持 visual_trigger_lead_ms={current_lead_ms:.1f}ms 直接重试"
            ),
        )

    abs_net = abs(net)
    if abs_net <= 2:
        step = 3.0
    elif abs_net <= 6:
        step = 5.0
    else:
        step = 8.0

    # LATE > FAST -> need earlier hits -> decrease visual_trigger_lead_ms
    # FAST > LATE -> need later hits   -> increase visual_trigger_lead_ms
    raw_delta = -step if net > 0 else step

    # Oscillation damping: if sign reversed compared to previous retry on this song, bisect the step
    damped = False
    if last_delta_ms != 0.0 and (raw_delta * last_delta_ms) < 0.0:
        raw_delta = raw_delta * 0.5
        damped = True

    # Snap to 0.5ms resolution
    new_lead = round(max(lo, min(hi, current_lead_ms + raw_delta)) * 2.0) / 2.0
    actual_delta = round(new_lead - current_lead_ms, 2)

    direction = "偏慢(LATE多)→提前出键" if net > 0 else "偏快(FAST多)→延后出键"
    damp_note = "（反折减半收敛）" if damped else ""
    if abs(actual_delta) < 0.1:
        return TimingAdjustment(
            old_lead_ms=current_lead_ms,
            new_lead_ms=current_lead_ms,
            delta_ms=0.0,
            adjusted=False,
            reason=f"LATE={late}, FAST={fast}（{direction}），但已触及安全调节边界 [{lo:.1f}, {hi:.1f}]ms，直接重试",
        )

    return TimingAdjustment(
        old_lead_ms=current_lead_ms,
        new_lead_ms=new_lead,
        delta_ms=actual_delta,
        adjusted=True,
        reason=(
            f"LATE={late}, FAST={fast}（{direction}{damp_note}）→ "
            f"调整 visual_trigger_lead_ms: {current_lead_ms:.1f}ms → {new_lead:.1f}ms ({actual_delta:+.1f}ms)"
        ),
    )


@dataclass
class SongPlayRecord:
    music_id: int
    title: str
    difficulty: str
    attempt: int
    result: str  # "AP" | "NON_AP" | "UNKNOWN" | "ERROR"
    detail: str = ""
    elapsed_s: float = 0.0


@dataclass
class AutoAPSummary:
    finished_reason: str
    songs_played: int = 0
    ap_count: int = 0
    non_ap_count: int = 0
    records: List[SongPlayRecord] = field(default_factory=list)
    total_elapsed_s: float = 0.0


class AutoAPRunner:
    """Orchestrates continuous Song Select -> Autoplay -> Settlement -> Song Select loop."""

    def __init__(
        self,
        app_cfg: Optional[AppConfig] = None,
        loop_cfg: Optional[AutoAPConfig] = None,
        catalog: Optional[MusicCatalog] = None,
        log_fn: Optional[Callable[[str, str], None]] = None,
        status_fn: Optional[Callable[[str, str, Optional[int], Optional[str]], None]] = None,
        progress_fn: Optional[Callable[[float, float, int, int], None]] = None,
        clock_fn: Optional[Callable[[Optional[Dict[str, Any]]], None]] = None,
    ) -> None:
        self.app_cfg = app_cfg or load_config()
        self.loop_cfg = loop_cfg or AutoAPConfig()
        self.catalog = catalog or MusicCatalog()
        self._log_cb = log_fn
        self._status_cb = status_fn
        self._progress_cb = progress_fn
        self._clock_cb = clock_fn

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

    def _set_status(
        self,
        status: str,
        label: str,
        music_id: Optional[int] = None,
        difficulty: Optional[str] = None,
    ) -> None:
        if self._status_cb is not None:
            self._status_cb(status, label, music_id, difficulty)

    def request_stop(self) -> None:
        self._stop_event.set()
        self.runner.request_stop()
        self.runner.release_all()

    def is_stopped(self) -> bool:
        if self._stop_event.is_set() or self.runner.is_stopped():
            return True
        if self.driver.is_key_down(HOTKEY_STOP_CG) or self.driver.is_key_down(HOTKEY_ESC_CG):
            self.log("检测到 F9 / Esc 急停按键，立即停止连续自动 AP 脚本。", "warn")
            self.request_stop()
            return True
        return False

    def _sleep(self, seconds: float) -> bool:
        """Interruptible sleep that checks F9 / Esc every 40ms. Returns False if stopped."""
        deadline = time.perf_counter() + max(0.0, seconds)
        while time.perf_counter() < deadline:
            if self.is_stopped():
                return False
            time.sleep(min(0.04, max(0.005, deadline - time.perf_counter())))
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

    def _tap_norm(self, norm_x: float, norm_y: float, label: str = "") -> bool:
        """Tap normalized content coordinates (0..1, 0..1) via NativeTouchBridge or mouse."""
        if self.is_stopped():
            return False
        nx = max(0.01, min(0.99, float(norm_x)))
        ny = max(0.01, min(0.99, float(norm_y)))

        tap_key = f"{label}:{nx:.2f},{ny:.2f}"
        if tap_key == self._last_tap_key:
            self._same_tap_streak += 1
        else:
            self._last_tap_key = tap_key
            self._same_tap_streak = 1

        # In auto mode: prefer NativeTouchBridge; if the exact same menu tap failed twice,
        # alternate to a real CoreGraphics mouse click as self-healing fallback.
        use_mouse = self.loop_cfg.click_mode == "mouse"
        if self.loop_cfg.click_mode == "auto":
            if not self._bridge_ok or self._bridge is None:
                use_mouse = True
            elif self._same_tap_streak >= 3 and (self._same_tap_streak % 2 == 1):
                use_mouse = True

        if not use_mouse and self._bridge is not None and self._bridge_ok:
            self._bridge.send_batch([NativeTouchOp(0.0, 0, PHASE_BEGAN, nx, ny, kind="ui_tap")])
            if not self._sleep(0.065):
                self._bridge.clear_all()
                return False
            self._bridge.send_batch([NativeTouchOp(0.065, 0, PHASE_ENDED, nx, ny, kind="ui_tap")])
            return True

        # CoreGraphics mouse click fallback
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
        time.sleep(0.025)
        self.driver.send_mouse("mouse_down", px, py)
        time.sleep(0.065)
        self.driver.send_mouse("mouse_up", px, py)
        return True

    def _reset_tap_streak(self) -> None:
        self._last_tap_key = ""
        self._same_tap_streak = 0

    def _capture_and_ocr(
        self,
        crop: Optional[Tuple[float, float, float, float]] = None,
        include_offscreen: bool = False,
    ) -> Tuple[Optional[WindowRect], Optional[object], List[OCRBox]]:
        assert self._ocr is not None
        win, rgb = capture_pjsekai_content(include_offscreen=include_offscreen)
        if win is None or rgb is None:
            return None, None, []
        boxes = self._ocr.recognize_rgb(rgb, crop=crop)
        return win, rgb, boxes

    def diagnose_current_screen(self) -> SongRecognitionResult:
        """Read-only diagnostic: capture current game window and recognize song/difficulty/empty-list."""
        if not self.catalog.musics:
            self.catalog.load()
        ocr = VisionOCR()
        try:
            win, rgb = capture_pjsekai_content(include_offscreen=True)
            if win is None or rgb is None:
                return SongRecognitionResult(
                    on_song_select=False,
                    is_empty_list=False,
                    reason="未找到运行中的 Project Sekai 窗口或截屏失败",
                )
            boxes = ocr.recognize_rgb(rgb)
            return recognize_song_select(
                rgb,
                boxes,
                self.catalog,
                override_difficulty=self.loop_cfg.difficulty,
            )
        finally:
            ocr.close()

    def _prepare_chart(
        self,
        music: MusicEntry,
        difficulty: str,
    ) -> Tuple[ParsedChart, Optional[NativeTouchPlan], Optional[ContactPlan]]:
        sus_path = self.catalog.fetch_sus(music.id, difficulty)
        chart = parse_sus_file(sus_path)
        native_plan: Optional[NativeTouchPlan] = None
        fallback_plan: Optional[ContactPlan] = None

        if self._bridge_ok and self._bridge is not None:
            native_plan = build_native_touch_plan(chart, self.app_cfg)
            self.log(
                f"已预编译原生 10 指谱面: [{music.id:03d}] {music.title} ({difficulty.upper()}) "
                f"· {len(native_plan.batches)} 批 / 峰值 {native_plan.max_simultaneous_fingers} 指 / "
                f"时长 {chart.last_note_time:.1f}s",
                "ok",
            )
        else:
            fallback_plan = build_contact_plan(chart, self.app_cfg)
            self.log(
                f"已预编译回退键鼠谱面: [{music.id:03d}] {music.title} ({difficulty.upper()}) "
                f"· {len(fallback_plan.events)} 事件",
                "warn",
            )
        return chart, native_plan, fallback_plan

    def _handle_common_popups(self, boxes: Sequence[OCRBox]) -> bool:
        """Handle download / network retry / safe dismiss popups. Returns True if a popup was tapped."""
        all_text = "".join(b.text for b in boxes)

        # Safety guard: NEVER click OK/Yes on crystal/bonus refill/shop/story dialogs
        if has_dangerous_dialog(boxes):
            cancel_btn = find_button_box(boxes, ("キャンセル", "閉じる", "いいえ", "あとで"))
            if cancel_btn is not None:
                self.log(f"检测到消费/恢复/剧情弹窗，安全点击「{cancel_btn.text}」跳过。", "warn")
                self._tap_norm(cancel_btn.cx, cancel_btn.cy, label="safe_cancel")
                return True
            return False

        # Pre-live Note Speed confirmation modal (ノーツの速さ -> 決定)
        if "ノーツの速さ" in all_text or "次回から表示しない" in all_text:
            ok_btn = find_button_box(
                boxes,
                ("決定", "决定", "OK"),
                region=(0.45, 0.62, 0.78, 0.86),
            )
            if ok_btn is not None:
                self.log(f"检测到开局前「ノーツの速さ」确认弹窗，点击「{ok_btn.text}」继续进入 Live...", "info")
                self._tap_norm(ok_btn.cx, ok_btn.cy, label="note_speed_ok")
                return True

        # Download confirmation popup
        if "ダウンロード" in all_text:
            dl_btn = find_button_box(
                boxes,
                ("ダウンロード", "OK", "はい"),
                region=(0.45, 0.50, 0.90, 0.88),
            )
            if dl_btn is not None:
                self.log(f"检测到曲目数据下载提示，点击「{dl_btn.text}」...", "info")
                self._tap_norm(dl_btn.cx, dl_btn.cy, label="download_ok")
                return True

        # Network retry popup
        if "通信エラー" in all_text or "接続" in all_text or "リトライ" in all_text:
            retry_btn = find_button_box(boxes, ("リトライ", "再試行", "OK"), region=(0.35, 0.50, 0.90, 0.88))
            if retry_btn is not None:
                self.log(f"检测到网络提示，点击「{retry_btn.text}」...", "warn")
                self._tap_norm(retry_btn.cx, retry_btn.cy, label="net_retry")
                return True

        return False

    def _enter_live_from_confirm(
        self,
        decide_pos: Optional[Tuple[float, float]] = None,
        already_clicked_decide: bool = False,
    ) -> bool:
        """Click 決定 (if needed) then click ライブ開始 on Unit Confirm screen."""
        self._reset_tap_streak()
        if not already_clicked_decide and decide_pos is not None:
            self.log(f"点击「決定」({decide_pos[0]:.3f}, {decide_pos[1]:.3f}) 进入编队确认页...", "info")
            if not self._tap_norm(decide_pos[0], decide_pos[1], label="decide"):
                return False
            if not self._sleep(0.85):
                return False

        deadline = time.perf_counter() + self.loop_cfg.enter_live_timeout_s
        clicked_start = False
        start_clicked_at = 0.0
        last_decide_retry = time.perf_counter()

        while time.perf_counter() < deadline:
            if self.is_stopped():
                return False
            win, rgb, boxes = self._capture_and_ocr()
            if rgb is None:
                if not self._sleep(0.4):
                    return False
                continue

            if self._handle_common_popups(boxes):
                if not self._sleep(0.9):
                    return False
                continue

            # Look for Live Start button (PJSK 3.0+ circular ▶ icon on Unit Confirm, or legacy ライブ開始 text)
            play_target = find_unit_confirm_play_button(boxes)
            if play_target is not None:
                px, py, plabel = play_target
                if not clicked_start or (time.perf_counter() - start_clicked_at) >= 2.0:
                    self.log(
                        f"识别到编队确认页「{plabel}」({px:.3f}, {py:.3f})，启动 Live！",
                        "ok",
                    )
                    if not self._tap_norm(px, py, label="live_start"):
                        return False
                    clicked_start = True
                    start_clicked_at = time.perf_counter()
                if not self._sleep(0.6):
                    return False
                continue

            # If we already clicked ライブ開始 and it disappeared -> Live is loading!
            if clicked_start and (time.perf_counter() - start_clicked_at) >= 0.5:
                return True

            # Check if we are still stuck on Song Select (first tap on 決定 missed)
            if not clicked_start and not already_clicked_decide:
                decide_btn = find_button_box(boxes, ("決定", "决定"), region=(0.64, 0.74, 0.92, 0.90))
                if decide_btn is not None and (time.perf_counter() - last_decide_retry) >= 1.6:
                    self.log("仍在选歌页，重试点击「決定」...", "warn")
                    if not self._tap_norm(decide_btn.cx, decide_btn.cy, label="decide"):
                        return False
                    last_decide_retry = time.perf_counter()

            if not self._sleep(self.loop_cfg.poll_interval_s):
                return False

        self.log("等待「ライブ開始」进入 Live 超时。", "error")
        return False

    def _play_single_chart(
        self,
        music: MusicEntry,
        difficulty: str,
        chart: ParsedChart,
        native_plan: Optional[NativeTouchPlan],
        fallback_plan: Optional[ContactPlan],
    ) -> bool:
        """Wait for visual first note and execute the pre-compiled chart plan."""
        self._set_status("waiting", f"视觉等待首音 · {music.title}", music.id, difficulty)
        first_t, first_l, first_r, first_kind = chart.first_note_visual_info()
        first_ts = chart.first_note_approach_time_scale()
        _, extra_lead_ms = compute_adjusted_watch_y(
            self.app_cfg.visual_watch_y, self.app_cfg.judge_y, first_ts
        )

        # Re-ping & clear bridge right before waiting for first note (zero latency after anchor_ns)
        if self._bridge is not None and self._bridge_ok:
            self._bridge.clear_all()

        # Retry visual Stage 1 once if a download popup appeared during loading
        anchor_res: Optional[Tuple[int, str]] = None
        for wait_try in range(2):
            if self.is_stopped():
                return False
            anchor_res = wait_for_visual_first_note(
                self.runner,
                self.app_cfg,
                first_l,
                first_r,
                log_fn=lambda m: self.log(m, "info"),
                first_note_kind=first_kind,
                stage1_timeout_s=self.loop_cfg.live_start_timeout_s,
                stage2_timeout_s=35.0,
                first_note_time_scale=first_ts,
            )
            if anchor_res is not None or self.is_stopped():
                break
            # Stage 1/2 timed out — check if a popup (download/network) is blocking Live start
            _, rgb, boxes = self._capture_and_ocr()
            if rgb is not None and self._handle_common_popups(boxes):
                self.log("已处理加载期弹窗，重新进入视觉首音监测...", "info")
                if not self._sleep(1.0):
                    return False
                continue
            break

        if anchor_res is None:
            return False

        anchor_ns, reason = anchor_res
        eff_lead_ms = self.app_cfg.visual_trigger_lead_ms + extra_lead_ms
        chart_t = (
            first_t
            if reason == "manual_override"
            else first_t - (eff_lead_ms / 1000.0)
        )
        self._set_status("playing", f"自动 AP 演奏中 · {music.title}", music.id, difficulty)
        self.log(f"首音锁定，开始自动演奏 [{music.id:03d}] {music.title} ({difficulty.upper()})！", "ok")
        if self._clock_cb is not None:
            self._clock_cb(
                {
                    "active": True,
                    "music_id": music.id,
                    "difficulty": difficulty,
                    "anchor_perf_ns": anchor_ns,
                    "chart_time_at_anchor": chart_t,
                    "total_s": chart.last_note_time,
                }
            )

        def _on_prog(cur_s: float, disp: int, tot: int) -> None:
            if self._progress_cb is not None:
                self._progress_cb(cur_s, chart.last_note_time, disp, tot)

        try:
            if self._bridge is not None and self._bridge_ok and native_plan is not None:
                dispatched, jitter = self.runner.execute_native_plan(
                    plan=native_plan,
                    anchor_perf_ns=anchor_ns,
                    chart_time_at_anchor=chart_t,
                    lead_ms=self.app_cfg.lead_ms,
                    progress_fn=_on_prog,
                    bridge=self._bridge,
                    skip_initial_clear=True,
                )
                self.log(
                    f"演奏完成：派发 {dispatched}/{len(native_plan.batches)} 批，峰值抖动 {jitter:.2f}ms。",
                    "ok",
                )
            else:
                assert fallback_plan is not None
                win_now = find_pjsekai_window()
                win_rect = win_now.content_rect() if win_now is not None else None
                dispatched, jitter = self.runner.execute_plan(
                    plan=fallback_plan,
                    anchor_perf_ns=anchor_ns,
                    chart_time_at_anchor=chart_t,
                    lead_ms=self.app_cfg.lead_ms,
                    progress_fn=_on_prog,
                    window_rect=win_rect,
                )
                self.log(
                    f"回退键鼠演奏完成：派发 {dispatched}/{len(fallback_plan.events)} 事件，峰值抖动 {jitter:.2f}ms。",
                    "ok",
                )
        finally:
            if self._clock_cb is not None:
                self._clock_cb(None)

        return not self.is_stopped()

    def _handle_settlement(
        self,
        music: MusicEntry,
        difficulty: str,
        can_retry_again: bool,
    ) -> Tuple[str, str, str, Optional[ResultJudgmentInfo]]:
        """Navigate settlement screens until returning to Song Select or clicking もう一度.

        Returns (next_action, ap_status, detail, judgment_info):
          - next_action:   "song_select" | "retry_again" | "stopped" | "timeout"
          - ap_status:     "AP" | "NON_AP" | "UNKNOWN"
          - detail:        judgment summary string
          - judgment_info: parsed ResultJudgmentInfo (including FAST/LATE/FLICK) if observed
        """
        self._set_status("waiting", f"结算中 · {music.title}", music.id, difficulty)
        self._reset_tap_streak()
        if not self._sleep(self.loop_cfg.post_song_wait_s):
            return "stopped", "UNKNOWN", "", None

        deadline = time.perf_counter() + self.loop_cfg.settlement_timeout_s
        ap_status = "UNKNOWN"
        judgment_detail = ""
        last_jinfo: Optional[ResultJudgmentInfo] = None
        waited_for_fast_late = False
        last_action_t = time.perf_counter()
        saw_result_once = False

        while time.perf_counter() < deadline:
            if self.is_stopped():
                return "stopped", ap_status, judgment_detail, last_jinfo

            _, rgb, boxes = self._capture_and_ocr()
            if rgb is None:
                if not self._sleep(0.4):
                    return "stopped", ap_status, judgment_detail, last_jinfo
                continue

            # 1. Check if we already returned to Song Select screen
            probe = recognize_song_select(
                rgb,
                boxes,
                self.catalog,
                override_difficulty=self.loop_cfg.difficulty,
            )
            if probe.on_song_select:
                self.log("已返回选歌页面。", "ok")
                return "song_select", ap_status, judgment_detail, last_jinfo

            # 2. Check if we landed directly on Unit Confirm (after clicking もう一度)
            if find_unit_confirm_play_button(boxes) is not None and saw_result_once:
                self.log("已进入「もう一度」编队确认页。", "ok")
                return "retry_again", ap_status, judgment_detail, last_jinfo

            # 3. Record AP vs non-AP judgment counts (and FAST/LATE/FLICK) on Result Page 1
            need_fast_late = (
                ap_status == "NON_AP"
                and (last_jinfo is None or (last_jinfo.fast is None and last_jinfo.late is None))
            )
            if ap_status == "UNKNOWN" or need_fast_late:
                jinfo: ResultJudgmentInfo = parse_result_judgments(boxes)
                if jinfo.is_result_screen:
                    saw_result_once = True
                    # Preserve richer detail once FAST/LATE are captured
                    if last_jinfo is None or jinfo.fast is not None or jinfo.late is not None:
                        last_jinfo = jinfo
                        judgment_detail = jinfo.raw_summary
                    if ap_status == "UNKNOWN":
                        if jinfo.is_all_perfect is True:
                            ap_status = "AP"
                            self.log(f"结算判定识别: ★ ALL PERFECT ★ ({jinfo.raw_summary})", "ok")
                        elif jinfo.is_all_perfect is False:
                            ap_status = "NON_AP"
                            self.log(f"结算判定识别: 未达成 AP ({jinfo.raw_summary})", "warn")
                            # If FAST/LATE haven't appeared yet (e.g. still fading in), pause once before clicking 次へ
                            if jinfo.fast is None and jinfo.late is None and not waited_for_fast_late:
                                waited_for_fast_late = True
                                if not self._sleep(0.55):
                                    return "stopped", ap_status, judgment_detail, last_jinfo
                                continue
                    elif jinfo.fast is not None or jinfo.late is not None:
                        self.log(f"补充识别 FAST/LATE: ({jinfo.raw_summary})", "info")

            # 4. Guard against dangerous crystal / bonus refill / story dialogs
            if has_dangerous_dialog(boxes):
                cancel_btn = find_button_box(boxes, ("キャンセル", "閉じる", "いいえ", "あとで"))
                if cancel_btn is not None:
                    self.log(f"结算弹窗涉及恢复/消费/剧情，安全点击「{cancel_btn.text}」。", "warn")
                    self._tap_norm(cancel_btn.cx, cancel_btn.cy, label="settle_cancel")
                    last_action_t = time.perf_counter()
                    if not self._sleep(0.75):
                        return "stopped", ap_status, judgment_detail, last_jinfo
                    continue

            # 5. Check final result screen with BOTH もう一度 (Play Again) and 次へ / 楽曲選択へ (Song Select)
            again_btn = find_button_box(boxes, ("もう一度", "もう1度"), region=(0.10, 0.75, 0.78, 0.98))
            song_sel_btn = find_button_box(
                boxes,
                ("楽曲選択へ", "選曲へ", "曲選択へ", "楽曲選択"),
                region=(0.40, 0.75, 0.98, 0.98),
            )
            next_btn = find_button_box(boxes, ("次へ",), region=(0.55, 0.75, 0.98, 0.98))

            if again_btn is not None and (song_sel_btn is not None or next_btn is not None):
                saw_result_once = True
                if ap_status == "NON_AP" and can_retry_again and self.loop_cfg.retry_via_again:
                    self.log(
                        f"本局未 AP 且剩余重试次数，点击「{again_btn.text}」再来一曲！",
                        "warn",
                    )
                    self._tap_norm(again_btn.cx, again_btn.cy, label="again")
                    last_action_t = time.perf_counter()
                    if not self._sleep(1.0):
                        return "stopped", ap_status, judgment_detail, last_jinfo
                    continue
                target = song_sel_btn or next_btn
                assert target is not None
                self.log(f"结算完成，点击「{target.text}」返回选歌页...", "info")
                self._tap_norm(target.cx, target.cy, label="to_song_select")
                last_action_t = time.perf_counter()
                if not self._sleep(0.9):
                    return "stopped", ap_status, judgment_detail, last_jinfo
                continue

            # 6. Safe progression buttons on intermediate result / reward / rank-up popups
            prog_btn = (
                song_sel_btn
                or next_btn
                or find_button_box(boxes, ("閉じる", "とじる"), region=(0.20, 0.55, 0.95, 0.98))
                or find_button_box(boxes, ("スキップ", "SKIP"), region=(0.65, 0.02, 0.99, 0.98))
                or find_button_box(boxes, ("OK", "はい", "確認"), region=(0.25, 0.55, 0.90, 0.95))
            )
            if prog_btn is not None:
                saw_result_once = True
                self.log(f"结算推进：点击「{prog_btn.text}」({prog_btn.cx:.2f}, {prog_btn.cy:.2f})", "info")
                self._tap_norm(prog_btn.cx, prog_btn.cy, label=f"prog_{prog_btn.text}")
                last_action_t = time.perf_counter()
                if not self._sleep(0.75):
                    return "stopped", ap_status, judgment_detail, last_jinfo
                continue

            # 7. No button visible (animation / gauge / LIVE CLEAR / ALL PERFECT banner):
            # tap an off-center neutral spot (avoiding center event/drop reward icons
            # that open item tooltips instead of advancing) every ~1.4s.
            if (time.perf_counter() - last_action_t) >= 1.4:
                nx, ny = self.loop_cfg.neutral_skip_pos
                self._tap_norm(nx, ny, label="neutral_skip")
                last_action_t = time.perf_counter()

            if not self._sleep(self.loop_cfg.poll_interval_s):
                return "stopped", ap_status, judgment_detail, last_jinfo

        self.log(f"结算超时 ({self.loop_cfg.settlement_timeout_s:.0f}s)，未回到选歌页面。", "error")
        return "timeout", ap_status, judgment_detail, last_jinfo

    def run(self) -> AutoAPSummary:
        """Run the full automated un-AP clearing loop until the filtered list is empty."""
        t_start = time.perf_counter()
        summary = AutoAPSummary(finished_reason="unknown")

        # Permission & environment preflight
        if not self.driver.is_accessibility_trusted():
            msg = "未授予 macOS 辅助功能（Accessibility）权限，无法运行自动连打脚本。"
            self.log(msg, "error")
            summary.finished_reason = msg
            return summary

        if not _ScreenSampler().has_permission():
            msg = "未授予 macOS 录屏（Screen Recording）权限，无法识别选歌与视觉首音。"
            self.log(msg, "error")
            summary.finished_reason = msg
            return summary

        if not self.catalog.musics:
            self.log("加载日服曲库...", "info")
            self.catalog.load()

        if self.app_cfg.auto_focus_game:
            focus_pjsekai_window()
            if not self._sleep(0.35):
                summary.finished_reason = "用户取消"
                return summary

        win = find_pjsekai_window()
        if win is None:
            msg = "未检测到运行中的 Project Sekai 窗口，请先打开游戏并进入选歌页面。"
            self.log(msg, "error")
            summary.finished_reason = msg
            return summary

        if self._ensure_bridge():
            self.log("已连接 PlayTools 10 指原生触控桥，进入连续自动 AP 模式（按 F9 / Esc 随时急停）。", "ok")
        else:
            self.log(
                "⚠️ 未检测到 PlayTools 10 指原生触控桥！将回退为键鼠模式（高难谱易掉判，建议重装触控桥并直接打开游戏本体）。",
                "warn",
            )

        self._ocr = VisionOCR()
        attempts: Dict[Tuple[int, str], int] = {}
        last_tune_delta: Dict[Tuple[int, str], float] = {}
        many_streak: Dict[Tuple[int, str], Tuple[str, int]] = {}  # key -> ("late"|"fast", count)
        baseline_lead_ms = float(self.app_cfg.visual_trigger_lead_ms)
        empty_confirm_streak = 0
        level_exceed_streak = 0
        recog_fail_streak = 0

        max_level_val = parse_level_value(self.loop_cfg.max_level)
        max_level_label = format_level_value(max_level_val)
        if max_level_val > 0:
            self.log(
                f"已启用难度上限筛选：仅打 Lv.{max_level_label} 及以下的歌曲（请确保选歌页已筛选「未AP」并按「楽曲Lv.順」升序排列）。",
                "info",
            )

        # State carried over when retrying directly via もう一度 (skipping Song Select OCR)
        pending_retry: Optional[Tuple[MusicEntry, str, ParsedChart, Optional[NativeTouchPlan], Optional[ContactPlan]]] = None

        try:
            while not self.is_stopped():
                if self.loop_cfg.max_songs > 0 and summary.songs_played >= self.loop_cfg.max_songs:
                    summary.finished_reason = f"已达到设定的最大曲目数上限 ({self.loop_cfg.max_songs})"
                    self.log(summary.finished_reason, "ok")
                    break

                # --- Step 2: Recognize currently selected song on Song Select (unless retrying via もう一度) ---
                if pending_retry is not None:
                    music, difficulty, chart, native_plan, fallback_plan = pending_retry
                    pending_retry = None
                    decide_pos = None
                    already_at_confirm = True
                else:
                    self._set_status("waiting", "识别当前选中曲目...")
                    win, rgb, boxes = self._capture_and_ocr()
                    if rgb is None:
                        recog_fail_streak += 1
                        if recog_fail_streak >= 8:
                            summary.finished_reason = "连续截屏失败，停止运行"
                            self.log(summary.finished_reason, "error")
                            break
                        if not self._sleep(0.6):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    rec = recognize_song_select(
                        rgb,
                        boxes,
                        self.catalog,
                        override_difficulty=self.loop_cfg.difficulty,
                    )

                    if rec.is_empty_list:
                        empty_confirm_streak += 1
                        self.log(f"检测到列表为空 ({empty_confirm_streak}/2): {rec.reason}", "ok")
                        if empty_confirm_streak >= 2:
                            summary.finished_reason = "当前筛选的未 AP 歌曲列表已全部清空！"
                            self.log(f"🎉 {summary.finished_reason}", "ok")
                            break
                        if not self._sleep(0.85):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    empty_confirm_streak = 0

                    if not rec.on_song_select:
                        # Check if a lingering popup (e.g. mission reward / notice) is on screen
                        if self._handle_common_popups(boxes):
                            if not self._sleep(0.8):
                                summary.finished_reason = "用户停止"
                                break
                            continue
                        recog_fail_streak += 1
                        self.log(
                            f"等待选歌页面 ({recog_fail_streak}/12): {rec.reason}",
                            "warn",
                        )
                        if recog_fail_streak >= 12:
                            summary.finished_reason = "未处于选歌页面，停止运行"
                            self.log(summary.finished_reason, "error")
                            break
                        if not self._sleep(0.8):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    if rec.music is None or rec.difficulty is None:
                        recog_fail_streak += 1
                        self.log(
                            f"曲目识别重试 ({recog_fail_streak}/6): {rec.reason}",
                            "warn",
                        )
                        if recog_fail_streak >= 6:
                            summary.finished_reason = f"无法可靠识别当前选中曲目: {rec.reason}"
                            self.log(summary.finished_reason, "error")
                            break
                        if not self._sleep(0.65):
                            summary.finished_reason = "用户停止"
                            break
                        continue

                    recog_fail_streak = 0
                    music = rec.music
                    difficulty = rec.difficulty
                    decide_pos = rec.decide_pos
                    already_at_confirm = False

                    if difficulty in music.difficulties:
                        d_info = music.difficulties[difficulty]
                        lv_val = d_info.sort_level
                        lv_label = d_info.level_label
                    elif difficulty in rec.ocr_levels:
                        lv_val = parse_level_value(rec.ocr_levels[difficulty])
                        lv_label = format_level_value(lv_val)
                    else:
                        lv_val = 0.0
                        lv_label = "0"
                    self.log(
                        f"识别当前选中曲目: [{music.id:03d}] {music.title} · {difficulty.upper()} Lv.{lv_label} "
                        f"(置信度 {rec.confidence * 100:.0f}%, OCR={rec.ocr_title!r} / {rec.ocr_composer!r})",
                        "ok",
                    )

                    # Max level filter: when sorted ascending by song level, the first song is the
                    # lowest-level remaining un-AP song. If it exceeds max_level, we're done!
                    if max_level_val > 0 and lv_val > max_level_val:
                        level_exceed_streak += 1
                        self.log(
                            f"当前未 AP 最低难度曲目 Lv.{lv_label} 高于设定上限 Lv.{max_level_label} ({level_exceed_streak}/2)...",
                            "warn",
                        )
                        if level_exceed_streak >= 2:
                            summary.finished_reason = (
                                f"当前未 AP 最低难度曲目 [{music.id:03d}] {music.title} "
                                f"({difficulty.upper()} Lv.{lv_label}) 高于设定上限 Lv.{max_level_label}，连续自动 AP 已自动停止！"
                            )
                            self.log(f"🎉 {summary.finished_reason}", "ok")
                            break
                        if not self._sleep(0.65):
                            summary.finished_reason = "用户停止"
                            break
                        continue
                    level_exceed_streak = 0

                    # Guard against infinite loops on a song that repeatedly fails AP
                    key = (music.id, difficulty)
                    prev_tries = attempts.get(key, 0)
                    max_attempts = 1 + max(0, self.loop_cfg.max_retries_per_song)
                    if prev_tries >= max_attempts:
                        summary.finished_reason = (
                            f"[{music.id:03d}] {music.title} ({difficulty.upper()}) 已连续尝试 {prev_tries} 次仍留在未 AP 列表，为避免死循环已停止。"
                        )
                        self.log(summary.finished_reason, "warn")
                        break

                    # Pre-fetch & pre-compile SUS chart BEFORE entering Live
                    self._set_status("waiting", f"拉取与预编译谱面 · {music.title}", music.id, difficulty)
                    prep_ok = False
                    last_prep_exc: Optional[Exception] = None
                    for prep_try in range(2):
                        try:
                            chart, native_plan, fallback_plan = self._prepare_chart(music, difficulty)
                            prep_ok = True
                            break
                        except Exception as exc:
                            last_prep_exc = exc
                            if prep_try == 0 and not self.stop_event.is_set():
                                self.log(
                                    f"拉取谱面暂时失败 [{music.id} {difficulty}]: {exc}，4 秒后自动重试一次...",
                                    "warn",
                                )
                                if not self._sleep_or_stop(4.0):
                                    break
                    if not prep_ok:
                        if self.stop_event.is_set():
                            summary.finished_reason = "用户手动停止"
                            break
                        summary.finished_reason = f"拉取/解析谱面失败 [{music.id} {difficulty}]: {last_prep_exc}"
                        self.log(summary.finished_reason, "error")
                        break

                # Increment attempt counter
                key = (music.id, difficulty)
                attempts[key] = attempts.get(key, 0) + 1
                cur_attempt = attempts[key]
                song_t0 = time.perf_counter()

                # --- Step 3a: Enter Live (決定 -> ライブ開始) ---
                self._set_status("waiting", f"进入曲目 · {music.title}", music.id, difficulty)
                entered = self._enter_live_from_confirm(
                    decide_pos=decide_pos,
                    already_clicked_decide=already_at_confirm,
                )
                if not entered:
                    if self.is_stopped():
                        summary.finished_reason = "用户停止"
                    else:
                        summary.finished_reason = f"未能从选歌/编队页进入 Live: [{music.id}] {music.title}"
                    break

                # --- Step 3b: Wait for first note & Autoplay ---
                played = self._play_single_chart(music, difficulty, chart, native_plan, fallback_plan)
                if not played:
                    if self.is_stopped():
                        summary.finished_reason = "用户停止"
                    else:
                        summary.finished_reason = f"视觉首音同步或演奏中断: [{music.id}] {music.title}"
                    break

                # --- Step 4: Settlement -> 再来一曲 or 返回选歌 ---
                max_attempts = 1 + max(0, self.loop_cfg.max_retries_per_song)
                can_retry_again = cur_attempt < max_attempts
                next_action, ap_status, detail, jinfo = self._handle_settlement(
                    music,
                    difficulty,
                    can_retry_again=can_retry_again,
                )

                elapsed_song = time.perf_counter() - song_t0
                summary.songs_played += 1
                if ap_status == "AP":
                    summary.ap_count += 1
                    # If we tuned visual_trigger_lead_ms on a prior retry and now achieved AP, lock in the new baseline
                    if abs(self.app_cfg.visual_trigger_lead_ms - baseline_lead_ms) >= 0.1:
                        baseline_lead_ms = float(self.app_cfg.visual_trigger_lead_ms)
                        if self.loop_cfg.save_tuned_lead_on_ap:
                            save_config(self.app_cfg)
                            self.log(
                                f"自适应调参后成功 AP！已将新的 visual_trigger_lead_ms={baseline_lead_ms:.1f}ms 同步保存至 config.json。",
                                "ok",
                            )
                    last_tune_delta.pop(key, None)
                    many_streak.pop(key, None)
                elif ap_status == "NON_AP":
                    summary.non_ap_count += 1
                    if can_retry_again and self.loop_cfg.auto_tune_visual_lead:
                        # Track consecutive massive LATE / FAST streak on the same song
                        cur_dir = ""
                        if jinfo is not None:
                            la_v = int(jinfo.late or 0)
                            fa_v = int(jinfo.fast or 0)
                            nm_v = int(jinfo.great or 0) + int(jinfo.good or 0) + int(jinfo.bad or 0)
                            if jinfo.late is None and jinfo.fast == 0 and nm_v >= self.loop_cfg.many_late_threshold:
                                la_v = nm_v
                            elif jinfo.fast is None and jinfo.late == 0 and nm_v >= self.loop_cfg.many_late_threshold:
                                fa_v = nm_v
                            if la_v >= self.loop_cfg.many_late_threshold and la_v > fa_v:
                                cur_dir = "late"
                            elif fa_v >= self.loop_cfg.many_late_threshold and fa_v > la_v:
                                cur_dir = "fast"
                        if cur_dir:
                            prev_dir, prev_cnt = many_streak.get(key, ("", 0))
                            consec = (prev_cnt + 1) if prev_dir == cur_dir else 1
                            many_streak[key] = (cur_dir, consec)
                        else:
                            consec = 0
                            many_streak.pop(key, None)

                        adj = decide_retry_timing_adjustment(
                            jinfo=jinfo,
                            current_lead_ms=float(self.app_cfg.visual_trigger_lead_ms),
                            baseline_lead_ms=baseline_lead_ms,
                            last_delta_ms=last_tune_delta.get(key, 0.0),
                            many_threshold=self.loop_cfg.many_late_threshold,
                            consecutive_many_same_dir=max(1, consec),
                        )
                        if adj.adjusted:
                            self.app_cfg.visual_trigger_lead_ms = adj.new_lead_ms
                            last_tune_delta[key] = adj.delta_ms
                            self.log(f"失败自适应调参: {adj.reason}", "warn")
                        else:
                            self.log(f"失败分析: {adj.reason}", "info")
                    elif not can_retry_again and abs(self.app_cfg.visual_trigger_lead_ms - baseline_lead_ms) >= 0.1:
                        # Exhausted retries without AP: restore last known-good baseline
                        self.log(
                            f"单曲重试次数已用尽，恢复 visual_trigger_lead_ms 为基准值 {baseline_lead_ms:.1f}ms。",
                            "info",
                        )
                        self.app_cfg.visual_trigger_lead_ms = baseline_lead_ms

                summary.records.append(
                    SongPlayRecord(
                        music_id=music.id,
                        title=music.title,
                        difficulty=difficulty,
                        attempt=cur_attempt,
                        result=ap_status,
                        detail=detail,
                        elapsed_s=elapsed_song,
                    )
                )

                if next_action == "stopped":
                    summary.finished_reason = "用户停止"
                    break
                if next_action == "timeout":
                    summary.finished_reason = f"结算返回选歌页超时: [{music.id}] {music.title}"
                    break
                if next_action == "retry_again":
                    # Jump directly to Step 3a (already at Unit Confirm) with the precompiled chart!
                    pending_retry = (music, difficulty, chart, native_plan, fallback_plan)
                    continue

                # Step 5: Back on Song Select -> wait briefly for filtered list to settle, then loop to Step 2
                if not self._sleep(0.85):
                    summary.finished_reason = "用户停止"
                    break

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
