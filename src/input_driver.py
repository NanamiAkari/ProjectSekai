"""High-precision macOS CoreGraphics (ctypes) keyboard event dispatcher."""
from __future__ import annotations

import ctypes
import subprocess
import threading
import time
from typing import Callable, List, Optional, Set, Tuple

from .contact_plan import ContactPlan, KeyEvent
from .native_touch import NativeTouchBridge, NativeTouchPlan
from .playmap_gen import HOTKEY_ESC_CG, HOTKEY_STOP_CG, HOTKEY_SYNC_ALT_CG, HOTKEY_SYNC_CG, KEY_BY_NAME

# CoreGraphics constants
_kCGHIDEventTap = 0
_kCGEventSourceStateHIDSystemState = 1
_kCGEventLeftMouseDown = 1
_kCGEventLeftMouseUp = 2
_kCGEventMouseMoved = 5
_kCGEventLeftMouseDragged = 6
_kCGMouseButtonLeft = 0
_kCGMouseEventDeltaX = 4
_kCGMouseEventDeltaY = 5


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGDriver:
    """Thin ctypes wrapper around macOS CoreGraphics keyboard, mouse & key-state APIs."""

    def __init__(self) -> None:
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")

        self.cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
        self.cg.CGEventSourceCreate.restype = ctypes.c_void_p

        self.cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        self.cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p

        self.cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, _CGPoint, ctypes.c_uint32]
        self.cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p

        self.cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        self.cg.CGEventSetIntegerValueField.restype = None

        self.cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        self.cg.CGEventSetFlags.restype = None

        self.cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        self.cg.CGEventPost.restype = None

        self.cg.CGEventSourceKeyState.argtypes = [ctypes.c_int32, ctypes.c_uint16]
        self.cg.CGEventSourceKeyState.restype = ctypes.c_bool

        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFRelease.restype = None

        self.ax.AXIsProcessTrusted.argtypes = []
        self.ax.AXIsProcessTrusted.restype = ctypes.c_bool

        self._source = self.cg.CGEventSourceCreate(_kCGEventSourceStateHIDSystemState)

    def is_accessibility_trusted(self) -> bool:
        return bool(self.ax.AXIsProcessTrusted())

    def is_key_down(self, cg_code: int) -> bool:
        return bool(self.cg.CGEventSourceKeyState(_kCGEventSourceStateHIDSystemState, cg_code))

    def send_key(self, cg_code: int, is_down: bool) -> None:
        ev = self.cg.CGEventCreateKeyboardEvent(self._source, cg_code, bool(is_down))
        if ev:
            self.cg.CGEventSetFlags(ev, 0)
            self.cg.CGEventPost(_kCGHIDEventTap, ev)
            self.cf.CFRelease(ev)

    def send_mouse(self, action: str, x: float, y: float, dx: int = 0, dy: int = 0) -> None:
        if action == "mouse_move":
            ev_type = _kCGEventMouseMoved
        elif action == "mouse_down":
            ev_type = _kCGEventLeftMouseDown
        elif action == "mouse_drag":
            ev_type = _kCGEventLeftMouseDragged
        elif action == "mouse_up":
            ev_type = _kCGEventLeftMouseUp
        else:
            return
        pt = _CGPoint(float(x), float(y))
        ev = self.cg.CGEventCreateMouseEvent(self._source, ev_type, pt, _kCGMouseButtonLeft)
        if ev:
            # Never inject large synthetic deltas on mouse_move/mouse_down (causes WindowServer
            # cursor overshoot into macOS Hot Corners such as bottom-right Quick Note).
            if action == "mouse_drag" and (dx != 0 or dy != 0):
                self.cg.CGEventSetIntegerValueField(ev, _kCGMouseEventDeltaX, max(-60, min(60, int(dx))))
                self.cg.CGEventSetIntegerValueField(ev, _kCGMouseEventDeltaY, max(-60, min(60, int(dy))))
            self.cg.CGEventPost(_kCGHIDEventTap, ev)
            self.cf.CFRelease(ev)


