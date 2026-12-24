"""Native 10-finger UITouch multi-touch bridge client and chart planner for modified PlayTools.framework."""
from __future__ import annotations

import math
import socket
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .config import AppConfig
from .sus_parser import ParsedChart, SlideNote, TapNote, _TickToTime

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 27182
BRIDGE_MAGIC = 0x544D4A50  # "PJMT" little-endian

CMD_PING = 0
CMD_BATCH = 1
CMD_CLEAR = 2

PHASE_BEGAN = 0
PHASE_MOVED = 1
PHASE_STATIONARY = 2
PHASE_ENDED = 3
PHASE_CANCELLED = 4

MAX_FINGERS = 10
MAX_OPS_PER_BATCH = 16


@dataclass
class NativeTouchOp:
    time_s: float
    finger_id: int
    phase: int  # PHASE_*
    norm_x: float
    norm_y: float
    priority: int = 1  # 0=ENDED, 1=BEGAN, 2=MOVED
    note_id: int = -1
    kind: str = ""


@dataclass
class NativeTouchBatch:
    time_s: float
    ops: List[NativeTouchOp]


@dataclass
class NativeTouchPlan:
    batches: List[NativeTouchBatch]
    first_note_time: float
    last_note_time: float
    total_taps: int
    total_flicks: int
    total_slides: int
    total_ops: int
    max_simultaneous_fingers: int
    warnings: List[str] = field(default_factory=list)


