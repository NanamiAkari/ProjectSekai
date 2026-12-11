"""Window locator and two-stage CoreGraphics ROI visual first-note detector."""
from __future__ import annotations

import ctypes
import math
import subprocess
import time
import unicodedata
from dataclasses import dataclass
from typing import Callable, Optional, Set, Tuple

import numpy as np

from .config import AppConfig
from .input_driver import PlaybackRunner, focus_pjsekai_window, get_driver
from .playmap_gen import HOTKEY_ESC_CG, HOTKEY_STOP_CG, HOTKEY_SYNC_ALT_CG, HOTKEY_SYNC_CG

# Official Project Sekai / sonolus-pjsekai-engine 3D highway camera constants (Initialization.ts & note.ts):
#   vanishing point (approach=0): y_norm = -1.15875 * (47 / 1176) ≈ -0.04631
#   note sprite half-height: note.h = 75 / 850 / 2 ≈ 0.04412; effective bright leading edge ≈ 0.036.
PJSK_VANISH_Y = -1.15875 * (47.0 / 1176.0)
PJSK_NOTE_EDGE_H = 0.036
_PJSK_APPROACH_K = 45.0 * math.log(1.06)


def compute_adjusted_watch_y(
    base_watch_y: float,
    judge_y: float,
    time_scale: float,
    h_eff: float = PJSK_NOTE_EDGE_H,
) -> Tuple[float, float]:
    """Adjust `visual_watch_y` for non-1.0 #TIL opening scroll speed so the first note crosses
    the watch strip at the EXACT same real time before `first_t` as a 1.0x chart — completely
    independent of the player's in-game note speed!

    Derivation from official PJSK approach(u) = 1.06^(45 * u) where u = -scaled_dt / note.duration:
      At 1.0x, the note's bright leading edge hits base_watch_y at approach_center_1 = approach(base_watch_y)/(1+h_eff).
      At scroll speed `s`, at the EXACT same real time dt before first_t, u_s = s * u_1, so
        approach_center_s = approach_center_1 ** s
        y_adj = y_vanish + (judge_y - y_vanish) * (approach_center_s * (1 + h_eff))
    Both `note.duration` (note speed) and screen-capture pipeline latency cancel out identically!

    Returns (effective_watch_y, residual_extra_lead_ms). For all practical speeds (0.35 <= s <= 3.5),
    y_adj stays strictly inside [0.35, judge_y - 0.030] and residual_extra_lead_ms == 0.0.
    """
    if abs(time_scale - 1.0) <= 1e-3 or time_scale <= 0.0 or base_watch_y >= judge_y:
        return base_watch_y, 0.0

    span_y = max(0.05, judge_y - PJSK_VANISH_Y)
    a_edge_1 = max(0.05, min(0.9999, (base_watch_y - PJSK_VANISH_Y) / span_y))
    a_center_1 = max(0.05, min(0.9999, a_edge_1 / (1.0 + h_eff)))
    a_center_s = a_center_1 ** time_scale
    a_edge_s = a_center_s * (1.0 + h_eff)
    y_raw = PJSK_VANISH_Y + span_y * a_edge_s

    y_min = 0.35
    y_max = max(y_min, judge_y - 0.030)
    y_adj = max(y_min, min(y_max, y_raw))

    extra_lead_ms = 0.0
    if abs(y_adj - y_raw) > 1e-4:
        # Extreme slow/fast speed hit the visual clamp: estimate residual travel-time difference
        # at a typical 10.7 noteSpeed (note.duration ≈ 0.52s).
        a_edge_act = max(0.05, min(0.9999, (y_adj - PJSK_VANISH_Y) / span_y))
        a_center_act = max(0.05, min(0.9999, a_edge_act / (1.0 + h_eff)))
        u_target = math.log(a_center_1) / _PJSK_APPROACH_K
        u_actual_1x = (math.log(a_center_act) / _PJSK_APPROACH_K) / time_scale
        # Positive extra_lead_ms means the note arrives at y_adj EARLIER than at 1.0x -> subtract more from first_t
        extra_lead_ms = ((-u_actual_1x) - (-u_target)) * 520.0

    return y_adj, extra_lead_ms