_DRIVER: Optional[_CGDriver] = None


def get_driver() -> _CGDriver:
    global _DRIVER
    if _DRIVER is None:
        _DRIVER = _CGDriver()
    return _DRIVER


def focus_pjsekai_window() -> bool:
    """Bring the PlayCover Project Sekai window to front without needing System Events permission."""
    # Prefer `open -b` (LaunchServices) which works inside sandboxed/non-Automation .app bundles
    try:
        r = subprocess.run(
            ["open", "-b", "com.sega.pjsekai"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        if r.returncode == 0:
            return True
    except Exception:
        pass

    script = (
        'tell application "System Events"\n'
        '  set procs to (every process whose bundle identifier is "com.sega.pjsekai")\n'
        '  if (count of procs) > 0 then\n'
        '    set frontmost of item 1 of procs to true\n'
        '    return "OK"\n'
        '  end if\n'
        'end tell\n'
        'return "NOT_FOUND"\n'
    )
    try:
        out = subprocess.check_output(["osascript", "-e", script], text=True, timeout=2.0).strip()
        return out == "OK"
    except Exception:
        return False


class PlaybackRunner:
    """Executes a ContactPlan with sub-millisecond timing and guaranteed key-release safety."""

    def __init__(self, log_fn: Optional[Callable[[str], None]] = None) -> None:
        self.driver = get_driver()
        self.log = log_fn or (lambda msg: None)
        self._stop_event = threading.Event()
        self._pressed_keys: Set[int] = set()
        self._mouse_down: bool = False
        self._has_mouse_pos: bool = False
        self._last_mouse_xy: Tuple[float, float] = (0.0, 0.0)
        self._active_bridge: Optional[NativeTouchBridge] = None
        self._lock = threading.Lock()

    def request_stop(self) -> None:
        self._stop_event.set()

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def _press(self, cg_code: int) -> None:
        with self._lock:
            self._pressed_keys.add(cg_code)
        self.driver.send_key(cg_code, True)

    def _release(self, cg_code: int) -> None:
        with self._lock:
            self._pressed_keys.discard(cg_code)
        self.driver.send_key(cg_code, False)

    def _mouse_event(self, action: str, x: float, y: float) -> None:
        with self._lock:
            if self._has_mouse_pos and action == "mouse_drag":
                prev_x, prev_y = self._last_mouse_xy
                dx = int(round(x - prev_x))
                dy = int(round(y - prev_y))
            else:
                dx, dy = 0, 0
            self._last_mouse_xy = (x, y)
            self._has_mouse_pos = True
            if action == "mouse_down":
                self._mouse_down = True
            elif action == "mouse_up":
                self._mouse_down = False
        self.driver.send_mouse(action, x, y, dx=dx, dy=dy)

    def release_all(self) -> None:
        with self._lock:
            keys = list(self._pressed_keys)
            self._pressed_keys.clear()
            was_mouse_down = self._mouse_down
            self._mouse_down = False
            mx, my = self._last_mouse_xy
            bridge = self._active_bridge
        if bridge is not None:
            try:
                bridge.clear_all()
            except Exception:
                pass
        if was_mouse_down:
            try:
                self.driver.send_mouse("mouse_up", mx, my)
            except Exception:
                pass
        for cg_code in keys:
            try:
                self.driver.send_key(cg_code, False)
            except Exception:
                pass

    def wait_for_hotkey(
        self,
        trigger_cg: int = HOTKEY_SYNC_CG,
        poll_hz: float = 250.0,
    ) -> bool:
        """Block until the user presses F8 or ` (grave), or cancels with F9/Esc.

        Returns True if triggered, False if cancelled.
        """
        sleep_dt = 1.0 / poll_hz
        triggers = (trigger_cg, HOTKEY_SYNC_ALT_CG)
        # Wait for trigger keys to be released first if already held
        while not self._stop_event.is_set() and any(self.driver.is_key_down(k) for k in triggers):
            time.sleep(0.01)

        while not self._stop_event.is_set():
            if self.driver.is_key_down(HOTKEY_STOP_CG) or self.driver.is_key_down(HOTKEY_ESC_CG):
                self._stop_event.set()
                return False
            if any(self.driver.is_key_down(k) for k in triggers):
                return True
            time.sleep(sleep_dt)
        return False

    def execute_plan(
        self,
        plan: ContactPlan,
        anchor_perf_ns: int,
        chart_time_at_anchor: float,
        lead_ms: float,
        dry_run: bool = False,
        progress_fn: Optional[Callable[[float, int, int], None]] = None,
        window_rect: Optional[Tuple[int, int, int, int]] = None,
    ) -> Tuple[int, float]:
        """Run all KeyEvents relative to anchor_perf_ns.

        At `anchor_perf_ns`, the song's chart clock equals `chart_time_at_anchor`.
        Events fire at: anchor_perf_ns + (ev.time_s - chart_time_at_anchor - lead_ms/1000) * 1e9.

        Returns (dispatched_events_count, max_jitter_ms).
        """
        self._stop_event.clear()
        lead_s = lead_ms / 1000.0
        dispatched = 0
        max_jitter_ms = 0.0
        total = len(plan.events)
        last_progress_t = 0.0
        # Track actual press wall-clock time for flick keys whose scheduled DOWN was already
        # in the past at anchor (e.g. first-note flick on manual sync), so they still hold >= 55ms
        # (> PlayTools' 40ms joystick swipe delay) instead of getting truncated to <40ms.
        clamped_flick_down_ns: dict[str, int] = {}
        min_flick_hold_ns = 55_000_000

        try:
            for idx, ev in enumerate(plan.events):
                if self._stop_event.is_set():
                    break
                if self.driver.is_key_down(HOTKEY_STOP_CG) or self.driver.is_key_down(HOTKEY_ESC_CG):
                    self.log("检测到 F9/Esc 紧急停止键，立即中断演奏并松开全部按键。")
                    self._stop_event.set()
                    break

                rel_s = (ev.time_s - chart_time_at_anchor) - lead_s
                target_ns = anchor_perf_ns + int(rel_s * 1_000_000_000)

                if not dry_run and not ev.is_down and ev.kind.startswith("flick_"):
                    down_ns = clamped_flick_down_ns.get(ev.key_name)
                    if down_ns is not None:
                        min_release_ns = down_ns + min_flick_hold_ns
                        if target_ns < min_release_ns:
                            target_ns = min_release_ns

                # Hybrid wait: coarse sleep until 2.5ms before target, then tight spin-wait
                while True:
                    now_ns = time.perf_counter_ns()
                    rem_ns = target_ns - now_ns
                    if rem_ns <= 0:
                        break
                    if rem_ns > 4_000_000:  # > 4ms
                        if self._stop_event.is_set():
                            break
                        if self.driver.is_key_down(HOTKEY_STOP_CG) or self.driver.is_key_down(HOTKEY_ESC_CG):
                            self._stop_event.set()
                            break
                        time.sleep(min(0.015, (rem_ns - 2_500_000) / 1_000_000_000))
                    else:
                        # Tight spin for last ~2.5ms for sub-millisecond accuracy
                        pass

                if self._stop_event.is_set():
                    break

                fire_ns = time.perf_counter_ns()
                jitter_ms = abs(fire_ns - target_ns) / 1_000_000.0
                # Ignore initial catch-up jitter on events that were already slightly in the past at anchor
                if idx > 3 and jitter_ms > max_jitter_ms:
                    max_jitter_ms = jitter_ms

                if not dry_run and ev.kind.startswith("flick_"):
                    if ev.is_down:
                        if fire_ns - target_ns > 5_000_000:
                            clamped_flick_down_ns[ev.key_name] = fire_ns
                    else:
                        clamped_flick_down_ns.pop(ev.key_name, None)

                if ev.key_name == "MOUSE":
                    if not dry_run and window_rect is not None and ev.norm_x >= 0.0 and ev.norm_y >= 0.0:
                        cx, cy, cw, ch = window_rect
                        px = cx + ev.norm_x * cw
                        py = cy + ev.norm_y * ch
                        self._mouse_event(ev.kind, px, py)
                else:
                    spec = KEY_BY_NAME.get(ev.key_name)
                    if spec is not None and not dry_run:
                        if ev.is_down:
                            self._press(spec.cg_code)
                        else:
                            self._release(spec.cg_code)
                dispatched += 1

                if progress_fn is not None and (fire_ns - last_progress_t) > 150_000_000:
                    last_progress_t = fire_ns
                    progress_fn(ev.time_s, dispatched, total)

        finally:
            self.release_all()

        return dispatched, max_jitter_ms

    def execute_native_plan(
        self,
        plan: NativeTouchPlan,
        anchor_perf_ns: int,
        chart_time_at_anchor: float,
        lead_ms: float,
        dry_run: bool = False,
        progress_fn: Optional[Callable[[float, int, int], None]] = None,
        bridge: Optional[NativeTouchBridge] = None,
        skip_initial_clear: bool = False,
    ) -> Tuple[int, float]:
        """Dispatch a NativeTouchPlan over localhost UDP to the modified PlayTools.framework bridge."""
        self._stop_event.clear()
        lead_s = lead_ms / 1000.0
        dispatched = 0
        max_jitter_ms = 0.0
        total = len(plan.batches)
        last_progress_t = 0.0

        owns_bridge = bridge is None and not dry_run
        active_bridge = bridge if bridge is not None else (None if dry_run else NativeTouchBridge())
        with self._lock:
            self._active_bridge = active_bridge

        try:
            if active_bridge is not None and not dry_run and not skip_initial_clear:
                active_bridge.clear_all()

            for idx, batch in enumerate(plan.batches):
                if self._stop_event.is_set():
                    break
                if self.driver.is_key_down(HOTKEY_STOP_CG) or self.driver.is_key_down(HOTKEY_ESC_CG):
                    self.log("检测到 F9/Esc 紧急停止键，立即中断演奏并清空全部触点。")
                    self._stop_event.set()
                    break

                rel_s = (batch.time_s - chart_time_at_anchor) - lead_s
                target_ns = anchor_perf_ns + int(rel_s * 1_000_000_000)

                while True:
                    now_ns = time.perf_counter_ns()
                    rem_ns = target_ns - now_ns
                    if rem_ns <= 0:
                        break
                    if rem_ns > 4_000_000:
                        if self._stop_event.is_set():
                            break
                        if self.driver.is_key_down(HOTKEY_STOP_CG) or self.driver.is_key_down(HOTKEY_ESC_CG):
                            self._stop_event.set()
                            break
                        time.sleep(min(0.015, (rem_ns - 2_500_000) / 1_000_000_000))

                if self._stop_event.is_set():
                    break

                fire_ns = time.perf_counter_ns()
                jitter_ms = abs(fire_ns - target_ns) / 1_000_000.0
                if idx > 3 and jitter_ms > max_jitter_ms:
                    max_jitter_ms = jitter_ms

                if active_bridge is not None and not dry_run:
                    active_bridge.send_batch(batch.ops)
                dispatched += 1

                if progress_fn is not None and (fire_ns - last_progress_t) > 150_000_000:
                    last_progress_t = fire_ns
                    progress_fn(batch.time_s, dispatched, total)
        finally:
            self.release_all()
            with self._lock:
                self._active_bridge = None
            if owns_bridge and active_bridge is not None:
                active_bridge.close()

        return dispatched, max_jitter_ms