class NativeTouchBridge:
    """Zero-allocation localhost UDP client for the PlayTools.framework multi-touch bridge."""

    def __init__(self, host: str = BRIDGE_HOST, port: int = BRIDGE_PORT) -> None:
        self.host = host
        self.port = port
        self._addr = (host, port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._seq = 0

    def ping(self, timeout: float = 0.25) -> Optional[Dict[str, float]]:
        """Check whether the modified PlayTools.framework bridge is active in the running game."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            pkt = struct.pack("<IBBH", BRIDGE_MAGIC, CMD_PING, 0, 1)
            for _ in range(2):
                s.sendto(pkt, self._addr)
                try:
                    data, _ = s.recvfrom(256)
                except socket.timeout:
                    continue
                text = data.decode("utf-8", errors="ignore").strip()
                if text.startswith("PJSK_BRIDGE_OK"):
                    parts = text.split()
                    win_w = float(parts[1]) if len(parts) > 1 else 0.0
                    win_h = float(parts[2]) if len(parts) > 2 else 0.0
                    active = int(parts[3]) if len(parts) > 3 else 0
                    batches = int(parts[4]) if len(parts) > 4 else 0
                    ops = int(parts[5]) if len(parts) > 5 else 0
                    return {
                        "win_w": win_w,
                        "win_h": win_h,
                        "active": active,
                        "batches": batches,
                        "ops": ops,
                    }
        except OSError:
            return None
        finally:
            s.close()
        return None

    def send_batch(self, ops: List[NativeTouchOp]) -> None:
        if not ops:
            return
        # Split if ever > MAX_OPS_PER_BATCH (cannot exceed MAX_FINGERS in practice)
        for i in range(0, len(ops), MAX_OPS_PER_BATCH):
            chunk = ops[i : i + MAX_OPS_PER_BATCH]
            self._seq = (self._seq + 1) & 0xFFFF
            buf = bytearray(struct.pack("<IBBH", BRIDGE_MAGIC, CMD_BATCH, len(chunk), self._seq))
            for op in chunk:
                buf.extend(
                    struct.pack(
                        "<BBHff",
                        int(op.finger_id) & 0xFF,
                        int(op.phase) & 0xFF,
                        0,
                        float(op.norm_x),
                        float(op.norm_y),
                    )
                )
            self._sock.sendto(buf, self._addr)

    def clear_all(self) -> None:
        self._seq = (self._seq + 1) & 0xFFFF
        pkt = struct.pack("<IBBH", BRIDGE_MAGIC, CMD_CLEAR, 0, self._seq)
        try:
            self._sock.sendto(pkt, self._addr)
        except OSError:
            pass

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class _FingerPool:
    """Interval allocator for 10 true independent iOS UITouch fingers (0..9)."""

    def __init__(self, count: int = MAX_FINGERS) -> None:
        self.count = count
        self.slots: List[List[Tuple[float, float]]] = [[] for _ in range(count)]

    def _is_free(self, fid: int, start: float, end: float, gap: float) -> bool:
        for s, e in self.slots[fid]:
            if not (end + gap <= s or start >= e + gap):
                return False
        return True

    def allocate(self, start: float, end: float, gap: float = 0.016) -> Optional[int]:
        # Prefer least-loaded free finger to evenly rotate slots
        best_fid: Optional[int] = None
        best_load = 10**9
        for fid in range(self.count):
            if self._is_free(fid, start, end, gap):
                load = len(self.slots[fid])
                if load < best_load:
                    best_load = load
                    best_fid = fid
        if best_fid is not None:
            self.slots[best_fid].append((start, end))
            return best_fid
        return None

    def allocate_relaxed(self, start: float, end: float) -> Optional[int]:
        """Packed allocation for primary slides: reuses highest-loaded free fingers (with >= 40ms
        preferred inter-slide gap, relaxing to 18ms / 8ms / 2ms when saturated) instead of
        round-robin spraying sequential short slides across all 10 fingers (which previously
        fragmented all 10 slots on 0499_append 65.7..68.2s and dropped TAP#562 at 66.000s!)."""
        for gap in (0.040, 0.018, 0.008, 0.002):
            best_fid: Optional[int] = None
            best_load = -1
            for fid in range(self.count):
                if self._is_free(fid, start, end, gap):
                    load = len(self.slots[fid])
                    if load > best_load:
                        best_load = load
                        best_fid = fid
            if best_fid is not None:
                self.slots[best_fid].append((start, end))
                return best_fid
        return None

    def allocate_packed(self, start: float, end: float) -> Optional[int]:
        """First-fit allocation for short Taps/Flicks: packs short notes onto the fewest fingers
        (preferring the highest-loaded free finger) so remaining fingers stay completely unfragmented
        for long crossing slides, hand-lock holds (锁手), and 敷 (embedded-note holds)!"""
        for gap in (0.018, 0.010, 0.003):
            best_fid: Optional[int] = None
            best_load = -1
            for fid in range(self.count):
                if self._is_free(fid, start, end, gap):
                    load = len(self.slots[fid])
                    if load > best_load:
                        best_load = load
                        best_fid = fid
            if best_fid is not None:
                self.slots[best_fid].append((start, end))
                return best_fid
        return None

    def max_active_in(self, start: float, end: float) -> int:
        """Return peak simultaneous fingers active at any moment overlapping [start, end]."""
        events: List[Tuple[float, int]] = []
        for fid in range(self.count):
            for s, e in self.slots[fid]:
                if e >= start and s <= end:
                    events.append((max(start, s), 1))
                    events.append((min(end, e) + 1e-6, -1))
        events.sort()
        cur = 0
        peak = 0
        for _, d in events:
            cur += d
            if cur > peak:
                peak = cur
        return peak


_FINGER_Y_OFFSETS = (0.010, -0.004, 0.024, -0.018, 0.038, 0.003, 0.017, -0.011, 0.031, 0.045)
_FLICK_START_Y_OFFSETS = (0.045, 0.035, 0.055, 0.025, 0.065, 0.040, 0.050, 0.030, 0.060, 0.070)


def _finger_judge_y(fid: int, base_y: float) -> float:
    """Assign each finger_id a distinct Y row inside PJSK's uniform judgment band.

    Prevents two crossing UITouch fingers from ever colliding at the exact same (x, y) pixel
    in UIKit/Unity while keeping every touch comfortably inside PJSK's [0.65, 0.88] judge strip
    (with enough upward headroom so slide-end flicks never shoot above y=0.65).
    """
    off = _FINGER_Y_OFFSETS[fid % len(_FINGER_Y_OFFSETS)]
    return max(0.765, min(0.865, base_y + off))


def _flick_start_y(fid: int, base_y: float) -> float:
    """Start standalone flicks in the lower half of PJSK's [0.65, 0.88] judgment band.

    Guarantees BEGAN, MOVED#1, MOVED#2, and even MOVED#3 stay strictly inside [0.654, 0.870]
    for all 10 finger slots (preventing F1/F3 MOVED#2 from escaping above y=0.65 as seen on
    0755_master TAP#1030/#1032 and 0668_master TAP#1240).
    """
    off = _FLICK_START_Y_OFFSETS[fid % len(_FLICK_START_Y_OFFSETS)]
    return max(0.815, min(0.870, base_y + off))


def _lane_to_norm_x(lane_f: float, cfg: AppConfig) -> float:
    span = cfg.lane_right - cfg.lane_left
    x = cfg.lane_left + (lane_f / 12.0) * span
    return max(0.02, min(0.98, x))


def _flick_delta(direction: str) -> Tuple[float, float]:
    """Return normalized (dx, dy) displacement for crisp flick velocity > minFlickVR.

    Calibrated so every flick step (0.75x -> 1.40x -> 1.95x over 18ms) delivers vr >= 2.6..4.65/s
    while staying strictly inside PJSK's [0.65, 0.88] judgment Y band and keeping adjacent
    simultaneous same-direction flicks strictly inside their own lane hitboxes.
    """
    if direction == "left":
        return -0.048, -0.072
    if direction == "right":
        return 0.048, -0.072
    return 0.0, -0.085  # "up"


def _slide_fully_covered_by_existing(
    slide: SlideNote,
    assigned_slides: List[Tuple[SlideNote, int]],
    pad: float = 0.45,
) -> bool:
    """Return True if an ignore-start, non-normal-end slide is already covered by existing active fingers."""
    t0 = slide.start_time
    t1 = slide.end_time
    candidates = [other for other, _ in assigned_slides if other.start_time <= t1 and other.end_time >= t0]
    if not candidates:
        return False
    dur = max(0.0, t1 - t0)
    steps = max(2, int(math.ceil(dur * 60.0)) + 1)
    for k in range(steps):
        t = t0 + (dur * k / max(1, steps - 1))
        sl, sr = slide.bounds_at(t)
        covered = False
        for other in candidates:
            if other.start_time <= t + 0.004 and other.end_time >= t - 0.004:
                ol, or_ = other.bounds_at(t)
                oc = 0.5 * (ol + or_)
                if sl - pad <= oc <= sr + pad:
                    covered = True
                    break
        if not covered:
            return False
    return True


def _find_began_steals(
    t_began: float,
    lane_f: float,
    began_targets: List[Tuple[float, float, float]],
) -> List[Tuple[float, float, float]]:
    """Return any judged Tap/SlideStart whose touch.began window would be stolen by a BEGAN at (t_began, lane_f)."""
    hits: List[Tuple[float, float, float]] = []
    for tt, tl, tr in began_targets:
        dt = tt - t_began
        if 0.008 <= dt <= 0.172 and tl <= lane_f <= tr:
            hits.append((tt, tl, tr))
    return hits


def _safe_trace_began(
    tr0: TapNote,
    began_targets: List[Tuple[float, float, float]],
) -> Tuple[float, float, bool]:
    """Choose a steal-free (t_began, lane_began, needs_slide_in) for a standalone Trace/Sweep start.

    In PJSK, TraceNotes do NOT consume touch.began, so a PHASE_BEGAN placed 15..135ms before a
    nearby TapNote or SlideStartNote steals that note into an early BAD/GOOD.
    Strategy:
      1) Use tr0.center_lane at tr0.time if no upcoming tap is threatened.
      2) Else pick an interior lane inside tr0 that doesn't overlap any threatened tap.
      3) Else place PHASE_BEGAN 14ms earlier on a completely clear lane (outside all active taps
         within ±142ms) and slide via PHASE_MOVED onto tr0.center_lane at exact tr0.time!
      4) Else (full-width 12-lane tap right after tr0) place PHASE_BEGAN before the tap's -125ms
         BAD window opens (min_threat_t - 148ms) and hold/move into tr0.time.
    """
    t0 = tr0.time
    center = tr0.center_lane
    threats = _find_began_steals(t0, center, began_targets)
    if not threats:
        return t0, center, False

    # 2) Try an alternative lane inside tr0's own bounds (fine 0.25-lane grid so narrow slides
    #    can still clear ±1.55-lane neighbor hitboxes cleanly without falling back to slide-in)
    if tr0.width >= 2:
        step = 0.25
        cand = float(tr0.lane) + 0.30
        best_in: Optional[float] = None
        best_dist = 1e9
        while cand <= float(tr0.lane + tr0.width) - 0.30 + 1e-6:
            if not _find_began_steals(t0, cand, began_targets):
                d = abs(cand - center)
                if d < best_dist:
                    best_dist = d
                    best_in = cand
            cand += step
        if best_in is not None:
            return t0, best_in, False

    # 3) Place PHASE_BEGAN earlier (> 2-3 full 60fps Unity frames, immune to frame hitches)
    #    on a clear lane, then PHASE_MOVED onto tr0 at t0. Prefer 56ms pre-landing so by t0
    #    the touch is already well past Unity's BEGAN+MOVED fold window.
    #    For directional Trace-Flicks (left/right), strongly prefer a clear lane on the side
    #    OPPOSITE the flick direction so the slide-in MOVED vector never opposes tr0.flick!
    for pre_off in (0.056, 0.036, 0.024):
        t_pre = max(0.0, t0 - pre_off)
        best_clear: Optional[float] = None
        best_key = (2, 1e9)
        for i in range(23):
            cand = 0.5 + i * 0.5
            # Ensure t_pre on cand steals no upcoming or co-temporal judged tap/slide-start
            unsafe = False
            for tt, tl, tr in began_targets:
                if -0.025 <= (tt - t_pre) <= 0.172 and (tl - 0.10) <= cand <= (tr + 0.10):
                    unsafe = True
                    break
            if not unsafe:
                side_pen = 0
                if tr0.flick == "left" and cand < center:
                    side_pen = 1
                elif tr0.flick == "right" and cand > center:
                    side_pen = 1
                key = (side_pen, abs(cand - center))
                if key < best_key:
                    best_key = key
                    best_clear = cand
        if best_clear is not None:
            return t_pre, best_clear, True

    # 4) Fallback for 12-wide full-screen tap: begin strictly before its early BAD window
    #    with extra 38ms margin so even a subsequent MOVED stays outside -172ms!
    #    (iterate up to 12x in case stepping back lands inside an earlier tap's steal window)
    t_early = max(0.0, min(tt for tt, _, _ in threats) - 0.210)
    for _ in range(12):
        more = _find_began_steals(t_early, center, began_targets)
        if not more or t_early <= 0.0:
            break
        t_early = max(0.0, min(tt for tt, _, _ in more) - 0.210)
    return t_early, center, True


def _slide_motion_profile(slide: SlideNote) -> Tuple[int, float, bool, bool]:
    """Return (min_width, peak_speed_lanes_per_s, has_ease, has_micro_zigzag)."""
    pts = [p for p in slide.points if p.kind != "attach"]
    if len(pts) < 2:
        pts = slide.points
    min_w = min(p.width for p in pts)
    has_ease = any(p.ease != "linear" for p in pts)
    max_spd = 0.0
    reversals = 0
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        dt = max(1e-4, b.time - a.time)
        ca = a.lane + a.width * 0.5
        cb = b.lane + b.width * 0.5
        spd = abs(cb - ca) / dt
        if a.ease in ("in", "out"):
            spd *= 2.0
        if spd > max_spd:
            max_spd = spd
        if i > 0:
            prev = pts[i - 1]
            dt0 = max(1e-4, a.time - prev.time)
            c0 = prev.lane + prev.width * 0.5
            if dt0 <= 0.16 and dt <= 0.16 and (ca - c0) * (cb - ca) < -0.25:
                reversals += 1
    return min_w, max_spd, has_ease, (reversals >= 1)


@dataclass
class _HumanSlideStrategy:
    """Pro-human trajectory strategy for a SlideNote.

    mode:
      - 'static':    High-frequency lightning/zigzag slide with a global shared hitbox
                     intersection -> hold dead-still at `static_lane` (zero thrashing!).
      - 'vib_pad':   Ultra-fast wide vibrating slide (e.g. 0671 APPEND 100-360Hz wide vibration)
                     that exceeds single-finger coverage -> hold a motionless multi-finger pad
                     (`pad_anchors`) spanning the entire vibration window [vib_t0, vib_t1]!
      - 'piecewise': Drifting lightning slide (zigzags while moving across screen) ->
                     greedy stationary hold segments with smooth glides only when needed.
      - 'curve':     Normal smooth slide or crossing slide -> exact centerline tracking.
    """
    mode: str
    static_lane: float = 6.0
    static_l: float = 0.0
    static_r: float = 12.0
    strict_static: bool = False
    segments: List[Tuple[float, float, float]] = field(default_factory=list)  # (t0, t1, anchor_lane)
    seg_glides: List[float] = field(default_factory=list)  # sub-flick glide duration for each seg -> seg+1
    vib_t0: float = 0.0
    vib_t1: float = 0.0
    pad_anchors: List[float] = field(default_factory=list)
    primary_pad_anchor: float = 6.0

    def lane_at(self, slide: SlideNote, t: float, prev_lane: Optional[float] = None) -> float:
        if self.mode == "static":
            return self.static_lane
        if self.mode == "vib_pad":
            # Hold dead-still on primary_pad_anchor throughout [vib_t0, vib_t1];
            # glide smoothly from pre-vibration segment / start into primary_pad_anchor,
            # and smoothly out of primary_pad_anchor into post-vibration segment / end.
            if self.vib_t0 <= t <= self.vib_t1:
                return self.primary_pad_anchor
            if t < self.vib_t0:
                glide = min(0.024, max(0.0, self.vib_t0 - slide.start_time))
                base = self._piecewise_lane_at(slide, t, prev_lane)
                if glide > 1e-4 and t > self.vib_t0 - glide:
                    a = max(0.0, min(1.0, (t - (self.vib_t0 - glide)) / glide))
                    return base + (self.primary_pad_anchor - base) * a
                return base
            else:
                glide = min(0.036, max(0.0, slide.end_time - self.vib_t1))
                base = self._piecewise_lane_at(slide, t, prev_lane)
                if glide > 1e-4 and t < self.vib_t1 + glide:
                    a = max(0.0, min(1.0, (t - self.vib_t1) / glide))
                    return self.primary_pad_anchor + (base - self.primary_pad_anchor) * a
                return base
        if self.mode == "piecewise" and self.segments:
            return self._piecewise_lane_at(slide, t, prev_lane)
        return _human_slide_lane(slide, t, prev_lane)

    def _piecewise_lane_at(self, slide: SlideNote, t: float, prev_lane: Optional[float] = None) -> float:
        if self.segments:
            for idx, (st0, st1, anchor) in enumerate(self.segments):
                if t <= st1 + 1e-6 or idx == len(self.segments) - 1:
                    if idx + 1 < len(self.segments):
                        if idx < len(self.seg_glides) and self.seg_glides[idx] > 0.0:
                            glide_dt = self.seg_glides[idx]
                        else:
                            glide_dt = min(0.024, 0.35 * max(0.001, st1 - st0))
                        if t > st1 - glide_dt:
                            nxt_anchor = self.segments[idx + 1][2]
                            alpha = max(0.0, min(1.0, (t - (st1 - glide_dt)) / max(1e-4, glide_dt)))
                            return anchor + (nxt_anchor - anchor) * alpha
                    return anchor
        return _human_slide_lane(slide, t, prev_lane)


def _compute_piecewise_glides(
    slide: SlideNote,
    segs: List[Tuple[float, float, float]],
    samples: List[Tuple[float, float, float]],
    judged_start: bool,
) -> List[float]:
    """Expand piecewise segment transitions backwards to sub-Flick speed (<= 9.5 lanes/s)
    whenever the linear ramp stays safely inside the slide's hitbox, eliminating involuntary
    high-speed (+100+ lanes/s) 24ms teleports that steal adjacent directional Flicks
    (e.g. 0633_master SL#902 [4.0->7.0] crossing Tap #752 Trace-Flick LEFT at 98.928s).
    """
    glides: List[float] = []
    t0 = slide.start_time
    l0, r0 = slide.bounds_at(t0)
    for idx in range(len(segs)):
        st0, st1, anc0 = segs[idx]
        min_glide = min(0.024, 0.35 * max(0.001, st1 - st0))
        if idx + 1 >= len(segs):
            glides.append(min_glide)
            continue
        anc1 = segs[idx + 1][2]
        dist = abs(anc1 - anc0)
        if dist < 0.45 or (st1 - st0) <= min_glide + 0.01:
            glides.append(min_glide)
            continue
        # Target <= 9.0 lanes/s (strictly below PJSK's Flick velocity threshold)
        max_avail = max(min_glide, (st1 - st0) * 0.90)
        want_dt = min(0.38, max_avail, max(min_glide, dist / 9.0))
        chosen = min_glide
        steps = 16
        for k in range(steps + 1):
            cand_dt = want_dt - (want_dt - min_glide) * (k / float(steps))
            if cand_dt <= min_glide + 1e-4:
                chosen = min_glide
                break
            g_start = st1 - cand_dt
            ok = True
            for ts, ls, rs in samples:
                if ts < g_start - 1e-6 or ts > st1 + 1e-6:
                    continue
                alpha = max(0.0, min(1.0, (ts - g_start) / cand_dt))
                lane_q = anc0 + (anc1 - anc0) * alpha
                if lane_q < ls - 0.35 or lane_q > rs + 0.35:
                    ok = False
                    break
                if judged_start and ts <= t0 + 0.006:
                    if lane_q < l0 + 0.15 or lane_q > r0 - 0.15:
                        ok = False
                        break
            if ok:
                chosen = cand_dt
                break
        glides.append(chosen)
    return glides


def _compute_static_pad_anchors(intervals: List[Tuple[float, float]]) -> List[float]:
    """Compute minimum motionless finger anchors covering every [lo, hi] interval with max margin."""
    if not intervals:
        return [6.0]
    ordered = sorted(intervals, key=lambda iv: (iv[1], iv[0]))
    anchors: List[float] = []
    cur_l, cur_r = ordered[0]
    for lo, hi in ordered[1:]:
        nl = max(cur_l, lo)
        nr = min(cur_r, hi)
        if nl <= nr:
            cur_l, cur_r = nl, nr
        else:
            anchors.append(max(0.25, min(11.75, 0.5 * (cur_l + cur_r))))
            cur_l, cur_r = lo, hi
    anchors.append(max(0.25, min(11.75, 0.5 * (cur_l + cur_r))))
    anchors.sort()
    return anchors


def _analyze_human_slide_strategy(slide: SlideNote) -> _HumanSlideStrategy:
    """Detect strict motionless-core holds and high-frequency lightning/zigzag slides."""
    geom = [p for p in slide.points if p.kind != "attach"]
    if len(geom) < 2:
        return _HumanSlideStrategy(mode="curve")

    t0, t1 = slide.start_time, slide.end_time
    dur = t1 - t0
    if dur < 0.05:
        return _HumanSlideStrategy(mode="curve")

    # Dense sample every 10ms + all geometric control points to check true curve bounds
    sample_ts = sorted({p.time for p in geom} | {t0 + 0.010 * k for k in range(int(dur / 0.010) + 1)} | {t1})
    samples = [(st, *slide.bounds_at(st)) for st in sample_ts]
    l0, r0 = slide.bounds_at(t0)
    l1, r1 = slide.bounds_at(t1)

    # Case 0: Strict global interior core intersection (ZERO leniency needed!).
    # Whenever a slide expands/contracts around a shared interior core (e.g. 0370_master
    # SL#1733 [0..3]<->[0..9], SL#1734 [9..12]<->[3..12], SL#1661 [0..6]->[3..6]), a human
    # holds 1 finger dead-still inside [core_l, core_r]. Since it stays >= 0.25 lanes inside
    # [l(t), r(t)] at every millisecond, it is 100% drift-immune and needs NO guard fingers!
    core_l = max(l + 0.25 for _, l, _ in samples)
    core_r = min(r - 0.25 for _, _, r in samples)
    if core_l <= core_r:
        c0 = 0.5 * (l0 + r0)
        # Prefer start centerline if inside core (keeps SlideStart dead-center), else core center
        anchor = max(core_l, min(core_r, c0))
        anchor = max(0.25, min(11.75, anchor))
        return _HumanSlideStrategy(
            mode="static",
            static_lane=anchor,
            static_l=core_l,
            static_r=core_r,
            strict_static=True,
        )

    if len(geom) < 3:
        return _HumanSlideStrategy(mode="curve")

    # Count rapid direction reversals, peak speed, and plateau-separated fast square-wave jumps
    # (e.g. 0396_append SL#1035/#962/#1059/#899/#996/#1080/#927/#1039: 2-lane holds jumping 4 lanes
    # in 18..83ms separated by 40..170ms flat plateaus, where consecutive triples have ca-c0 == 0).
    reversals = 0
    fast_reversals = 0
    max_spd = 0.0
    fast_jumps: List[Tuple[int, float]] = []  # (geom_idx, delta_center)
    for i in range(len(geom) - 1):
        a, b = geom[i], geom[i + 1]
        dt = max(1e-4, b.time - a.time)
        ca = a.lane + a.width * 0.5
        cb = b.lane + b.width * 0.5
        delta_c = cb - ca
        spd = abs(delta_c) / dt
        if a.ease in ("in", "out"):
            spd *= 2.0
        if spd > max_spd:
            max_spd = spd
        if abs(delta_c) >= 2.0 and dt <= 0.085 and (abs(delta_c) / dt) >= 45.0:
            fast_jumps.append((i, delta_c))
        if i > 0:
            prev = geom[i - 1]
            dt0 = max(1e-4, a.time - prev.time)
            c0 = prev.lane + prev.width * 0.5
            if dt0 <= 0.16 and dt <= 0.16 and (ca - c0) * (cb - ca) < -0.25:
                reversals += 1
                if min(dt0, dt) <= 0.060:
                    fast_reversals += 1

    sp = slide.start_point
    ep = slide.end_point
    judged_start = (sp.kind != "ignore") and (not sp.trace)
    judged_end = (ep.kind != "ignore") and (not ep.trace)

    # Case 0b: Plateau-separated rapid square-wave alternating jumps (e.g. 0396_append 2-lane
    # mirror zigzags [0..2]<->[4..6] and [6..8]<->[10..12] at 108..435 lanes/s).
    # Single-finger chasing across 4 lanes in 18..45ms misses interior ticks under ±20ms drift;
    # holding motionless anchors dead-center on each plateau (auto-shared across mirror pairs!)
    # is 100% drift-immune and hands off smoothly to any trailing ease curve.
    if len(fast_jumps) >= 4:
        best_cl: List[int] = []
        best_rev = 0
        cur_cl: List[int] = [fast_jumps[0][0]]
        cur_dir = fast_jumps[0][1]
        cur_rev = 0
        for j_idx, j_delta in fast_jumps[1:]:
            prev_idx = cur_cl[-1]
            gap_s = geom[j_idx].time - geom[prev_idx + 1].time
            if gap_s <= 0.22:
                cur_cl.append(j_idx)
                if (cur_dir * j_delta) < 0.0:
                    cur_rev += 1
                    cur_dir = j_delta
            else:
                if cur_rev >= 2 and len(cur_cl) > len(best_cl):
                    best_cl = cur_cl
                    best_rev = cur_rev
                cur_cl = [j_idx]
                cur_dir = j_delta
                cur_rev = 0
        if cur_rev >= 2 and len(cur_cl) > len(best_cl):
            best_cl = cur_cl
            best_rev = cur_rev
        if len(best_cl) >= 4 and best_rev >= 2:
            min_jump_w = min(min(geom[i].width, geom[i + 1].width) for i in best_cl)
            disjoint_jumps = sum(
                1
                for i in best_cl
                if max(geom[i].lane, geom[i + 1].lane)
                > min(geom[i].lane + geom[i].width, geom[i + 1].lane + geom[i + 1].width)
            )
            if min_jump_w <= 3 or disjoint_jumps >= 2:
                first_i = best_cl[0]
                last_i = best_cl[-1]
                vib_t0 = geom[first_i].time
                if (
                    first_i > 0
                    and geom[first_i - 1].lane == geom[first_i].lane
                    and geom[first_i - 1].width == geom[first_i].width
                    and (geom[first_i].time - geom[first_i - 1].time) <= 0.30
                ):
                    vib_t0 = geom[first_i - 1].time
                vib_t1 = geom[last_i + 1].time
                if judged_start and vib_t0 <= t0 + 0.006:
                    vib_t0 = min(vib_t1, t0 + 0.012)
                if judged_end and vib_t1 >= t1 - 0.006:
                    vib_t1 = max(vib_t0, t1 - 0.016)
                plateau_ivs: List[Tuple[float, float]] = []
                for idx_j in best_cl:
                    pa, pb = geom[idx_j], geom[idx_j + 1]
                    plateau_ivs.append((float(pa.lane), float(pa.lane + pa.width)))
                    plateau_ivs.append((float(pb.lane), float(pb.lane + pb.width)))
                pad_anchors = _compute_static_pad_anchors(plateau_ivs)
                if len(pad_anchors) > 3:
                    # For full-screen 100Hz glitch slides with 0.5ms teleports across 12 lanes
                    # (e.g. 0671_append M58 SL#1647 & M60 SL#1648, 54 pts in 0.545s), use PJSK's
                    # conservative ±0.65 lane leniency (matching Case 2b) so 3-4 motionless pad
                    # fingers cover 100% of the glitch body with 0 misses under ±20ms drift!
                    padded_ivs = [
                        (max(0.25, l_iv - 0.65), min(11.75, r_iv + 0.65))
                        for l_iv, r_iv in plateau_ivs
                    ]
                    pad_anchors = _compute_static_pad_anchors(padded_ivs)
                if len(pad_anchors) <= 5:
                    c_vib0 = 0.5 * sum(slide.bounds_at(vib_t0))
                    primary_anc = min(pad_anchors, key=lambda a: abs(a - c_vib0))
                    return _HumanSlideStrategy(
                        mode="vib_pad",
                        segments=[],
                        seg_glides=[],
                        vib_t0=vib_t0,
                        vib_t1=vib_t1,
                        pad_anchors=pad_anchors,
                        primary_pad_anchor=primary_anc,
                    )

    # Only apply out-of-bounds (±0.65 leniency) lightning/zigzag hold optimization when the slide
    # is a GENUINE multi-reversal lightning/zigzag (reversals >= 2) or ultra-fast <=60ms snap-back!
    # A slow 1-reversal V-curve (e.g. 0766_master SL#1091 [0,4]->[4,8]->[0,6] @ 136ms/leg, #573)
    # MUST track its true curve dead-center ([4,8] -> L=6.0) instead of parking 0.42 lanes outside
    # the middle hidden tick at L=3.58 (where 3D trapezoid perspective causes random tick MISS!).
    if reversals == 0 or (reversals == 1 and fast_reversals == 0):
        return _HumanSlideStrategy(mode="curve")

    # Case 1: Global motionless lightning hold (covers ~85% of true PJSK lightning slides!)
    # Use conservative ±0.65 leniency for interior ticks, AND strictly keep judged SlideStart
    # / SlideEnd inside their actual note bounds so SlideStartNote NEVER misses by landing outside!
    inter_l = max(l - 0.65 for _, l, _ in samples)
    inter_r = min(r + 0.65 for _, _, r in samples)
    if judged_start:
        inter_l = max(inter_l, l0 + 0.15)
        inter_r = min(inter_r, r0 - 0.15)
    if judged_end:
        inter_l = max(inter_l, l1 + 0.10)
        inter_r = min(inter_r, r1 - 0.10)
    if inter_l <= inter_r:
        lo_pref = max(inter_l, l0)
        hi_pref = min(inter_r, r0)
        if lo_pref <= hi_pref:
            anchor = 0.5 * (lo_pref + hi_pref)
        else:
            anchor = 0.5 * (inter_l + inter_r)
        anchor = max(0.25, min(11.75, anchor))
        return _HumanSlideStrategy(mode="static", static_lane=anchor, static_l=inter_l, static_r=inter_r)

    # Case 2: Drifting lightning slide (zigzags while moving across the screen, e.g. 0131 #1137)
    # Build greedy minimum-motion stationary hold segments (conservative ±0.45 leniency so we
    # never drift far outside thin 2-lane holds like MarbleBlue APPEND #1463/#1495).
    if reversals >= 2:
        pad_pw = 0.45
        segs: List[Tuple[float, float, float]] = []
        seg_start_t = samples[0][0]
        cur_l = (l0 + 0.15) if judged_start else (samples[0][1] - pad_pw)
        cur_r = (r0 - 0.15) if judged_start else (samples[0][2] + pad_pw)
        prev_t = seg_start_t
        for st, l, r in samples[1:]:
            nl = max(cur_l, l - pad_pw)
            nr = min(cur_r, r + pad_pw)
            if nl <= nr:
                cur_l, cur_r = nl, nr
                prev_t = st
            else:
                segs.append((seg_start_t, prev_t, max(0.25, min(11.75, 0.5 * (cur_l + cur_r)))))
                seg_start_t = prev_t
                cur_l = l - pad_pw
                cur_r = r + pad_pw
                prev_t = st
        if judged_end:
            el_nl = max(cur_l, l1 + 0.10)
            el_nr = min(cur_r, r1 - 0.10)
            if el_nl <= el_nr:
                cur_l, cur_r = el_nl, el_nr
        segs.append((seg_start_t, samples[-1][0], max(0.25, min(11.75, 0.5 * (cur_l + cur_r)))))

        # Case 2b: Ultra-fast wide vibration (>= 4 rapid segments <= 42ms, e.g. 0671 APPEND 100-360Hz
        # art slides). Single-finger thrashing gets quantized out of phase by 60fps Unity AND triggers
        # early flick steals; instead hold a motionless multi-finger pad across [vib_t0, vib_t1]!
        short_idx = [i for i, (a, b, _) in enumerate(segs) if (b - a) <= 0.042]
        if len(short_idx) >= 4:
            vib_t0 = segs[short_idx[0]][0]
            vib_t1 = segs[short_idx[-1]][1]
            # Keep a tiny entry/exit margin if judged start/end is right at the boundary
            if judged_start and vib_t0 <= t0 + 0.006:
                vib_t0 = min(vib_t1, t0 + 0.012)
            if judged_end and vib_t1 >= t1 - 0.006:
                vib_t1 = max(vib_t0, t1 - 0.016)
            vib_ivs = [
                (max(0.25, l - 0.72), min(11.75, r + 0.72))
                for st, l, r in samples
                if (vib_t0 - 0.006) <= st <= (vib_t1 + 0.006)
            ]
            pad_anchors = _compute_static_pad_anchors(vib_ivs)
            if len(pad_anchors) <= 5:
                # Filter segs to keep only clean non-vibrating prefix/suffix segments
                clean_segs = [
                    seg for i, seg in enumerate(segs)
                    if i < short_idx[0] or i > short_idx[-1]
                ]
                c_vib0 = 0.5 * sum(slide.bounds_at(vib_t0))
                primary_anc = min(pad_anchors, key=lambda a: abs(a - c_vib0))
                return _HumanSlideStrategy(
                    mode="vib_pad",
                    segments=clean_segs,
                    seg_glides=_compute_piecewise_glides(slide, clean_segs, samples, judged_start),
                    vib_t0=vib_t0,
                    vib_t1=vib_t1,
                    pad_anchors=pad_anchors,
                    primary_pad_anchor=primary_anc,
                )

        return _HumanSlideStrategy(
            mode="piecewise",
            segments=segs,
            seg_glides=_compute_piecewise_glides(slide, segs, samples, judged_start),
        )

    return _HumanSlideStrategy(mode="curve")


def _human_slide_lane(slide: SlideNote, t: float, prev_lane: Optional[float] = None) -> float:
    """Pro-human minimum-motion envelope for rapid micro-zigzags; exact centerline for curves.

    On rapid zigzags (e.g. [6..8] <-> [8..10] every 31ms), human players hold steadily inside
    the shared hitbox intersection [7..9] instead of thrashing 32x/sec out of phase.
    """
    l0, r0 = slide.bounds_at(t)
    center = 0.5 * (l0 + r0)
    t0, t1 = slide.start_time, slide.end_time
    if (t1 - t0) < 0.08:
        return center

    # Sample ±34ms window to detect rapid direction reversal (zigzag)
    ta = max(t0, t - 0.034)
    tb = min(t1, t + 0.034)
    la, ra = slide.bounds_at(ta)
    lb, rb = slide.bounds_at(tb)
    ca = 0.5 * (la + ra)
    cb = 0.5 * (lb + rb)

    # Check if moving back-and-forth around t (genuine micro-zigzag on both sides, not a gentle
    # taper meeting a one-way fast sweep like 0755_append SL#1974 @ 128.036s!).
    d_left = center - ca
    d_right = cb - center
    if d_left * d_right < -0.15 and abs(d_left) >= 0.45 and abs(d_right) >= 0.45:
        # Compute conservative shared hitbox intersection clamped strictly to the slide's own
        # current [l0, r0] bounds so a fast corner never pushes the finger outside [l0, r0]
        # and snaps it back at high speed.
        inter_l = max(la - 0.75, l0, lb - 0.75)
        inter_r = min(ra + 0.75, r0, rb + 0.75)
        for frac in (0.5,):
            lm, rm = slide.bounds_at(0.5 * (ta + t))
            ln, rn = slide.bounds_at(0.5 * (t + tb))
            inter_l = max(inter_l, lm - 0.75, ln - 0.75)
            inter_r = min(inter_r, rm + 0.75, rn + 0.75)
        if inter_l <= inter_r:
            # Stay as close to prev_lane as possible inside the safe shared envelope
            if prev_lane is not None:
                return max(inter_l, min(inter_r, prev_lane))
            return 0.5 * (inter_l + inter_r)

    return center


@dataclass
class _TraceSweepChain:
    anchor_tap: Optional[TapNote]
    waypoints: List[Tuple[float, float, int, str]]  # (time_s, lane_f, note_id, kind)
    first_trace: Optional[TapNote]
    last_l: float
    last_r: float
    end_flick: Optional[TapNote] = None

    @property
    def last_t(self) -> float:
        return self.waypoints[-1][0]

    @property
    def last_lane(self) -> float:
        return self.waypoints[-1][1]


def build_native_touch_plan(chart: ParsedChart, cfg: AppConfig) -> NativeTouchPlan:
    """Compile a ParsedChart into a true 10-finger continuous UITouch schedule.

    Every Tap, Flick, Slide, and Trace Sweep (扫键) uses clean independent UITouch fingers:
      - Tap: BEGAN at t, ENDED at t + 24ms (or extended continuously if followed by a Trace sweep!)
      - Trace Sweep (扫键): Tap->Trace chains and Trace->Trace chains merge onto 1 sweeping finger
        using continuous PHASE_MOVED (zero extra PHASE_BEGAN -> zero stealing of upcoming Taps!)
      - Isolated Trace: anti-steal checked (interior shift / clear-lane slide-in / pre-window hold)
      - Flick: BEGAN at t - 16ms, MOVED(half) at t, MOVED(full) at t + 10ms, ENDED at t + 24ms
      - Slide: 1 dedicated finger for entire duration at 120Hz along exact Bezier/ease centerline
      - Slide-end Flick: same slide finger swipes at t1 + 2ms -> t1 + 12ms -> ENDED at t1 + 26ms
      - Slide-end Normal: exact ENDED at t1
    """
    pool = _FingerPool(MAX_FINGERS)
    raw_ops: List[NativeTouchOp] = []
    warnings: List[str] = []

    judge_y = max(0.20, min(0.92, cfg.judge_y))
    sample_dt = 1.0 / max(60.0, min(120.0, cfg.slide_sample_hz))
    tick_to_time = _TickToTime(chart.ticks_per_beat, chart.bpm_changes, chart.wave_offset)
    eighth_ticks = max(1, chart.ticks_per_beat // 2)

    def _slide_last_interior_tick_time(slide: SlideNote) -> Optional[float]:
        """Return timestamp of the latest judged interior tick (visible tick, attach, or
        hidden 1/8-beat tick strictly inside (start.tick, end.tick)), or None if none exists."""
        last_t: Optional[float] = None
        for pt in slide.points[1:-1]:
            if pt.kind in ("tick", "attach"):
                if last_t is None or pt.time > last_t:
                    last_t = pt.time
        sp_tk = slide.start_point.tick
        ep_tk = slide.end_point.tick
        if ep_tk > 0:
            last_htick = ((ep_tk - 1) // eighth_ticks) * eighth_ticks
            if last_htick > sp_tk:
                ht_sec = tick_to_time.to_sec(last_htick)
                if last_t is None or ht_sec > last_t:
                    last_t = ht_sec
        return last_t
    # Prefer >= 38ms (> 2.2 full 60fps Unity frames) tap hold so a routine 24ms Unity frame hitch
    # never collapses BEGAN + ENDED into one frame; falls back to 24ms only if all 10 fingers are full.
    tap_hold_s = max(0.038, min(0.045, cfg.tap_hold_ms / 1000.0))
    tap_hold_short_s = 0.024
    # 18ms > 1 full 60fps Unity frame (16.67ms) so BEGAN, MOVED#1, and MOVED#2 ALWAYS land in
    # 3 distinct Unity frames (never collapsed into a zero-delta same-frame touch!).
    flick_pre_s = 0.018
    flick_step2_s = 0.018
    flick_end_s = 0.024

    # Pre-index all tap/flick/slide-start targets that consume touch.began (full ±1.25 lane hitbox
    # to prevent marginal -90ms steals like 0671 APPEND SL#1722 -> TAP#1222!).
    began_targets: List[Tuple[float, float, float]] = []
    # Co-temporal judged targets with note_id so guard fingers never land inside a neighbor's note
    cotemporal_judged: List[Tuple[float, float, float, int]] = []
    # Pre-index all normal SlideEndNote targets (touch.ended inside [et-128ms, et-4ms] steals early!)
    normal_end_targets: List[Tuple[float, float, float]] = []
    # Pre-index all Flick targets (for guard-flick conflict avoidance & sweep anti-crossing)
    all_flick_targets: List[Tuple[float, float, float, int]] = []
    # Non-trace base Flicks (TapFlick + SlideEndFlick) for stacked Trace-Flick deferral
    base_flick_targets: List[Tuple[float, float, float, int]] = []
    # Active non-trace SlideEndFlick slides: slide_id -> (start_time, end_time, flick_dir).
    # Per official SlideEndFlickNote.ts, earlyTouch() (time.now < end_time) immediately returns when
    # the primary slide finger is held (lastActiveTime === time.now) OR when an in-band touch has
    # !touch.ended && hitbox.contains(touch.position). Therefore in-band continuous rubbing / MOVED#2
    # inside an active slide hold CANNOT early-steal its SlideEndFlickNote!
    active_slide_end_flicks: Dict[int, Tuple[float, float, str]] = {}
    # Trace-Flick targets (Tap Trace-Flick + SlideEnd Trace-Flick) for upcoming early-steal backup
    trace_flick_targets: List[Tuple[float, float, float, int]] = []
    for n in chart.taps:
        if not n.trace:
            # Real PJSK horizontal touch hitbox + perspective projection can reach ~1.70 lanes
            # (confirmed 4/4 steals on 0814_append SL#1172/#1173/#1175/#1178 & 0250_master SL#909
            # at d=1.70 while d=1.92 steals 0); pad ±1.85 lanes for full safety.
            began_targets.append((n.time, float(n.lane) - 1.85, float(n.lane + n.width) + 1.85))
            cotemporal_judged.append((n.time, float(n.lane) - 0.85, float(n.lane + n.width) + 0.85, -n.note_id))
        if n.flick in ("up", "left", "right"):
            all_flick_targets.append((n.time, float(n.lane) - 1.10, float(n.lane + n.width) + 1.10, -n.note_id))
            if not n.trace:
                base_flick_targets.append((n.time, float(n.lane) - 1.55, float(n.lane + n.width) + 1.55, -n.note_id))
            else:
                trace_flick_targets.append((n.time, float(n.lane) - 1.55, float(n.lane + n.width) + 1.55, -n.note_id))
    for s in chart.slides:
        sp = s.start_point
        if sp.kind != "ignore" and not sp.trace:
            began_targets.append((sp.time, float(sp.lane) - 1.85, float(sp.lane + sp.width) + 1.85))
            cotemporal_judged.append((sp.time, float(sp.lane) - 0.85, float(sp.lane + sp.width) + 0.85, s.note_id))
        ep = s.end_point
        el_s, er_s = s.bounds_at(s.end_time)
        if ep.flick in ("up", "left", "right"):
            all_flick_targets.append((s.end_time, el_s - 1.10, er_s + 1.10, s.note_id))
            # Trace-Flick slide ends (ep.trace=True) are TraceFlickNotes with [-108ms,+125ms]
            # all-PERFECT windows (zero early GREAT/GOOD/BAD), so exclude them from base_flick_targets
            # just like trace Tap-Flicks!
            if not ep.trace:
                base_flick_targets.append((s.end_time, el_s - 1.55, er_s + 1.55, s.note_id))
                active_slide_end_flicks[s.note_id] = (s.start_time, s.end_time, ep.flick)
            else:
                trace_flick_targets.append((s.end_time, el_s - 1.55, er_s + 1.55, s.note_id))
        elif (not ep.trace) and (ep.kind != "ignore"):
            normal_end_targets.append((s.end_time, el_s - 1.55, er_s + 1.55))

    def _safe_release_time(t_rel: float, lane_f: float) -> float:
        """Delay PHASE_ENDED past any nearby normal SlideEndNote so lifting never steals an early tail.

        Never clamps mid-window inside a chained SlideEnd relay (e.g. 0248_master M34/M35 4x 161ms
        alternating slides all ending on [4,8], where a 0.36s cap previously dropped slide_guard_end
        & tap_end right at -111.9ms / -85.9ms before the 4th slide's tail!).
        """
        t_orig = t_rel
        for _ in range(24):
            bumped = False
            for et, el, er in normal_end_targets:
                if (et - 0.170) <= t_rel <= (et - 0.004) and el <= lane_f <= er:
                    t_next = et + 0.014
                    if (t_next - t_orig) <= 2.50:
                        t_rel = t_next
                        bumped = True
                        break
            if not bumped:
                break
        return t_rel

    # Pre-index non-trace, non-flick Taps & pure Traces so Step 1 can:
    # (a) Merge a preceding Tap (0..15ms before an ignore-start slide on overlapping lanes) onto the
    #     slide's primary finger so PHASE_BEGAN is 100% CONSUMED by the Tap (eliminating unconsumed
    #     BEGAN -> MOVED Tap stealing on 0755_master SL#1590, 0668_append SL#1489..1566, etc.)!
    # (b) Extend ignore-end slides that have a seam Trace right at [t1 - 4ms, t1 + 12ms] so the
    #     slide finger cleanly covers the seam Trace instead of releasing 4ms early (eliminating
    #     seam Trace MISSes on 0813_append, 0745_append, 0668_append, 0671_master)!
    non_trace_taps_all = [n for n in chart.taps if not n.trace and n.flick not in ("up", "left", "right")]
    raw_traces_all = [n for n in chart.taps if n.trace and n.flick not in ("up", "left", "right")]
    slide_merged_tap_ids: set[int] = set()

    # Detect consecutive overlapping SlideEnd Trace-Flick UP clusters (e.g. 0669_master 64.255..64.681s
    # 5-layer stacked 敷 ending in 5x full-width Trace-Flick UP every 106ms). Treat the spanning tail
    # slide like a continuously moving rubbing slide (こすり) across [t_first - 20ms, t_last] whenever
    # no non-trace base_flick_targets sit nearby, so every 60fps frame delivers crisp flick velocity!
    trace_flick_rub_windows: Dict[int, Tuple[float, float]] = {}
    _stf_up = sorted(
        [s for s in chart.slides if s.end_point.trace and s.end_point.flick == "up"],
        key=lambda s: s.end_time,
    )
    if len(_stf_up) >= 2:
        _cl: List[SlideNote] = [_stf_up[0]]
        _clusters: List[List[SlideNote]] = []
        for _s in _stf_up[1:]:
            if (_s.end_time - _cl[-1].end_time) <= 0.180:
                _cl.append(_s)
            else:
                if len(_cl) >= 2:
                    _clusters.append(_cl)
                _cl = [_s]
        if len(_cl) >= 2:
            _clusters.append(_cl)
        for _cl in _clusters:
            _t_first = _cl[0].end_time
            _t_last = _cl[-1].end_time
            if _t_last - _t_first < 0.040:
                continue
            _tail_s = _cl[-1]
            # Tail slide must span the entire cluster window and be wide enough (>= 3 lanes) to rub safely
            if _tail_s.start_time <= _t_first - 0.040:
                _rl0, _rr0 = _tail_s.bounds_at(_t_first)
                _rl1, _rr1 = _tail_s.bounds_at(_t_last)
                if (_rr0 - _rl0) >= 3.0 and (_rr1 - _rl1) >= 3.0:
                    _no_base_conflict = not any(
                        (_t_first - 0.040) <= ft <= (_t_last + 0.150)
                        and fl <= max(_rr0, _rr1)
                        and fr >= min(_rl0, _rl1)
                        for ft, fl, fr, _ in base_flick_targets
                    )
                    if _no_base_conflict:
                        trace_flick_rub_windows[_tail_s.note_id] = (_t_first - 0.020, _t_last)

    # 1. Schedule all Slides (prioritize slides with real start/end/flick, then longer duration)
    slides_sorted = sorted(
        chart.slides,
        key=lambda s: (
            s.start_time,
            0 if (s.start_point.kind != "ignore" or s.end_point.flick or not s.end_point.trace) else 1,
            -(s.end_time - s.start_time),
        ),
    )

    assigned_slides: List[Tuple[SlideNote, int]] = []
    slide_strategies: Dict[int, _HumanSlideStrategy] = {}
    slide_end_lane_map: Dict[int, Tuple[float, bool]] = {}
    # Track motionless anchors already held during vibrating slide windows: (vt0, vt1, anchor_lane)
    active_vib_anchors: List[Tuple[float, float, float]] = []
    for s in slides_sorted:
        sp = s.start_point
        ep = s.end_point
        t0 = s.start_time
        t1 = s.end_time
        has_end_flick = ep.flick in ("up", "left", "right")
        is_normal_end = (not has_end_flick) and (not ep.trace) and (ep.kind != "ignore")

        # Skip pure decorative Ch3 art slides that contain ZERO judged objects (ignore start,
        # ignore end, zero explicit ticks, zero 1/8-beat virtual ticks — e.g. 0668_append 52.5s/100s
        # art flashes that otherwise whip across adjacent SlideEndFlicks and trigger FAST GOOD/BAD!).
        if sp.kind == "ignore" and ep.kind == "ignore":
            _has_exp_tk = any(p.kind in ("tick", "attach") for p in s.points[1:-1])
            _has_htk = ((sp.tick // eighth_ticks + 1) * eighth_ticks) < ep.tick
            if not _has_exp_tk and not _has_htk:
                continue

        # Pure continuation/connector slide with no start/end judgment can share an already covering finger
        if sp.kind == "ignore" and not is_normal_end and not has_end_flick:
            if _slide_fully_covered_by_existing(s, assigned_slides):
                continue

        strat = _analyze_human_slide_strategy(s)
        # If multiple simultaneous vib_pad slides overlap in [vib_t0, vib_t1] (e.g. 0671 APPEND 61.1s
        # 4-slide full-screen vibration), spread their primary fingers across distinct pad_anchors
        # so the 4 primary fingers collectively blanket the entire board motionless!
        if strat.mode == "vib_pad" and strat.pad_anchors:
            overlapping = [
                anc for vt0, vt1, anc in active_vib_anchors
                if vt0 <= strat.vib_t1 and vt1 >= strat.vib_t0
            ]
            if overlapping:
                c_vib0 = 0.5 * sum(s.bounds_at(strat.vib_t0))
                uncovered = [
                    a for a in strat.pad_anchors
                    if min(abs(a - o) for o in overlapping) > 1.25
                ]
                if uncovered:
                    # Prefer the uncovered anchor closest to this slide's own start lane
                    # (prevents e.g. 0151_append SL#491 [6,8) from abandoning L=8.0 to jump
                    # 4 lanes away to L=11.0 and dropping its own [6,8) visible tick!).
                    strat.primary_pad_anchor = min(uncovered, key=lambda a: abs(a - c_vib0))
                else:
                    strat.primary_pad_anchor = max(
                        strat.pad_anchors,
                        key=lambda a: (min(abs(a - o) for o in overlapping), -abs(a - c_vib0)),
                    )
            active_vib_anchors.append((strat.vib_t0, strat.vib_t1, strat.primary_pad_anchor))
        slide_strategies[s.note_id] = strat

        # Pre-compute SlideEndFlick target lane (with bilateral simultaneous-flick separation)
        # BEFORE finger allocation & trajectory sampling so:
        #   1) _safe_release_time on SlideEndFlick is reserved inside pool.slots[fid] (preventing
        #      a delayed SlideEndFlick PHASE_ENDED from colliding with the next touch on fid!);
        #   2) static slides or slides with <6ms end-narrowing micro-steps glide gently at
        #      sub-flick speed over the last 160ms instead of flicking outside [el, er].
        el, er = s.bounds_at(t1)
        end_lane_primary = strat.static_lane if strat.mode == "static" else 0.5 * (el + er)
        if has_end_flick and (er - el) >= 0.50:
            end_lane_primary = max(el + 0.25, min(er - 0.25, end_lane_primary))
        end_lane_shifted = False
        if has_end_flick and (er - el) >= 1.5:
            sim_fls = [
                (fl - 0.30, fr + 0.30)
                for ft, fl, fr, oid in base_flick_targets
                if oid != s.note_id and abs(ft - t1) <= 0.025
            ]
            sim_fls_raw = [
                (fl + 1.55, fr - 1.55)
                for ft, fl, fr, oid in base_flick_targets
                if oid != s.note_id and abs(ft - t1) <= 0.025
            ]
            if sim_fls:
                dx_sl, _ = _flick_delta(ep.flick or "up")
                dx_sl_lanes = (dx_sl * 1.45) / max(1e-6, cfg.lane_right - cfg.lane_left) * 12.0
                if any((fl <= end_lane_primary <= fr) or (fl <= (end_lane_primary + dx_sl_lanes) <= fr) for fl, fr in sim_fls):
                    best_el_c = None
                    best_el_d = 1e9
                    cand_el = el + 0.35
                    pref_anchor = strat.static_lane if strat.mode == "static" else 0.5 * (el + er)
                    while cand_el <= er - 0.35 + 1e-6:
                        if not any((fl <= cand_el <= fr) or (fl <= (cand_el + dx_sl_lanes) <= fr) for fl, fr in sim_fls):
                            d_c = abs(cand_el - pref_anchor)
                            if d_c < best_el_d:
                                best_el_d = d_c
                                best_el_c = cand_el
                        cand_el += 0.25
                    if best_el_c is not None:
                        end_lane_primary = best_el_c
                        end_lane_shifted = True
                    else:
                        def _min_raw_clear(lane_q: float) -> float:
                            c_min = 1e9
                            for nl_r, nr_r in sim_fls_raw:
                                for qx in (lane_q, lane_q + dx_sl_lanes):
                                    d_r = 0.0 if (nl_r <= qx <= nr_r) else min(abs(qx - nl_r), abs(qx - nr_r))
                                    if d_r < c_min:
                                        c_min = d_r
                            return c_min

                        best_mc_c = None
                        best_mc_key = (-1.0, -1e9)
                        cands_mc = [el + 0.25, er - 0.25]
                        _c_it = el + 0.25
                        while _c_it <= er - 0.25 + 1e-6:
                            cands_mc.append(_c_it)
                            _c_it += 0.25
                        for cand_m in cands_mc:
                            clr = _min_raw_clear(cand_m)
                            key_m = (clr, -abs(cand_m - pref_anchor))
                            if key_m > best_mc_key:
                                best_mc_key = key_m
                                best_mc_c = cand_m
                        if best_mc_c is not None and best_mc_key[0] > _min_raw_clear(end_lane_primary) + 0.05:
                            end_lane_primary = best_mc_c
                            end_lane_shifted = True
                        elif ep.flick == "left":
                            end_lane_primary = min(er - 0.35, 0.5 * (el + er) + 0.55)
                            end_lane_shifted = True
                        elif ep.flick == "right":
                            end_lane_primary = max(el + 0.35, 0.5 * (el + er) - 0.55)
                            end_lane_shifted = True

        end_lane_chk = end_lane_primary
        has_end_flick_long_tail = False
        ef_occ_raw = 0.0
        last_ig_tick_t: Optional[float] = None
        if has_end_flick:
            # Prefer +40ms tail so full-velocity 2-step SlideEndFlick (t1 + 2ms / +20ms + 18ms
            # release = +38ms) hits immediately on on-time/late sync (0 LATE) while covering
            # early sync down to -20ms (and -31ms with half-frame staggered guard flick!).
            # Reserve _safe_release_time inside occ_end so PHASE_ENDED never overruns pool.slots!
            _ft1_pre = max(t0 + flick_pre_s, t1 + 0.002)
            _ft2_pre = _ft1_pre + 0.018
            _ft2_st_pre = any(
                oid != s.note_id
                and 0.025 <= (ft - _ft2_pre) <= 0.145
                and fl <= end_lane_primary <= fr
                for ft, fl, fr, oid in base_flick_targets
            )
            ef_occ_raw = (_ft1_pre + flick_step2_s + 0.006) if _ft2_st_pre else max(t0 + 0.056, t1 + 0.040, _ft2_pre + 0.018)
            occ_end = _safe_release_time(ef_occ_raw, end_lane_primary)
            has_end_flick_long_tail = True
        elif is_normal_end:
            occ_end = max(t0 + 0.018, t1)
        elif ep.kind == "ignore":
            # Compute latest judged interior tick (visible/attach/hidden 1/8-beat). Charts with
            # 1-tick ignore tails placed right after a beat/warp (e.g. 0543_append SL#1728/#1698
            # @ 81.7333s -> ignore @ 81.7339s, 0022_append, 0398_append, 0676_append, 0095_append)
            # generate a single-frame hidden 1/8-beat tick <1ms before t1; releasing at t1 - 4ms
            # drops those ticks deterministically! Hold +25ms past the last interior tick (exceeding
            # +20ms clock drift plus a 4ms post-frame hold margin) so the final tick never drops.
            last_ig_tick_t = _slide_last_interior_tick_time(s)
            ig_tick_hold = (last_ig_tick_t + 0.025) if last_ig_tick_t is not None else 0.0
            # Check if a seam Trace sits right at this ignore-end (e.g. 0813_append TR#4/#17..20,
            # 0745_append TR#330/#345, 0668_append, 0671_master TR#50/#58). If so, hold smoothly
            # past the seam Trace instead of cutting off 4ms early!
            seam_traces = [
                tr.time
                for tr in raw_traces_all
                if (t1 - 0.004) <= tr.time <= (t1 + 0.012)
                and (float(tr.lane) - 0.45) <= end_lane_chk <= (float(tr.lane + tr.width) + 0.45)
            ]
            if seam_traces:
                occ_end = _safe_release_time(
                    max(t0 + 0.020, ig_tick_hold, max(seam_traces) + 0.014),
                    end_lane_chk,
                )
            else:
                # Invisible continuation seam with no seam Trace: release cleanly right before seam,
                # UNLESS holding is required for a final interior tick or nearby normal SlideEndNote!
                # Keep >= 24ms (> 1 full 60fps Unity frame) whenever sp is a judged SlideStartNote
                # (e.g. 0793_master 20x 0.52ms start->ignore slides) so BEGAN+ENDED never collapse.
                min_ig_hold = tap_hold_s if sp.kind != "ignore" else 0.020
                occ_end = _safe_release_time(
                    max(t0 + min_ig_hold, ig_tick_hold, t1 - 0.004),
                    end_lane_chk,
                )
        else:
            # Trace-end slide (SL_TR_E): hold +22ms past t1 so even +20ms clock drift never misses!
            occ_end = _safe_release_time(max(t0 + 0.020, t1 + 0.022), end_lane_chk)

        # Check for a preceding non-trace Tap (0..15ms before an ignore-start slide on overlapping lanes)
        # to merge onto this slide's primary finger (consumed PHASE_BEGAN -> zero unconsumed steals!).
        l0, r0 = s.bounds_at(t0)
        desired_start_lane = strat.static_lane if strat.mode == "static" else 0.5 * (l0 + r0)
        merged_tap: Optional[TapNote] = None
        if sp.kind == "ignore":
            best_mt_score = (1e9, 1e9)
            for tp in non_trace_taps_all:
                if tp.note_id in slide_merged_tap_ids:
                    continue
                dt_tp = t0 - tp.time
                if dt_tp < -0.001:
                    if tp.time > t0 + 0.002:
                        break
                    continue
                if dt_tp > 0.015:
                    continue
                ov_l = max(float(tp.lane), l0)
                ov_r = min(float(tp.lane + tp.width), r0)
                if ov_r - ov_l >= 0.5:
                    sc = (abs(tp.center_lane - desired_start_lane), abs(dt_tp))
                    if sc < best_mt_score:
                        best_mt_score = sc
                        merged_tap = tp

        start_lane = desired_start_lane
        t_began_sl = t0
        sl_needs_slide_in = False
        began_kind_sl = "slide_start"
        began_nid_sl = s.note_id
        if merged_tap is not None:
            t_began_sl = merged_tap.time
            ov_l = max(float(merged_tap.lane), l0)
            ov_r = min(float(merged_tap.lane + merged_tap.width), r0)
            if (float(merged_tap.lane) + 0.15) <= desired_start_lane <= (float(merged_tap.lane + merged_tap.width) - 0.15):
                start_lane = desired_start_lane
            else:
                start_lane = 0.5 * (ov_l + ov_r)
            began_kind_sl = "tap_slide_start"
            began_nid_sl = merged_tap.note_id
        elif sp.kind == "ignore" or sp.trace:
            # For unconsumed ignore-start or trace-start slides (no touch.began judgment), run full
            # anti-steal so the slide's PHASE_BEGAN never steals an upcoming Tap/SlideStart.
            dummy_tr = TapNote(
                tick=sp.tick,
                time=t0,
                lane=sp.lane,
                width=sp.width,
                flick=None,
                critical=sp.critical,
                trace=True,
                note_id=s.note_id,
            )
            t_began_sl, start_lane, sl_needs_slide_in = _safe_trace_began(dummy_tr, began_targets)

        fid = pool.allocate_relaxed(t_began_sl, occ_end)
        if fid is None and ep.kind == "ignore":
            ig_min_hold = tap_hold_short_s if sp.kind != "ignore" else 0.020
            ig_tick_min = (last_ig_tick_t + 0.010) if last_ig_tick_t is not None else 0.0
            shrunk_end = _safe_release_time(max(t0 + ig_min_hold, ig_tick_min, t1 - 0.004), end_lane_chk)
            if shrunk_end < occ_end - 1e-6:
                occ_end = shrunk_end
                fid = pool.allocate_relaxed(t_began_sl, occ_end)
        if fid is None and has_end_flick and occ_end > ef_occ_raw:
            occ_end = ef_occ_raw
            fid = pool.allocate_relaxed(t_began_sl, occ_end)
        if fid is None and has_end_flick_long_tail:
            occ_end = max(t0 + 0.044, t1 + 0.028)
            has_end_flick_long_tail = False
            fid = pool.allocate_relaxed(t_began_sl, occ_end)
        if fid is None and t_began_sl < t0:
            # If stepping back collided with a full 10-finger chord right before t0, fall back to t0.
            fid = pool.allocate_relaxed(t0, occ_end)
            if fid is not None:
                merged_tap = None
                t_began_sl = t0
                start_lane = desired_start_lane
                sl_needs_slide_in = False
                began_kind_sl = "slide_start"
                began_nid_sl = s.note_id
        if fid is None and sp.kind == "ignore" and (t1 - t0) > 0.08:
            # An ignore-start slide has no start judgment; if 10 fingers are momentarily saturated
            # right at t0 (e.g. 0755_append SL#2019 at 38.188s when 10 fan-out rays start 6ms after
            # SL#1903 ends), wait up to 36ms for the first finger to free up before its first tick!
            for delay_ms in (0.012, 0.024, 0.036):
                t_try = t0 + delay_ms
                if t_try >= t1 - 0.02:
                    break
                fid = pool.allocate_relaxed(t_try, occ_end)
                if fid is not None:
                    merged_tap = None
                    t_began_sl = t_try
                    l_try, r_try = s.bounds_at(t_try)
                    start_lane = strat.static_lane if strat.mode == "static" else 0.5 * (l_try + r_try)
                    sl_needs_slide_in = False
                    began_kind_sl = "slide_start"
                    began_nid_sl = s.note_id
                    break
        if fid is None:
            warnings.append(f"Slide {s.note_id} at {t0:.3f}s exceeded 10 simultaneous fingers")
            continue
        if merged_tap is not None:
            slide_merged_tap_ids.add(merged_tap.note_id)
        assigned_slides.append((s, fid))
        rub_win = trace_flick_rub_windows.get(s.note_id)
        sy = _flick_start_y(fid, judge_y) if (has_end_flick and rub_win is None) else _finger_judge_y(fid, judge_y)

        x0 = _lane_to_norm_x(start_lane, cfg)
        raw_ops.append(
            NativeTouchOp(
                time_s=t_began_sl,
                finger_id=fid,
                phase=PHASE_BEGAN,
                norm_x=x0,
                norm_y=sy,
                priority=1,
                note_id=began_nid_sl,
                kind=began_kind_sl,
            )
        )
        is_unconsumed_sl = (merged_tap is None) and (sp.kind == "ignore" or sp.trace)
        if sl_needs_slide_in:
            x_center0 = _lane_to_norm_x(desired_start_lane, cfg)
            t_sl_in = t0
            if is_unconsumed_sl and (t_sl_in - t_began_sl) < 0.064 and _find_began_steals(t_sl_in, desired_start_lane, began_targets):
                t_sl_in = min(t1, t_began_sl + 0.065)
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_sl_in,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=x_center0,
                    norm_y=sy,
                    priority=2,
                    note_id=s.note_id,
                    kind="slide_move",
                )
            )
            x0 = x_center0

        # Sample continuous trajectory along pro-human strategy (static lightning / piecewise / smooth curve)
        track_end = (t1 - 0.006) if has_end_flick else (occ_end - 0.004)
        c_track_end = strat.lane_at(s, max(t0, track_end))
        if (
            has_end_flick
            and strat.mode != "static"
            and (er - el) >= 0.50
            and (c_track_end < el + 0.05 or c_track_end > er - 0.05 or abs(c_track_end - end_lane_primary) >= 0.45)
        ):
            end_lane_shifted = True
        slide_end_lane_map[s.note_id] = (end_lane_primary, end_lane_shifted)
        sample_times: List[float] = []
        if track_end > t0 + 0.006:
            t_cur = t0 + sample_dt
            while t_cur < track_end - 1e-4:
                sample_times.append(t_cur)
                t_cur += sample_dt
            for p in s.points[1:-1]:
                if t0 + 0.004 < p.time < track_end - 0.002:
                    sample_times.append(p.time)
            sample_times.append(track_end)
            sample_times.sort()

        ramp_dur = min(0.160, max(0.060, (t1 - t0) * 0.45))
        ramp_t0 = track_end - ramp_dur
        rub_theta = 0.0
        rub_dt_s = 0.012
        rub_omega = (2.0 * math.pi) / 0.105
        rub_y_mid = max(0.790, min(0.795, sy))
        rub_y_amp = 0.060
        last_emit_t = max(t0, t_began_sl)
        last_emit_x = x0
        last_lane_f = desired_start_lane if sl_needs_slide_in else start_lane
        last_end_bias = 0.0
        wiggle_sign = 1.0
        for st in sample_times:
            if rub_win is not None and st >= rub_win[0] - 1e-4:
                # Pro-human continuous moving-slide elliptical rub (こすり): sample at ~83Hz (12ms < 16.67ms
                # Unity 60fps frame) along a smooth 2D ellipse strictly inside the slide's bounds and the
                # judgment Y band [0.73, 0.86]. Unlike 2-point A<->B ping-pong, consecutive steps never
                # cancel to zero displacement on a Unity frame hitch and maintain vr >= 3.5/s at all 360°!
                # Stop >= 8ms before ft1 (t1) so final upward flick MOVED#1 sits cleanly without >22ms gap.
                if st > (t1 - 0.008) + 1e-4:
                    continue
                if st - last_emit_t < rub_dt_s - 0.0005:
                    continue
                sl_r, sr_r = s.bounds_at(st)
                rc = 0.5 * (sl_r + sr_r)
                rh = min(2.0, max(0.35, (sr_r - sl_r - 0.7) * 0.45))
                rub_theta -= rub_omega * max(rub_dt_s, st - last_emit_t)
                target_lane = max(sl_r + 0.30, min(sr_r - 0.30, rc + rh * math.cos(rub_theta)))
                rub_y = max(0.730, min(0.860, rub_y_mid + rub_y_amp * math.sin(rub_theta)))
                cx = _lane_to_norm_x(target_lane, cfg)
                raw_ops.append(
                    NativeTouchOp(
                        time_s=st,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=cx,
                        norm_y=rub_y,
                        priority=2,
                        note_id=s.note_id,
                        kind="slide_trace_rub",
                    )
                )
                last_emit_t = st
                last_emit_x = cx
                last_lane_f = target_lane
                continue
            is_ef_track_end = (
                has_end_flick
                and rub_win is None
                and abs(st - track_end) <= 1e-4
                and st > t_began_sl + 0.012
            )
            if st - last_emit_t < (0.0025 if is_ef_track_end else 0.006):
                continue
            target_lane = strat.lane_at(s, st, last_lane_f - last_end_bias)
            cur_end_bias = 0.0
            if end_lane_shifted and strat.mode != "vib_pad" and st >= ramp_t0 and track_end > ramp_t0 + 0.01:
                frac_r = max(0.0, min(1.0, (st - ramp_t0) / (track_end - ramp_t0)))
                if strat.mode == "static":
                    target_lane = strat.static_lane + (end_lane_primary - strat.static_lane) * frac_r
                else:
                    sl_r_st, sr_r_st = s.bounds_at(st)
                    end_bias = end_lane_primary - c_track_end
                    biased_lane = max(sl_r_st + 0.25, min(sr_r_st - 0.25, target_lane + end_bias * frac_r))
                    cur_end_bias = biased_lane - target_lane
                    target_lane = biased_lane
            # Unconsumed BEGAN+MOVED shield: never move an unconsumed ignore/trace slide start
            # into a began_targets danger zone within 65ms of PHASE_BEGAN.
            if is_unconsumed_sl and (st - t_began_sl) < 0.064:
                if _find_began_steals(st, target_lane, began_targets):
                    continue
            # Minimum-motion width-expansion damping: when a slide suddenly widens (e.g. [0..6]->[0..12]
            # on 0668_append SL#1336 @ 39.332s) and last_lane_f stays comfortably inside the bounds
            # for the next 120ms, glide gently at sub-flick speed (<= 10 lanes/s) instead of teleporting
            # 3 lanes in 1 frame and triggering an adjacent SlideEndFlick early as FAST BAD!
            # Scoped so fast curved slides moving away (e.g. 0555_append SL#1086/1038/1138/1141/1142)
            # are NEVER lagged behind and forced to teleport at t1-6ms.
            if strat.mode == "curve" and abs(target_lane - last_lane_f) >= 0.45:
                sl_now, sr_now = s.bounds_at(st)
                w_now = sr_now - sl_now
                sl_p40, sr_p40 = s.bounds_at(max(t0, st - 0.040))
                sl_p120, sr_p120 = s.bounds_at(max(t0, st - 0.120))
                widened = (w_now >= 7.0) or (w_now >= min(sr_p40 - sl_p40, sr_p120 - sl_p120) + 1.0)
                if widened:
                    sl_fut, sr_fut = s.bounds_at(min(t1, st + 0.060))
                    sl_fut2, sr_fut2 = s.bounds_at(min(t1, st + 0.120))
                    if (
                        (sl_now + 0.35) <= last_lane_f <= (sr_now - 0.35)
                        and (sl_fut + 0.35) <= last_lane_f <= (sr_fut - 0.35)
                        and (sl_fut2 + 0.35) <= last_lane_f <= (sr_fut2 - 0.35)
                    ):
                        max_step = max(0.08, 10.0 * (st - last_emit_t))
                        delta_l = target_lane - last_lane_f
                        if abs(delta_l) > max_step:
                            target_lane = last_lane_f + math.copysign(max_step, delta_l)
            cx = _lane_to_norm_x(target_lane, cfg)
            # Emit whenever moved meaningfully OR as gentle sub-flick keepalive.
            # During the final 48ms before a SlideEndFlick, tighten keepalive to 12ms (<1 Unity 60fps
            # frame) and ALWAYS emit at track_end (t1 - 6ms) so MOVED#1 has a crisp 8ms pre_dt!
            moved = abs(cx - last_emit_x) >= 0.0018
            keepalive_dt = 0.012 if (has_end_flick and rub_win is None and st >= (t1 - 0.048)) else 0.032
            keepalive = ((st - last_emit_t) >= keepalive_dt) or is_ef_track_end
            if moved or keepalive:
                emit_x = cx
                if not moved:
                    # Tiny 2.5px sub-flick wiggle keeps Unity touch state fresh without triggering flick
                    emit_x = max(0.02, min(0.98, cx + wiggle_sign * 0.0014))
                    wiggle_sign = -wiggle_sign
                raw_ops.append(
                    NativeTouchOp(
                        time_s=st,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=emit_x,
                        norm_y=sy,
                        priority=2,
                        note_id=s.note_id,
                        kind="slide_move",
                    )
                )
                last_emit_t = st
                last_emit_x = emit_x
                last_lane_f = target_lane
                last_end_bias = cur_end_bias

        # Slide end: Flick swipe on same finger OR exact release at t1
        end_x = _lane_to_norm_x(end_lane_primary, cfg)
        last_in_end_bounds = (
            ((el + 0.05) <= last_lane_f <= (er - 0.05))
            if (er - el) >= 0.20
            else (el <= last_lane_f <= er)
        )
        if (
            has_end_flick
            and rub_win is None
            and (not last_in_end_bounds or end_lane_shifted)
            and abs(end_x - last_emit_x) >= 0.025
            and (t1 - 0.006) > last_emit_t + 0.0025
            and not (
                is_unconsumed_sl
                and ((t1 - 0.006) - t_began_sl) < 0.064
                and _find_began_steals(t1 - 0.006, end_lane_primary, began_targets)
            )
        ):
            raw_ops.append(
                NativeTouchOp(
                    time_s=t1 - 0.006,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=end_x,
                    norm_y=sy,
                    priority=2,
                    note_id=s.note_id,
                    kind="slide_move",
                )
            )
            last_emit_t = t1 - 0.006
            last_emit_x = end_x
            last_lane_f = end_lane_primary
            last_in_end_bounds = True
        if has_end_flick:
            dx, dy = _flick_delta(ep.flick or "up")
            # Start MOVED#1 at t1 + 2ms so on-time sync lands strictly inside lateTouch() (>= t1)
            # with zero late penalty, while MOVED#2 at t1 + 20ms covers early sync down to -20ms
            # and PHASE_ENDED at t1 + 38ms hits the empirically optimal 0-LATE SlideEndFlick window!
            ft1 = max(t0 + flick_pre_s, t1 + 0.002)
            # Ensure a fresh UITouch MOVED timestamp <= 9.5ms (typically 8ms at t1 - 6ms) before ft1
            # so every SlideEndFlick (including shifted outer 4-chords) achieves full startup velocity!
            t_pre_anc = ft1 - 0.008
            if (
                rub_win is None
                and (ft1 - last_emit_t) > 0.0095
                and t_pre_anc >= last_emit_t + 0.0025
                and t_pre_anc > t_began_sl + 0.012
                and not (
                    is_unconsumed_sl
                    and (t_pre_anc - t_began_sl) < 0.064
                    and _find_began_steals(t_pre_anc, end_lane_primary, began_targets)
                )
            ):
                anc_x = end_x if abs(end_x - last_emit_x) >= 0.025 else last_emit_x
                if abs(anc_x - last_emit_x) < 0.0020:
                    anc_x = max(0.02, min(0.98, anc_x + wiggle_sign * 0.0018))
                    wiggle_sign = -wiggle_sign
                raw_ops.append(
                    NativeTouchOp(
                        time_s=t_pre_anc,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=anc_x,
                        norm_y=sy,
                        priority=2,
                        note_id=s.note_id,
                        kind="slide_move",
                    )
                )
                last_emit_t = t_pre_anc
                last_emit_x = anc_x
                if abs(end_x - last_emit_x) < 0.005:
                    last_lane_f = end_lane_primary
            ef_step2_s = 0.018 if has_end_flick_long_tail else flick_step2_s
            ft2 = ft1 + ef_step2_s
            # If MOVED#2 (unconsumed after MOVED#1 claims s's own SlideEndFlick!) would land inside
            # a DIFFERENT upcoming non-trace Flick's [-140ms, -25ms] early window (e.g. 0668_append
            # SL#1435_EF @ 39.567 -> SL#1336_EF[0..12] @ 39.685, or 0669_master SL#731..849 stacked
            # 敷 Trace-Flick ends every 106ms), fire 1 crisp full-amplitude swipe on ft1 and omit ft2,
            # BUT keep PHASE_ENDED >= 24ms after ft1 (> 1 full 60fps Unity frame of 16.67ms!) so
            # Unity NEVER collapses MOVED + ENDED into the same frame and wipes deltaPosition to 0!
            ft2_steals = any(
                oid != s.note_id
                and 0.025 <= (ft - ft2) <= 0.145
                and fl <= end_lane_primary <= fr
                for ft, fl, fr, oid in base_flick_targets
            )
            _is_up_ef = (ep.flick or "up") == "up"
            # Anchor flick displacement off last_emit_x whenever it is already inside the end bounds
            # so residual horizontal offset never flattens or inverts a directional left/right flick!
            flick_base_x = last_emit_x if (rub_win is None and last_in_end_bounds) else end_x
            if ft2_steals:
                fx1 = max(0.02, min(0.98, flick_base_x + dx * (1.15 if _is_up_ef else 1.05)))
                fy1 = max(0.65, min(0.88, sy + dy * (1.15 if _is_up_ef else 1.20)))
                ft_end = min(occ_end, _safe_release_time(ft1 + flick_step2_s + 0.006, end_lane_primary))
                ft_end = max(ft1 + 0.020, ft_end)
                raw_ops.append(
                    NativeTouchOp(
                        time_s=ft1,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=fx1,
                        norm_y=fy1,
                        priority=2,
                        note_id=s.note_id,
                        kind=f"slide_flick_{ep.flick}",
                    )
                )
                raw_ops.append(
                    NativeTouchOp(
                        time_s=ft_end,
                        finger_id=fid,
                        phase=PHASE_ENDED,
                        norm_x=fx1,
                        norm_y=fy1,
                        priority=0,
                        note_id=s.note_id,
                        kind="slide_end",
                    )
                )
            else:
                # Full-velocity 2-step swipe starting from _flick_start_y [0.820..0.865]:
                # Step 1 (t1 + 2ms) delivers >= 10.0/s (even >= 3.8/s on a 25ms frame hitch!) and
                # Step 2 (t1 + 20ms) delivers >= 3.9/s while keeping both strictly inside [0.65, 0.88].
                fx1 = max(0.02, min(0.98, flick_base_x + dx * (1.12 if _is_up_ef else 0.90)))
                fy1 = max(0.65, min(0.88, sy + dy * (1.12 if _is_up_ef else 1.05)))
                fx2 = max(0.02, min(0.98, flick_base_x + dx * (1.95 if _is_up_ef else 1.45)))
                fy2 = max(0.65, min(0.88, sy + dy * (1.95 if _is_up_ef else 1.90)))
                tail_hold = 0.018 if has_end_flick_long_tail else 0.006
                ft_end = min(occ_end, _safe_release_time(ft2 + tail_hold, end_lane_primary))
                ft_end = max(ft2 + tail_hold, ft_end)
                # Give PHASE_ENDED (at t1 + 38ms) a crisp in-band follow-through velocity when no
                # upcoming non-trace Flick sits within [+25ms, +145ms]. If early sync (-18..-35ms)
                # causes both ft1 (+2ms) and ft2 (+20ms) to land before t1 and get rejected by
                # SlideEndFlickNote.earlyTouch() (e.g. NEO APPEND M74 SL#920 with no guard finger),
                # PHASE_ENDED still fires at +38ms with touch.ended=true & vr >= 2.7/s -> 0 MISS
                # with ZERO added LATE latency!
                ft_end_steals = any(
                    oid != s.note_id
                    and 0.025 <= (ft - ft_end) <= 0.145
                    and fl <= end_lane_primary <= fr
                    and not (oid < 0 and (ft - ft_end) >= 0.025)
                    for ft, fl, fr, oid in base_flick_targets
                )
                fx_end, fy_end = fx2, fy2
                if not ft_end_steals and (ft_end - ft2) >= 0.014 and (ft_end - ft2) <= 0.024:
                    if _is_up_ef:
                        fy_end = (fy2 - 0.048) if (fy2 - 0.048) >= 0.654 else min(0.865, fy2 + 0.052)
                    else:
                        fx_end = max(0.02, min(0.98, fx2 + dx * 0.60))
                        fy_end = max(0.654, min(0.870, fy2 + dy * 0.50))
                raw_ops.append(
                    NativeTouchOp(
                        time_s=ft1,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=fx1,
                        norm_y=fy1,
                        priority=2,
                        note_id=s.note_id,
                        kind=f"slide_flick_{ep.flick}",
                    )
                )
                raw_ops.append(
                    NativeTouchOp(
                        time_s=ft2,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=fx2,
                        norm_y=fy2,
                        priority=2,
                        note_id=s.note_id,
                        kind=f"slide_flick_{ep.flick}",
                    )
                )
                raw_ops.append(
                    NativeTouchOp(
                        time_s=ft_end,
                        finger_id=fid,
                        phase=PHASE_ENDED,
                        norm_x=fx_end,
                        norm_y=fy_end,
                        priority=0,
                        note_id=s.note_id,
                        kind="slide_end",
                    )
                )
        else:
            raw_ops.append(
                NativeTouchOp(
                    time_s=occ_end,
                    finger_id=fid,
                    phase=PHASE_ENDED,
                    norm_x=end_x,
                    norm_y=sy,
                    priority=0,
                    note_id=s.note_id,
                    kind="slide_end",
                )
            )

    # 2. Separate non-trace Taps/Flicks from Trace Notes and build Trace Sweep Chains (扫键)
    non_trace_taps = [n for n in chart.taps if not n.trace and n.flick not in ("up", "left", "right")]
    non_trace_flicks = [n for n in chart.taps if not n.trace and n.flick in ("up", "left", "right")]
    raw_traces = [n for n in chart.taps if n.trace and n.flick not in ("up", "left", "right")]
    raw_trace_flicks = [n for n in chart.taps if n.trace and n.flick in ("up", "left", "right")]

    # Collect already-scheduled flick swipes (time, lane_center, direction) for Trace-Flick sharing
    scheduled_flicks: List[Tuple[float, float, str]] = []
    for s, _ in assigned_slides:
        if s.end_point.flick in ("up", "left", "right"):
            el, er = s.bounds_at(s.end_time)
            scheduled_flicks.append((s.end_time, 0.5 * (el + er), s.end_point.flick))

    # Filter out pure Traces already continuously covered by an ACTUAL emitted primary slide finger
    # (check real emitted finger lifetime, lane, and judge-band Y across [n.time, n.time + 10ms] —
    # NEVER raw s.bounds_at(n.time), and NEVER a finger actively flicking away out of the judge line!).
    slide_tracks: Dict[int, List[Tuple[float, int, float, float, str]]] = {}
    _span_x = max(1e-6, cfg.lane_right - cfg.lane_left)
    for _op in raw_ops:
        _lane_op = (_op.norm_x - cfg.lane_left) / _span_x * 12.0
        slide_tracks.setdefault(_op.finger_id, []).append(
            (_op.time_s, _op.phase, _lane_op, _op.norm_y, _op.kind)
        )
    for _evs in slide_tracks.values():
        _evs.sort(key=lambda x: x[0])

    def _slide_finger_covers_trace(n: TapNote) -> bool:
        # Require an actual emitted slide finger to be actively down AT n.time (or arriving within
        # +2ms) AND remain pressed, inside [lo_l, hi_l], inside the judge Y band (>= 0.65), and
        # not actively flicking away continuously through n.time + 10ms!
        lo_l = float(n.lane) - 0.45
        hi_l = float(n.lane + n.width) + 0.45
        for _evs in slide_tracks.values():
            for dt_chk in (0.0, 0.002):
                t_chk = n.time + dt_chk
                t_hold = t_chk + 0.010
                last_ev = None
                idx_after = len(_evs)
                for i, ev in enumerate(_evs):
                    if ev[0] <= t_chk + 1e-6:
                        last_ev = ev
                    else:
                        idx_after = i
                        break
                if (
                    last_ev is None
                    or last_ev[1] == PHASE_ENDED
                    or not (lo_l <= last_ev[2] <= hi_l)
                    or last_ev[3] < 0.65
                    or "flick" in last_ev[4]
                ):
                    continue
                # Verify no event during [t_chk, t_hold] lifts, flicks away, or leaves [lo_l, hi_l]
                ok_span = True
                for ev in _evs[idx_after:]:
                    if ev[0] > t_hold + 1e-6:
                        break
                    if (
                        ev[1] == PHASE_ENDED
                        or not (lo_l <= ev[2] <= hi_l)
                        or ev[3] < 0.65
                        or "flick" in ev[4]
                    ):
                        ok_span = False
                        break
                if ok_span:
                    return True
        return False

    uncovered_traces: List[TapNote] = []
    for n in raw_traces:
        if not _slide_finger_covers_trace(n):
            uncovered_traces.append(n)

    # Keep ALL Trace-Flicks eligible for dedicated fingers (do NOT blindly skip stacked Trace-Flicks
    # on top of Slide-End Flicks or Tap Flicks — in real PJSK fireworks stacks like 0671 APPEND,
    # 1 swipe frame only claims 1 flick layer so skipping stacked Trace-Flicks causes MISSes!).
    uncovered_trace_flicks: List[TapNote] = list(raw_trace_flicks)

    # Greedily assemble Trace Sweep Chains (扫键):
    # - Pro-human rule: if a Tap is followed by a Trace (within 2..320ms & reachable lanes),
    #   DO NOT lift the Tap finger — keep holding and sweep continuously through ALL Traces!
    # - Consecutive Traces within 2..320ms chain onto the same sweeping finger!
    # - A Trace-Flick right after a Tap or Sweep chain attaches as the finger's ending flick!
    sweep_chains: List[_TraceSweepChain] = []
    consumed_tap_ids = set(slide_merged_tap_ids)

    def _spatially_reachable(l1: float, r1: float, c1: float, l2: float, r2: float, c2: float) -> Tuple[bool, float]:
        # Overlap/touch within 2.5 lanes OR center distance <= 6.5 lanes
        gap = max(0.0, l2 - r1, l1 - r2)
        dist = abs(c2 - c1)
        return (gap <= 2.5 or dist <= 6.5), dist

    def _sweep_crosses_flick(t_prev: float, c_prev: float, t_next: float, c_next: float) -> bool:
        """Prevent wide fast horizontal sweeps from crossing right through an upcoming Flick's
        early window (e.g. MarbleBlue APPEND t=33.22s TAP#198 -> TAP#201 sweeping across TAP#200)."""
        if abs(c_next - c_prev) <= 1.8:
            return False
        lo_x = min(c_prev, c_next)
        hi_x = max(c_prev, c_next)
        for ft, fl, fr, _ in all_flick_targets:
            # Sweep segment [t_prev, t_next] overlaps the flick's early window [ft - 0.125, ft - 0.015]
            win_l = ft - 0.125
            win_r = ft - 0.015
            if t_prev <= win_r and t_next >= win_l and hi_x >= fl and lo_x <= fr:
                return True
        return False

    uncovered_traces.sort(key=lambda n: (n.time, n.lane))
    _tap_by_id_sw = {n.note_id: n for n in chart.taps}
    for tr in uncovered_traces:
        tr_l, tr_r, tr_c = float(tr.lane), float(tr.lane + tr.width), tr.center_lane
        best_kind = ""
        best_score = (1e9, 1e9)
        best_chain: Optional[_TraceSweepChain] = None
        best_tap: Optional[TapNote] = None

        # Option A: continue an existing open sweep chain
        for ch in sweep_chains:
            dt = tr.time - ch.last_t
            if 0.002 <= dt <= 0.320:
                ok, dist = _spatially_reachable(ch.last_l, ch.last_r, ch.last_lane, tr_l, tr_r, tr_c)
                if ok and not _sweep_crosses_flick(ch.last_t, ch.last_lane, tr.time, tr_c):
                    # Sub-frame Unity skip guard: never drag a sweep finger outside a recent Trace
                    # waypoint's safe hitbox ([l-0.50, r+0.50]) within < 30ms (~1.8 Unity 60fps
                    # frames) of that waypoint! Otherwise Unity collapses the ultra-fast fan into
                    # 1 frame and drops the earlier Trace as pure MISS (e.g. 0668_master 52.68..52.71s
                    # 7.4ms outward fan TAP#555..#562 dropping 2-3 MISSes at Combo 838!).
                    _next_l = (
                        max(tr_l + 0.25, min(tr_r - 0.25, ch.last_lane))
                        if (tr_r - tr_l) >= 0.50
                        else tr_c
                    )
                    _skips_recent = False
                    for _wt_p, _, _wnid_p, _wk_p in reversed(ch.waypoints):
                        if tr.time - _wt_p >= 0.030:
                            break
                        if _wk_p == "trace":
                            _tn_p = _tap_by_id_sw.get(_wnid_p)
                            if _tn_p is not None:
                                if not ((float(_tn_p.lane) - 0.50) <= _next_l <= (float(_tn_p.lane + _tn_p.width) + 0.50)):
                                    _skips_recent = True
                                    break
                    if _skips_recent:
                        continue
                    # Weight elapsed silence strongly (16 lanes/s) so a stale ~300ms-old chain from
                    # a previous beat NEVER steals a Trace out of an active 10..20ms 32nd-note sweep
                    # (e.g. 0499_append TAP#561 @ 65.743s stealing TAP#565 @ 66.059s from TAP#564!).
                    score = (dist + dt * 16.0, dt)
                    if score < best_score:
                        best_score = score
                        best_kind = "chain"
                        best_chain = ch

        # Option B: attach to a fresh preceding non-trace Tap (classic 扫键: 点键后接 Trace 不松手!)
        for tp in non_trace_taps:
            if tp.note_id in consumed_tap_ids:
                continue
            dt = tr.time - tp.time
            if dt < 0.002:
                if tp.time > tr.time:
                    break
                continue
            if dt > 0.320:
                continue
            ok, dist = _spatially_reachable(
                float(tp.lane), float(tp.lane + tp.width), tp.center_lane, tr_l, tr_r, tr_c
            )
            if ok and not _sweep_crosses_flick(tp.time, tp.center_lane, tr.time, tr_c):
                # Prefer a fresh Tap if it is closer & recent (don't let a 250ms-old tap steal from a 20ms chain)
                score = (dist - 0.15 + dt * 16.0, dt)
                if score < best_score:
                    best_score = score
                    best_kind = "tap"
                    best_tap = tp

        if best_kind == "chain" and best_chain is not None:
            best_chain.waypoints.append((tr.time, tr_c, tr.note_id, "trace"))
            best_chain.last_l = tr_l
            best_chain.last_r = tr_r
        elif best_kind == "tap" and best_tap is not None:
            consumed_tap_ids.add(best_tap.note_id)
            sweep_chains.append(
                _TraceSweepChain(
                    anchor_tap=best_tap,
                    waypoints=[
                        (best_tap.time, best_tap.center_lane, best_tap.note_id, "tap"),
                        (tr.time, tr_c, tr.note_id, "trace"),
                    ],
                    first_trace=tr,
                    last_l=tr_l,
                    last_r=tr_r,
                )
            )
        else:
            sweep_chains.append(
                _TraceSweepChain(
                    anchor_tap=None,
                    waypoints=[(tr.time, tr_c, tr.note_id, "trace")],
                    first_trace=tr,
                    last_l=tr_l,
                    last_r=tr_r,
                )
            )

    # 2a. Pro-Human Moving-Slide Continuous Rubbing (こすり) for Stacked / Consecutive Trace-Flick UP!
    #     Runs BEFORE sweep_chains end_flick attachment so preceding Taps NEVER rip the first 1-2
    #     Trace-Flicks out of a stacked stream (e.g. 0766_master 105.84..107.73s 84x full-width
    #     Trace-Flick UP @ 22.7ms, 63.84..64.09s 12x wave, 0543_append 4x29, 0783_master 55x)!
    #     Treats stacked/consecutive Trace-Flick UP clusters like a continuously moving slide inside
    #     the judgment zone (83Hz / 12ms smooth 2D ellipse, y in [0.73, 0.86], vr >= 3.5/s at ALL 360°),
    #     avoiding any concurrent non-trace base_flick_targets dynamically per timestamp!
    def _widest_safe_subinterval(
        lo: float, hi: float, blocks: List[Tuple[float, float]]
    ) -> Optional[Tuple[float, float]]:
        if hi < lo:
            return None
        segs: List[Tuple[float, float]] = [(lo, hi)]
        for bl, br in blocks:
            next_segs: List[Tuple[float, float]] = []
            for sl, sr in segs:
                if br <= sl or bl >= sr:
                    next_segs.append((sl, sr))
                else:
                    if sl < bl:
                        next_segs.append((sl, bl))
                    if br < sr:
                        next_segs.append((br, sr))
            segs = next_segs
            if not segs:
                return None
        best = max(segs, key=lambda ab: ab[1] - ab[0])
        return best

    def _slide_end_flick_immune_at(t_q: float, oid: int, allow_up_until_end: bool = True) -> bool:
        """True if base_flick_target `oid` is an active SlideEndFlickNote that CANNOT be
        early-stolen by an in-band continuous MOVED (!touch.ended, y in [0.65, 0.88]) at `t_q`.
        For FlickDirection.Up, even lateTouch() (under +20ms clock drift) always has
        isCorrectDirection === true; for directional left/right SlideEndFlicks, stay >= 32ms
        before s_t1 so even +25ms late drift remains inside earlyTouch() (rejected 100%).
        """
        info = active_slide_end_flicks.get(oid)
        if info is None:
            return False
        s_t0, s_t1, s_dir = info
        if t_q < s_t0 + 0.010:
            return False
        if s_dir == "up" and allow_up_until_end:
            return t_q <= s_t1 + 0.004
        return t_q <= s_t1 - 0.032

    rub_consumed_tf_ids: set[int] = set()
    _tf_up_all = sorted(
        [n for n in uncovered_trace_flicks if n.flick == "up"],
        key=lambda x: (x.time, x.lane),
    )
    if len(_tf_up_all) >= 2:
        _raw_rub_chains: List[List[TapNote]] = []
        for _n in _tf_up_all:
            _nl, _nr = float(_n.lane), float(_n.lane + _n.width)
            _best_ci = -1
            _best_sc = (1e9, 1e9)
            for _ci, _rc in enumerate(_raw_rub_chains):
                _last = _rc[-1]
                _dt = _n.time - _last.time
                if _dt < 0.0 or _dt > 0.135:
                    continue
                _ll, _lr = float(_last.lane), float(_last.lane + _last.width)
                _ov = min(_nr, _lr) - max(_nl, _ll)
                if _dt < 0.005:
                    # Simultaneous notes only merge into 1 finger if they genuinely overlap
                    if _ov < 1.5:
                        continue
                elif _dt > 0.115:
                    # Wider gap (115..135ms, e.g. 0487_master 118.1ms 5x full-width TR_FL_up)
                    # only chains when consecutive notes substantially overlap in lane space
                    if _ov < 2.0:
                        continue
                else:
                    # Consecutive moving-slide continuity: overlapping, touching, or within 1.5 lanes
                    # (fast <=60ms wave sweeps like 0668_master 109.36..109.79s allow up to 6.5-lane
                    # center jumps so one continuous 2-finger rub wave tracks the entire stream instead
                    # of spawning 2 overlapping 4-finger waves at 360 batches/s!).
                    _max_cdiff = 6.5 if _dt <= 0.060 else 4.5
                    if _ov < -1.5 and abs(_n.center_lane - _last.center_lane) > _max_cdiff:
                        continue
                _sc = (_dt, abs(_n.center_lane - _last.center_lane))
                if _sc < _best_sc:
                    _best_sc = _sc
                    _best_ci = _ci
            if _best_ci >= 0:
                _raw_rub_chains[_best_ci].append(_n)
            else:
                _raw_rub_chains.append([_n])

        # Split any chain around notes completely blocked by an upcoming non-trace base_flick_target
        # that CAN be early-stolen (i.e. SingleFlickNote/TapFlick or non-active/imminent directional
        # SlideEndFlick). Active enclosing SlideEndFlick UP slides (e.g. 0668_append SL#1361 & SL#1595,
        # 0783_master SL#1704) are immune to early-steal by in-band continuous rubbing (SlideEndFlickNote.ts
        # earlyTouch() rejects whenever lastActiveTime === time.now or !touch.ended && hitbox.contains(pos)),
        # so keep the entire overlay Trace-Flick stream in one smooth continuous rub instead of amputating
        # the tail into fragile single-step flicks!
        _qual_rub_runs: List[List[TapNote]] = []
        for _rc in _raw_rub_chains:
            if len(_rc) < 2:
                continue
            _cur_run: List[TapNote] = []
            for _n in _rc:
                _ilo = float(_n.lane) + 0.30
                _ihi = float(_n.lane + _n.width) - 0.30
                if _ihi < _ilo:
                    _ilo = _ihi = _n.center_lane
                # SingleFlickNote (oid < 0) ONLY activates via claimStart(BEGAN) once time >= ft - 125ms
                # and rejects any touch with startTime < ft - 125ms; an already-active rub finger
                # (PHASE_MOVED) therefore CANNOT early-steal an unactivated SingleFlickNote at ft - t >= 25ms!
                # Blocking on oid < 0 here previously shattered 0783_append M110 #1690..#1695 into
                # fragile 1-step standalone flicks (#1691/#1692 -> MISS).
                _up_blocks = [
                    (fl, fr)
                    for ft, fl, fr, oid in base_flick_targets
                    if oid != (-_n.note_id)
                    and 0.015 <= (ft - _n.time) <= 0.145
                    and not (oid < 0 and (ft - _n.time) >= 0.025)
                    and not _slide_end_flick_immune_at(_n.time, oid)
                ]
                _safe_sub = _widest_safe_subinterval(_ilo, _ihi, _up_blocks)
                if _safe_sub is not None:
                    _cur_run.append(_n)
                else:
                    if len(_cur_run) >= 3 or (len(_cur_run) >= 2 and (_cur_run[-1].time - _cur_run[0].time) <= 0.060):
                        _qual_rub_runs.append(_cur_run)
                    _cur_run = []
            if len(_cur_run) >= 3 or (len(_cur_run) >= 2 and (_cur_run[-1].time - _cur_run[0].time) <= 0.060):
                _qual_rub_runs.append(_cur_run)

        _rub_dt_s = 0.012  # ~83.3Hz (< 16.67ms Unity 60fps frame -> 0 empty Stationary frames!)
        _rub_omega = (2.0 * math.pi) / 0.105  # ~59.84 rad/s (vr_min >= 3.8/s at ALL 360°)
        _rub_y_amp = 0.065  # stays strictly inside [0.730, 0.860] judgment band!

        for _rc in _qual_rub_runs:
            _t0_r = _rc[0].time
            _t1_r = _rc[-1].time

            # Group notes by distinct timestamps for smooth moving-slide interpolation [cl(t), cr(t)]
            _ts_groups: List[Tuple[float, float, float, int]] = []  # (time, l, r, rep_nid)
            for _cn in _rc:
                _cl_n, _cr_n = float(_cn.lane), float(_cn.lane + _cn.width)
                if _ts_groups and abs(_cn.time - _ts_groups[-1][0]) < 1e-4:
                    _pt, _pl, _pr, _pnid = _ts_groups[-1]
                    _il, _ir = max(_pl, _cl_n), min(_pr, _cr_n)
                    if _ir - _il >= 1.0:
                        _ts_groups[-1] = (_pt, _il, _ir, _pnid)
                    else:
                        _ts_groups[-1] = (_pt, min(_pl, _cl_n), max(_pr, _cr_n), _pnid)
                else:
                    _ts_groups.append((_cn.time, _cl_n, _cr_n, _cn.note_id))

            def _bounds_in_run(tq: float) -> Tuple[float, float, int]:
                if tq <= _ts_groups[0][0]:
                    return _ts_groups[0][1], _ts_groups[0][2], _ts_groups[0][3]
                if tq >= _ts_groups[-1][0]:
                    return _ts_groups[-1][1], _ts_groups[-1][2], _ts_groups[-1][3]
                for _gi in range(len(_ts_groups) - 1):
                    _tA, _lA, _rA, _nA = _ts_groups[_gi]
                    _tB, _lB, _rB, _nB = _ts_groups[_gi + 1]
                    if _tA <= tq <= _tB:
                        _span_g = max(1e-6, _tB - _tA)
                        _f = (tq - _tA) / _span_g
                        return _lA + (_lB - _lA) * _f, _rA + (_rB - _rA) * _f, (_nA if _f < 0.5 else _nB)
                return _ts_groups[-1][1], _ts_groups[-1][2], _ts_groups[-1][3]

            # If a non-trace base flick sits right before/on _rc[0] (e.g. 0766_master TAP#726 @ 105.8182s
            # before #727..#810 @ 105.8409s), land >= 8ms AFTER that base flick so it clears cleanly first!
            _pre_base_after = 0.0
            _cl0, _cr0, _ = _bounds_in_run(_t0_r)
            for _ft, _fl, _fr, _oid in base_flick_targets:
                if (_t0_r - 0.045) <= _ft <= (_t0_r + 0.015) and _fl <= _cr0 and _fr >= _cl0:
                    _pre_base_after = max(_pre_base_after, _ft + 0.008)

            # Cap rub end before any full-blocking upcoming base_flick_target after _t1_r
            _cl1, _cr1, _ = _bounds_in_run(_t1_r)
            _max_rub_end = _t1_r + 0.036
            for _ft, _fl, _fr, _oid in base_flick_targets:
                if _ft > _t0_r + 0.015 and (_ft - _t1_r) <= 0.160 and _fl <= _cr1 and _fr >= _cl1:
                    _sub_end = _widest_safe_subinterval(_cl1 + 0.30, _cr1 - 0.30, [(_fl, _fr)])
                    if _sub_end is None:
                        _s_info = active_slide_end_flicks.get(_oid)
                        if _s_info is not None and _t1_r >= _s_info[0] + 0.010:
                            _cap_t = (_s_info[1] + 0.004) if _s_info[2] == "up" else (_s_info[1] - 0.032)
                            _max_rub_end = min(_max_rub_end, _cap_t)
                        elif _oid < 0:
                            # End rub cleanly before upcoming SingleFlickNote activates (~ft - 25ms)
                            _max_rub_end = min(_max_rub_end, _ft - 0.026)
                        else:
                            _max_rub_end = min(_max_rub_end, _ft - 0.148)
            if _max_rub_end < _t1_r - 0.025:
                continue

            # Choose steal-free BEGAN time & lane inside _rc[0].
            # Prefer landing 36ms before _t0_r (when steal-free & after any preceding base flick)
            # so MOVED#1 arrives at _t0_r - 18ms (giving the first note pre-arrival rubbing frames
            # just like interior notes, e.g. 0647_master #461 and 0487_master #787!).
            def _pick_safe_lane_at(t_q: float, lo_q: float, hi_q: float, pref_q: Optional[float] = None) -> Optional[float]:
                _c_q = pref_q if pref_q is not None else 0.5 * (lo_q + hi_q)
                _c_q = max(lo_q, min(hi_q, _c_q))
                if not _find_began_steals(t_q, _c_q, began_targets):
                    return _c_q
                _best_l = None
                _best_d = 1e9
                _cl_scan = lo_q
                while _cl_scan <= hi_q + 1e-6:
                    if not _find_began_steals(t_q, _cl_scan, began_targets):
                        _d = abs(_cl_scan - _c_q)
                        if _d < _best_d:
                            _best_d = _d
                            _best_l = _cl_scan
                    _cl_scan += 0.25
                return _best_l

            _ilo0 = min(_cr0 - 0.30, _cl0 + 0.30) if (_cr0 - _cl0) >= 0.60 else 0.5 * (_cl0 + _cr0)
            _ihi0 = max(_cl0 + 0.30, _cr0 - 0.30) if (_cr0 - _cl0) >= 0.60 else 0.5 * (_cl0 + _cr0)
            _tb_r = max(_pre_base_after, max(0.0, _t0_r - flick_pre_s))
            _lb_r: Optional[float] = None
            for _pre_lead in (0.036, 0.024, flick_pre_s):
                _cand_tb = max(0.0, _t0_r - _pre_lead)
                if _cand_tb < _pre_base_after:
                    continue
                # Ensure the earlier pre-landing window doesn't collide with a co-temporal base flick
                _pre_fl_hit = any(
                    -0.020 <= (ft - (_cand_tb + flick_pre_s)) <= 0.145
                    and fl <= _ihi0
                    and fr >= _ilo0
                    and not _slide_end_flick_immune_at(_cand_tb + flick_pre_s, oid)
                    for ft, fl, fr, oid in base_flick_targets
                )
                if _pre_lead > flick_pre_s and _pre_fl_hit:
                    continue
                _cand_lb = _pick_safe_lane_at(_cand_tb, _ilo0, _ihi0)
                if _cand_lb is not None:
                    _tb_r = _cand_tb
                    _lb_r = _cand_lb
                    break
            if _lb_r is None and (_t0_r + 0.004) >= _pre_base_after:
                _alt_tb = _t0_r + 0.004
                _alt_lb = _pick_safe_lane_at(_alt_tb, _ilo0, _ihi0)
                if _alt_lb is not None:
                    _tb_r = _alt_tb
                    _lb_r = _alt_lb
            if _lb_r is None:
                _stb, _slb, _ = _safe_trace_began(_rc[0], began_targets)
                if _stb >= _pre_base_after and not _find_began_steals(_stb, _slb, began_targets):
                    _tb_r = _stb
                    _lb_r = _slb
            if _lb_r is None:
                continue

            # Build smooth continuous 83Hz moving-slide elliptical trajectory.
            # Align PHASE_BEGAN directly onto the ellipse perimeter at `phase_offset` (when steal-free)
            # so step 1 -> step 2 -> step 3 sweep monotonically along one continuous arc with ZERO
            # center-jump X-reversal cancellation (prevents 2-3 step vr dips like 1.51/s on 0647 #461
            # and 0697 #785!).
            def _build_rub_trajectory(
                tb: float,
                lb_init: float,
                t_end_limit: float,
                phase_offset: float,
                time_offset: float,
                lane_half: int,  # 0 = full safe interval, -1 = left half, +1 = right half
            ) -> Optional[Tuple[float, float, float, List[Tuple[float, float, float, int]], float]]:
                _pts: List[Tuple[float, float, float, int]] = []  # (t, lane_f, y_off, nid)
                _t_cur = max(tb + flick_pre_s, _t0_r - 0.018) + time_offset
                _min_w_seen = 12.0
                _theta = phase_offset
                _first_step = True
                _lb_start = lb_init
                _yoff_start = 0.0
                # Compute perimeter-aligned BEGAN position at _t_cur's safe interval
                _cl_0, _cr_0, _ = _bounds_in_run(_t_cur)
                _lo_0 = _cl_0 + 0.35 if (_cr_0 - _cl_0) >= 0.70 else 0.5 * (_cl_0 + _cr_0)
                _hi_0 = _cr_0 - 0.35 if (_cr_0 - _cl_0) >= 0.70 else 0.5 * (_cl_0 + _cr_0)
                _blk_0: List[Tuple[float, float]] = [
                    (fl, fr)
                    for ft, fl, fr, oid in base_flick_targets
                    if -0.020 <= (ft - _t_cur) <= 0.145
                    and not (oid < 0 and (ft - _t_cur) >= 0.025)
                    and not _slide_end_flick_immune_at(_t_cur, oid)
                ]
                if (_t_cur - tb) < 0.064:
                    for _tt, _tl, _tr in began_targets:
                        if 0.008 <= (_tt - _t_cur) <= 0.145:
                            _blk_0.append((_tl, _tr))
                _sub_0 = _widest_safe_subinterval(_lo_0, _hi_0, _blk_0)
                if _sub_0 is not None:
                    _sl_0, _sr_0 = _sub_0
                    _w_0 = _sr_0 - _sl_0
                    if lane_half < 0 and _w_0 >= 3.0:
                        _sr_0 = _sl_0 + 0.55 * _w_0
                    elif lane_half > 0 and _w_0 >= 3.0:
                        _sl_0 = _sr_0 - 0.55 * _w_0
                    _cm_0 = 0.5 * (_sl_0 + _sr_0)
                    _rx_0 = min(2.2, max(0.0, (_sr_0 - _sl_0) * 0.48))
                    _cand_perim = max(_sl_0, min(_sr_0, _cm_0 + _rx_0 * math.cos(phase_offset)))
                    if not _find_began_steals(tb, _cand_perim, began_targets):
                        _lb_start = _cand_perim
                        _yoff_start = _rub_y_amp * math.sin(phase_offset)

                _prev_l_r = _lb_start
                _prev_y_r = _yoff_start
                _prev_t_r = tb
                while _t_cur <= t_end_limit + 1e-6:
                    _cl_t, _cr_t, _nid_t = _bounds_in_run(_t_cur)
                    _lo_t = _cl_t + 0.35 if (_cr_t - _cl_t) >= 0.70 else 0.5 * (_cl_t + _cr_t)
                    _hi_t = _cr_t - 0.35 if (_cr_t - _cl_t) >= 0.70 else 0.5 * (_cl_t + _cr_t)
                    _blocks_t: List[Tuple[float, float]] = [
                        (fl, fr)
                        for ft, fl, fr, oid in base_flick_targets
                        if -0.020 <= (ft - _t_cur) <= 0.145
                        and not (oid < 0 and (ft - _t_cur) >= 0.025)
                        and not _slide_end_flick_immune_at(_t_cur, oid)
                    ]
                    if (_t_cur - tb) < 0.064:
                        for _tt, _tl, _tr in began_targets:
                            if 0.008 <= (_tt - _t_cur) <= 0.145:
                                _blocks_t.append((_tl, _tr))
                    _sub = _widest_safe_subinterval(_lo_t, _hi_t, _blocks_t)
                    if _sub is None:
                        return None
                    _sl_t, _sr_t = _sub
                    _w_t = _sr_t - _sl_t
                    if _w_t < _min_w_seen:
                        _min_w_seen = _w_t
                    if lane_half < 0 and _w_t >= 3.0:
                        _sr_t = _sl_t + 0.55 * _w_t
                    elif lane_half > 0 and _w_t >= 3.0:
                        _sl_t = _sr_t - 0.55 * _w_t
                    _cm_t = 0.5 * (_sl_t + _sr_t)
                    _rx_t = min(2.2, max(0.0, (_sr_t - _sl_t) * 0.48))
                    if _first_step:
                        _dth_first = max(0.85, min(1.20, _rub_omega * max(flick_pre_s, _t_cur - tb)))
                        _theta = phase_offset - _dth_first
                        _first_step = False
                    else:
                        _theta -= _rub_omega * _rub_dt_s
                    _tlane = max(_sl_t, min(_sr_t, _cm_t + _rx_t * math.cos(_theta)))
                    _yoff = _rub_y_amp * math.sin(_theta)
                    # Velocity floor guard: when the note wave moves rapidly in the opposite direction
                    # of cos(theta), advance phase slightly so BOTH 1-step speed (>= 3.8/s) AND
                    # 2-step coalesced speed (when two 12ms packets land in one 16.67ms Unity frame,
                    # >= 3.0/s) NEVER dip into marginal territory!
                    _step_dt_r = max(1e-4, _t_cur - _prev_t_r)
                    _dx_h = ((_tlane - _prev_l_r) / 12.0) * _span_x * (16.0 / 9.0)
                    _dy_h = _yoff - _prev_y_r
                    _vr1_ok = (math.hypot(_dx_h, _dy_h) / _step_dt_r) >= 3.8
                    _p2_ref: Optional[Tuple[float, float, float]] = None
                    if len(_pts) >= 2:
                        _p2_ref = (_pts[-2][0], _pts[-2][1], _pts[-2][2])
                    elif len(_pts) == 1:
                        _p2_ref = (tb, _lb_start, _yoff_start)
                    _vr2_ok = True
                    if _p2_ref is not None:
                        _dt2_r = max(1e-4, _t_cur - _p2_ref[0])
                        _dx2_h = ((_tlane - _p2_ref[1]) / 12.0) * _span_x * (16.0 / 9.0)
                        _dy2_h = _yoff - _p2_ref[2]
                        _vr2_ok = (math.hypot(_dx2_h, _dy2_h) / _dt2_r) >= 3.0
                    if not (_vr1_ok and _vr2_ok):
                        for _bump in (0.45, 0.90, 1.35, 1.80):
                            _th_b = _theta - _bump
                            _tl_b = max(_sl_t, min(_sr_t, _cm_t + _rx_t * math.cos(_th_b)))
                            _yo_b = _rub_y_amp * math.sin(_th_b)
                            _dx_b = ((_tl_b - _prev_l_r) / 12.0) * _span_x * (16.0 / 9.0)
                            _dy_b = _yo_b - _prev_y_r
                            if (math.hypot(_dx_b, _dy_b) / _step_dt_r) < 3.8:
                                continue
                            if _p2_ref is not None:
                                _dx2_b = ((_tl_b - _p2_ref[1]) / 12.0) * _span_x * (16.0 / 9.0)
                                _dy2_b = _yo_b - _p2_ref[2]
                                if (math.hypot(_dx2_b, _dy2_b) / _dt2_r) < 3.0:
                                    continue
                            _theta, _tlane, _yoff = _th_b, _tl_b, _yo_b
                            break
                    _pts.append((_t_cur, _tlane, _yoff, _nid_t))
                    _prev_l_r, _prev_y_r, _prev_t_r = _tlane, _yoff, _t_cur
                    _t_cur += _rub_dt_s
                if len(_pts) < 2:
                    return None
                return tb, _lb_start, _yoff_start, _pts, _min_w_seen

            _primary_traj = _build_rub_trajectory(_tb_r, _lb_r, _max_rub_end, 0.0, 0.0, 0)
            if _primary_traj is None:
                continue
            _tb_p, _lb_p, _yoff_p, _rub_pts, _min_safe_w = _primary_traj
            _t_rel_raw = _rub_pts[-1][0] + 0.020
            _t_rel_r = _safe_release_time(_t_rel_raw, _rub_pts[-1][1])
            _rfid = pool.allocate_packed(_tb_p, _t_rel_r)
            if _rfid is None and _t_rel_r > _t_rel_raw:
                _t_rel_r = _t_rel_raw
                _rfid = pool.allocate_packed(_tb_p, _t_rel_r)
            if _rfid is None:
                continue

            _ry_base = _finger_judge_y(_rfid, judge_y)
            _ry_mid = max(0.795, min(0.795, _ry_base))  # center ellipse cleanly inside [0.730, 0.860]
            raw_ops.append(
                NativeTouchOp(
                    time_s=_tb_p,
                    finger_id=_rfid,
                    phase=PHASE_BEGAN,
                    norm_x=_lane_to_norm_x(_lb_p, cfg),
                    norm_y=max(0.725, min(0.865, _ry_mid + _yoff_p)),
                    priority=1,
                    note_id=_rc[0].note_id,
                    kind="trace_began",
                )
            )
            for _rt, _rlane, _ryoff, _rnid in _rub_pts:
                raw_ops.append(
                    NativeTouchOp(
                        time_s=_rt,
                        finger_id=_rfid,
                        phase=PHASE_MOVED,
                        norm_x=_lane_to_norm_x(_rlane, cfg),
                        norm_y=max(0.725, min(0.865, _ry_mid + _ryoff)),
                        priority=2,
                        note_id=_rnid,
                        kind="trace_flick_rub",
                    )
                )
            raw_ops.append(
                NativeTouchOp(
                    time_s=_t_rel_r,
                    finger_id=_rfid,
                    phase=PHASE_ENDED,
                    norm_x=_lane_to_norm_x(_rub_pts[-1][1], cfg),
                    norm_y=max(0.725, min(0.865, _ry_mid + _rub_pts[-1][2])),
                    priority=0,
                    note_id=_rc[-1].note_id,
                    kind="flick_end",
                )
            )

            # Add a 2nd phase-staggered anti-phase companion rubbing finger (両手こすり) for:
            #  - ultra-dense wide streams (avg_dt <= 35ms, width >= 3.5, peak <= 7), OR
            #  - any >=4-note rubbing wave (including width=2 narrow streams like 0456_append M42
            #    #525..#540 and 0783_append M110 #1680..#1685 / #1690..#1695 where a single finger's
            #    vertical sine turnaround can cancel dy in a 60fps Unity frame!) when idle fingers
            #    remain (peak <= 6, safe span >= 0.80). Because the 2nd finger uses phase + pi and a
            #    distinct _ry_mid2 row, the two fingers stay ~140px apart vertically even on width=2!
            _avg_dt = (_t1_r - _t0_r) / max(1, len(_rc) - 1)
            _peak_rub = pool.max_active_in(_tb_p, _t_rel_r)
            _want_companion = (
                len(_rc) >= 4
                and (
                    (_avg_dt <= 0.035 and _min_safe_w >= 3.5 and _peak_rub <= 7)
                    or ((_ihi0 - _ilo0) >= 0.80 and _peak_rub <= 7)
                )
            )
            if _want_companion:
                _lb2 = _pick_safe_lane_at(_tb_p, _ilo0, _ihi0)
                if _lb2 is not None:
                    # Prefer opposite half of wide note if steal-free
                    _cand_lb2 = max(_ilo0, min(_ihi0, _cl0 + 0.72 * (_cr0 - _cl0)))
                    if not _find_began_steals(_tb_p, _cand_lb2, began_targets):
                        _lb2 = _cand_lb2
                    _comp_half = 1 if _min_safe_w >= 4.0 else 0
                    _comp_traj = _build_rub_trajectory(_tb_p, _lb2, _max_rub_end, math.pi, 0.006, _comp_half)
                    if _comp_traj is not None:
                        _tb_c, _lb_c, _yoff_c, _rub_pts2, _ = _comp_traj
                        _t_rel2_raw = _rub_pts2[-1][0] + 0.020
                        _t_rel2 = _safe_release_time(_t_rel2_raw, _rub_pts2[-1][1])
                        _rfid2 = pool.allocate_packed(_tb_c, _t_rel2)
                        if _rfid2 is None and _t_rel2 > _t_rel2_raw:
                            _t_rel2 = _t_rel2_raw
                            _rfid2 = pool.allocate_packed(_tb_c, _t_rel2)
                        if _rfid2 is not None:
                            _ry_mid2 = 0.785 if _ry_mid >= 0.792 else 0.802
                            raw_ops.append(
                                NativeTouchOp(
                                    time_s=_tb_c,
                                    finger_id=_rfid2,
                                    phase=PHASE_BEGAN,
                                    norm_x=_lane_to_norm_x(_lb_c, cfg),
                                    norm_y=max(0.725, min(0.865, _ry_mid2 + _yoff_c)),
                                    priority=1,
                                    note_id=_rc[0].note_id,
                                    kind="trace_began",
                                )
                            )
                            for _rt, _rlane, _ryoff, _rnid in _rub_pts2:
                                raw_ops.append(
                                    NativeTouchOp(
                                        time_s=_rt,
                                        finger_id=_rfid2,
                                        phase=PHASE_MOVED,
                                        norm_x=_lane_to_norm_x(_rlane, cfg),
                                        norm_y=max(0.725, min(0.865, _ry_mid2 + _ryoff)),
                                        priority=2,
                                        note_id=_rnid,
                                        kind="trace_flick_rub",
                                    )
                                )
                            raw_ops.append(
                                NativeTouchOp(
                                    time_s=_t_rel2,
                                    finger_id=_rfid2,
                                    phase=PHASE_ENDED,
                                    norm_x=_lane_to_norm_x(_rub_pts2[-1][1], cfg),
                                    norm_y=max(0.725, min(0.865, _ry_mid2 + _rub_pts2[-1][2])),
                                    priority=0,
                                    note_id=_rc[-1].note_id,
                                    kind="flick_end",
                                )
                            )

            # For ultra-dense streams exceeding 60fps (>50 notes/s, avg_dt <= 20ms, e.g. 0668_append
            # SL#1595 31x Trace-Flick UP @ 14.76ms), add a 3rd left-half rubbing finger synchronized
            # to primary timestamps (time_offset=0.0 -> ZERO extra UDP batches/sec!) so left/center/right
            # coverage runs simultaneously at ~180 finger-frames/s!
            if (
                len(_rc) >= 8
                and _avg_dt <= 0.020
                and _min_safe_w >= 3.5
                and pool.max_active_in(_tb_p, _t_rel_r) <= 6
            ):
                _lb3 = _pick_safe_lane_at(_tb_p, _ilo0, _ihi0)
                if _lb3 is not None:
                    _cand_lb3 = max(_ilo0, min(_ihi0, _cl0 + 0.28 * (_cr0 - _cl0)))
                    if not _find_began_steals(_tb_p, _cand_lb3, began_targets):
                        _lb3 = _cand_lb3
                    _comp3_traj = _build_rub_trajectory(_tb_p, _lb3, _max_rub_end, (2.0 * math.pi) / 3.0, 0.0, -1)
                    if _comp3_traj is not None:
                        _tb_c3, _lb_c3, _yoff_c3, _rub_pts3, _ = _comp3_traj
                        _t_rel3_raw = _rub_pts3[-1][0] + 0.020
                        _t_rel3 = _safe_release_time(_t_rel3_raw, _rub_pts3[-1][1])
                        _rfid3 = pool.allocate_packed(_tb_c3, _t_rel3)
                        if _rfid3 is None and _t_rel3 > _t_rel3_raw:
                            _t_rel3 = _t_rel3_raw
                            _rfid3 = pool.allocate_packed(_tb_c3, _t_rel3)
                        if _rfid3 is not None:
                            _ry_mid3 = 0.803
                            raw_ops.append(
                                NativeTouchOp(
                                    time_s=_tb_c3,
                                    finger_id=_rfid3,
                                    phase=PHASE_BEGAN,
                                    norm_x=_lane_to_norm_x(_lb_c3, cfg),
                                    norm_y=max(0.725, min(0.865, _ry_mid3 + _yoff_c3)),
                                    priority=1,
                                    note_id=_rc[0].note_id,
                                    kind="trace_began",
                                )
                            )
                            for _rt, _rlane, _ryoff, _rnid in _rub_pts3:
                                raw_ops.append(
                                    NativeTouchOp(
                                        time_s=_rt,
                                        finger_id=_rfid3,
                                        phase=PHASE_MOVED,
                                        norm_x=_lane_to_norm_x(_rlane, cfg),
                                        norm_y=max(0.725, min(0.865, _ry_mid3 + _ryoff)),
                                        priority=2,
                                        note_id=_rnid,
                                        kind="trace_flick_rub",
                                    )
                                )
                            raw_ops.append(
                                NativeTouchOp(
                                    time_s=_t_rel3,
                                    finger_id=_rfid3,
                                    phase=PHASE_ENDED,
                                    norm_x=_lane_to_norm_x(_rub_pts3[-1][1], cfg),
                                    norm_y=max(0.725, min(0.865, _ry_mid3 + _rub_pts3[-1][2])),
                                    priority=0,
                                    note_id=_rc[-1].note_id,
                                    kind="flick_end",
                                )
                            )

            for _cn in _rc:
                rub_consumed_tf_ids.add(_cn.note_id)
                scheduled_flicks.append((_cn.time, _cn.center_lane, "up"))

    # 2a-dir. Pro-Human Continuous Directional Sweep (斜め擦り / 一筆スワイプ) for consecutive
    #         same-direction LEFT/RIGHT Trace-Flick staircases (e.g. 0503_append M29-M30
    #         33.75..34.286s 2x8 critical right trace-flick stairs @ 35.7ms, 0447_append
    #         11x right/left @ 25ms, 0755_append 5x @ 68ms, 0691_append 4x @ 15.7ms)!
    #         Replaces fragile bursts of 15+ standalone 2-step flicks (vulnerable to 60fps
    #         frame hitches & BEGAN/ENDED churn) with 1-2 phase-staggered continuous monotonic
    #         up-right / up-left fingers delivering crisp vr >= 3.4/s & strict directional angle
    #         on every 1/2/3-step window while dynamically clearing any nearby base_flick_targets!
    for _fdir in ("left", "right"):
        _dsign = 1.0 if _fdir == "right" else -1.0
        _tf_dir_all = sorted(
            [n for n in uncovered_trace_flicks if n.flick == _fdir and n.note_id not in rub_consumed_tf_ids],
            key=lambda x: (x.time, _dsign * x.center_lane),
        )
        if len(_tf_dir_all) < 3:
            continue
        _raw_dir_chains: List[List[TapNote]] = []
        for _n in _tf_dir_all:
            _nl, _nr = float(_n.lane), float(_n.lane + _n.width)
            _best_ci = -1
            _best_sc = (1e9, 1e9)
            for _ci, _rc in enumerate(_raw_dir_chains):
                _last = _rc[-1]
                _dt = _n.time - _last.time
                if _dt < 0.0 or _dt > 0.115:
                    continue
                _ll, _lr = float(_last.lane), float(_last.lane + _last.width)
                _ov = min(_nr, _lr) - max(_nl, _ll)
                _dc_dir = (_n.center_lane - _last.center_lane) * _dsign
                if _dt < 0.005:
                    if _ov < 1.5:
                        continue
                else:
                    # Must march monotonically in _fdir (prevents merging separate staircase waves
                    # like 0503_append #320 [8..11] -> #321 [2..5]!).
                    if _dc_dir < -0.25 or _dc_dir > 5.5:
                        continue
                    if _ov < -2.5 and _dc_dir > 4.5:
                        continue
                _sc = (_dt, abs(_n.center_lane - _last.center_lane))
                if _sc < _best_sc:
                    _best_sc = _sc
                    _best_ci = _ci
            if _best_ci >= 0:
                _raw_dir_chains[_best_ci].append(_n)
            else:
                _raw_dir_chains.append([_n])

        _qual_dir_runs: List[List[TapNote]] = []
        for _rc in _raw_dir_chains:
            if len(_rc) < 3:
                continue
            _cur_run: List[TapNote] = []
            for _n in _rc:
                _ilo = float(_n.lane) + 0.30
                _ihi = float(_n.lane + _n.width) - 0.30
                if _ihi < _ilo:
                    _ilo = _ihi = _n.center_lane
                # SingleFlickNote (oid < 0) ONLY activates via claimStart(BEGAN) once time >= ft - 125ms
                # and rejects any touch with startTime < ft - 125ms; an already-active rub finger
                # (PHASE_MOVED) therefore CANNOT early-steal an unactivated SingleFlickNote at ft - t >= 25ms!
                # Blocking on oid < 0 here previously shattered 0783_append M110 #1690..#1695 into
                # fragile 1-step standalone flicks (#1691/#1692 -> MISS).
                _up_blocks = [
                    (fl, fr)
                    for ft, fl, fr, oid in base_flick_targets
                    if oid != (-_n.note_id)
                    and 0.015 <= (ft - _n.time) <= 0.145
                    and not (oid < 0 and (ft - _n.time) >= 0.025)
                    and not _slide_end_flick_immune_at(_n.time, oid)
                ]
                _safe_sub = _widest_safe_subinterval(_ilo, _ihi, _up_blocks)
                if _safe_sub is not None:
                    _cur_run.append(_n)
                else:
                    if len(_cur_run) >= 3:
                        _qual_dir_runs.append(_cur_run)
                    _cur_run = []
            if len(_cur_run) >= 3:
                _qual_dir_runs.append(_cur_run)

        _dir_dt_s = 0.012
        for _rc in _qual_dir_runs:
            _t0_r = _rc[0].time
            _t1_r = _rc[-1].time
            _dur_r = _t1_r - _t0_r
            _travel_dir = (_rc[-1].center_lane - _rc[0].center_lane) * _dsign
            if _dur_r < 0.018 or _travel_dir < 1.5 or (_travel_dir / _dur_r) < 18.0:
                continue

            _ts_groups_d: List[Tuple[float, float, float, int]] = []
            for _cn in _rc:
                _cl_n, _cr_n = float(_cn.lane), float(_cn.lane + _cn.width)
                if _ts_groups_d and abs(_cn.time - _ts_groups_d[-1][0]) < 1e-4:
                    _pt, _pl, _pr, _pnid = _ts_groups_d[-1]
                    _il, _ir = max(_pl, _cl_n), min(_pr, _cr_n)
                    if _ir - _il >= 1.0:
                        _ts_groups_d[-1] = (_pt, _il, _ir, _pnid)
                    else:
                        _ts_groups_d[-1] = (_pt, min(_pl, _cl_n), max(_pr, _cr_n), _pnid)
                else:
                    _ts_groups_d.append((_cn.time, _cl_n, _cr_n, _cn.note_id))
            if len(_ts_groups_d) < 2:
                continue

            _c_first_d = 0.5 * (_ts_groups_d[0][1] + _ts_groups_d[0][2])
            _c_last_d = 0.5 * (_ts_groups_d[-1][1] + _ts_groups_d[-1][2])
            _raw_rate_d = (_c_last_d - _c_first_d) / max(0.018, _t1_r - _t0_r)
            _extrap_rate_d = _dsign * max(28.0, min(65.0, abs(_raw_rate_d)))

            def _dir_bounds_at(tq: float) -> Tuple[float, float, float, int]:
                if tq <= _ts_groups_d[0][0]:
                    _l0, _r0, _n0 = _ts_groups_d[0][1], _ts_groups_d[0][2], _ts_groups_d[0][3]
                    _pref = _c_first_d - _extrap_rate_d * (_ts_groups_d[0][0] - tq)
                    return _l0, _r0, _pref, _n0
                if tq >= _ts_groups_d[-1][0]:
                    _l1, _r1, _n1 = _ts_groups_d[-1][1], _ts_groups_d[-1][2], _ts_groups_d[-1][3]
                    _pref = _c_last_d + _extrap_rate_d * (tq - _ts_groups_d[-1][0])
                    return _l1, _r1, _pref, _n1
                for _gi in range(len(_ts_groups_d) - 1):
                    _tA, _lA, _rA, _nA = _ts_groups_d[_gi]
                    _tB, _lB, _rB, _nB = _ts_groups_d[_gi + 1]
                    if _tA <= tq <= _tB:
                        _f = (tq - _tA) / max(1e-6, _tB - _tA)
                        _lq = _lA + (_lB - _lA) * _f
                        _rq = _rA + (_rB - _rA) * _f
                        return _lq, _rq, 0.5 * (_lq + _rq), (_nA if _f < 0.5 else _nB)
                _l1, _r1, _n1 = _ts_groups_d[-1][1], _ts_groups_d[-1][2], _ts_groups_d[-1][3]
                return _l1, _r1, 0.5 * (_l1 + _r1), _n1

            _cl0_d, _cr0_d, _, _ = _dir_bounds_at(_t0_r)
            _pre_base_after_d = 0.0
            for _ft, _fl, _fr, _oid in base_flick_targets:
                if (_t0_r - 0.045) <= _ft <= (_t0_r + 0.015) and _fl <= _cr0_d and _fr >= _cl0_d:
                    _pre_base_after_d = max(_pre_base_after_d, _ft + 0.008)

            _cl1_d, _cr1_d, _, _ = _dir_bounds_at(_t1_r)
            _max_dir_end = _t1_r + 0.030
            for _ft, _fl, _fr, _oid in base_flick_targets:
                if _ft > _t0_r + 0.015 and (_ft - _t1_r) <= 0.160 and _fl <= _cr1_d and _fr >= _cl1_d:
                    _sub_end = _widest_safe_subinterval(_cl1_d + 0.30, _cr1_d - 0.30, [(_fl, _fr)])
                    if _sub_end is None:
                        _s_info = active_slide_end_flicks.get(_oid)
                        if _s_info is not None and _t1_r >= _s_info[0] + 0.010:
                            _cap_t = (_s_info[1] + 0.004) if _s_info[2] == "up" else (_s_info[1] - 0.032)
                            _max_dir_end = min(_max_dir_end, _cap_t)
                        elif _oid < 0:
                            _max_dir_end = min(_max_dir_end, _ft - 0.026)
                        else:
                            _max_dir_end = min(_max_dir_end, _ft - 0.148)
            if _max_dir_end < _t1_r - 0.010:
                continue

            def _pick_dir_began(t_q: float, pref_l: float) -> Optional[float]:
                _lo_b = max(-0.50, min(_cl0_d - 0.70, pref_l - 0.50))
                _hi_b = min(12.50, max(_cr0_d + 0.70, pref_l + 0.50))
                _c_q = max(_lo_b, min(_hi_b, pref_l))
                if not _find_began_steals(t_q, _c_q, began_targets):
                    return _c_q
                _best_l = None
                _best_key = (2, 1e9)
                _scan = _lo_b
                while _scan <= _hi_b + 1e-6:
                    if not _find_began_steals(t_q, _scan, began_targets):
                        # Prefer trailing side of _c_first_d so MOVED#1 always moves forward in _fdir
                        _ahead_pen = 1 if ((_scan - _c_first_d) * _dsign) > 0.25 else 0
                        _key = (_ahead_pen, abs(_scan - _c_q))
                        if _key < _best_key:
                            _best_key = _key
                            _best_l = _scan
                    _scan += 0.25
                return _best_l

            _tb_d: Optional[float] = None
            _lb_d: Optional[float] = None
            for _pre_lead in (0.036, 0.024, flick_pre_s):
                _cand_tb = max(0.0, _t0_r - _pre_lead)
                if _cand_tb < _pre_base_after_d:
                    continue
                _, _, _pref_l, _ = _dir_bounds_at(_cand_tb)
                _pre_fl_hit = any(
                    -0.020 <= (ft - (_cand_tb + flick_pre_s)) <= 0.145
                    and fl <= max(_cr0_d, _pref_l)
                    and fr >= min(_cl0_d, _pref_l)
                    and not _slide_end_flick_immune_at(_cand_tb + flick_pre_s, oid)
                    for ft, fl, fr, oid in base_flick_targets
                )
                if _pre_lead > flick_pre_s and _pre_fl_hit:
                    continue
                _cand_lb = _pick_dir_began(_cand_tb, _pref_l)
                if _cand_lb is not None:
                    _tb_d = _cand_tb
                    _lb_d = _cand_lb
                    break
            if _tb_d is None or _lb_d is None:
                continue

            def _build_dir_sweep_trajectory(
                tb: float,
                lb_init: float,
                t_end_limit: float,
                y_start: float,
                y_min: float,
                time_offset: float,
            ) -> Optional[Tuple[float, float, float, List[Tuple[float, float, float, int]]]]:
                _tb_eff = tb + time_offset
                if _tb_eff > _t0_r - 0.008:
                    _tb_eff = tb
                _lb_eff = lb_init
                if _tb_eff != tb:
                    _, _, _p_off, _ = _dir_bounds_at(_tb_eff)
                    _cand_off = _pick_dir_began(_tb_eff, _p_off)
                    if _cand_off is not None:
                        _lb_eff = _cand_off
                    else:
                        _tb_eff = tb
                _t_cur = max(_tb_eff + flick_pre_s, _t0_r - 0.018 + time_offset)
                if _t_cur > t_end_limit:
                    return None
                _total_dur = max(0.024, t_end_limit - _tb_eff)
                _y_span = max(0.04, y_start - y_min)
                _pts: List[Tuple[float, float, float, int]] = []
                _prev_t = _tb_eff
                _prev_l = _lb_eff
                _prev_y = y_start
                while _t_cur <= t_end_limit + 1e-6:
                    _cl_t, _cr_t, _pref_t, _nid_t = _dir_bounds_at(_t_cur)
                    _blk_t: List[Tuple[float, float]] = [
                        (fl, fr)
                        for ft, fl, fr, oid in base_flick_targets
                        if -0.020 <= (ft - _t_cur) <= 0.145
                        and not (oid < 0 and (ft - _t_cur) >= 0.025)
                        and not _slide_end_flick_immune_at(_t_cur, oid)
                    ]
                    if (_t_cur - _tb_eff) < 0.064:
                        for _tt, _tl, _tr in began_targets:
                            if 0.008 <= (_tt - _t_cur) <= 0.145:
                                _blk_t.append((_tl, _tr))
                    if _t_cur <= _t1_r + 1e-4:
                        if _t_cur < _t0_r:
                            _lo_t = max(-0.80, min(_cl_t - 0.85, _pref_t - 0.40))
                            _hi_t = min(12.80, max(_cr_t + 0.85, _pref_t + 0.40))
                        else:
                            _lo_t = _cl_t + 0.25 if (_cr_t - _cl_t) >= 0.50 else 0.5 * (_cl_t + _cr_t)
                            _hi_t = _cr_t - 0.25 if (_cr_t - _cl_t) >= 0.50 else 0.5 * (_cl_t + _cr_t)
                    else:
                        # Follow-through tail past _t1_r: stay within last note's ±0.85 hitbox
                        # (and screen norm_x [0.04, 0.96]) while preserving forward flick speed.
                        _lo_t = max(-0.80, _cl_t - 0.85)
                        _hi_t = min(12.80, _cr_t + 0.85)
                    _sub = _widest_safe_subinterval(_lo_t, _hi_t, _blk_t)
                    if _sub is None:
                        if _t_cur > _t1_r and len(_pts) >= 2:
                            break
                        return None
                    _sl_t, _sr_t = _sub
                    _step_dt = max(1e-4, _t_cur - _prev_t)
                    # Enforce minimum forward lane velocity (>= 26 lanes/s -> vx >= 3.08/s)
                    # inside the safe interval so every 1/2/3-step window stays crisp & directional.
                    _min_l_fwd = _prev_l + _dsign * 26.0 * _step_dt
                    _tlane = max(_sl_t, min(_sr_t, _pref_t))
                    if (_tlane - _prev_l) * _dsign < 26.0 * _step_dt:
                        if _sl_t <= _min_l_fwd <= _sr_t:
                            _tlane = _min_l_fwd
                        elif _dsign > 0 and _sr_t > _prev_l + 18.0 * _step_dt:
                            _tlane = _sr_t
                        elif _dsign < 0 and _sl_t < _prev_l - 18.0 * _step_dt:
                            _tlane = _sl_t
                        elif _t_cur > _t1_r and len(_pts) >= 2:
                            # Reached edge or block during tail follow-through: stop cleanly!
                            break
                        else:
                            return None
                    _dx_h = ((_tlane - _prev_l) / 12.0) * _span_x * (16.0 / 9.0)
                    if _dx_h * _dsign <= 1e-4:
                        if _t_cur > _t1_r and len(_pts) >= 2:
                            break
                        return None
                    # Monotonic gentle upward Y ramp strictly inside [y_min, y_start] with angle <= 50°
                    _frac_y = max(0.0, min(1.0, (_t_cur - _tb_eff) / _total_dur))
                    _target_y = y_start - _y_span * _frac_y
                    _dy_up = max(0.0, _prev_y - _target_y)
                    _max_dy_up = 0.75 * abs(_dx_h)  # keeps angle <= 37° (right) / >= 143° (left)!
                    if _dy_up > _max_dy_up:
                        _dy_up = _max_dy_up
                    _cur_y = max(y_min, _prev_y - _dy_up)
                    _vr_step = math.hypot(_dx_h, _prev_y - _cur_y) / _step_dt
                    if _vr_step < 2.8:
                        if _t_cur > _t1_r and len(_pts) >= 2:
                            break
                        return None
                    _pts.append((_t_cur, _tlane, _cur_y, _nid_t))
                    _prev_t, _prev_l, _prev_y = _t_cur, _tlane, _cur_y
                    _t_cur += _dir_dt_s
                if len(_pts) < 2 or _pts[-1][0] < _t1_r - 0.012:
                    return None
                return _tb_eff, _lb_eff, y_start, _pts

            _dir_traj1 = _build_dir_sweep_trajectory(_tb_d, _lb_d, _max_dir_end, 0.865, 0.665, 0.0)
            if _dir_traj1 is None:
                continue
            _tb_p, _lb_p, _y0_p, _dpts = _dir_traj1
            _t_rel_raw = _dpts[-1][0] + 0.020
            _t_rel_d = _safe_release_time(_t_rel_raw, _dpts[-1][1])
            _dfid = pool.allocate_packed(_tb_p, _t_rel_d)
            if _dfid is None and _t_rel_d > _t_rel_raw:
                _t_rel_d = _t_rel_raw
                _dfid = pool.allocate_packed(_tb_p, _t_rel_d)
            if _dfid is None:
                continue

            raw_ops.append(
                NativeTouchOp(
                    time_s=_tb_p,
                    finger_id=_dfid,
                    phase=PHASE_BEGAN,
                    norm_x=_lane_to_norm_x(_lb_p, cfg),
                    norm_y=_y0_p,
                    priority=1,
                    note_id=_rc[0].note_id,
                    kind="trace_began",
                )
            )
            for _dt_p, _dl_p, _dy_p, _dnid_p in _dpts:
                raw_ops.append(
                    NativeTouchOp(
                        time_s=_dt_p,
                        finger_id=_dfid,
                        phase=PHASE_MOVED,
                        norm_x=_lane_to_norm_x(_dl_p, cfg),
                        norm_y=_dy_p,
                        priority=2,
                        note_id=_dnid_p,
                        kind=f"trace_flick_sweep_{_fdir}",
                    )
                )
            raw_ops.append(
                NativeTouchOp(
                    time_s=_t_rel_d,
                    finger_id=_dfid,
                    phase=PHASE_ENDED,
                    norm_x=_lane_to_norm_x(_dpts[-1][1], cfg),
                    norm_y=_dpts[-1][2],
                    priority=0,
                    note_id=_rc[-1].note_id,
                    kind="flick_end",
                )
            )

            # 2nd phase-staggered (+6ms) companion sweep finger (両手擦り) for >= 4-note staircases
            # whenever idle fingers remain (peak <= 6), giving 167Hz alternating coverage!
            if len(_rc) >= 4 and pool.max_active_in(_tb_p, _t_rel_d) <= 6:
                _dir_traj2 = _build_dir_sweep_trajectory(_tb_d, _lb_d, _max_dir_end, 0.857, 0.657, 0.006)
                if _dir_traj2 is not None:
                    _tb_c, _lb_c, _y0_c, _dpts2 = _dir_traj2
                    _t_rel2_raw = _dpts2[-1][0] + 0.020
                    _t_rel2 = _safe_release_time(_t_rel2_raw, _dpts2[-1][1])
                    _dfid2 = pool.allocate_packed(_tb_c, _t_rel2)
                    if _dfid2 is None and _t_rel2 > _t_rel2_raw:
                        _t_rel2 = _t_rel2_raw
                        _dfid2 = pool.allocate_packed(_tb_c, _t_rel2)
                    if _dfid2 is not None:
                        raw_ops.append(
                            NativeTouchOp(
                                time_s=_tb_c,
                                finger_id=_dfid2,
                                phase=PHASE_BEGAN,
                                norm_x=_lane_to_norm_x(_lb_c, cfg),
                                norm_y=_y0_c,
                                priority=1,
                                note_id=_rc[0].note_id,
                                kind="trace_began",
                            )
                        )
                        for _dt_p, _dl_p, _dy_p, _dnid_p in _dpts2:
                            raw_ops.append(
                                NativeTouchOp(
                                    time_s=_dt_p,
                                    finger_id=_dfid2,
                                    phase=PHASE_MOVED,
                                    norm_x=_lane_to_norm_x(_dl_p, cfg),
                                    norm_y=_dy_p,
                                    priority=2,
                                    note_id=_dnid_p,
                                    kind=f"trace_flick_sweep_{_fdir}",
                                )
                            )
                        raw_ops.append(
                            NativeTouchOp(
                                time_s=_t_rel2,
                                finger_id=_dfid2,
                                phase=PHASE_ENDED,
                                norm_x=_lane_to_norm_x(_dpts2[-1][1], cfg),
                                norm_y=_dpts2[-1][2],
                                priority=0,
                                note_id=_rc[-1].note_id,
                                kind="flick_end",
                            )
                        )

            for _cn in _rc:
                rub_consumed_tf_ids.add(_cn.note_id)
                scheduled_flicks.append((_cn.time, _cn.center_lane, _fdir))
    if rub_consumed_tf_ids:
        uncovered_trace_flicks = [n for n in uncovered_trace_flicks if n.note_id not in rub_consumed_tf_ids]

    # Attach eligible remaining Trace-Flicks onto the end of matching sweep chains OR directly onto a preceding Tap
    remaining_trace_flicks: List[TapNote] = []
    uncovered_trace_flicks.sort(key=lambda n: (n.time, n.lane))
    for tf in uncovered_trace_flicks:
        tf_l, tf_r, tf_c = float(tf.lane), float(tf.lane + tf.width), tf.center_lane
        best_ch: Optional[_TraceSweepChain] = None
        best_tp: Optional[TapNote] = None
        best_score = (1e9, 1e9)
        for ch in sweep_chains:
            if ch.end_flick is not None:
                continue
            dt = tf.time - ch.last_t
            if 0.002 <= dt <= 0.240:
                ok, dist = _spatially_reachable(ch.last_l, ch.last_r, ch.last_lane, tf_l, tf_r, tf_c)
                if ok and (dist, dt) < best_score:
                    best_score = (dist, dt)
                    best_ch = ch
        for tp in non_trace_taps:
            if tp.note_id in consumed_tap_ids:
                continue
            dt = tf.time - tp.time
            if dt < 0.0002:
                if tp.time > tf.time:
                    break
                continue
            # Only glue a bare Tap directly onto a Trace-Flick when tightly coupled (<=80ms, e.g.
            # 0793_master 0.52ms Tap->TraceFlick). Longer gaps (e.g. 0755_master 159ms TAP#1029->#1033)
            # are cleaner & safer with a fresh steal-free flick finger (zero stale-timestamp risk!).
            if dt > 0.080:
                continue
            ok, dist = _spatially_reachable(
                float(tp.lane), float(tp.lane + tp.width), tp.center_lane, tf_l, tf_r, tf_c
            )
            if ok and (dist - 0.15, dt) < best_score:
                best_score = (dist - 0.15, dt)
                best_ch = None
                best_tp = tp
        if best_ch is not None:
            best_ch.end_flick = tf
            scheduled_flicks.append((tf.time, tf_c, tf.flick or "up"))
        elif best_tp is not None:
            consumed_tap_ids.add(best_tp.note_id)
            sweep_chains.append(
                _TraceSweepChain(
                    anchor_tap=best_tp,
                    waypoints=[(best_tp.time, best_tp.center_lane, best_tp.note_id, "tap")],
                    first_trace=None,
                    last_l=float(best_tp.lane),
                    last_r=float(best_tp.lane + best_tp.width),
                    end_flick=tf,
                )
            )
            scheduled_flicks.append((tf.time, tf_c, tf.flick or "up"))
        else:
            remaining_trace_flicks.append(tf)

    # Emit all Sweep Chains (1 continuous finger each; pure PHASE_MOVED after initial BEGAN!).
    # If a long multi-note sweep chain ever crosses staggered holds where no SINGLE finger slot stays
    # continuously free across [t_began, t_end], split cleanly at the longest allocatable prefix and
    # hand off the remaining suffix onto another free finger — NEVER drop anchor_tap or Trace notes!
    tap_by_id = {n.note_id: n for n in chart.taps}
    ch_idx = 0
    while ch_idx < len(sweep_chains):
        ch = sweep_chains[ch_idx]
        ch_idx += 1
        if ch.anchor_tap is not None:
            t_began = ch.anchor_tap.time
            lane_began = ch.anchor_tap.center_lane
            needs_slide_in = False
            began_nid = ch.anchor_tap.note_id
            began_kind = "tap"
        else:
            assert ch.first_trace is not None
            t_began, lane_began, needs_slide_in = _safe_trace_began(ch.first_trace, began_targets)
            began_nid = ch.first_trace.note_id
            began_kind = "trace_began"

        end_flick_stacked = False
        t_f1_plan = 0.0
        if ch.end_flick is not None:
            tf = ch.end_flick
            end_flick_stacked = any(
                oid != (-tf.note_id)
                and abs(ft - tf.time) <= 0.025
                and fl <= tf.center_lane <= fr
                for ft, fl, fr, oid in all_flick_targets
            )
            # Keep >= 18ms (>1 Unity frame) from BEGAN / last waypoint before launching the
            # Trace-Flick swipe (TraceFlickNote has [-108ms, +125ms] all-PERFECT window!), and
            # prefer +20ms (>1 Unity frame) between final MOVED and PHASE_ENDED.
            t_f1_plan = max(t_began + flick_pre_s, ch.last_t + flick_pre_s, tf.time)
            t_last_m = t_f1_plan + (flick_step2_s * 2 if end_flick_stacked else flick_step2_s)
            t_end_raw = t_last_m + 0.020
            t_end_short = t_last_m + 0.006
            end_lane_rel = tf.center_lane
        else:
            # Prefer >= 36ms (>2 full 60fps Unity frames) after the final sweep waypoint so a routine
            # 25ms Unity frame hitch NEVER collapses the last Trace MOVED + ENDED into one frame
            # (fixes 15 vulnerable traces on 0668_master including TAP#561/#562/#566 and 109.3..109.8s!);
            # gracefully falls back to 20ms -> 16ms if all 10 fingers are saturated.
            t_end_raw = max(t_began + tap_hold_s, ch.last_t + 0.036)
            t_end_mid = max(t_began + tap_hold_short_s, ch.last_t + 0.020)
            t_end_short = max(t_began + 0.018, ch.last_t + 0.016)
            end_lane_rel = ch.last_lane
        t_end = _safe_release_time(t_end_raw, end_lane_rel)

        fid = pool.allocate_packed(t_began, t_end)
        if fid is None and t_end > t_end_raw:
            t_end = t_end_raw
            fid = pool.allocate_packed(t_began, t_end)
        if fid is None and ch.end_flick is None and t_end > t_end_mid:
            t_end = t_end_mid
            fid = pool.allocate_packed(t_began, t_end)
        if fid is None and t_end > t_end_short:
            t_end = t_end_short
            fid = pool.allocate_packed(t_began, t_end)
        if fid is None and (len(ch.waypoints) > 1 or ch.end_flick is not None):
            max_split = len(ch.waypoints) if ch.end_flick is not None else (len(ch.waypoints) - 1)
            for split_len in range(max_split, 0, -1):
                sub_t, sub_lane, _, _ = ch.waypoints[split_len - 1]
                s_raw = max(t_began + tap_hold_s, sub_t + 0.036)
                s_mid = max(t_began + tap_hold_short_s, sub_t + 0.020)
                s_short = max(t_began + 0.018, sub_t + 0.016)
                s_safe = _safe_release_time(s_raw, sub_lane)
                for cand_e in (s_safe, s_raw, s_mid, s_short):
                    fid = pool.allocate_packed(t_began, cand_e)
                    if fid is not None:
                        t_end = cand_e
                        break
                if fid is not None:
                    orig_wps = ch.waypoints
                    orig_ef = ch.end_flick
                    ch.waypoints = orig_wps[:split_len]
                    ch.end_flick = None
                    if split_len < len(orig_wps):
                        rem_wps = orig_wps[split_len:]
                        first_rem = tap_by_id.get(rem_wps[0][2])
                        last_rem = tap_by_id.get(rem_wps[-1][2])
                        rem_l = float(last_rem.lane) if last_rem is not None else (rem_wps[-1][1] - 0.5)
                        rem_r = float(last_rem.lane + last_rem.width) if last_rem is not None else (rem_wps[-1][1] + 0.5)
                        if first_rem is not None:
                            sweep_chains.insert(
                                ch_idx,
                                _TraceSweepChain(
                                    anchor_tap=None,
                                    waypoints=rem_wps,
                                    first_trace=first_rem,
                                    last_l=rem_l,
                                    last_r=rem_r,
                                    end_flick=orig_ef,
                                ),
                            )
                        elif orig_ef is not None:
                            remaining_trace_flicks.append(orig_ef)
                    elif orig_ef is not None:
                        remaining_trace_flicks.append(orig_ef)
                    break
        if fid is None:
            warnings.append(f"Trace sweep at {t_began:.3f}s exceeded 10 simultaneous fingers")
            continue
        cy = _flick_start_y(fid, judge_y) if ch.end_flick is not None else _finger_judge_y(fid, judge_y)

        x_began = _lane_to_norm_x(lane_began, cfg)
        raw_ops.append(
            NativeTouchOp(
                time_s=t_began,
                finger_id=fid,
                phase=PHASE_BEGAN,
                norm_x=x_began,
                norm_y=cy,
                priority=1,
                note_id=began_nid,
                kind=began_kind,
            )
        )

        # Build sequence of (t, lane_f, nid, kind) to sweep through via PHASE_MOVED
        move_targets: List[Tuple[float, float, int, str]] = []
        if needs_slide_in:
            move_targets.extend(ch.waypoints)
        else:
            move_targets.extend(ch.waypoints[1:])

        prev_t = t_began
        prev_x = x_began
        prev_lane_sw = lane_began
        wiggle_s = 1.0
        for wt, wlane, wnid, wkind in move_targets:
            # Minimum-motion clamping for overlapping pure Trace zigzags (e.g. 0633_master
            # [6..8] <-> [7..9] x7 before Trace-Flick RIGHT #285): hold steadily inside the
            # shared interior instead of thrashing back and forth at ±28 lanes/s and triggering
            # an opposite-direction FLICK GREAT!
            if wkind == "trace":
                tn = tap_by_id.get(wnid)
                if tn is not None and tn.trace and not tn.flick:
                    lo_in = float(tn.lane) + 0.25
                    hi_in = float(tn.lane + tn.width) - 0.25
                    if lo_in <= hi_in:
                        wlane = max(lo_in, min(hi_in, prev_lane_sw))
            wx = _lane_to_norm_x(wlane, cfg)
            wt_eff = wt
            if began_kind == "trace_began" and (wt_eff - t_began) < 0.0375:
                if _find_began_steals(wt_eff, wlane, began_targets):
                    wt_eff = min(t_end - 0.002, t_began + 0.038)
            seg_dt = wt_eff - prev_t
            # Interpolate smoothly along moving sweeps (12ms / 83Hz); throttle stationary / tiny-drift
            # trace holds (<0.33 lanes) to 32ms (31Hz) keepalive to avoid flooding Unity's main RunLoop
            # during simultaneous rub streams (e.g. 0647_master M34, 0668_master 109.3..109.8s).
            _is_stationary_sw = abs(wx - prev_x) < 0.022
            _sw_step_dt = 0.032 if _is_stationary_sw else 0.012
            if seg_dt > (0.036 if _is_stationary_sw else 0.016):
                steps = max(1, int(math.ceil(seg_dt / _sw_step_dt)))
                for k in range(1, steps):
                    frac = k / steps
                    it = prev_t + seg_dt * frac
                    il = prev_lane_sw + (wlane - prev_lane_sw) * frac
                    # Unity same-frame BEGAN+MOVED fold shield: never emit an intermediate MOVED
                    # within 55ms of an unconsumed trace_began into a hitbox (lets 56ms pre-land
                    # wait cleanly at the safe lane until exact waypoint arrival at t0!).
                    if began_kind == "trace_began" and (it - t_began) < 0.055:
                        if _find_began_steals(it, il, began_targets):
                            continue
                    ix = prev_x + (wx - prev_x) * frac
                    if abs(ix - prev_x) < 0.0008 and (it - prev_t) >= 0.024:
                        ix = max(0.02, min(0.98, ix + wiggle_s * 0.0014))
                        wiggle_s = -wiggle_s
                    raw_ops.append(
                        NativeTouchOp(
                            time_s=it,
                            finger_id=fid,
                            phase=PHASE_MOVED,
                            norm_x=ix,
                            norm_y=cy,
                            priority=2,
                            note_id=wnid,
                            kind="trace_sweep",
                        )
                    )
            emit_x = wx
            if abs(emit_x - prev_x) < 0.0008:
                emit_x = max(0.02, min(0.98, wx + wiggle_s * 0.0014))
                wiggle_s = -wiggle_s
            raw_ops.append(
                NativeTouchOp(
                    time_s=wt_eff,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=emit_x,
                    norm_y=cy,
                    priority=2,
                    note_id=wnid,
                    kind=wkind,
                )
            )
            prev_t = wt_eff
            prev_x = emit_x
            prev_lane_sw = wlane

        if ch.end_flick is not None:
            tf = ch.end_flick
            # If the finger is already inside the end Trace-Flick's interior, launch the flick
            # directly from prev_lane_sw without an unnecessary pre-flick jump to center_lane
            # (which could move opposite to tf.flick and steal it as a wrong-direction FLICK).
            lo_f = float(tf.lane) + 0.25
            hi_f = float(tf.lane + tf.width) - 0.25
            flane0 = max(lo_f, min(hi_f, prev_lane_sw)) if lo_f <= hi_f else tf.center_lane
            fx0 = _lane_to_norm_x(flane0, cfg)
            # Glide cleanly onto flick start position only if outside tf's interior, keeping
            # >= 18ms (>1 Unity frame) between trace_sweep and trace_flick MOVED#1 whenever room exists.
            t_f1_cap = t_end - (flick_step2_s * 2 + 0.004 if end_flick_stacked else flick_step2_s + 0.004)
            t_f1 = min(t_f1_cap, max(t_f1_plan, prev_t + flick_pre_s))
            if t_f1 <= prev_t + 0.002:
                t_f1 = max(prev_t + 0.002, tf.time)
            if abs(fx0 - prev_x) > 0.012 and (t_f1 - prev_t) > 0.004:
                mid_t = max(prev_t + 0.002, t_f1 - flick_pre_s)
                raw_ops.append(
                    NativeTouchOp(
                        time_s=mid_t,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=fx0,
                        norm_y=cy,
                        priority=2,
                        note_id=tf.note_id,
                        kind="trace_sweep",
                    )
                )
            elif (t_f1 - prev_t) > 0.022:
                # Pre-flick timestamp refresh: if the finger sat stationary >22ms after a preceding
                # Tap/Trace (e.g. Tap->TraceFlick 90..220ms later), refresh UITouch.timestamp 18ms
                # before MOVED#1 so Unity touch.deltaTime stays ~18ms and flick velocity stays full!
                mid_t = t_f1 - flick_pre_s
                if mid_t > prev_t + 0.002 and (
                    began_kind != "trace_began"
                    or (mid_t - t_began) >= 0.055
                    or not _find_began_steals(mid_t, flane0, began_targets)
                ):
                    raw_ops.append(
                        NativeTouchOp(
                            time_s=mid_t,
                            finger_id=fid,
                            phase=PHASE_MOVED,
                            norm_x=fx0,
                            norm_y=min(0.878, cy + 0.0040),
                            priority=2,
                            note_id=tf.note_id,
                            kind="trace_sweep",
                        )
                    )
            dx, dy = _flick_delta(tf.flick or "up")
            fx1 = max(0.02, min(0.98, fx0 + dx * 0.75))
            fy1 = max(0.65, min(0.88, cy + dy * 0.75))
            fx2 = max(0.02, min(0.98, fx0 + dx * 1.40))
            fy2 = max(0.65, min(0.88, cy + dy * 1.40))
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_f1,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=fx1,
                    norm_y=fy1,
                    priority=2,
                    note_id=tf.note_id,
                    kind=f"trace_flick_{tf.flick}",
                )
            )
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_f1 + flick_step2_s,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=fx2,
                    norm_y=fy2,
                    priority=2,
                    note_id=tf.note_id,
                    kind=f"trace_flick_{tf.flick}",
                )
            )
            end_sfx, end_sfy = fx2, fy2
            if end_flick_stacked:
                fx3 = max(0.02, min(0.98, fx0 + dx * 1.95))
                fy3 = max(0.65, min(0.88, cy + dy * 1.95))
                raw_ops.append(
                    NativeTouchOp(
                        time_s=t_f1 + flick_step2_s * 2,
                        finger_id=fid,
                        phase=PHASE_MOVED,
                        norm_x=fx3,
                        norm_y=fy3,
                        priority=2,
                        note_id=tf.note_id,
                        kind=f"trace_flick_{tf.flick}",
                    )
                )
                end_sfx, end_sfy = fx3, fy3
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_end,
                    finger_id=fid,
                    phase=PHASE_ENDED,
                    norm_x=end_sfx,
                    norm_y=end_sfy,
                    priority=0,
                    note_id=tf.note_id,
                    kind="flick_end",
                )
            )
        else:
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_end,
                    finger_id=fid,
                    phase=PHASE_ENDED,
                    norm_x=prev_x,
                    norm_y=cy,
                    priority=0,
                    note_id=ch.waypoints[-1][2],
                    kind="trace_end",
                )
            )

    # 3. Schedule Single Flicks (non-trace Flicks FIRST, then standalone Trace-Flicks)
    #    - Adjacent simultaneous same-direction Flicks bias their start lane away from their swipe-side
    #      neighbor (e.g. MarbleBlue APPEND 39.804s 3x left-flick) so swipes stay outside neighbor hitboxes!
    #    - Stacked Trace-Flicks on top of SlideEndFlick / TapFlick defer 1 full 60fps frame (+22ms/+40ms/+58ms,
    #      dead-center inside TraceFlickNote's [-108ms, +125ms] 100%-PERFECT window) so underlying base
    #      flicks clear cleanly first with zero same-frame touch contention!
    #    - Every Flick enforces (t_move1 - t_start) >= 18ms so BEGAN and MOVED#1 NEVER collapse into 1 Unity frame.
    all_single_flicks = sorted(non_trace_flicks + remaining_trace_flicks, key=lambda x: (x.time, 1 if x.trace else 0, x.lane))
    for n in all_single_flicks:
        is_stacked = any(
            oid != (-n.note_id)
            and abs(ft - n.time) <= 0.025
            and fl <= n.center_lane <= fr
            for ft, fl, fr, oid in all_flick_targets
        )
        overlaps_base_flick = n.trace and any(
            oid != (-n.note_id)
            and abs(ft - n.time) <= 0.025
            and fl <= n.center_lane <= fr
            for ft, fl, fr, oid in base_flick_targets
        )

        # Neighbor-aware & upcoming-Flick-aware start anchor:
        # 1) Keep simultaneous adjacent same-direction flicks outside swipe-side neighbor hitboxes.
        # 2) Keep swipe start & MOVED#2 outside any upcoming non-trace Flick's ±1.55 lane window
        #    within +25..145ms (e.g. 0814_append TAP#63[5..10]->TAP#64[2..7], 0668 TAP#52->TAP#53)!
        anchor_lane = n.center_lane
        _is_up_sf = (n.flick or "up") == "up"
        dx_chk, _ = _flick_delta(n.flick or "up")
        dx_lanes_1 = (dx_chk * (1.00 if _is_up_sf else 0.75)) / max(1e-6, cfg.lane_right - cfg.lane_left) * 12.0
        dx_lanes_2 = (dx_chk * (1.80 if _is_up_sf else 1.40)) / max(1e-6, cfg.lane_right - cfg.lane_left) * 12.0
        dx_lanes_3 = (dx_chk * (1.95 if _is_up_sf else 1.80)) / max(1e-6, cfg.lane_right - cfg.lane_left) * 12.0
        upcoming_fl = [
            (ft, fl, fr)
            for ft, fl, fr, oid in base_flick_targets
            if oid != (-n.note_id) and 0.025 <= (ft - n.time) <= 0.145
        ]
        if not n.trace and n.width >= 2 and n.flick in ("left", "right"):
            if n.flick == "left":
                has_left_nb = any(
                    o.note_id != n.note_id
                    and abs(o.time - n.time) <= 0.025
                    and (o.lane + o.width) <= n.lane + 0.5
                    and (o.lane + o.width) >= n.lane - 1.5
                    for o in all_single_flicks
                )
                if has_left_nb:
                    anchor_lane = min(float(n.lane + n.width) - 0.35, n.center_lane + 0.35)
            elif n.flick == "right":
                has_right_nb = any(
                    o.note_id != n.note_id
                    and abs(o.time - n.time) <= 0.025
                    and o.lane >= (n.lane + n.width) - 0.5
                    and o.lane <= (n.lane + n.width) + 1.5
                    for o in all_single_flicks
                )
                if has_right_nb:
                    anchor_lane = max(float(n.lane) + 0.35, n.center_lane - 0.35)
        if upcoming_fl and n.width >= 2:
            def _hits_upcoming(cand_l: float) -> bool:
                c2 = cand_l + dx_lanes_2
                return any((fl <= cand_l <= fr) or (fl <= c2 <= fr) for _, fl, fr in upcoming_fl)
            if _hits_upcoming(anchor_lane):
                best_al = None
                best_d = 1e9
                cand_a = float(n.lane) + 0.35
                while cand_a <= float(n.lane + n.width) - 0.35 + 1e-6:
                    if not _hits_upcoming(cand_a):
                        d = abs(cand_a - anchor_lane)
                        if d < best_d:
                            best_d = d
                            best_al = cand_a
                    cand_a += 0.25
                if best_al is not None:
                    anchor_lane = best_al

        # Recent-Tap contention avoidance for wide standalone Flicks (e.g. 0671_append M74
        # TAP#927 [6,12) @ 80.693s -> FL#928 [0,12) @ 80.727s, 34.1ms apart):
        # Because FL's BEGAN sits only ~16ms after the preceding Tap (<1 60fps Unity frame),
        # landing FL's BEGAN inside the preceding Tap's hitbox lets UIEvent.allTouches claimStart
        # swap the two fingers (Tap eats the flicking finger, FL gets the stationary Tap finger -> MISS!).
        # Shift wide Flick's anchor_lane strictly outside any preceding Tap within 60ms!
        if not n.trace and n.width >= 3:
            recent_taps = [
                (ot, ol, or_)
                for ot, ol, or_ in began_targets
                if (n.time - 0.060) <= ot < (n.time - 0.004)
            ]
            if recent_taps and any(ol <= anchor_lane <= or_ for _, ol, or_ in recent_taps):
                def _clear_recent_and_up(cand_l: float) -> bool:
                    if any(ol <= cand_l <= or_ for _, ol, or_ in recent_taps):
                        return False
                    if upcoming_fl:
                        c2 = cand_l + dx_lanes_2
                        if any((fl <= cand_l <= fr) or (fl <= c2 <= fr) for _, fl, fr in upcoming_fl):
                            return False
                    return True

                best_rt = None
                best_rt_d = 1e9
                cand_a = float(n.lane) + 0.50
                while cand_a <= float(n.lane + n.width) - 0.50 + 1e-6:
                    if _clear_recent_and_up(cand_a):
                        d = abs(cand_a - anchor_lane)
                        if d < best_rt_d:
                            best_rt_d = d
                            best_rt = cand_a
                    cand_a += 0.25
                if best_rt is not None:
                    anchor_lane = best_rt

        lane_began_safe = anchor_lane
        needs_flick_slide_in = False
        if n.trace:
            if overlaps_base_flick:
                # Defer stacked Trace-Flick 1 full 60fps frame after underlying base flick!
                t_post = n.time + 0.004
                if not _find_began_steals(t_post, anchor_lane, began_targets):
                    t_start = t_post
                    lane_began_safe = anchor_lane
                else:
                    t_began_safe, lane_began_safe, needs_flick_slide_in = _safe_trace_began(n, began_targets)
                    t_start = t_began_safe
            else:
                cand_pre = max(0.0, n.time - flick_pre_s)
                if not _find_began_steals(cand_pre, anchor_lane, began_targets):
                    t_start = cand_pre
                    lane_began_safe = anchor_lane
                elif not _find_began_steals(n.time + 0.004, anchor_lane, began_targets):
                    t_start = n.time + 0.004
                    lane_began_safe = anchor_lane
                else:
                    t_began_safe, lane_began_safe, needs_flick_slide_in = _safe_trace_began(n, began_targets)
                    t_start = t_began_safe
            # If _safe_trace_began shifted BEGAN to an interior safe lane inside n's bounds,
            # anchor the flick displacement directly off lane_began_safe so MOVED#1 NEVER flattens
            # or reverses direction (e.g. 0503_append #315 @ 78.8°, 0006_append #579/#985)!
            if (float(n.lane) - 0.35) <= lane_began_safe <= (float(n.lane + n.width) + 0.35):
                anchor_lane = lane_began_safe
                needs_flick_slide_in = False
            x_began = _lane_to_norm_x(lane_began_safe, cfg)
        else:
            # Keep BEGAN strictly >= 16ms after any earlier overlapping real note so BEGAN NEVER
            # collides in the same 16.67ms Unity frame with a preceding Tap. When clear of earlier
            # overlapping notes within 50ms, pre-land 25ms early so BEGAN->MOVED#1 is 20ms (+20%
            # over 1 60fps Unity frame, preventing micro-hitch collapse) and MOVED#1 sits centered
            # at -5ms (eliminating LATE GREAT bias on standalone SingleFlickNotes!).
            has_close_earlier = any(
                (n.time - 0.050) <= ot < (n.time - 0.004) and ol <= anchor_lane <= or_
                for ot, ol, or_ in began_targets
            )
            t_start = max(0.0, n.time - (flick_pre_s if has_close_earlier else 0.025))
            x_began = _lane_to_norm_x(anchor_lane, cfg)

        if not n.trace:
            t_move1 = max(t_start + flick_pre_s, n.time - (0.0 if has_close_earlier else 0.005))
        else:
            t_move1 = max(t_start + flick_pre_s, (n.time + 0.022) if overlaps_base_flick else n.time)
        # If BEGAN pre-landed on a distant clear lane (needs_flick_slide_in) OR sat >24ms before
        # t_move1 (e.g. _safe_trace_began -56ms pre-land on 0447_append / 0697_master / 0006_append),
        # schedule a pre-flick anchor MOVED at t_pre_ref so MOVED#1 starts from anchor_lane with
        # fresh 18ms deltaTime (vr >= 4.0/s, exact direction) and respects the >=55ms fold shield!
        t_pre_ref: Optional[float] = None
        lane_pre_ref = anchor_lane
        if needs_flick_slide_in:
            _t_si = max(t_start + flick_pre_s, t_move1 - flick_pre_s)
            if (_t_si - t_start) < 0.056 and _find_began_steals(_t_si, anchor_lane, began_targets):
                _t_si = t_start + 0.056
            t_pre_ref = _t_si
            lane_pre_ref = anchor_lane
            t_move1 = max(t_move1, _t_si + flick_pre_s)
        elif (t_move1 - t_start) > 0.024:
            _t_ref = t_move1 - flick_pre_s
            if (_t_ref - t_start) >= 0.012:
                if (_t_ref - t_start) >= 0.055 or not _find_began_steals(_t_ref, lane_began_safe, began_targets):
                    t_pre_ref = _t_ref
                    lane_pre_ref = lane_began_safe
                elif n.trace:
                    # Respect >=56ms BEGAN+MOVED fold shield while refreshing timestamp 18ms before MOVED#1
                    # (TraceFlickNote has [-108ms, +125ms] all-PERFECT window, so +18ms is dead-center!).
                    _t_ref = t_start + 0.056
                    t_pre_ref = _t_ref
                    lane_pre_ref = lane_began_safe
                    t_move1 = max(t_move1, _t_ref + flick_pre_s)
        # Check if follow-up unconsumed MOVED#2/#3 frames would steal a DIFFERENT upcoming non-trace
        # Flick in [-145ms, -25ms] (e.g. 0668_append TF storm before SL#1361_EF[0..12] / SL#1595_EF[0..12],
        # or 0814_append TAP#63 -> TAP#64). When true, emit 1 crisp full-amplitude swipe on t_move1
        # (consumed by n itself!) and omit unconsumed MOVED#2/#3!
        _sf_step2_s = 0.020 if (not n.trace and not has_close_earlier) else flick_step2_s
        _m2_cand = t_move1 + _sf_step2_s
        single_step_flick = any(
            oid != (-n.note_id)
            and 0.025 <= (ft - _m2_cand) <= 0.145
            and (fl <= anchor_lane <= fr or fl <= (anchor_lane + dx_lanes_2) <= fr)
            and not (n.trace and oid < 0 and (ft - _m2_cand) >= 0.025)
            and not _slide_end_flick_immune_at(_m2_cand, oid, allow_up_until_end=False)
            for ft, fl, fr, oid in base_flick_targets
        ) and not overlaps_base_flick
        if single_step_flick:
            t_move2 = None
            t_move3 = None
            # Keep PHASE_ENDED >= 24ms after t_move1 (> 1 full 60fps Unity frame) so MOVED#1
            # is never collapsed into the same frame as ENDED (which wipes deltaPosition to 0).
            t_end_raw = t_move1 + flick_step2_s + 0.006
            t_end_short = t_end_raw
        else:
            t_move2 = _m2_cand
            _m3_cand = t_move2 + _sf_step2_s
            _m3_steals_base = any(
                oid != (-n.note_id)
                and 0.025 <= (ft - _m3_cand) <= 0.145
                and (fl <= anchor_lane <= fr or fl <= (anchor_lane + dx_lanes_3) <= fr)
                and not _slide_end_flick_immune_at(_m3_cand, oid, allow_up_until_end=False)
                for ft, fl, fr, oid in base_flick_targets
            )
            # When an upcoming Trace-Flick sits within [0, +115ms] on overlapping lanes (e.g.
            # 0755_master TAP#1030 -> #1032 at +68ms, 0668_master TAP#1240 -> #1246 at +89ms),
            # append a 3rd in-band MOVED step so even if the Trace-Flick claims MOVED#1 (or a
            # Unity frame hitch collapses two steps), two crisp in-band steps remain!
            _has_upcoming_tf = (not n.trace) and any(
                oid != (-n.note_id)
                and -0.005 <= (ft - n.time) <= 0.115
                and (fl <= anchor_lane <= fr or fl <= (anchor_lane + dx_lanes_1) <= fr)
                for ft, fl, fr, oid in trace_flick_targets
            )
            _want_m3 = (is_stacked or overlaps_base_flick or (_has_upcoming_tf and not _m3_steals_base))
            t_move3 = _m3_cand if _want_m3 else None
            # Prefer +20ms (>1 Unity frame) after final MOVED so MOVED#2/#3 also never collapses
            # with ENDED; falls back to +6ms only if all 10 fingers are momentarily saturated.
            t_end_raw = (t_move3 + 0.020) if t_move3 is not None else (t_move2 + 0.020)
            t_end_short = (t_move3 + 0.008) if t_move3 is not None else (t_move2 + 0.006)
        t_end = _safe_release_time(t_end_raw, anchor_lane)

        fid = pool.allocate_packed(t_start, t_end)
        if fid is None and t_end > t_end_raw:
            t_end = t_end_raw
            fid = pool.allocate_packed(t_start, t_end)
        if fid is None and t_end > t_end_short:
            t_end = t_end_short
            fid = pool.allocate_packed(t_start, t_end)
        if fid is None and n.trace and t_start < n.time + 0.004:
            # If pre-landing collided with a slide ending right before n.time, land 4ms AFTER n.time!
            t_post = n.time + 0.004
            if not _find_began_steals(t_post, anchor_lane, began_targets):
                t_m1_alt = t_post + flick_pre_s
                if single_step_flick:
                    t_m2_alt = None
                    t_m3_alt = None
                    t_end_alt_raw = t_m1_alt + flick_step2_s + 0.006
                else:
                    t_m2_alt = t_m1_alt + flick_step2_s
                    t_m3_alt = (t_m2_alt + flick_step2_s) if (is_stacked or overlaps_base_flick) else None
                    t_end_alt_raw = (t_m3_alt + 0.008) if t_m3_alt is not None else (t_m2_alt + 0.006)
                t_end_alt = _safe_release_time(t_end_alt_raw, anchor_lane)
                fid = pool.allocate_packed(t_post, t_end_alt)
                if fid is None and t_end_alt > t_end_alt_raw:
                    t_end_alt = t_end_alt_raw
                    fid = pool.allocate_packed(t_post, t_end_alt)
                if fid is not None:
                    t_start = t_post
                    x_began = _lane_to_norm_x(anchor_lane, cfg)
                    t_pre_ref = None
                    t_move1, t_move2, t_move3, t_end = t_m1_alt, t_m2_alt, t_m3_alt, t_end_alt
        if fid is None:
            # Only fall back to sharing an overlapping same-direction flick if ALL 10 fingers are full
            if n.trace and any(
                abs(ft - n.time) <= 0.020
                and (n.lane - 0.55) <= fl <= (n.lane + n.width + 0.55)
                and (n.flick == "up" or fdir == n.flick)
                for ft, fl, fdir in scheduled_flicks
            ):
                continue
            warnings.append(f"Flick {n.note_id} at {n.time:.3f}s exceeded 10 simultaneous fingers")
            continue
        scheduled_flicks.append((n.time, anchor_lane, n.flick or "up"))
        fy = _flick_start_y(fid, judge_y)

        x0 = _lane_to_norm_x(anchor_lane, cfg)
        dx, dy = _flick_delta(n.flick or "up")
        # Boost vertical UP flick amplitude to 1.00x -> 1.80x (vr@33ms >= 2.55/s, zero horizontal
        # bleed into adjacent lanes) while keeping directional left/right horizontal dx compact
        # (0.75x -> 1.40x) so simultaneous adjacent chords (e.g. 0671_append 84.000s 4-chord)
        # never intrude on neighbor hitboxes!
        if t_move2 is None:
            m1_sx = 1.10 if _is_up_sf else 1.00
            m1_sy = 1.10 if _is_up_sf else 1.10
            m2_sx, m2_sy = m1_sx, m1_sy
            m3_sx, m3_sy = m1_sx, m1_sy
        elif t_move3 is not None:
            m1_sx = 0.85 if _is_up_sf else 0.75
            m1_sy = 0.85 if _is_up_sf else 0.90
            m2_sx = 1.45 if _is_up_sf else 1.35
            m2_sy = 1.45 if _is_up_sf else 1.45
            m3_sx = 1.95 if _is_up_sf else 1.80
            m3_sy = 1.95 if _is_up_sf else 1.95
        else:
            m1_sx = 1.00 if _is_up_sf else 0.75
            m1_sy = 1.00 if _is_up_sf else 0.95
            m2_sx = 1.80 if _is_up_sf else 1.40
            m2_sy = 1.80 if _is_up_sf else 1.85
            m3_sx, m3_sy = m2_sx, m2_sy
        fx1 = max(0.02, min(0.98, x0 + dx * m1_sx))
        fy1 = max(0.65, min(0.88, fy + dy * m1_sy))
        fx2 = max(0.02, min(0.98, x0 + dx * m2_sx))
        fy2 = max(0.65, min(0.88, fy + dy * m2_sy))

        raw_ops.append(
            NativeTouchOp(
                time_s=t_start,
                finger_id=fid,
                phase=PHASE_BEGAN,
                norm_x=x_began,
                norm_y=fy,
                priority=1,
                note_id=n.note_id,
                kind=f"flick_{n.flick}_began",
            )
        )
        if t_pre_ref is not None and t_start + 0.002 < t_pre_ref < t_move1 - 0.002:
            x_ref = _lane_to_norm_x(lane_pre_ref, cfg)
            y_ref = min(0.878, fy + 0.0040) if abs(x_ref - x_began) < 0.002 else fy
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_pre_ref,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=x_ref,
                    norm_y=y_ref,
                    priority=2,
                    note_id=n.note_id,
                    kind="trace_sweep",
                )
            )
        raw_ops.append(
            NativeTouchOp(
                time_s=t_move1,
                finger_id=fid,
                phase=PHASE_MOVED,
                norm_x=fx1,
                norm_y=fy1,
                priority=2,
                note_id=n.note_id,
                kind=f"flick_{n.flick}",
            )
        )
        end_fx, end_fy = fx1, fy1
        if t_move2 is not None:
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_move2,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=fx2,
                    norm_y=fy2,
                    priority=2,
                    note_id=n.note_id,
                    kind=f"flick_{n.flick}",
                )
            )
            end_fx, end_fy = fx2, fy2
        if t_move3 is not None:
            fx3 = max(0.02, min(0.98, x0 + dx * m3_sx))
            fy3 = max(0.65, min(0.88, fy + dy * m3_sy))
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_move3,
                    finger_id=fid,
                    phase=PHASE_MOVED,
                    norm_x=fx3,
                    norm_y=fy3,
                    priority=2,
                    note_id=n.note_id,
                    kind=f"flick_{n.flick}",
                )
            )
            end_fx, end_fy = fx3, fy3
        raw_ops.append(
            NativeTouchOp(
                time_s=t_end,
                finger_id=fid,
                phase=PHASE_ENDED,
                norm_x=end_fx,
                norm_y=end_fy,
                priority=0,
                note_id=n.note_id,
                kind="flick_end",
            )
        )

    # 4. Schedule Remaining Non-Trace Taps (not already used as sweep heads)
    #    - Uses first-fit packed finger allocation so short taps stay on 1-2 fingers and leave
    #      plenty of unfragmented fingers for crossing slides, hand-lock holds, and 敷 holds!
    #    - Uses pro-human anti-early-release ("防松手抢尾判"): if lifting at t0+24ms would fall
    #      inside an adjacent Slide's normal SlideEndNote [-128ms, -4ms] window, hold the finger
    #      down until just past the slide release instead of stealing an early GOOD/BAD!
    for n in non_trace_taps:
        if n.note_id in consumed_tap_ids:
            continue
        t0 = n.time
        t1_safe = _safe_release_time(t0 + tap_hold_s, n.center_lane)
        fid = pool.allocate_packed(t0, t1_safe)
        if fid is None and t1_safe > t0 + tap_hold_s:
            t1_safe = t0 + tap_hold_s
            fid = pool.allocate_packed(t0, t1_safe)
        if fid is None and tap_hold_s > tap_hold_short_s:
            t1_safe = _safe_release_time(t0 + tap_hold_short_s, n.center_lane)
            fid = pool.allocate_packed(t0, t1_safe)
            if fid is None and t1_safe > t0 + tap_hold_short_s:
                t1_safe = t0 + tap_hold_short_s
                fid = pool.allocate_packed(t0, t1_safe)
        if fid is None:
            warnings.append(f"Tap {n.note_id} at {n.time:.3f}s exceeded 10 simultaneous fingers")
            continue
        t1 = t1_safe
        ty = _finger_judge_y(fid, judge_y)

        x0 = _lane_to_norm_x(n.center_lane, cfg)
        raw_ops.append(
            NativeTouchOp(
                time_s=t0,
                finger_id=fid,
                phase=PHASE_BEGAN,
                norm_x=x0,
                norm_y=ty,
                priority=1,
                note_id=n.note_id,
                kind="tap",
            )
        )
        raw_ops.append(
            NativeTouchOp(
                time_s=t1,
                finger_id=fid,
                phase=PHASE_ENDED,
                norm_x=x0,
                norm_y=ty,
                priority=0,
                note_id=n.note_id,
                kind="tap_end",
            )
        )

    # 5a. Pro-Human Motionless Multi-Finger Pad for ultra-fast wide vibrating slides (vib_pad)!
    #     Allocates idle fingers ONLY for uncovered static anchors during [vib_t0, vib_t1] so 100-360Hz
    #     art slides (e.g. 0671 APPEND SL#1420/#1591/#1601/#1700) hold completely motionless across
    #     the entire vibration span — 100% immune to 60fps phase quantization and zero early flick steals!
    for s, _primary_fid in assigned_slides:
        strat = slide_strategies.get(s.note_id)
        if strat is None or strat.mode != "vib_pad" or not strat.pad_anchors:
            continue
        vt0 = max(s.start_time, strat.vib_t0 - 0.020)
        vt1 = min(s.end_time, strat.vib_t1 + 0.020)
        if vt1 <= vt0 + 0.010:
            continue
        for anc in strat.pad_anchors:
            # Skip if an already-placed primary or pad-guard finger covers this anchor across [vib_t0, vib_t1]
            already_cov = any(
                ov0 <= strat.vib_t0 + 0.008
                and ov1 >= strat.vib_t1 - 0.008
                and abs(oa - anc) <= 0.85
                for ov0, ov1, oa in active_vib_anchors
            )
            if already_cov:
                continue
            dummy_pad = TapNote(
                tick=s.start_point.tick,
                time=vt0,
                lane=max(0, min(11, int(math.floor(anc)))),
                width=1,
                flick=None,
                critical=False,
                trace=True,
                note_id=s.note_id,
            )
            tb_pad, lb_pad, sli_pad = _safe_trace_began(dummy_pad, began_targets)
            if (vt0 - tb_pad) > 0.045 or _find_began_steals(tb_pad, lb_pad, began_targets):
                continue
            t_pad_end = _safe_release_time(vt1, anc)
            pfid = pool.allocate(tb_pad, t_pad_end, gap=0.020)
            if pfid is None and t_pad_end > vt1:
                t_pad_end = vt1
                pfid = pool.allocate(tb_pad, t_pad_end, gap=0.020)
            if pfid is None:
                continue
            active_vib_anchors.append((strat.vib_t0, strat.vib_t1, anc))
            py = _finger_judge_y(pfid, judge_y)
            px_init = _lane_to_norm_x(lb_pad if sli_pad else anc, cfg)
            px_anc = _lane_to_norm_x(anc, cfg)
            raw_ops.append(
                NativeTouchOp(
                    time_s=tb_pad,
                    finger_id=pfid,
                    phase=PHASE_BEGAN,
                    norm_x=px_init,
                    norm_y=py,
                    priority=1,
                    note_id=s.note_id,
                    kind="slide_vib_pad_start",
                )
            )
            if sli_pad:
                raw_ops.append(
                    NativeTouchOp(
                        time_s=vt0,
                        finger_id=pfid,
                        phase=PHASE_MOVED,
                        norm_x=px_anc,
                        norm_y=py,
                        priority=2,
                        note_id=s.note_id,
                        kind="slide_vib_pad_move",
                    )
                )
            # Gentle 32ms sub-flick keepalive at anchor (never fast movement!)
            pt_cur = vt0 + 0.032
            pwiggle = 1.0
            while pt_cur < t_pad_end - 0.008:
                raw_ops.append(
                    NativeTouchOp(
                        time_s=pt_cur,
                        finger_id=pfid,
                        phase=PHASE_MOVED,
                        norm_x=max(0.02, min(0.98, px_anc + pwiggle * 0.0012)),
                        norm_y=py,
                        priority=2,
                        note_id=s.note_id,
                        kind="slide_vib_pad_move",
                    )
                )
                pwiggle = -pwiggle
                pt_cur += 0.032
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_pad_end,
                    finger_id=pfid,
                    phase=PHASE_ENDED,
                    norm_x=px_anc,
                    norm_y=py,
                    priority=0,
                    note_id=s.note_id,
                    kind="slide_vib_pad_end",
                )
            )

    # 5b. Pro-Human Phase-2 Multi-Finger Pad (双指/三指铺手护航) on thin/curved/fast/crossing/hand-lock slides!
    #    Uses ONLY genuinely idle fingers remaining in the 10-finger pool after ALL primary
    #    slides, sweeps, flicks, and taps are already placed (never steals primary finger slots).
    #    - Fast crossing / curved slides (even width >= 4 when peak speed >= 18 lanes/s!)
    #    - Thin slides (width <= 3) and long hand-lock holds (dur >= 1.2s)
    #    - Mid-slide guard entry: if t0 is a full-screen chord, enters at the first steal-free
    #      moment along the slide instead of giving up on a 5-10s crossing/hand-lock slide!
    #    - Static lightning slides: guard fingers hold dead-still inside [static_l, static_r]!
    #    - Distinct Y rows per finger_id so crossing UITouch fingers NEVER collide on same pixel!
    guard_candidates: List[Tuple[int, int, float, SlideNote]] = []
    for s, _primary_fid in assigned_slides:
        dur = s.end_time - s.start_time
        if dur < 0.055:
            continue
        # Skip short slides with ZERO interior ticks (e.g. 67ms Tap+Trace alternating trills on
        # 0487_append SL#1347/#1348, or 161ms 4-lane zero-tick diagonal relays on 0248_master M34/M35):
        # 1 centered primary finger at 120Hz already covers start, ribbon, and end with huge drift
        # margin, whereas redundant guard fingers pile up on chained slide ends!
        _has_tk_g = any(p.kind in ("tick", "attach") for p in s.points[1:-1]) or (
            ((s.start_point.tick // eighth_ticks + 1) * eighth_ticks) < s.end_point.tick
        )
        if not _has_tk_g and dur < 0.12:
            continue
        min_w, max_spd, has_ease, has_zz = _slide_motion_profile(s)
        if not _has_tk_g and dur < 0.25 and min_w >= 3 and not has_ease and not has_zz:
            continue
        # Detect 敷 (shiki / embedded-note hold): a slide with Taps/Flicks landing INSIDE its ribbon!
        is_shiki = dur >= 0.25 and any(
            s.start_time + 0.015 < n.time < s.end_time - 0.015
            and (s.bounds_at(n.time)[0] - 0.5) <= n.center_lane <= (s.bounds_at(n.time)[1] + 0.5)
            for n in chart.taps
            if not n.trace
        )
        # Completely straight stationary slides (zero lateral motion, no ease, no zigzag) are already
        # 100% drift-immune on 1 dedicated centered UITouch finger (even when 敷 taps land inside them,
        # because taps use separate fingers). Spawning 2 guard fingers on stationary vertical bars
        # gives zero coverage gain while injecting unconsumed BEGAN/MOVED/ENDED near adjacent/embedded taps
        # (e.g. 0370_master SL#1733/#1734/#1739/#1740/#1741 stealing 5 taps at -81ms FAST GREAT!).
        is_stationary_straight = (max_spd < 0.5) and (not has_ease) and (not has_zz)
        is_moving_thin = (min_w <= 3 and max_spd >= 9.0) or (
            min_w <= 2 and (max_spd >= 4.0 or has_ease or has_zz)
        )
        eligible = (not is_stationary_straight) and (
            is_moving_thin or (max_spd >= 18.0) or (dur >= 1.20) or is_shiki
        )
        if eligible:
            # Prioritize ultra-fast crossing/curved slides & 敷 (embedded holds) first, then thinnest & fastest
            prio_tier = 0 if (max_spd >= 18.0 or is_shiki) else 1
            guard_candidates.append((prio_tier, min_w, -max_spd, s))
    guard_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3].start_time))

    for _tier, min_w, _neg_spd, s in guard_candidates:
        sp = s.start_point
        ep = s.end_point
        t0 = s.start_time
        t1 = s.end_time
        strat = slide_strategies.get(s.note_id, _HumanSlideStrategy(mode="curve"))
        # vib_pad slides already received motionless multi-finger pad anchors in Phase 5a,
        # and static slides (global shared hitbox intersection — both strict_static and
        # lightning static, e.g. 0250_master SL#909) are already 100% drift-immune on their
        # 1 stationary primary finger and need ZERO guard fingers!
        if strat.mode in ("vib_pad", "static"):
            continue
        has_end_flick = ep.flick in ("up", "left", "right")
        is_normal_end = (not has_end_flick) and (not ep.trace) and (ep.kind != "ignore")
        if has_end_flick:
            occ_end = max(t0 + 0.042, t1 + 0.026)
        elif is_normal_end:
            occ_end = max(t0 + 0.018, t1)
        elif ep.kind == "ignore":
            last_ig_tick_t_g = _slide_last_interior_tick_time(s)
            ig_tick_hold_g = (last_ig_tick_t_g + 0.025) if last_ig_tick_t_g is not None else 0.0
            occ_end = max(t0 + 0.014, ig_tick_hold_g, t1 - 0.004)
        else:
            occ_end = max(t0 + 0.020, t1 + 0.012)

        # Collect steal-free guard entry candidates at t0 and mid-slide (for slides >= 0.30s so a
        # crowded opening or early Tap steal never abandons a fast mid-slide crossover like
        # 0755_append M117 SL#1974/#2008 150 lanes/s sweeps or 0676_append SL#3189!).
        entry_cands: List[Tuple[float, float, float, bool]] = []
        cand_t = t0
        while cand_t <= t1 - 0.06 and len(entry_cands) < 8:
            cl, cr = s.bounds_at(cand_t)
            c_lane = max(0, min(11, int(math.floor(cl))))
            c_width = max(1, min(12 - c_lane, int(math.ceil(cr)) - c_lane))
            dummy_guard_tr = TapNote(
                tick=sp.tick,
                time=cand_t,
                lane=c_lane,
                width=c_width,
                flick=None,
                critical=sp.critical,
                trace=True,
                note_id=s.note_id,
            )
            tb, lb, sli = _safe_trace_began(dummy_guard_tr, began_targets)
            if (cand_t - tb) <= 0.045 and not _find_began_steals(tb, lb, began_targets):
                entry_cands.append((cand_t, tb, lb, sli))
            # Only scan mid-slide for longer crossing/hand-lock slides (>= 0.30s)
            if (t1 - t0) < 0.30:
                break
            cand_t += 0.060
        if not entry_cands:
            continue

        track_end = (t1 - 0.006) if has_end_flick else (occ_end - 0.004)
        el, er = s.bounds_at(t1)
        _g_end_info = slide_end_lane_map.get(s.note_id)
        if _g_end_info is not None:
            end_center, g_end_shifted = _g_end_info
        else:
            end_center = strat.static_lane if strat.mode == "static" else 0.5 * (el + er)
            g_end_shifted = False
        g_c_track_end = strat.lane_at(s, max(t0, track_end))
        g_ramp_dur = min(0.160, max(0.060, (t1 - t0) * 0.45))
        g_ramp_t0 = track_end - g_ramp_dur
        end_x = _lane_to_norm_x(end_center, cfg)
        dx_gf, _ = _flick_delta(ep.flick or "up")
        _is_up_gf_chk = (ep.flick or "up") == "up"
        dx_gf_l1 = (dx_gf * (1.00 if _is_up_gf_chk else 0.90)) / max(1e-6, cfg.lane_right - cfg.lane_left) * 12.0
        dx_gf_l2 = (dx_gf * (1.85 if _is_up_gf_chk else 1.45)) / max(1e-6, cfg.lane_right - cfg.lane_left) * 12.0
        guard_flick_conflict = has_end_flick and (
            any(
                oid != s.note_id
                and -0.015 <= (ft - t1) <= 0.130
                and fl <= end_center <= fr
                for ft, fl, fr, oid in all_flick_targets
            )
            or any(
                oid != s.note_id
                and -0.015 <= (ft - t1) <= 0.178
                and (
                    fl <= end_center <= fr
                    or fl <= (end_center + dx_gf_l1) <= fr
                    or fl <= (end_center + dx_gf_l2) <= fr
                )
                for ft, fl, fr, oid in base_flick_targets
            )
        )

        # Pre-index judged tick times and fast segments (>= 45 lanes/s) on slide s so pre-whip
        # truncation only activates when the guard meaningfully protects a tick or fast sweep.
        _s_tick_times: List[float] = [p.time for p in s.points[1:-1] if p.kind in ("tick", "attach")]
        _gt_s = ((sp.tick // eighth_ticks) + 1) * eighth_ticks
        while _gt_s < ep.tick:
            _s_tick_times.append(tick_to_time.to_sec(_gt_s))
            _gt_s += eighth_ticks
        _s_fast_segs: List[Tuple[float, float]] = []
        for _pi in range(len(s.points) - 1):
            _pa, _pb = s.points[_pi], s.points[_pi + 1]
            _pdt = _pb.time - _pa.time
            if _pdt >= 0.012:
                _pdc = abs((_pb.lane + _pb.width * 0.5) - (_pa.lane + _pa.width * 0.5))
                if _pdc >= 2.0 and (_pdc / _pdt) >= 45.0:
                    _s_fast_segs.append((_pa.time, _pb.time))

        def _safe_guard_early_lane(st_q: float, want_l: float, gl_q: float, gr_q: float) -> Optional[float]:
            """Keep a guard finger steal-free during its first 160ms by nudging laterally inside
            the slide's own [gl_q + 0.20, gr_q - 0.20] bounds away from any Tap/SlideStart ±1.85 zone."""
            def _clear_with_margin(lq: float) -> bool:
                return (
                    not _find_began_steals(st_q, lq, began_targets)
                    and not _find_began_steals(st_q, lq - 0.04, began_targets)
                    and not _find_began_steals(st_q, lq + 0.04, began_targets)
                )

            if _clear_with_margin(want_l):
                return want_l
            lo_q = gl_q + 0.20
            hi_q = gr_q - 0.20
            if hi_q < lo_q - 1e-6:
                return None
            best_c: Optional[float] = None
            best_d = 1e9
            c_q = lo_q
            while c_q <= hi_q + 1e-6:
                cq_clamped = min(hi_q, c_q)
                if _clear_with_margin(cq_clamped):
                    dq = abs(cq_clamped - want_l)
                    if dq < best_d:
                        best_d = dq
                        best_c = cq_clamped
                c_q += 0.25
            if _clear_with_margin(hi_q):
                dq = abs(hi_q - want_l)
                if dq < best_d:
                    best_c = hi_q
            return best_c

        def _guard_step_lane(st_q: float, p_shift: float, lb_bias: float, prev_l: Optional[float]) -> Tuple[float, float, float]:
            gl_now, gr_now = s.bounds_at(st_q)
            if strat.mode == "piecewise":
                t_eff = min(t1, max(t0, st_q + p_shift))
                t_g = strat.lane_at(s, t_eff)
            else:
                t_eff_cap = track_end if (has_end_flick and track_end > t0 + 0.01) else t1
                t_eff = min(t_eff_cap, max(t0, st_q + p_shift))
                c_now = 0.5 * (gl_now + gr_now)
                gl_eff, gr_eff = s.bounds_at(t_eff)
                c_eff = 0.5 * (gl_eff + gr_eff)
                # Ignore momentary full-width [0,12] 3-tick bridges (e.g. 0755_append M117 5c)
                # when prev_l is already comfortably inside [gl_eff, gr_eff] to avoid 1-frame jumps!
                if (gr_eff - gl_eff) >= 9.0 and prev_l is not None and (gl_eff + 0.50) <= prev_l <= (gr_eff - 0.50):
                    t_g = prev_l
                elif abs(c_eff - c_now) < 0.35 and (gr_now - gl_now) <= 2.5:
                    t_g = max(0.25, min(11.75, c_now + lb_bias))
                else:
                    t_g = c_eff
            if g_end_shifted and has_end_flick and strat.mode != "vib_pad" and st_q >= g_ramp_t0 and track_end > g_ramp_t0 + 0.01:
                frac_rg = max(0.0, min(1.0, (st_q - g_ramp_t0) / (track_end - g_ramp_t0)))
                t_g = max(gl_now + 0.25, min(gr_now - 0.25, t_g + (end_center - g_c_track_end) * frac_rg))
            return t_g, gl_now, gr_now

        def _plan_guard_for_entry(
            cand_entry: Tuple[float, float, float, bool],
            p_shift: float,
            lb_bias: float,
        ) -> Optional[Tuple[List[Tuple[float, float]], Optional[float], float, bool, Optional[float]]]:
            """Validate and build (planned_moves, stop_t_or_None, init_c, truncated, early_anchor_lane)."""
            te, tb, _lb, sli = cand_entry
            s_times: List[float] = []
            if track_end > te + 0.006:
                t_cur = te + sample_dt
                while t_cur < track_end - 1e-4:
                    s_times.append(t_cur)
                    t_cur += sample_dt
                for pt in s.points[1:-1]:
                    if te + 0.004 < pt.time < track_end - 0.002:
                        s_times.append(pt.time)
                s_times.append(track_end)
                s_times.sort()

            l0_g, r0_g = s.bounds_at(min(t1, max(t0, te + p_shift)))
            c0_g = 0.5 * (l0_g + r0_g)
            if sli:
                gl_e0, gr_e0 = s.bounds_at(te)
                if (te - tb) <= 0.160:
                    safe_c0 = _safe_guard_early_lane(te, c0_g, gl_e0, gr_e0)
                    if safe_c0 is None:
                        return None
                    c0_g = safe_c0

            planned: List[Tuple[float, float]] = []
            first_whip_t: Optional[float] = None
            early_anchor: Optional[float] = None
            prev_gt = te
            prev_gl = c0_g
            for st_q in s_times:
                if st_q - prev_gt < 0.008:
                    continue
                cur_gl, gl_now, gr_now = _guard_step_lane(st_q, p_shift, lb_bias, prev_gl)
                if (st_q - tb) <= 0.160:
                    safe_gl = _safe_guard_early_lane(st_q, cur_gl, gl_now, gr_now)
                    if safe_gl is None:
                        return None
                    if abs(safe_gl - cur_gl) > 0.05 and early_anchor is None:
                        early_anchor = safe_gl
                    cur_gl = safe_gl
                if first_whip_t is None:
                    spd_norm = abs(cur_gl - prev_gl) / 12.0 * (cfg.lane_right - cfg.lane_left) / max(1e-4, st_q - prev_gt)
                    dist_norm = abs(cur_gl - prev_gl) / 12.0 * (cfg.lane_right - cfg.lane_left)
                    if dist_norm >= 0.018 and spd_norm >= 1.5:
                        lo_g, hi_g = min(prev_gl, cur_gl), max(prev_gl, cur_gl)
                        for ft, fl, fr, _oid in base_flick_targets:
                            if 0.035 <= (ft - st_q) <= 0.145 and hi_g >= fl and lo_g <= fr:
                                first_whip_t = st_q
                                break
                planned.append((st_q, cur_gl))
                prev_gt = st_q
                prev_gl = cur_gl

            if first_whip_t is not None:
                g_stop_t = first_whip_t - 0.030
                if g_stop_t < te + 0.18:
                    return None
                protects_mid = any(te <= tk_t <= g_stop_t for tk_t in _s_tick_times) or any(
                    fs_a <= g_stop_t and fs_b >= te for fs_a, fs_b in _s_fast_segs
                )
                if not protects_mid:
                    return None
                planned = [(st_q, lg) for st_q, lg in planned if st_q <= g_stop_t + 1e-6]
                if not planned:
                    return None
                return planned, g_stop_t, c0_g, True, early_anchor

            # On short slides (end <= tb + 160ms), ensure the guard's end-flick MOVED steps
            # never land inside an upcoming Tap/SlideStart's ±1.85 steal window (e.g. 0028_master SL#788/#792).
            if has_end_flick and not guard_flick_conflict:
                ft1_chk = max(te + 0.014, t1 + 0.011)
                for t_ef_q, l_ef_q in (
                    (ft1_chk - 0.010, end_center),
                    (ft1_chk, end_center + dx_gf_l1),
                    (ft1_chk + 0.020, end_center + dx_gf_l2),
                ):
                    if (t_ef_q - tb) <= 0.160 and _find_began_steals(t_ef_q, l_ef_q, began_targets):
                        return None

            return planned, None, c0_g, False, early_anchor

        # Try up to 2 idle guard fingers: Lead (+20ms / +0.42 lane) and Lag (-20ms / -0.42 lane)
        # Keep >= 2 fingers headroom (max_active < 8) so optional guards never saturate the 10-touch pool.
        for phase_shift, lat_bias in ((0.020, 0.42), (-0.020, -0.42)):
            chosen_entry: Optional[Tuple[float, float, float, bool]] = None
            chosen_plan = None
            for cand_entry in entry_cands:
                res_p = _plan_guard_for_entry(cand_entry, phase_shift, lat_bias)
                if res_p is not None:
                    chosen_entry = cand_entry
                    chosen_plan = res_p
                    break
            if chosen_entry is None or chosen_plan is None:
                continue

            t_enter, t_guard_began, lane_guard_began, guard_slide_in = chosen_entry
            planned_moves, g_stop_t, init_c, guard_truncated, early_anchor = chosen_plan
            use_guard_flick = has_end_flick and (not guard_flick_conflict) and (not guard_truncated)

            # Guard fingers are UNCONSUMED on release (primary finger already claims SlideEndNote at t1),
            # so release slightly after t1 and delay past any subsequent normal SlideEndNote within 170ms!
            # Stagger guard SlideEndFlick by +9ms (half a 60fps Unity frame: +11ms / +31ms vs primary +2ms / +22ms)
            # so guarded SlideEndFlicks deliver full-velocity flick coverage continuously across +2..+31ms!
            if guard_truncated and g_stop_t is not None:
                stop_lane_g = planned_moves[-1][1]
                g_alloc_end = _safe_release_time(max(t_guard_began + 0.024, g_stop_t), stop_lane_g)
            elif use_guard_flick:
                g_alloc_end = _safe_release_time(max(t_enter + 0.014, t1 + 0.011) + 0.020 + 0.018, end_center)
            elif is_normal_end or guard_flick_conflict:
                g_alloc_end = _safe_release_time(t1 + 0.012, end_center)
            else:
                g_alloc_end = _safe_release_time(occ_end, end_center)

            if pool.max_active_in(t_guard_began, g_alloc_end) >= 8:
                continue
            gfid = pool.allocate(t_guard_began, g_alloc_end, gap=0.024)
            if gfid is None:
                continue
            gy = _flick_start_y(gfid, judge_y) if use_guard_flick else _finger_judge_y(gfid, judge_y)

            if not guard_slide_in:
                l_e, r_e = s.bounds_at(t_enter)
                if early_anchor is not None and (l_e + 0.15) <= early_anchor <= (r_e - 0.15):
                    cand_init = early_anchor
                else:
                    cand_init = max(0.25, min(11.75, init_c + (lat_bias if (r_e - l_e) <= 2.5 else 0.0)))
                # Strictly clamp guard PHASE_BEGAN inside the slide's own [l_e, r_e] span so a
                # +20ms lead guard NEVER lands inside an adjacent co-temporal Tap/Flick
                # (e.g. MarbleBlue APPEND 39.804s f8 landing at 8.44 inside TAP#277 [6..9]!).
                if (r_e - l_e) >= 0.6:
                    cand_init = max(l_e + 0.20, min(r_e - 0.20, cand_init))
                    # If still overlapping a co-temporal judged note from another note_id, nudge inside [l_e, r_e]
                    hits_co = any(
                        oid != s.note_id
                        and abs(tt - t_guard_began) <= 0.025
                        and tl <= cand_init <= tr
                        for tt, tl, tr, oid in cotemporal_judged
                    )
                    if hits_co:
                        c_mid = 0.5 * (l_e + r_e)
                        best_safe = None
                        best_d = 1e9
                        for k in range(11):
                            test_l = l_e + 0.25 + (r_e - l_e - 0.50) * (k / 10.0)
                            if not any(
                                oid != s.note_id
                                and abs(tt - t_guard_began) <= 0.025
                                and tl <= test_l <= tr
                                for tt, tl, tr, oid in cotemporal_judged
                            ) and not _find_began_steals(t_guard_began, test_l, began_targets):
                                d = abs(test_l - c_mid)
                                if d < best_d:
                                    best_d = d
                                    best_safe = test_l
                        if best_safe is not None:
                            cand_init = best_safe
                if not _find_began_steals(t_guard_began, cand_init, began_targets):
                    start_gl = cand_init
                else:
                    start_gl = lane_guard_began
            else:
                start_gl = lane_guard_began

            gx0 = _lane_to_norm_x(start_gl, cfg)
            raw_ops.append(
                NativeTouchOp(
                    time_s=t_guard_began,
                    finger_id=gfid,
                    phase=PHASE_BEGAN,
                    norm_x=gx0,
                    norm_y=gy,
                    priority=1,
                    note_id=s.note_id,
                    kind="slide_guard_start",
                )
            )
            if guard_slide_in:
                t_g_in = t_enter
                if (t_g_in - t_guard_began) < 0.064 and _find_began_steals(t_g_in, init_c, began_targets):
                    t_g_in = min(track_end, t_guard_began + 0.065)
                if t_g_in <= track_end and (g_stop_t is None or t_g_in <= g_stop_t):
                    gx_in = _lane_to_norm_x(init_c, cfg)
                    raw_ops.append(
                        NativeTouchOp(
                            time_s=t_g_in,
                            finger_id=gfid,
                            phase=PHASE_MOVED,
                            norm_x=gx_in,
                            norm_y=gy,
                            priority=2,
                            note_id=s.note_id,
                            kind="slide_guard_move",
                        )
                    )
                    gx0 = gx_in

            last_gt = t_enter
            last_gx = gx0
            gwiggle = 1.0
            for st, target_g in planned_moves:
                if st - last_gt < 0.008:
                    continue
                # Unconsumed BEGAN+MOVED fold shield: never move a guard finger into a
                # began_targets danger zone within 64ms of PHASE_BEGAN!
                if (st - t_guard_began) < 0.064 and _find_began_steals(st, target_g, began_targets):
                    continue
                gx = _lane_to_norm_x(target_g, cfg)
                moved_g = abs(gx - last_gx) >= 0.0022
                keep_g_dt = 0.012 if (use_guard_flick and st >= (t1 - 0.048)) else 0.032
                keep_g = (st - last_gt) >= keep_g_dt
                if moved_g or keep_g:
                    if moved_g:
                        emit_gx = gx
                    else:
                        emit_gx = max(0.02, min(0.98, gx + gwiggle * 0.0012))
                        if (st - t_guard_began) <= 0.160:
                            emit_gl = ((emit_gx - cfg.lane_left) / max(1e-6, cfg.lane_right - cfg.lane_left)) * 12.0
                            if _find_began_steals(st, emit_gl, began_targets):
                                alt_gx = max(0.02, min(0.98, gx - gwiggle * 0.0012))
                                alt_gl = ((alt_gx - cfg.lane_left) / max(1e-6, cfg.lane_right - cfg.lane_left)) * 12.0
                                emit_gx = alt_gx if not _find_began_steals(st, alt_gl, began_targets) else gx
                        gwiggle = -gwiggle
                    raw_ops.append(
                        NativeTouchOp(
                            time_s=st,
                            finger_id=gfid,
                            phase=PHASE_MOVED,
                            norm_x=emit_gx,
                            norm_y=gy,
                            priority=2,
                            note_id=s.note_id,
                            kind="slide_guard_move",
                        )
                    )
                    last_gt = st
                    last_gx = emit_gx

            if use_guard_flick:
                dx, dy = _flick_delta(ep.flick or "up")
                _is_up_gf = (ep.flick or "up") == "up"
                ft1 = max(t_enter + 0.014, t1 + 0.011)
                if (ft1 - last_gt) > 0.014 and (ft1 - 0.010) > last_gt + 0.002:
                    raw_ops.append(
                        NativeTouchOp(
                            time_s=ft1 - 0.010,
                            finger_id=gfid,
                            phase=PHASE_MOVED,
                            norm_x=end_x,
                            norm_y=gy,
                            priority=2,
                            note_id=s.note_id,
                            kind="slide_guard_move",
                        )
                    )
                fx1 = max(0.02, min(0.98, end_x + dx * (1.00 if _is_up_gf else 0.90)))
                fy1 = max(0.65, min(0.88, gy + dy * (1.00 if _is_up_gf else 1.05)))
                fx2 = max(0.02, min(0.98, end_x + dx * (1.85 if _is_up_gf else 1.45)))
                fy2 = max(0.65, min(0.88, gy + dy * (1.85 if _is_up_gf else 1.90)))
                raw_ops.append(
                    NativeTouchOp(
                        time_s=ft1,
                        finger_id=gfid,
                        phase=PHASE_MOVED,
                        norm_x=fx1,
                        norm_y=fy1,
                        priority=2,
                        note_id=s.note_id,
                        kind=f"slide_guard_flick_{ep.flick}",
                    )
                )
                raw_ops.append(
                    NativeTouchOp(
                        time_s=ft1 + 0.020,
                        finger_id=gfid,
                        phase=PHASE_MOVED,
                        norm_x=fx2,
                        norm_y=fy2,
                        priority=2,
                        note_id=s.note_id,
                        kind=f"slide_guard_flick_{ep.flick}",
                    )
                )
                raw_ops.append(
                    NativeTouchOp(
                        time_s=g_alloc_end,
                        finger_id=gfid,
                        phase=PHASE_ENDED,
                        norm_x=fx2,
                        norm_y=fy2,
                        priority=0,
                        note_id=s.note_id,
                        kind="slide_guard_end",
                    )
                )
            else:
                # If truncated early (before a late flick whip), release gently at last_gx
                # rather than teleporting to end_x! Also keep keepalive alive if _safe_release_time
                # delayed release past last_gt + 35ms.
                rel_gx = last_gx if guard_truncated else end_x
                if guard_truncated and (g_alloc_end - last_gt) > 0.038:
                    kt = last_gt + 0.032
                    while kt < g_alloc_end - 0.008:
                        emit_kx = max(0.02, min(0.98, rel_gx + gwiggle * 0.0012))
                        gwiggle = -gwiggle
                        raw_ops.append(
                            NativeTouchOp(
                                time_s=kt,
                                finger_id=gfid,
                                phase=PHASE_MOVED,
                                norm_x=emit_kx,
                                norm_y=gy,
                                priority=2,
                                note_id=s.note_id,
                                kind="slide_guard_move",
                            )
                        )
                        kt += 0.032
                raw_ops.append(
                    NativeTouchOp(
                        time_s=g_alloc_end,
                        finger_id=gfid,
                        phase=PHASE_ENDED,
                        norm_x=rel_gx,
                        norm_y=gy,
                        priority=0,
                        note_id=s.note_id,
                        kind="slide_guard_end",
                    )
                )

    # 6. Sort and coalesce co-temporal ops (within 0.8ms) into atomic frame batches
    raw_ops.sort(key=lambda o: (o.time_s, o.priority, o.finger_id))

    batches: List[NativeTouchBatch] = []
    coalesce_s = 0.0008
    for op in raw_ops:
        if (
            batches
            and (op.time_s - batches[-1].time_s) <= coalesce_s
            and len(batches[-1].ops) < MAX_OPS_PER_BATCH
            and all(existing.finger_id != op.finger_id for existing in batches[-1].ops)
        ):
            batches[-1].ops.append(op)
        else:
            batches.append(NativeTouchBatch(time_s=op.time_s, ops=[op]))

    # Compute peak simultaneous active fingers
    active_fids = set()
    peak_fingers = 0
    for b in batches:
        for op in b.ops:
            if op.phase == PHASE_BEGAN:
                active_fids.add(op.finger_id)
            elif op.phase in (PHASE_ENDED, PHASE_CANCELLED):
                active_fids.discard(op.finger_id)
        if len(active_fids) > peak_fingers:
            peak_fingers = len(active_fids)

    return NativeTouchPlan(
        batches=batches,
        first_note_time=chart.first_note_time,
        last_note_time=chart.last_note_time,
        total_taps=len(non_trace_taps) + len(raw_traces),
        total_flicks=len(non_trace_flicks) + len(raw_trace_flicks),
        total_slides=len(chart.slides),
        total_ops=len(raw_ops),
        max_simultaneous_fingers=peak_fingers,
        warnings=warnings,
    )