_kCFStringEncodingUTF8 = 0x08000100
_kCFNumberSInt64Type = 4
_kCFNumberFloat64Type = 6
_kCGWindowListOptionOnScreenOnly = 1 << 0
_kCGWindowListExcludeDesktopElements = 1 << 4


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


@dataclass
class WindowRect:
    x: int
    y: int
    width: int
    height: int
    window_id: int = 0
    pid: int = 0

    def content_rect(self, titlebar_height: int = 28) -> Tuple[int, int, int, int]:
        """Return (x, y, w, h) excluding the standard macOS window title bar."""
        th = titlebar_height if self.height > 400 else 0
        return self.x, self.y + th, self.width, max(1, self.height - th)


class _WindowQuery:
    """Fast, permission-free CoreGraphics window lookup via CGWindowListCopyWindowInfo."""

    def __init__(self) -> None:
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        self.cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        self.cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p

        self.cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        self.cf.CFArrayGetCount.restype = ctypes.c_long
        self.cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        self.cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        self.cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        self.cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self.cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        self.cf.CFStringGetCString.restype = ctypes.c_bool
        self.cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        self.cf.CFNumberGetValue.restype = ctypes.c_bool
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFRelease.restype = None

        self._k_owner = self._cfstr("kCGWindowOwnerName")
        self._k_pid = self._cfstr("kCGWindowOwnerPID")
        self._k_num = self._cfstr("kCGWindowNumber")
        self._k_layer = self._cfstr("kCGWindowLayer")
        self._k_bounds = self._cfstr("kCGWindowBounds")
        self._k_x = self._cfstr("X")
        self._k_y = self._cfstr("Y")
        self._k_w = self._cfstr("Width")
        self._k_h = self._cfstr("Height")

    def _cfstr(self, s: str) -> ctypes.c_void_p:
        return self.cf.CFStringCreateWithCString(None, s.encode("utf-8"), _kCFStringEncodingUTF8)

    def _read_str(self, v: ctypes.c_void_p) -> str:
        if not v:
            return ""
        buf = ctypes.create_string_buffer(256)
        if self.cf.CFStringGetCString(v, buf, 256, _kCFStringEncodingUTF8):
            return unicodedata.normalize("NFC", buf.value.decode("utf-8", errors="ignore"))
        return ""

    def _read_int(self, v: ctypes.c_void_p) -> int:
        if not v:
            return 0
        out = ctypes.c_int64(0)
        self.cf.CFNumberGetValue(v, _kCFNumberSInt64Type, ctypes.byref(out))
        return int(out.value)

    def _read_float(self, v: ctypes.c_void_p) -> float:
        if not v:
            return 0.0
        out = ctypes.c_double(0.0)
        self.cf.CFNumberGetValue(v, _kCFNumberFloat64Type, ctypes.byref(out))
        return float(out.value)

    def find_pjsekai(self, include_offscreen: bool = False) -> Optional[WindowRect]:
        target_pids: Set[int] = set()
        try:
            out = subprocess.check_output(["pgrep", "-f", "com.sega.pjsekai"], text=True, timeout=1.0)
            for line in out.splitlines():
                if line.strip().isdigit():
                    target_pids.add(int(line.strip()))
        except Exception:
            pass

        opts = _kCGWindowListExcludeDesktopElements
        if not include_offscreen:
            opts |= _kCGWindowListOptionOnScreenOnly
        arr = self.cg.CGWindowListCopyWindowInfo(opts, 0)
        if not arr:
            return None
        try:
            best: Optional[WindowRect] = None
            count = self.cf.CFArrayGetCount(arr)
            for i in range(count):
                d = self.cf.CFArrayGetValueAtIndex(arr, i)
                layer = self._read_int(self.cf.CFDictionaryGetValue(d, self._k_layer))
                if layer != 0:
                    continue
                pid = self._read_int(self.cf.CFDictionaryGetValue(d, self._k_pid))
                owner = self._read_str(self.cf.CFDictionaryGetValue(d, self._k_owner))
                is_match = (pid in target_pids) or any(
                    tok in owner.lower() for tok in ("プロセカ", "colorful stage", "pjsekai", "project sekai")
                )
                if not is_match:
                    continue
                b = self.cf.CFDictionaryGetValue(d, self._k_bounds)
                if not b:
                    continue
                x = int(round(self._read_float(self.cf.CFDictionaryGetValue(b, self._k_x))))
                y = int(round(self._read_float(self.cf.CFDictionaryGetValue(b, self._k_y))))
                w = int(round(self._read_float(self.cf.CFDictionaryGetValue(b, self._k_w))))
                h = int(round(self._read_float(self.cf.CFDictionaryGetValue(b, self._k_h))))
                wid = self._read_int(self.cf.CFDictionaryGetValue(d, self._k_num))
                if w > 200 and h > 150:
                    cand = WindowRect(x=x, y=y, width=w, height=h, window_id=wid, pid=pid)
                    if best is None or (cand.width * cand.height > best.width * best.height):
                        best = cand
            return best
        finally:
            self.cf.CFRelease(arr)


_WIN_QUERY: Optional[_WindowQuery] = None


def find_pjsekai_window(include_offscreen: bool = False) -> Optional[WindowRect]:
    """Locate the running PlayCover Project Sekai window via CoreGraphics."""
    global _WIN_QUERY
    if _WIN_QUERY is None:
        _WIN_QUERY = _WindowQuery()
    return _WIN_QUERY.find_pjsekai(include_offscreen=include_offscreen)


class _ScreenSampler:
    """Captures a screen rectangle directly via CoreGraphics CGDisplayCreateImageForRect."""

    def __init__(self) -> None:
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        self.cg.CGMainDisplayID.argtypes = []
        self.cg.CGMainDisplayID.restype = ctypes.c_uint32

        self.cg.CGGetDisplaysWithRect.argtypes = [
            _CGRect,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self.cg.CGGetDisplaysWithRect.restype = ctypes.c_int32

        self.cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        self.cg.CGDisplayBounds.restype = _CGRect

        self.cg.CGDisplayCreateImageForRect.argtypes = [ctypes.c_uint32, _CGRect]
        self.cg.CGDisplayCreateImageForRect.restype = ctypes.c_void_p

        self.cg.CGImageGetWidth.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetWidth.restype = ctypes.c_size_t
        self.cg.CGImageGetHeight.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetHeight.restype = ctypes.c_size_t
        self.cg.CGImageGetBytesPerRow.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetBytesPerRow.restype = ctypes.c_size_t
        self.cg.CGImageGetBitsPerPixel.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetBitsPerPixel.restype = ctypes.c_size_t
        self.cg.CGImageGetBitsPerComponent.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetBitsPerComponent.restype = ctypes.c_size_t
        self.cg.CGImageGetDataProvider.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetDataProvider.restype = ctypes.c_void_p
        self.cg.CGImageRelease.argtypes = [ctypes.c_void_p]
        self.cg.CGImageRelease.restype = None

        self.cg.CGDataProviderCopyData.argtypes = [ctypes.c_void_p]
        self.cg.CGDataProviderCopyData.restype = ctypes.c_void_p

        self.cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetLength.restype = ctypes.c_long
        self.cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_uint8)
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFRelease.restype = None

        self.cg.CGPreflightScreenCaptureAccess.argtypes = []
        self.cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool

        self.display_id = self.cg.CGMainDisplayID()

    def _resolve_display_rect(self, x: float, y: float, w: float, h: float) -> Tuple[int, _CGRect]:
        global_rect = _CGRect(_CGPoint(x, y), _CGSize(max(4.0, w), max(4.0, h)))
        disp = ctypes.c_uint32(self.display_id)
        count = ctypes.c_uint32(0)
        err = self.cg.CGGetDisplaysWithRect(global_rect, 1, ctypes.byref(disp), ctypes.byref(count))
        did = int(disp.value) if (err == 0 and count.value > 0) else int(self.display_id)
        bounds = self.cg.CGDisplayBounds(did)
        local_rect = _CGRect(
            _CGPoint(x - bounds.origin.x, y - bounds.origin.y),
            _CGSize(max(4.0, w), max(4.0, h)),
        )
        return did, local_rect

    def has_permission(self) -> bool:
        return bool(self.cg.CGPreflightScreenCaptureAccess())

    def grab_rgb(self, x: float, y: float, w: float, h: float) -> Optional[np.ndarray]:
        did, rect = self._resolve_display_rect(x, y, w, h)
        img = self.cg.CGDisplayCreateImageForRect(did, rect)
        if not img:
            return None
        try:
            iw = int(self.cg.CGImageGetWidth(img))
            ih = int(self.cg.CGImageGetHeight(img))
            bpr = int(self.cg.CGImageGetBytesPerRow(img))
            bpp = int(self.cg.CGImageGetBitsPerPixel(img))
            bpc = int(self.cg.CGImageGetBitsPerComponent(img))
            prov = self.cg.CGImageGetDataProvider(img)
            if not prov or iw <= 0 or ih <= 0 or bpr <= 0:
                return None
            cf_data = self.cg.CGDataProviderCopyData(prov)
            if not cf_data:
                return None
            try:
                length = int(self.cf.CFDataGetLength(cf_data))
                ptr = self.cf.CFDataGetBytePtr(cf_data)
                expected = ih * bpr
                if not ptr or length < expected:
                    return None
                # Apple Silicon IOSurface/CFData buffers are 16KB page-aligned, so
                # `length` is often larger than `ih * bpr`; slice to exact byte size.
                buf = ctypes.string_at(ptr, expected)
                raw = np.frombuffer(buf, dtype=np.uint8).reshape((ih, bpr))
                bytes_per_px = max(1, bpp // 8)
                row_bytes = iw * bytes_per_px
                if row_bytes > bpr:
                    return None
                if bpp == 32 and bpc == 8:
                    bgra = raw[:, :row_bytes].reshape((ih, iw, 4))
                    return bgra[:, :, [2, 1, 0]].astype(np.float32)
                if bpp == 64 and bpc == 16:
                    rgba16 = np.frombuffer(
                        np.ascontiguousarray(raw[:, :row_bytes]), dtype=np.uint16
                    ).reshape((ih, iw, 4))
                    return rgba16[:, :, :3].astype(np.float32) / 257.0
                return None
            finally:
                self.cf.CFRelease(cf_data)
        finally:
            self.cg.CGImageRelease(img)


def wait_for_visual_first_note(
    runner: PlaybackRunner,
    cfg: AppConfig,
    first_left_lane: float,
    first_right_lane: float,
    log_fn: Optional[Callable[[str], None]] = None,
    first_note_kind: str = "tap",
    stage1_timeout_s: Optional[float] = None,
    stage2_timeout_s: Optional[float] = None,
    first_note_time_scale: float = 1.0,
) -> Optional[Tuple[int, str]]:
    """Two-stage visual first-note trigger:

    Stage 1: Wait until the game enters the dark, settled Live lane (ignoring song select,
             loading black screens, fade-in transitions, and window switches).
    Stage 2: Watch the first note's lane strip at speed-adapted `visual_watch_y` while cross-checking
             a lower reference strip below the judgment line to reject full-screen flashes.

    Also listens for F8 / ` (grave) as instant manual override and F9 / Esc to cancel.
    """
    log = log_fn or (lambda m: None)
    sampler = _ScreenSampler()
    driver = get_driver()

    if not sampler.has_permission():
        log("未检测到 macOS 录屏权限，无法使用视觉首音捕获；请改用 F8/` 手动同步或在系统设置中授权录屏。")
        return None

    win = find_pjsekai_window()
    if win is None:
        log("未找到运行中的 Project Sekai (com.sega.pjsekai) 窗口，请先打开游戏。")
        return None

    if cfg.auto_focus_game:
        focus_pjsekai_window()
        time.sleep(0.15)
        win = find_pjsekai_window() or win

    eff_watch_y, extra_lead_ms = compute_adjusted_watch_y(
        cfg.visual_watch_y, cfg.judge_y, first_note_time_scale
    )

    cx, cy, cw, ch = win.content_rect()
    lane_span = cfg.lane_right - cfg.lane_left
    x0_norm = cfg.lane_left + (first_left_lane / 12.0) * lane_span
    x1_norm = cfg.lane_left + (first_right_lane / 12.0) * lane_span
    # Account for Project Sekai's exact 3D highway perspective narrowing at eff_watch_y
    # (from perspectiveLayout + Initialization.ts: horizontal width scales linearly with approach(y)).
    if eff_watch_y < cfg.judge_y:
        persp = max(
            0.35,
            min(1.0, (eff_watch_y - PJSK_VANISH_Y) / max(0.05, cfg.judge_y - PJSK_VANISH_Y)),
        )
        x0_norm = 0.5 + (x0_norm - 0.5) * persp
        x1_norm = 0.5 + (x1_norm - 0.5) * persp
    # Slightly inset horizontally to stay solidly inside the note body
    pad = (x1_norm - x0_norm) * 0.15
    roi_x = cx + (x0_norm + pad) * cw
    roi_w = max(18.0, (x1_norm - x0_norm - 2 * pad) * cw)

    # Capture a single vertical band covering both eff_watch_y (top) and below-judgment ref_y (bottom)
    watch_y_px = cy + eff_watch_y * ch
    ref_y_norm = min(0.95, cfg.judge_y + 0.085)
    ref_y_px = cy + ref_y_norm * ch
    band_y = watch_y_px - 6.0
    band_h = max(24.0, (ref_y_px + 6.0) - band_y)

    ts_note = ""
    if abs(first_note_time_scale - 1.0) > 1e-3:
        extra_str = f"，残余提前补偿 {extra_lead_ms:+.1f}ms" if abs(extra_lead_ms) >= 0.5 else ""
        ts_note = (
            f"（检测到开头变速 ×{first_note_time_scale:.2f}，监测线自适应 "
            f"y={cfg.visual_watch_y:.3f} → {eff_watch_y:.3f}{extra_str}）"
        )
    log(
        f"视觉监测已就绪：窗口 {cw}x{ch}，监测首音轨 [{first_left_lane:.0f},{first_right_lane:.0f}] "
        f"区域 ({int(roi_x)},{int(watch_y_px)},{int(roi_w)}x12){ts_note}。请进入曲目（等待进入 Live 暗色轨道后自动锁基线），按 F8/` 可手动触发，F9/Esc 取消。"
    )

    def _split_bands(frame: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        h = frame.shape[0]
        strip_h = max(4, min(h // 4, int(round(h * (12.0 / band_h)))))
        return frame[:strip_h, :, :], frame[h - strip_h :, :, :]

    def _check_hotkeys() -> Optional[str]:
        if driver.is_key_down(HOTKEY_STOP_CG) or driver.is_key_down(HOTKEY_ESC_CG):
            runner.request_stop()
            return "stop"
        if driver.is_key_down(HOTKEY_SYNC_CG) or driver.is_key_down(HOTKEY_SYNC_ALT_CG):
            return "manual"
        return None

    # --- Stage 1: Wait for a stable, dark Live highway before arming trigger ---
    stable_frames = []
    prev_watch: Optional[np.ndarray] = None
    stable_since = 0.0
    logged_waiting_live = False
    stage1_start = time.perf_counter()

    while not runner.is_stopped():
        if stage1_timeout_s is not None and (time.perf_counter() - stage1_start) >= stage1_timeout_s:
            log(f"等待进入 Live 暗色轨道超时 ({stage1_timeout_s:.0f}s)。")
            return None
        hk = _check_hotkeys()
        if hk == "stop":
            return None
        if hk == "manual":
            return time.perf_counter_ns(), "manual_override"

        frame = sampler.grab_rgb(roi_x, band_y, roi_w, band_h)
        if frame is None:
            time.sleep(0.02)
            continue

        watch_strip, ref_strip = _split_bands(frame)
        luma = float(watch_strip.mean())
        # Live highway is dark (typically luma 12..58) and shows the white top-right Pause circle;
        # song-select & loading screens are brighter (>70) or lack the Pause icon.
        pause_f = sampler.grab_rgb(cx + 0.945 * cw, cy + 0.070 * ch, 24.0, 24.0)
        pause_luma = float(pause_f.mean()) if pause_f is not None else 0.0
        in_live_luma = (7.0 <= luma <= 65.0) and (pause_luma >= 145.0)

        if prev_watch is not None and prev_watch.shape == watch_strip.shape:
            motion = float(np.abs(watch_strip - prev_watch).mean())
        else:
            motion = 999.0
        prev_watch = watch_strip

        if in_live_luma and motion < 3.5:
            if not stable_frames:
                stable_since = time.perf_counter()
            if not stable_frames or frame.shape == stable_frames[0].shape:
                stable_frames.append(frame)
            if len(stable_frames) >= 8 and (time.perf_counter() - stable_since) >= 0.30:
                break
        else:
            stable_frames.clear()
            if not logged_waiting_live and not in_live_luma:
                log(f"等待进入 Live 暗色轨道（当前监测区亮度 {luma:.0f}，进入曲目后将自动锁定基线）...")
                logged_waiting_live = True

    if runner.is_stopped() or not stable_frames:
        return None

    base_full = np.median(np.stack(stable_frames[-8:], axis=0), axis=0)
    base_watch, base_ref = _split_bands(base_full)
    base_luma = float(base_watch.mean())
    raw_threshold = float(cfg.visual_diff_threshold)
    # Green slide starts, pink flicks, and thin traces have lower luminance contrast than
    # bright white/cyan taps; adapt threshold so opening notes are never skipped.
    if first_note_kind == "trace":
        threshold = min(raw_threshold, 52.0)
    elif first_note_kind in ("slide", "flick"):
        threshold = min(raw_threshold, 75.0)
    else:
        threshold = raw_threshold

    log(
        f"已进入 Live 轨道并锁定基准（基线亮度 {base_luma:.1f}，首音类型 {first_note_kind}，阈值 {threshold:.0f}），正在高速等待第一颗音符进入监测线..."
    )

    # --- Stage 2: High-speed first-note detection ---
    prev_ns = time.perf_counter_ns()
    stage2_start = time.perf_counter()
    while not runner.is_stopped():
        if stage2_timeout_s is not None and (time.perf_counter() - stage2_start) >= stage2_timeout_s:
            log(f"等待第一颗音符进入监测线超时 ({stage2_timeout_s:.0f}s)。")
            return None
        hk = _check_hotkeys()
        if hk == "stop":
            return None
        if hk == "manual":
            return time.perf_counter_ns(), "manual_override"

        t_before = time.perf_counter_ns()
        frame = sampler.grab_rgb(roi_x, band_y, roi_w, band_h)
        t_after = time.perf_counter_ns()
        mid_ns = (t_before + t_after) // 2

        if frame is not None and frame.shape == base_full.shape:
            watch_strip, ref_strip = _split_bands(frame)
            diff_w = float(np.abs(watch_strip - base_watch).mean())
            luma_rise = float(watch_strip.mean()) - base_luma
            diff_ref = float(np.abs(ref_strip - base_ref).mean())

            # Note entering watch strip brightens watch_strip strongly without a matching
            # full-screen flash/cut on the lower reference strip.
            if (
                diff_w >= threshold
                and luma_rise >= threshold * 0.35
                and diff_w > diff_ref * 1.45 + 6.0
            ):
                # Interpolate slightly toward previous frame to reduce ~23ms frame quantization
                trigger_ns = (prev_ns + mid_ns) // 2 if (mid_ns - prev_ns) < 40_000_000 else mid_ns
                log(
                    f"视觉捕获首音进入监测线 (diff={diff_w:.1f}, +luma={luma_rise:.1f}, ref={diff_ref:.1f})，启动演奏时钟！"
                )
                return trigger_ns, "visual"

            # If the whole screen suddenly changed (e.g. pause / restart / song exit), re-adapt smoothly
            if diff_ref > 35.0 and diff_w > 35.0:
                base_watch = watch_strip
                base_ref = ref_strip
                base_luma = float(base_watch.mean())
            else:
                # Gentle EMA adaptation for subtle 2DMV/3DMV lighting
                base_watch = base_watch * 0.95 + watch_strip * 0.05
                base_ref = base_ref * 0.95 + ref_strip * 0.05
                base_luma = float(base_watch.mean())

        prev_ns = mid_ns

    return None
