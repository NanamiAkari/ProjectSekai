"""Multi-lane contact & key scheduler with continuous mouse touch.moved & 120Hz replay simulator."""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .config import AppConfig
from .playmap_gen import FLICK_LEFT_KEYS, FLICK_RIGHT_KEYS, FLICK_UP_KEYS, TAP_KEYS
from .sus_parser import ParsedChart, SlideNote, TapNote


@dataclass(order=True)
class KeyEvent:
    time_s: float
    # Process releases & mouse pre-moves (0) before presses (1) before drags (2) at identical timestamps
    priority: int
    key_name: str = field(compare=False)
    is_down: bool = field(compare=False)
    lane: int = field(compare=False)
    # 'tap' | 'slide' | 'flick_up' | 'flick_left' | 'flick_right' | 'mouse_move' | 'mouse_down' | 'mouse_drag' | 'mouse_up'
    kind: str = field(compare=False)
    note_id: int = field(compare=False)
    norm_x: float = field(default=-1.0, compare=False)
    norm_y: float = field(default=-1.0, compare=False)
    lane_f: float = field(default=-1.0, compare=False)


@dataclass
class ContactPlan:
    events: List[KeyEvent]
    first_note_time: float
    last_note_time: float
    total_taps: int
    total_flicks: int
    total_slides: int
    warnings: List[str] = field(default_factory=list)
    swallowed_events: int = 0
    mouse_slides: int = 0


@dataclass
class SimulationReport:
    taps_hit: int
    taps_total: int
    flicks_hit: int
    flicks_total: int
    slide_ticks_hit: int
    slide_ticks_total: int
    slide_frames_ok: int
    slide_frames_total: int
    slide_starts_hit: int
    slide_starts_total: int
    slide_end_flicks_hit: int
    slide_end_flicks_total: int
    max_simultaneous_keys: int
    warnings: List[str] = field(default_factory=list)
    early_steals: int = 0
    swallowed_events: int = 0
    short_holds: int = 0
    mouse_slides: int = 0
    slide_ends_hit: int = 0
    slide_ends_total: int = 0
    premature_end_releases: int = 0
    flick_hold_blocks: int = 0

    @property
    def is_clean(self) -> bool:
        return (
            self.taps_hit == self.taps_total
            and self.flicks_hit == self.flicks_total
            and self.slide_ticks_hit == self.slide_ticks_total
            and self.slide_starts_hit == self.slide_starts_total
            and self.slide_ends_hit == self.slide_ends_total
            and self.slide_end_flicks_hit == self.slide_end_flicks_total
            and self.early_steals == 0
            and self.swallowed_events == 0
            and self.short_holds == 0
            and self.premature_end_releases == 0
            and self.flick_hold_blocks == 0
        )

    def format_summary(self) -> str:
        frame_pct = (
            100.0 * self.slide_frames_ok / self.slide_frames_total
            if self.slide_frames_total
            else 100.0
        )
        tick_pct = (
            100.0 * self.slide_ticks_hit / self.slide_ticks_total
            if self.slide_ticks_total
            else 100.0
        )
        lines = [
            f"Tap/Trace 命中: {self.taps_hit}/{self.taps_total}",
            f"单键 Flick 命中: {self.flicks_hit}/{self.flicks_total}",
            f"长条起点命中: {self.slide_starts_hit}/{self.slide_starts_total} | 普通尾判松手: {self.slide_ends_hit}/{self.slide_ends_total} (连续滑条: {self.mouse_slides})",
            f"长条尾判 Flick: {self.slide_end_flicks_hit}/{self.slide_end_flicks_total}",
            f"官方 1/8 拍长条 Tick 命中: {self.slide_ticks_hit}/{self.slide_ticks_total} ({tick_pct:.2f}%)",
            f"120Hz 连续帧覆盖率: {self.slide_frames_ok}/{self.slide_frames_total} ({frame_pct:.2f}%)",
            f"峰值并发按键数: {self.max_simultaneous_keys} | 抢判: {self.early_steals} | 尾判早松: {self.premature_end_releases} | 尾Flick冲突: {self.flick_hold_blocks} | 吞键: {self.swallowed_events}",
        ]
        if self.warnings:
            lines.append(f"告警 ({len(self.warnings)} 条): " + " | ".join(self.warnings[:5]))
        else:
            lines.append("离线回放校验: 0 告警，全判定点 100% 命中")
        return "\n".join(lines)


class _IntervalTracker:
    """Tracks [start, end, is_slide] occupancy intervals per discrete key index."""

    def __init__(self, count: int = 12) -> None:
        self.slots: List[List[List[float]]] = [[] for _ in range(count)]  # [start, end, is_slide]

    def has_conflict(self, slot: int, start: float, end: float, gap: float) -> bool:
        for s, e, _ in self.slots[slot]:
            if not (end + gap <= s or start >= e + gap):
                return True
        return False

    def is_active_at(self, slot: int, t: float) -> bool:
        for s, e, _ in self.slots[slot]:
            if s - 1e-4 <= t <= e + 1e-4:
                return True
        return False

    def last_end_before(self, slot: int, t: float) -> float:
        best = -1e9
        for s, e, _ in self.slots[slot]:
            if e <= t and e > best:
                best = e
        return best

    def try_trim_prior_tap(self, slot: int, new_start: float, gap: float, min_hold: float) -> bool:
        """If only a prior non-slide tap's tail slightly overlaps new_start, trim it safely."""
        to_trim: List[Tuple[List[float], float]] = []
        for iv in self.slots[slot]:
            s, e, is_slide = iv
            if not (new_start >= e + gap):
                if is_slide:
                    return False
                if s >= new_start:
                    return False
                trimmed_end = new_start - gap
                if trimmed_end - s < min_hold:
                    return False
                to_trim.append((iv, trimmed_end))
        for iv, trimmed_end in to_trim:
            iv[1] = trimmed_end
        return True

    def add(self, slot: int, start: float, end: float, is_slide: bool) -> List[float]:
        iv = [start, end, 1.0 if is_slide else 0.0]
        self.slots[slot].append(iv)
        return iv


def _candidate_lanes(left: float, right: float) -> List[int]:
    """Return integer lanes 0..11 whose centers lie inside [left, right] (with gentle fallback)."""
    lo = max(0, int(math.floor(left + 1e-4)))
    hi = min(11, int(math.ceil(right - 1e-4)) - 1)
    if hi < lo:
        center = int(round((left + right) / 2.0 - 0.5))
        return [max(0, min(11, center))]
    return list(range(lo, hi + 1))


def _expanded_ribbon_lanes(left: float, right: float, tol: float = 0.40) -> List[int]:
    """Return lanes whose centers lie within [left - tol, right + tol]."""
    out = [k for k in range(12) if (left - tol) <= (k + 0.5) <= (right + tol)]
    return out or _candidate_lanes(left, right)


def _preferred_order(lanes: List[int], center_f: float) -> List[int]:
    return sorted(lanes, key=lambda k: abs((k + 0.5) - center_f))


def _build_began_targets(chart: ParsedChart) -> Tuple[List[float], List[Tuple[float, float, float, int]]]:
    """Index all notes that consume touch.began (non-trace Tap & non-trace Slide Start)."""
    targets: List[Tuple[float, float, float, int]] = []
    for n in chart.taps:
        if not n.trace and n.flick is None:
            targets.append((n.time, float(n.lane), float(n.lane + n.width), n.note_id))
    for s in chart.slides:
        sp = s.start_point
        if sp.kind == "start" and not sp.trace:
            targets.append((sp.time, float(sp.lane), float(sp.lane + sp.width), s.note_id))
    targets.sort(key=lambda x: x[0])
    times = [x[0] for x in targets]
    return times, targets


def _find_steal_target_x(
    cx: float,
    press_t: float,
    owner_id: int,
    target_times: List[float],
    targets: List[Tuple[float, float, float, int]],
    min_early_s: float = 0.036,
    max_early_s: float = 0.132,
    lane_pad: float = 0.65,
) -> Optional[float]:
    """Return earliest judged note time jt that a touch.began at continuous lane `cx` could steal."""
    lo = bisect.bisect_left(target_times, press_t + min_early_s)
    hi = bisect.bisect_right(target_times, press_t + max_early_s)
    for i in range(lo, hi):
        jt, jl, jr, jid = targets[i]
        if jid == owner_id:
            continue
        if (jl - lane_pad) <= cx <= (jr + lane_pad):
            return jt
    return None


def _find_steal_target(
    lane: int,
    press_t: float,
    owner_id: int,
    target_times: List[float],
    targets: List[Tuple[float, float, float, int]],
    min_early_s: float = 0.036,
    max_early_s: float = 0.132,
    lane_pad: float = 0.65,
) -> Optional[float]:
    return _find_steal_target_x(
        lane + 0.5, press_t, owner_id, target_times, targets, min_early_s, max_early_s, lane_pad
    )


def _slide_needs_movement(bounds_list: List[Tuple[float, float]]) -> bool:
    """Return True if no single stationary integer lane stays within [l-0.08, r+0.08] for the entire slide."""
    for k in range(12):
        cx = k + 0.5
        if all((l - 0.08) <= cx <= (r + 0.08) for l, r in bounds_list):
            return False
    return True


def _slide_travel_span(bounds_list: List[Tuple[float, float]]) -> float:
    centers = [0.5 * (l + r) for l, r in bounds_list]
    return (max(centers) - min(centers)) if centers else 0.0


def build_contact_plan(chart: ParsedChart, cfg: AppConfig) -> ContactPlan:
    """Compile a ParsedChart into a conflict-free, steal-free KeyEvent + mouse touch.moved schedule."""
    tap_hold = cfg.tap_hold_ms / 1000.0
    min_tap_hold = max(0.016, min(0.022, tap_hold * 0.6))
    min_gap = cfg.min_gap_ms / 1000.0
    overlap = cfg.slide_handoff_overlap_ms / 1000.0
    flick_lead = cfg.flick_lead_ms / 1000.0
    flick_hold = max(0.055, cfg.flick_hold_ms / 1000.0)
    dt_step = 1.0 / max(60.0, cfg.slide_sample_hz)
    lane_span = cfg.lane_right - cfg.lane_left

    def _lane_f_to_norm_x(lane_f: float) -> float:
        clamped = max(0.2, min(11.8, lane_f))
        return round(cfg.lane_left + (clamped / 12.0) * lane_span, 6)

    tap_tracker = _IntervalTracker(12)
    flick_tracker = _IntervalTracker(12)
    mouse_tracker = _IntervalTracker(1)

    target_times, began_targets = _build_began_targets(chart)

    slide_spans: List[Tuple[float, float, SlideNote]] = [
        (s.start_time, s.end_time, s) for s in chart.slides
    ]

    def _inside_any_slide(lane: int, t: float) -> bool:
        cx = lane + 0.5
        for st, en, sl in slide_spans:
            if st - 0.015 <= t <= en + 0.015:
                l_f, r_f = sl.bounds_at(t)
                if (l_f - 0.25) <= cx <= (r_f + 0.25):
                    return True
        return False

    tap_records: List[Tuple[List[float], int, str, int]] = []
    # (f_began, f_swipe, f_end, lane, direction, note_id)
    flick_records: List[Tuple[float, float, float, int, str, int]] = []
    mouse_events: List[KeyEvent] = []
    mouse_slide_spans: List[Tuple[float, float, SlideNote]] = []
    warnings: List[str] = []

    # Pre-sample all slides so moving slides can be prioritized cleanly
    prepared_slides: List[Tuple[SlideNote, float, float, bool, List[float], List[Tuple[float, float]], bool, float]] = []
    for slide in chart.slides:
        t0 = slide.start_time
        t1 = slide.end_time
        end_has_flick = slide.end_point.flick is not None
        # For flick-end slides, NEVER extend the slide hold past t1:
        # SlideEndFlickNote.earlyTouch() ignores flicks while lastActiveTime == now,
        # and sampling past t1 causes useless last-millisecond handoffs.
        if end_has_flick and (t1 - t0) >= (min_tap_hold + 0.004):
            hold_end = t1 - 0.002
        else:
            hold_end = t1
        if hold_end - t0 < min_tap_hold:
            hold_end = t0 + min_tap_hold

        sample_times = [t0]
        cur = t0 + dt_step
        while cur < hold_end:
            sample_times.append(cur)
            cur += dt_step
        for p in slide.points:
            if t0 < p.time < hold_end and p.kind in ("start", "end", "tick", "attach"):
                sample_times.append(p.time)
        sample_times.append(hold_end)
        sample_times = sorted(set(round(t, 6) for t in sample_times))
        bounds_list = [slide.bounds_at(t) for t in sample_times]
        needs_move = _slide_needs_movement(bounds_list)
        travel = _slide_travel_span(bounds_list)
        prepared_slides.append((slide, t0, hold_end, end_has_flick, sample_times, bounds_list, needs_move, travel))

    # 1A. Allocate moving slides (and long holds >=0.30s when free) to the continuous mouse
    #     touch.moved channel, supporting seamless back-to-back chaining (prev_end == next_start).
    mouse_assigned_ids = set()
    if cfg.use_mouse_slide:
        eighth_ticks = max(1, chart.ticks_per_beat // 2)

        def _slide_tick_count(sl: SlideNote) -> int:
            vis = sum(1 for p in sl.points if p.kind in ("tick", "attach"))
            gt = ((sl.start_point.tick // eighth_ticks) + 1) * eighth_ticks
            hid = max(0, (sl.end_point.tick - gt + eighth_ticks - 1) // eighth_ticks) if gt < sl.end_point.tick else 0
            return vis + hid

        mouse_candidates = [item for item in prepared_slides if item[6] or (item[2] - item[1]) >= 0.30]
        # Prioritize moving slides with more ticks / larger travel, then longer stationary holds, then earlier start
        mouse_candidates.sort(
            key=lambda item: (
                0 if item[6] else 1,
                -_slide_tick_count(item[0]),
                -item[7],
                -(item[2] - item[1]),
                item[1],
            )
        )

        # Select non-overlapping slides (allow exact back-to-back prev_end == next_start; trimmed below)
        selected_mouse: List[Tuple[SlideNote, float, float, bool, List[float], List[Tuple[float, float]], bool, float]] = []
        selected_intervals: List[Tuple[float, float]] = []
        for item in mouse_candidates:
            _sl, t0, hold_end = item[0], item[1], item[2]
            if hold_end - t0 < min_tap_hold + 0.010:
                continue
            overlaps_existing = any(
                not (hold_end <= s + 0.004 or t0 >= e - 0.004) for s, e in selected_intervals
            )
            if overlaps_existing:
                continue
            selected_intervals.append((t0, hold_end))
            selected_mouse.append(item)
            mouse_assigned_ids.add(_sl.note_id)

        # Sort chronologically and insert clean 14ms mouse_up -> mouse_move -> mouse_down seams
        # whenever two selected mouse slides sit back-to-back (< 18ms apart).
        selected_mouse.sort(key=lambda item: item[1])
        eff_starts = [item[1] for item in selected_mouse]
        eff_ends = [item[2] for item in selected_mouse]
        pre_moves = [max(0.0, item[1] - 0.004) for item in selected_mouse]

        for i in range(len(selected_mouse) - 1):
            gap = eff_starts[i + 1] - eff_ends[i]
            if gap < 0.018:
                # Release previous mouse slide up to 14ms early (well inside SlideEndNote's [-58ms,+67ms] PERFECT window)
                target_up = min(eff_ends[i], eff_starts[i + 1] - 0.014)
                if target_up >= eff_starts[i] + min_tap_hold:
                    eff_ends[i] = target_up
                pre_moves[i + 1] = eff_ends[i] + 0.006
                eff_starts[i + 1] = max(eff_starts[i + 1], pre_moves[i + 1] + 0.006)

        y_norm = round(cfg.judge_y, 6)
        for idx_m, item in enumerate(selected_mouse):
            slide, _t0, _hold_end, _end_has_flick, sample_times, bounds_list, _nm, _tr = item
            t0 = eff_starts[idx_m]
            hold_end = eff_ends[idx_m]
            pre_t = pre_moves[idx_m]
            mouse_tracker.add(0, pre_t, hold_end, is_slide=True)
            mouse_slide_spans.append((t0, hold_end, slide))

            # Pick start x inside [l0, r0] (for ignore-start slides, avoid stealing an upcoming note if possible)
            l0, r0 = slide.bounds_at(t0)
            x0 = max(0.25, min(11.75, 0.5 * (l0 + r0)))
            if slide.start_point.kind == "ignore" or slide.start_point.trace:
                if _find_steal_target_x(x0, t0, slide.note_id, target_times, began_targets) is not None:
                    for cand_l in _preferred_order(_candidate_lanes(l0, r0), x0):
                        cx = cand_l + 0.5
                        if _find_steal_target_x(cx, t0, slide.note_id, target_times, began_targets) is None:
                            x0 = cx
                            break

            lane0_int = max(0, min(11, int(x0)))
            mouse_events.append(
                KeyEvent(pre_t, 0, "MOUSE", False, lane0_int, "mouse_move", slide.note_id, _lane_f_to_norm_x(x0), y_norm, x0)
            )
            mouse_events.append(
                KeyEvent(t0, 1, "MOUSE", True, lane0_int, "mouse_down", slide.note_id, _lane_f_to_norm_x(x0), y_norm, x0)
            )
            last_x = x0
            last_drag_t = t0
            keepalive_sign = 1.0
            mouse_sample_times = [t for t in sample_times if t0 < t < hold_end - 0.001]
            for p in slide.points:
                if t0 < p.time < hold_end - 0.001 and p.kind == "step":
                    mouse_sample_times.append(round(p.time, 6))
            mouse_sample_times = sorted(set(mouse_sample_times))
            for t in mouse_sample_times:
                l_f, r_f = slide.bounds_at(t)
                cx = max(0.25, min(11.75, 0.5 * (l_f + r_f)))
                moved = abs(cx - last_x) >= 0.03
                keepalive = (t - last_drag_t) >= 0.016
                if moved or keepalive:
                    if moved:
                        emit_x = cx
                    else:
                        # Guarantee >= 0.045 lanes (~4.5px) delta so CGEvent mouse_drag never has dx == 0
                        # (prevents PlayTools/macOS from dropping stationary slide keepalive at ease-out tips)
                        cand_x = max(0.25, min(11.75, cx + keepalive_sign * 0.055))
                        if abs(cand_x - last_x) < 0.04:
                            keepalive_sign = -keepalive_sign
                            cand_x = max(0.25, min(11.75, cx + keepalive_sign * 0.055))
                        emit_x = cand_x
                        keepalive_sign = -keepalive_sign
                    mouse_events.append(
                        KeyEvent(
                            t,
                            2,
                            "MOUSE",
                            True,
                            max(0, min(11, int(emit_x))),
                            "mouse_drag",
                            slide.note_id,
                            _lane_f_to_norm_x(emit_x),
                            y_norm,
                            emit_x,
                        )
                    )
                    last_x = emit_x
                    last_drag_t = t
            mouse_events.append(
                KeyEvent(
                    hold_end,
                    0,
                    "MOUSE",
                    False,
                    max(0, min(11, int(last_x))),
                    "mouse_up",
                    slide.note_id,
                    _lane_f_to_norm_x(last_x),
                    y_norm,
                    last_x,
                )
            )

    def _mouse_covers_at(t: float, left: float, right: float, pad: float = 0.35) -> bool:
        for st, en, sl in mouse_slide_spans:
            if st - 1e-4 <= t <= en + 1e-4:
                ml, mr = sl.bounds_at(t)
                mx = 0.5 * (ml + mr)
                if (left - pad) <= mx <= (right + pad):
                    return True
        return False

    # 1B. Schedule slides on 12-key channels using stationary-first + center-tracking 1-lane stepping
    #     with generous multi-frame overlap (~42ms) and normal-release premature-lift protection,
    #     plus all slide-end Flicks on dedicated Joystick channels.
    handoff_overlap = max(0.036, overlap)
    for slide, t0, hold_end, end_has_flick, sample_times, bounds_list, _nm, _tr in prepared_slides:
        t1 = slide.end_time
        end_is_normal_release = (
            slide.end_point.kind == "end" and not slide.end_point.trace and not end_has_flick
        )
        if slide.note_id not in mouse_assigned_ids:
            n_samples = len(sample_times)
            need_steal_check_at_start = slide.start_point.kind == "ignore" or slide.start_point.trace

            # Skip redundant stacked ignore-start/non-normal-end slides (common in multi-finger APPEND)
            # when existing MOUSE/KB slides already continuously cover the entire ribbon, preventing
            # PTFakeMetaTouch's livingTouchAry from exceeding Unity iOS's 10-touch simultaneous cap.
            skip_redundant = (
                need_steal_check_at_start
                and not end_is_normal_release
                and all(
                    _mouse_covers_at(sample_times[i], bounds_list[i][0], bounds_list[i][1], pad=0.05)
                    or any(
                        tap_tracker.is_active_at(k, sample_times[i])
                        for k in _candidate_lanes(bounds_list[i][0], bounds_list[i][1])
                    )
                    for i in range(n_samples)
                )
            )
            segments: List[Tuple[int, float, float]] = []
            if not skip_redundant:
                # Fast-path: if ONE single stationary lane stays inside the entire slide without conflict/steal,
                # hold it continuously with zero handoffs (maximizes stability & prevents unnecessary touch.began).
                stationary_cands: List[Tuple[int, int, float, int]] = []
                for k in range(12):
                    cx = k + 0.5
                    min_edge = min(min(cx - l, r - cx) for l, r in bounds_list)
                    if min_edge >= -0.05:
                        conf = 1 if tap_tracker.has_conflict(k, t0, hold_end, min_gap) else 0
                        steal = (
                            1
                            if (
                                need_steal_check_at_start
                                and _find_steal_target(k, t0, slide.note_id, target_times, began_targets) is not None
                            )
                            else 0
                        )
                        stationary_cands.append((conf, steal, -min_edge, k))

                if stationary_cands:
                    stationary_cands.sort()
                    best_conf, best_steal, _neg_edge, best_k = stationary_cands[0]
                    if best_conf == 0 and (best_steal == 0 or not need_steal_check_at_start):
                        segments = [(best_k, t0, hold_end)]

            if not skip_redundant and not segments:
                cur_lane: Optional[int] = None
                seg_start = t0

                for idx, t in enumerate(sample_times):
                    left, right = bounds_list[idx]
                    width_f = right - left
                    center_f = 0.5 * (left + right)
                    next_t = sample_times[min(idx + 1, n_samples - 1)]

                    if cur_lane is None:
                        keep_current = False
                    elif tap_tracker.has_conflict(cur_lane, t, next_t, min_gap):
                        keep_current = False
                    else:
                        cx = cur_lane + 0.5
                        # Trigger handoff EARLY while cur_lane still has comfortable inner margin,
                        # so BOTH old and new keys remain deeply inside the ribbon across the 42ms overlap
                        # and fast moving KB slides refresh at <=50ms cadence (avoiding PTFakeMetaTouch staleness).
                        if width_f >= 2.5:
                            inner_margin = 0.72
                            keep_current = (left + inner_margin) <= cx <= (right - inner_margin)
                        elif width_f >= 1.5:
                            inner_margin = 0.42
                            keep_current = (left + inner_margin) <= cx <= (right - inner_margin)
                        else:
                            keep_current = abs(cx - center_f) <= 0.45

                        # Anti-oscillation guard: if we just switched onto cur_lane <24ms ago and it
                        # is still inside the ribbon without conflict, don't ping-pong immediately.
                        if not keep_current and (t - seg_start) < 0.024:
                            if (left - 0.12) <= cx <= (right + 0.12):
                                keep_current = True

                        # Near slide end (<28ms left), avoid spawning a tiny throwaway handoff that
                        # could spill past hold_end / block SlideEndFlick, as long as cur_lane is
                        # still safely inside PJSK's ±1.0 lane hitbox.
                        if not keep_current and (hold_end - t) <= (min_tap_hold + 0.008):
                            if (left - 0.85) <= cx <= (right + 0.85):
                                keep_current = True

                        # If all candidate lanes would steal an upcoming judged note right now,
                        # ride cur_lane slightly longer while it is still safely inside the ribbon.
                        if not keep_current and (left - 0.25) <= cx <= (right + 0.25):
                            test_cands = _candidate_lanes(left, right)
                            if all(
                                _find_steal_target(c, t, slide.note_id, target_times, began_targets) is not None
                                for c in test_cands
                            ):
                                keep_current = True

                    if not keep_current:
                        cands = _candidate_lanes(left, right)
                        press_base = t0 if cur_lane is None else t
                        check_steal = (cur_lane is not None) or need_steal_check_at_start

                        pool = list(cands)
                        if all(tap_tracker.has_conflict(c, press_base, next_t, min_gap) for c in pool):
                            for ext in _expanded_ribbon_lanes(left, right, tol=0.38):
                                if ext not in pool:
                                    pool.append(ext)

                        def _cand_key(cand: int) -> Tuple[int, int, int, float]:
                            in_strict = 0 if cand in cands else 1
                            conf = 1 if tap_tracker.has_conflict(cand, press_base, next_t, min_gap) else 0
                            steal = (
                                1
                                if (
                                    check_steal
                                    and _find_steal_target(cand, press_base, slide.note_id, target_times, began_targets)
                                    is not None
                                )
                                else 0
                            )
                            # Always prefer the lane closest to the slide CENTER (never hug outer edges!)
                            return (conf, steal, in_strict, abs((cand + 0.5) - center_f))

                        chosen = min(pool, key=_cand_key)

                        # Smooth 1-lane stepping: when moving >= 2 lanes, step to the adjacent lane first
                        # if it is inside the ribbon, conflict-free, and steal-free.
                        if cur_lane is not None and abs(chosen - cur_lane) > 1:
                            step_lane = cur_lane + (1 if chosen > cur_lane else -1)
                            step_cx = step_lane + 0.5
                            if (
                                (left - 0.10) <= step_cx <= (right + 0.10)
                                and not tap_tracker.has_conflict(step_lane, press_base, next_t, min_gap)
                                and _find_steal_target(step_lane, press_base, slide.note_id, target_times, began_targets)
                                is None
                            ):
                                chosen = step_lane

                        if cur_lane is not None and chosen != cur_lane:
                            new_seg_start = t
                            stolen_jt = _find_steal_target(
                                chosen, new_seg_start, slide.note_id, target_times, began_targets
                            )
                            if stolen_jt is not None:
                                safe_early = stolen_jt - 0.138
                                if safe_early >= t0 and safe_early < new_seg_start:
                                    l_early, r_early = slide.bounds_at(safe_early)
                                    if (
                                        (l_early - 0.35) <= (chosen + 0.5) <= (r_early + 0.35)
                                        and not tap_tracker.has_conflict(chosen, safe_early, next_t, min_gap)
                                        and _find_steal_target(
                                            chosen, safe_early, slide.note_id, target_times, began_targets
                                        )
                                        is None
                                    ):
                                        new_seg_start = safe_early

                            # Keep old key held for a full handoff_overlap (~42ms, ~2.5 frames @ 60Hz)
                            # AFTER new key presses down so PlayCover/Unity never sees a zero-finger frame.
                            old_end = min(hold_end, max(seg_start + min_tap_hold, new_seg_start + handoff_overlap))
                            if tap_tracker.has_conflict(cur_lane, seg_start, old_end, min_gap):
                                # Trim only as little as necessary while preserving overlap if possible
                                trimmed = old_end
                                for cand_ov in (0.030, 0.020, 0.012, 0.0):
                                    cand_end = min(hold_end, max(seg_start + min_tap_hold, new_seg_start + cand_ov))
                                    if not tap_tracker.has_conflict(cur_lane, seg_start, cand_end, min_gap):
                                        trimmed = cand_end
                                        break
                                old_end = trimmed
                            segments.append((cur_lane, seg_start, old_end))
                            seg_start = new_seg_start
                        cur_lane = chosen

                if cur_lane is not None:
                    final_s = min(seg_start, max(t0, hold_end - min_tap_hold))
                    segments.append((cur_lane, final_s, max(final_s + min_tap_hold, hold_end)))

            # Merge overlapping or closely-spaced segments on the SAME lane (even across zigzag reversals!)
            merged: List[Tuple[int, float, float]] = []
            last_idx_by_lane: Dict[int, int] = {}
            for lane, s, e in segments:
                if e - s < min_tap_hold:
                    s = max(t0, e - min_tap_hold)
                    if e - s < min_tap_hold:
                        e = s + min_tap_hold
                prev_idx = last_idx_by_lane.get(lane)
                if prev_idx is not None and s <= merged[prev_idx][2] + min_gap:
                    merged[prev_idx] = (lane, merged[prev_idx][1], max(merged[prev_idx][2], e))
                else:
                    last_idx_by_lane[lane] = len(merged)
                    merged.append((lane, s, e))

            # PlayCover 3.1.0 PTFakeMetaTouch anti-stale keepalive for keyboard-fallback slides:
            # A ButtonAction touch held completely static for >60ms while MOUSE drags at 60Hz
            # can stop triggering intermediate slide ticks in Unity. Whenever a KB segment lasts >85ms
            # and an adjacent interior lane is free & steal-free, gently ping-pong every ~48ms (or ~85ms
            # in dense multi-finger APPEND passages) with full 42ms handoff_overlap (~2.5 frames @ 60Hz).
            if any((e - s) > 0.085 for _, s, e in merged):
                refreshed: List[Tuple[int, float, float]] = []

                def _local_free(
                    cand_ln: int, a: float, b: float, future_segs: List[Tuple[int, float, float]]
                ) -> bool:
                    if tap_tracker.has_conflict(cand_ln, a, b, min_gap):
                        return False
                    for r_ln, rs, re in refreshed:
                        if r_ln == cand_ln and not (b + min_gap <= rs or a >= re + min_gap):
                            return False
                    for f_ln, fs, fe in future_segs:
                        if f_ln == cand_ln and not (b + min_gap <= fs or a >= fe + min_gap):
                            return False
                    return True

                for m_idx, (lane, s, e) in enumerate(merged):
                    if (e - s) <= 0.085:
                        refreshed.append((lane, s, e))
                        continue
                    future_segs = merged[m_idx + 1 :]
                    cur_ln = lane
                    cur_s = s
                    cur_t = s + 0.048
                    while cur_t + 0.030 < e:
                        # Respect Unity iOS 10-touch simultaneous budget: avoid doubling touch slots via
                        # ping-pong overlap when >= 4 other KB slide lanes are already active simultaneously.
                        active_other = sum(1 for k_act in range(12) if tap_tracker.is_active_at(k_act, cur_t))
                        if active_other >= 4:
                            cur_t += 0.040
                            continue
                        step_dt = 0.048 if active_other < 3 else 0.085
                        next_step_t = cur_t + step_dt
                        is_last_hop = (next_step_t + 0.030) >= e
                        t_check_end = e if is_last_hop else min(e, next_step_t + handoff_overlap)
                        t_mid = 0.5 * (cur_t + t_check_end)
                        l_now, r_now = slide.bounds_at(cur_t)
                        l_mid, r_mid = slide.bounds_at(t_mid)
                        l_end, r_end = slide.bounds_at(t_check_end)
                        # Prefer adjacent lane strictly inside ribbon; allow up to ±0.45 hitbox on narrow slides.
                        # Never jump >= 2 lanes during ping-pong (avoids premature normal-end releases on fast moving slides).
                        alt_chosen: Optional[int] = None
                        for tol in (0.10, 0.45):
                            for alt in _preferred_order(
                                [k for k in (cur_ln - 1, cur_ln + 1) if 0 <= k <= 11],
                                0.5 * (l_now + r_now),
                            ):
                                acx = alt + 0.5
                                if (
                                    (l_now - tol) <= acx <= (r_now + tol)
                                    and (l_mid - tol) <= acx <= (r_mid + tol)
                                    and (l_end - tol) <= acx <= (r_end + tol)
                                    and _local_free(alt, cur_t, t_check_end, future_segs)
                                    and _find_steal_target(alt, cur_t, slide.note_id, target_times, began_targets)
                                    is None
                                ):
                                    alt_chosen = alt
                                    break
                            if alt_chosen is not None:
                                break
                        if alt_chosen is not None:
                            old_end = min(e, cur_t + handoff_overlap)
                            refreshed.append((cur_ln, cur_s, old_end))
                            cur_ln = alt_chosen
                            cur_s = cur_t
                            cur_t = next_step_t
                        else:
                            cur_t += 0.026
                    refreshed.append((cur_ln, cur_s, e))

                # Re-merge any same-lane segments that ended up within min_gap after ping-ponging
                merged = []
                last_idx_by_lane = {}
                for ln_r, sr, er in refreshed:
                    prev_idx = last_idx_by_lane.get(ln_r)
                    if prev_idx is not None and sr <= merged[prev_idx][2] + min_gap:
                        merged[prev_idx] = (ln_r, merged[prev_idx][1], max(merged[prev_idx][2], er))
                    else:
                        last_idx_by_lane[ln_r] = len(merged)
                        merged.append((ln_r, sr, er))

            # CRITICAL PJSK RULE (SlideEndNote.ts):
            # Normal slide ends open their touch.ended judgment window at [t1 - 125ms, t1 + 141.7ms]
            # across [end_l - 1.0, end_r + 1.0]. Any intermediate handoff key released inside that zone
            # will prematurely trigger SlideEndNote (early GOOD/GREAT or broken hold)!
            # Solution: extend such keys to release simultaneously with the final key at t1.
            if end_is_normal_release and len(merged) >= 2:
                ep = slide.end_point
                el_hb, er_hb = float(ep.lane) - 1.15, float(ep.lane + ep.width) + 1.15
                fixed_merged: List[Tuple[int, float, float]] = []
                for m_idx, (lane, s, e) in enumerate(merged):
                    if m_idx < len(merged) - 1:
                        cx = lane + 0.5
                        if (t1 - 0.135) <= e < (t1 - 0.002) and el_hb <= cx <= er_hb:
                            # Prefer extending to t1 so both fingers release cleanly together at t1
                            if not tap_tracker.has_conflict(lane, s, hold_end, min_gap):
                                e = hold_end
                            else:
                                # Fallback: if next segment starts early enough, finish release before t1 - 135ms
                                next_s = merged[m_idx + 1][1]
                                early_e = min(e, t1 - 0.136)
                                if early_e >= max(s + min_tap_hold, next_s + 0.022):
                                    e = early_e
                    fixed_merged.append((lane, s, e))
                # Re-merge in case extending a key to hold_end caused it to meet a later segment on the same lane
                merged = []
                last_idx_by_lane = {}
                for ln_f, sf, ef in fixed_merged:
                    prev_idx = last_idx_by_lane.get(ln_f)
                    if prev_idx is not None and sf <= merged[prev_idx][2] + min_gap:
                        merged[prev_idx] = (ln_f, merged[prev_idx][1], max(merged[prev_idx][2], ef))
                    else:
                        last_idx_by_lane[ln_f] = len(merged)
                        merged.append((ln_f, sf, ef))

            for seg_idx, (lane, s, e) in enumerate(merged):
                is_judged_start_seg = (
                    seg_idx == 0 and slide.start_point.kind == "start" and not slide.start_point.trace
                )
                if not tap_tracker.has_conflict(lane, s, e, min_gap):
                    iv = tap_tracker.add(lane, s, e, is_slide=True)
                    tap_records.append((iv, lane, "slide", slide.note_id))
                    continue

                mid = 0.5 * (s + e)
                l_s, r_s = slide.bounds_at(s)
                l_m, r_m = slide.bounds_at(mid)
                l_e, r_e = slide.bounds_at(e)
                alt_found: Optional[int] = None
                for alt in _preferred_order(_expanded_ribbon_lanes(l_m, r_m, tol=0.40), 0.5 * (l_m + r_m)):
                    cx = alt + 0.5
                    covers_all = (
                        (l_s - 0.40) <= cx <= (r_s + 0.40)
                        and (l_m - 0.40) <= cx <= (r_m + 0.40)
                        and (l_e - 0.40) <= cx <= (r_e + 0.40)
                    )
                    if covers_all and not tap_tracker.has_conflict(alt, s, e, min_gap):
                        if not is_judged_start_seg and _find_steal_target(alt, s, slide.note_id, target_times, began_targets) is not None:
                            continue
                        alt_found = alt
                        break

                if alt_found is not None:
                    iv = tap_tracker.add(alt_found, s, e, is_slide=True)
                    tap_records.append((iv, alt_found, "slide", slide.note_id))
                    continue

                sub_t = s
                sub_step = max(dt_step, 0.010)
                sub_segs: List[Tuple[int, float, float]] = []
                uncovered = False
                while sub_t < e - 1e-5:
                    sub_next = min(e, sub_t + sub_step)
                    t_mid = 0.5 * (sub_t + sub_next)
                    ls, rs = slide.bounds_at(t_mid)
                    cands_sub = _preferred_order(_expanded_ribbon_lanes(ls, rs, tol=0.45), 0.5 * (ls + rs))

                    need_fresh_start = is_judged_start_seg and sub_t <= s + 0.002
                    if not need_fresh_start and (
                        _mouse_covers_at(t_mid, ls, rs, pad=0.40)
                        or any(tap_tracker.is_active_at(k, t_mid) for k in cands_sub)
                    ):
                        sub_t = sub_next
                        continue

                    chosen_sub: Optional[int] = None
                    for cand in cands_sub:
                        if not tap_tracker.has_conflict(cand, sub_t, sub_next, min_gap):
                            chosen_sub = cand
                            break
                    if chosen_sub is None:
                        for cand in cands_sub:
                            if not tap_tracker.has_conflict(cand, sub_t, sub_next, 0.001):
                                chosen_sub = cand
                                break
                    if chosen_sub is not None:
                        if sub_segs and sub_segs[-1][0] == chosen_sub and sub_t <= sub_segs[-1][2] + 0.002:
                            sub_segs[-1] = (chosen_sub, sub_segs[-1][1], sub_next)
                        else:
                            sub_segs.append((chosen_sub, sub_t, sub_next))
                    else:
                        uncovered = True
                    sub_t = sub_next

                for sub_i, (slane, ss, se) in enumerate(sub_segs):
                    if se - ss < min_tap_hold:
                        ext_e = ss + min_tap_hold
                        if not tap_tracker.has_conflict(slane, ss, ext_e, 0.001):
                            se = ext_e
                        else:
                            ext_s = max(t0, se - min_tap_hold)
                            if not tap_tracker.has_conflict(slane, ext_s, se, 0.001):
                                ss = ext_s
                    if sub_i > 0:
                        ov_s = max(s, ss - min(overlap, 0.010))
                        if not tap_tracker.has_conflict(slane, ov_s, se, min_gap):
                            ss = ov_s
                    if se - ss < 0.014 and not (is_judged_start_seg and ss <= s + 0.002):
                        continue
                    if not tap_tracker.has_conflict(slane, ss, se, 0.001):
                        iv = tap_tracker.add(slane, ss, se, is_slide=True)
                        tap_records.append((iv, slane, "slide", slide.note_id))
                if uncovered:
                    warnings.append(f"长条轨道完全拥挤 @ {s:.3f}s..{e:.3f}s (slide {slide.note_id})")

        # Schedule slide-end flick on dedicated Joystick channel using PlayTools' synchronous
        # 2-stage FLOATING flick (verified from PlayAction.swift handleFree + handleCommon):
        #   1) up_key DOWN at f_began (f_swipe - 28ms, ~1.7 frames @ 60Hz): guarantees UITouchPhaseBegan
        #      drains through CFRunLoop BEFORE dir_key arrives (avoids PTFakeMetaTouch.m:745 drop).
        #   2) dir_key DOWN at f_swipe (ep.time + 4ms, strictly AFTER slide hold ended at ep.time - 2ms):
        #      synchronously fires UITouchPhaseMoved at exact f_swipe (0ms asyncAfter jitter!).
        #   3) release at f_end (f_began + 66ms = f_swipe + 38ms, 26ms after +40ms asyncAfter failsafe)
        #      so Unity ALWAYS observes a full frame at the swiped offset before UITouchPhaseEnded.
        if end_has_flick and slide.end_point.flick is not None:
            ep = slide.end_point
            f_swipe = ep.time + 0.004
            f_began = max(0.0, f_swipe - 0.024)
            f_end = f_began + max(0.066, flick_hold)
            cands = _preferred_order(
                _candidate_lanes(float(ep.lane), float(ep.lane + ep.width)),
                ep.lane + ep.width / 2.0,
            )
            ordered_f = sorted(
                cands,
                key=lambda k: (
                    1 if flick_tracker.has_conflict(k, f_began, f_end, min_gap) else 0,
                    1 if _find_steal_target(k, f_began, slide.note_id, target_times, began_targets) is not None else 0,
                    abs((k + 0.5) - (ep.lane + ep.width / 2.0)),
                ),
            )
            chosen_f = ordered_f[0]
            if flick_tracker.has_conflict(chosen_f, f_began, f_end, min_gap):
                expanded = [l for l in (min(cands) - 1, max(cands) + 1) if 0 <= l <= 11]
                for alt in expanded:
                    if not flick_tracker.has_conflict(alt, f_began, f_end, min_gap):
                        chosen_f = alt
                        break
            flick_tracker.add(chosen_f, f_began, f_end, is_slide=False)
            flick_records.append((f_began, f_swipe, f_end, chosen_f, ep.flick, slide.note_id))

    # 2. Schedule standalone Tap / Critical / Trace / Flick notes
    total_taps = 0
    total_flicks = sum(1 for s in chart.slides if s.end_point.flick is not None)

    for note in chart.taps:
        cands = _candidate_lanes(float(note.lane), float(note.lane + note.width))
        center_f = note.center_lane

        if note.flick is not None:
            total_flicks += 1
            f_swipe = note.time
            f_began = max(0.0, f_swipe - 0.024)
            f_end = f_began + max(0.066, flick_hold)
            ordered = sorted(
                cands,
                key=lambda k: (
                    1 if flick_tracker.has_conflict(k, f_began, f_end, min_gap) else 0,
                    1 if _find_steal_target(k, f_began, note.note_id, target_times, began_targets) is not None else 0,
                    abs((k + 0.5) - center_f),
                    flick_tracker.last_end_before(k, f_began),
                ),
            )
            chosen = ordered[0]
            if flick_tracker.has_conflict(chosen, f_began, f_end, min_gap):
                expanded = [l for l in (min(cands) - 1, max(cands) + 1) if 0 <= l <= 11]
                for alt in expanded:
                    if not flick_tracker.has_conflict(alt, f_began, f_end, min_gap):
                        chosen = alt
                        break
                else:
                    warnings.append(f"Flick 通道拥挤 @ {note.time:.3f}s (lane {note.lane})")
            flick_tracker.add(chosen, f_began, f_end, is_slide=False)
            flick_records.append((f_began, f_swipe, f_end, chosen, note.flick, note.note_id))
            continue

        total_taps += 1
        t_start = note.time
        t_end = t_start + tap_hold

        if note.trace:
            # PlayCover 3.1.0 PTFakeMetaTouch: actively dragging MOUSE touches and recently pressed
            # keyboard keys (<= 95ms old, kept fresh by 80ms ping-pong) reliably trigger TraceNotes.
            # Only emit an extra TraceNote pulse when NO live MOUSE or fresh (<95ms) keyboard touch
            # covers the trace, AND enforce full PJSK TapNote hitbox clearance (lane_pad=1.05) so
            # extra TraceNote pulses never steal an upcoming Tap into an early BAD.
            fresh_kb_hit = any(
                any(0.0 <= (t_start - iv[0]) <= 0.095 and t_start <= iv[1] + 1e-4 for iv in tap_tracker.slots[k])
                for k in _expanded_ribbon_lanes(float(note.lane), float(note.lane + note.width), tol=0.35)
            )
            if _mouse_covers_at(t_start, float(note.lane), float(note.lane + note.width), pad=0.35) or fresh_kb_hit:
                continue
            trace_end = t_start + min_tap_hold
            free_trace = [
                k for k in cands
                if not tap_tracker.has_conflict(k, t_start, trace_end, min_gap)
                and _find_steal_target(k, t_start, note.note_id, target_times, began_targets, lane_pad=1.05) is None
            ]
            if free_trace:
                free_trace.sort(
                    key=lambda k: (
                        abs((k + 0.5) - center_f),
                        tap_tracker.last_end_before(k, t_start),
                    )
                )
                iv = tap_tracker.add(free_trace[0], t_start, trace_end, is_slide=False)
                tap_records.append((iv, free_trace[0], "tap", note.note_id))
                continue
            if any(
                tap_tracker.is_active_at(k, t_start)
                for k in _expanded_ribbon_lanes(float(note.lane), float(note.lane + note.width), tol=0.35)
            ):
                continue

        free_cands = [
            k for k in cands if not tap_tracker.has_conflict(k, t_start, t_end, min_gap)
        ]
        chosen: Optional[int] = None
        if free_cands:
            free_cands.sort(
                key=lambda k: (
                    1 if _find_steal_target(k, t_start, note.note_id, target_times, began_targets) is not None else 0,
                    1 if _inside_any_slide(k, t_start) else 0,
                    0 if (t_start - tap_tracker.last_end_before(k, t_start)) > 0.06 else 1,
                    abs((k + 0.5) - center_f),
                    tap_tracker.last_end_before(k, t_start),
                )
            )
            chosen = free_cands[0]
        else:
            for k in _preferred_order(cands, center_f):
                if tap_tracker.try_trim_prior_tap(k, t_start, min_gap, min_tap_hold):
                    if not tap_tracker.has_conflict(k, t_start, t_end, min_gap):
                        chosen = k
                        break

        if chosen is None:
            expanded = [l for l in (min(cands) - 1, max(cands) + 1) if 0 <= l <= 11]
            free_exp = [
                alt for alt in expanded if not tap_tracker.has_conflict(alt, t_start, t_end, min_gap)
            ]
            if free_exp:
                free_exp.sort(
                    key=lambda k: (
                        1 if _find_steal_target(k, t_start, note.note_id, target_times, began_targets) is not None else 0,
                        1 if _inside_any_slide(k, t_start) else 0,
                        abs((k + 0.5) - center_f),
                    )
                )
                chosen = free_exp[0]

        if chosen is None:
            for k in _preferred_order(cands, center_f):
                if not tap_tracker.has_conflict(k, t_start, t_start + min_tap_hold, min_gap):
                    chosen = k
                    t_end = t_start + min_tap_hold
                    break

        if chosen is None:
            expanded = [l for l in (min(cands) - 1, max(cands) + 1) if 0 <= l <= 11]
            for alt in _preferred_order(expanded, center_f):
                if tap_tracker.try_trim_prior_tap(alt, t_start, min_gap, min_tap_hold):
                    if not tap_tracker.has_conflict(alt, t_start, t_end, min_gap):
                        chosen = alt
                        break

        if chosen is None:
            merged_into_slide = False
            for k in _preferred_order(cands, center_f):
                conflicts = [
                    iv
                    for iv in tap_tracker.slots[k]
                    if not (t_end + min_gap <= iv[0] or t_start >= iv[1] + min_gap)
                ]
                if conflicts and all(iv[2] > 0.5 and iv[0] >= t_start - 0.002 for iv in conflicts):
                    first_iv = min(conflicts, key=lambda iv: iv[0])
                    if first_iv[0] <= t_start + 0.015:
                        first_iv[0] = min(first_iv[0], t_start)
                        merged_into_slide = True
                        break
            if merged_into_slide:
                continue

            chosen = _preferred_order(cands, center_f)[0]
            warnings.append(f"Tap 通道冲突 @ {note.time:.3f}s (lane {note.lane}, w={note.width})")

        iv = tap_tracker.add(chosen, t_start, t_end, is_slide=False)
        tap_records.append((iv, chosen, "tap", note.note_id))

    # 3. Emit atomic KeyEvents (discrete keys + continuous mouse touch.moved)
    events: List[KeyEvent] = list(mouse_events)
    for iv, lane, kind, note_id in tap_records:
        s, e, _ = iv
        if e <= s:
            e = s + min_tap_hold
        kname = TAP_KEYS[lane].name
        events.append(KeyEvent(s, 1, kname, True, lane, kind, note_id))
        events.append(KeyEvent(e, 0, kname, False, lane, kind, note_id))

    for f_began, f_swipe, f_end, lane, direction, note_id in flick_records:
        up_key = FLICK_UP_KEYS[lane].name
        # Stage 1 (f_began): up_key DOWN -> UITouchPhaseBegan at lane center
        # Stage 2 (f_swipe, +28ms): dir_key DOWN -> synchronous UITouchPhaseMoved at exact f_swipe!
        # Stage 3 (f_end, +66ms from f_began): release dir_key then up_key (keeps dy upward until .ended).
        if direction == "right":
            dir_key = FLICK_RIGHT_KEYS[lane].name
            fkind = "flick_right"
        elif direction == "left":
            dir_key = FLICK_LEFT_KEYS[lane].name
            fkind = "flick_left"
        else:
            # Non-directional UP flick accepts any direction in PJSK; 45 deg UP-LEFT fires
            # synchronously on our spin-wait clock at f_swipe with zero PlayTools asyncAfter jitter.
            dir_key = FLICK_LEFT_KEYS[lane].name
            fkind = "flick_up"
        events.append(KeyEvent(f_began, 1, up_key, True, lane, fkind, note_id))
        events.append(KeyEvent(f_swipe, 1, dir_key, True, lane, fkind, note_id))
        events.append(KeyEvent(f_end, 0, dir_key, False, lane, fkind, note_id))
        events.append(KeyEvent(f_end + 0.0005, 0, up_key, False, lane, fkind, note_id))

    raw_len = len(events)
    events = _sanitize_key_stream(events)
    swallowed = raw_len - len(events)
    if swallowed > 0:
        warnings.append(f"同键重叠被吞并 {swallowed} 条事件")

    return ContactPlan(
        events=events,
        first_note_time=chart.first_note_time,
        last_note_time=chart.last_note_time,
        total_taps=total_taps,
        total_flicks=total_flicks,
        total_slides=len(chart.slides),
        warnings=warnings,
        swallowed_events=swallowed,
        mouse_slides=len(mouse_assigned_ids),
    )


def _sanitize_key_stream(events: List[KeyEvent]) -> List[KeyEvent]:
    """Ensure every discrete key strictly alternates down -> up via ref-counting; keep MOUSE stream intact."""
    events.sort()
    refcount: Dict[str, int] = {}
    clean: List[KeyEvent] = []
    for ev in events:
        if ev.key_name == "MOUSE":
            clean.append(ev)
            continue
        cur = refcount.get(ev.key_name, 0)
        if ev.is_down:
            refcount[ev.key_name] = cur + 1
            if cur == 0:
                clean.append(ev)
        else:
            if cur <= 0:
                continue
            refcount[ev.key_name] = cur - 1
            if cur == 1:
                clean.append(ev)
    return clean


def simulate_plan(chart: ParsedChart, plan: ContactPlan, cfg: AppConfig) -> SimulationReport:
    """Offline 120Hz PlayTools physics & Project Sekai PERFECT-window verifier.

    Models PlayTools' ButtonAction (instant began/ended), FLOATING JoystickAction
    (began at keyDown, moved after 40ms), and FakeMouseAction (continuous touch.began ->
    touch.moved -> touch.ended), plus early touch.began note-stealing and sub-frame hold checks.
    """
    perfect_window = 0.04167
    joystick_move_delay = 0.040

    # Touch began events: (time, continuous_lane_x)
    began_events: List[Tuple[float, float]] = []
    # Non-start slide handoffs & ignore-starts that could steal upcoming notes: (time, cx, kind, note_id)
    began_meta: List[Tuple[float, float, str, int]] = []
    flick_events: List[Tuple[float, float, str]] = []
    lane_active: List[List[Tuple[float, float]]] = [[] for _ in range(12)]
    # Continuous mouse touch trajectories: (start_t, end_t, [(t, lane_f), ...])
    mouse_trajs: List[Tuple[float, float, List[Tuple[float, float]]]] = []

    key_down_at: Dict[str, Tuple[float, int, str]] = {}
    joy_keys_held: List[Dict[str, float]] = [{} for _ in range(12)]
    joy_touch_start: List[Optional[float]] = [None] * 12

    mouse_down_t: Optional[float] = None
    mouse_pts: List[Tuple[float, float]] = []

    active_key_count = 0
    max_keys = 0
    short_holds = 0

    tap_key_to_lane = {k.name: i for i, k in enumerate(TAP_KEYS)}
    up_key_to_lane = {k.name: i for i, k in enumerate(FLICK_UP_KEYS)}
    left_key_to_lane = {k.name: i for i, k in enumerate(FLICK_LEFT_KEYS)}
    right_key_to_lane = {k.name: i for i, k in enumerate(FLICK_RIGHT_KEYS)}

    seen_slide_ids = set()
    slide_by_id = {s.note_id: s for s in chart.slides}

    for ev in plan.events:
        if ev.key_name == "MOUSE":
            if ev.kind == "mouse_down":
                active_key_count += 1
                max_keys = max(max_keys, active_key_count)
                mouse_down_t = ev.time_s
                cx = ev.lane_f if ev.lane_f >= 0 else (ev.lane + 0.5)
                mouse_pts = [(ev.time_s, cx)]
                began_events.append((ev.time_s, cx))
                sl = slide_by_id.get(ev.note_id)
                if sl is not None and (sl.start_point.kind == "ignore" or sl.start_point.trace):
                    began_meta.append((ev.time_s, cx, "mouse_ignore_start", ev.note_id))
            elif ev.kind == "mouse_drag":
                if mouse_down_t is not None:
                    cx = ev.lane_f if ev.lane_f >= 0 else (ev.lane + 0.5)
                    mouse_pts.append((ev.time_s, cx))
            elif ev.kind == "mouse_up":
                active_key_count = max(0, active_key_count - 1)
                if mouse_down_t is not None:
                    if ev.time_s - mouse_down_t < 0.0135:
                        short_holds += 1
                    mouse_trajs.append((mouse_down_t, ev.time_s, list(mouse_pts)))
                    mouse_down_t = None
                    mouse_pts = []
            continue

        if ev.is_down:
            active_key_count += 1
            max_keys = max(max_keys, active_key_count)
        else:
            active_key_count = max(0, active_key_count - 1)

        if ev.key_name in tap_key_to_lane:
            lane = tap_key_to_lane[ev.key_name]
            if ev.is_down:
                key_down_at[ev.key_name] = (ev.time_s, lane, ev.kind)
                began_events.append((ev.time_s, lane + 0.5))
                if ev.kind == "slide":
                    is_handoff = ev.note_id in seen_slide_ids
                    seen_slide_ids.add(ev.note_id)
                    sl = slide_by_id.get(ev.note_id)
                    is_ignore_start = sl is not None and (sl.start_point.kind == "ignore" or sl.start_point.trace)
                    if is_handoff or is_ignore_start:
                        began_meta.append((ev.time_s, lane + 0.5, "slide_handoff", ev.note_id))
            else:
                info = key_down_at.pop(ev.key_name, None)
                if info is not None:
                    if ev.time_s - info[0] < 0.0135:
                        short_holds += 1
                    lane_active[lane].append((info[0], ev.time_s))
        else:
            if ev.key_name in up_key_to_lane:
                lane, dname = up_key_to_lane[ev.key_name], "up"
            elif ev.key_name in left_key_to_lane:
                lane, dname = left_key_to_lane[ev.key_name], "left"
            elif ev.key_name in right_key_to_lane:
                lane, dname = right_key_to_lane[ev.key_name], "right"
            else:
                continue

            if ev.is_down:
                was_empty = len(joy_keys_held[lane]) == 0
                joy_keys_held[lane][dname] = ev.time_s
                if was_empty:
                    joy_touch_start[lane] = ev.time_s
                    began_events.append((ev.time_s, lane + 0.5))
                elif joy_touch_start[lane] is not None and (ev.time_s - joy_touch_start[lane]) >= 0.012:
                    # PlayAction.swift handleCommon(): 2nd key down while moving synchronously fires .moved!
                    if "left" in ev.kind:
                        fdir = "left"
                    elif "right" in ev.kind:
                        fdir = "right"
                    else:
                        fdir = "up"
                    flick_events.append((ev.time_s, lane + 0.5, fdir))
            else:
                joy_keys_held[lane].pop(dname, None)
                if len(joy_keys_held[lane]) == 0 and joy_touch_start[lane] is not None:
                    t_began = joy_touch_start[lane]
                    t_end = ev.time_s
                    lane_active[lane].append((t_began, t_end))
                    if t_end >= t_began + joystick_move_delay - 1e-6:
                        if "left" in ev.kind:
                            fdir = "left"
                        elif "right" in ev.kind:
                            fdir = "right"
                        else:
                            fdir = "up"
                        flick_events.append((t_began + joystick_move_delay, lane + 0.5, fdir))
                    joy_touch_start[lane] = None

    warnings: List[str] = list(plan.warnings)
    if short_holds > 0:
        warnings.append(f"存在 {short_holds} 处过短按住 (<13.5ms)，可能被游戏丢帧")

    def _x_covers(cx: float, left: float, right: float) -> bool:
        return (left - 0.6) <= cx <= (right + 0.6)

    def _mouse_pos_in_traj(t: float, pts: List[Tuple[float, float]]) -> float:
        # Step-hold at last dragged point <= t
        lo, hi = 0, len(pts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if pts[mid][0] <= t + 1e-4:
                lo = mid
            else:
                hi = mid - 1
        return pts[lo][1]

    def _is_covered_at(t: float, left: float, right: float) -> bool:
        for st, en, pts in mouse_trajs:
            if st - 1e-4 <= t <= en + 1e-4:
                mx = _mouse_pos_in_traj(t, pts)
                if _x_covers(mx, left, right):
                    return True
        for l_idx in range(12):
            if not _x_covers(l_idx + 0.5, left, right):
                continue
            for s, e in lane_active[l_idx]:
                if s - 1e-4 <= t <= e + 1e-4:
                    return True
        return False

    # Check early touch.began note-stealing
    target_times, began_targets = _build_began_targets(chart)
    early_steals = 0
    for bt, cx, bkind, bid in began_meta:
        jt = _find_steal_target_x(cx, bt, bid, target_times, began_targets, min_early_s=0.0417, max_early_s=0.125, lane_pad=0.55)
        if jt is not None:
            early_steals += 1
            if early_steals <= 3:
                warnings.append(f"滑条换手可能抢判 @ {jt:.3f}s (x={cx:.1f}, 提前 {(jt - bt) * 1000:.0f}ms)")

    taps_total = 0
    taps_hit = 0
    flicks_total = 0
    flicks_hit = 0

    for note in chart.taps:
        l_f, r_f = float(note.lane), float(note.lane + note.width)
        if note.flick is not None:
            flicks_total += 1
            hit = any(
                abs(ft - note.time) <= perfect_window
                and _x_covers(fx, l_f, r_f)
                and (note.flick == "up" or fd == note.flick)
                for ft, fx, fd in flick_events
            )
            if hit:
                flicks_hit += 1
            else:
                warnings.append(f"Flick 漏判/偏离 @ {note.time:.3f}s (lane {note.lane}, dir={note.flick})")
        else:
            taps_total += 1
            if note.trace:
                hit = _is_covered_at(note.time, l_f, r_f) or any(
                    abs(bt - note.time) <= perfect_window and _x_covers(bx, l_f, r_f)
                    for bt, bx in began_events
                )
            else:
                hit = any(
                    abs(bt - note.time) <= perfect_window and _x_covers(bx, l_f, r_f)
                    for bt, bx in began_events
                )
            if hit:
                taps_hit += 1
            else:
                warnings.append(f"Tap 漏判 @ {note.time:.3f}s (lane {note.lane}, w={note.width})")

    from .sus_parser import _TickToTime

    converter = _TickToTime(chart.ticks_per_beat, chart.bpm_changes, chart.wave_offset)
    eighth_beat_ticks = max(1, chart.ticks_per_beat // 2)

    slide_starts_total = 0
    slide_starts_hit = 0
    slide_ends_total = 0
    slide_ends_hit = 0
    slide_end_flicks_total = 0
    slide_end_flicks_hit = 0
    slide_ticks_total = 0
    slide_ticks_hit = 0
    slide_frames_total = 0
    slide_frames_ok = 0
    premature_end_releases = 0
    flick_hold_blocks = 0

    # Index discrete slide releases by note_id for SlideEndNote & premature-release checks
    slide_releases_by_id: Dict[int, List[Tuple[float, float]]] = {}
    for ev in plan.events:
        if ev.kind == "slide" and not ev.is_down and ev.key_name in tap_key_to_lane:
            slide_releases_by_id.setdefault(ev.note_id, []).append((ev.time_s, ev.lane + 0.5))
        elif ev.kind == "mouse_up":
            cx = ev.lane_f if ev.lane_f >= 0 else (ev.lane + 0.5)
            slide_releases_by_id.setdefault(ev.note_id, []).append((ev.time_s, cx))

    dt_120 = 1.0 / 120.0
    for slide in chart.slides:
        sp = slide.start_point
        if sp.kind == "start":
            slide_starts_total += 1
            l_f, r_f = float(sp.lane), float(sp.lane + sp.width)
            if sp.trace:
                ok = _is_covered_at(sp.time, l_f, r_f)
            else:
                ok = any(
                    abs(bt - sp.time) <= perfect_window and _x_covers(bx, l_f, r_f)
                    for bt, bx in began_events
                )
            if ok:
                slide_starts_hit += 1
            else:
                warnings.append(f"长条起点漏判 @ {sp.time:.3f}s")

        ep = slide.end_point
        if ep.flick is not None:
            slide_end_flicks_total += 1
            l_f, r_f = float(ep.lane), float(ep.lane + ep.width)
            matched_flicks = [
                (ft, fx, fd)
                for ft, fx, fd in flick_events
                if (-0.0583 <= (ft - ep.time) <= 0.0667)
                and _x_covers(fx, l_f, r_f)
                and (ep.flick == "up" or fd == ep.flick)
            ]
            if matched_flicks:
                slide_end_flicks_hit += 1
                # Warn if flick triggers before ep.time while a slide hold is still active on the ribbon
                if all(ft < ep.time and _is_covered_at(ft, l_f, r_f) for ft, _fx, _fd in matched_flicks):
                    flick_hold_blocks += 1
                    warnings.append(f"长条尾判 Flick 早于松手被拦截 @ {ep.time:.3f}s")
            else:
                warnings.append(f"长条尾判 Flick 漏判 @ {ep.time:.3f}s (dir={ep.flick})")
        elif ep.kind == "end" and not ep.trace:
            slide_ends_total += 1
            l_f, r_f = float(ep.lane), float(ep.lane + ep.width)
            rels = slide_releases_by_id.get(slide.note_id, [])
            ok_end = any(
                (-0.0583 <= (rt - ep.time) <= 0.0667) and (l_f - 1.0) <= rx <= (r_f + 1.0)
                for rt, rx in rels
            )
            if ok_end:
                slide_ends_hit += 1
            else:
                warnings.append(f"长条普通尾判松手漏判 @ {ep.time:.3f}s")
            # Check for premature handoff releases inside [ep.time - 125ms, ep.time - 35ms]
            for rt, rx in rels:
                if (ep.time - 0.125) <= rt < (ep.time - 0.035) and (l_f - 1.0) <= rx <= (r_f + 1.0):
                    premature_end_releases += 1
                    if premature_end_releases <= 3:
                        warnings.append(
                            f"长条尾判前误松手 @ {rt:.3f}s (距尾判 {(ep.time - rt) * 1000:.0f}ms)"
                        )
                    break

        judge_times = set()
        for p in slide.points:
            if p.kind in ("tick", "attach"):
                judge_times.add(p.time)
        first_grid = ((slide.start_point.tick // eighth_beat_ticks) + 1) * eighth_beat_ticks
        gt = first_grid
        while gt < slide.end_point.tick:
            judge_times.add(converter.to_sec(gt))
            gt += eighth_beat_ticks

        tick_miss_reported = False
        for jt in sorted(judge_times):
            if jt <= slide.start_time + 0.002 or jt >= slide.end_time - 0.002:
                continue
            slide_ticks_total += 1
            l_f, r_f = slide.bounds_at(jt)
            if _is_covered_at(jt, l_f, r_f):
                slide_ticks_hit += 1
            elif not tick_miss_reported:
                warnings.append(f"长条判定 Tick 漏判 @ {jt:.3f}s (bounds=[{l_f:.1f},{r_f:.1f}])")
                tick_miss_reported = True

        t = slide.start_time + 0.005
        t_limit = slide.end_time - 0.005
        while t <= t_limit:
            slide_frames_total += 1
            l_f, r_f = slide.bounds_at(t)
            if _is_covered_at(t, l_f, r_f):
                slide_frames_ok += 1
            t += dt_120

    return SimulationReport(
        taps_hit=taps_hit,
        taps_total=taps_total,
        flicks_hit=flicks_hit,
        flicks_total=flicks_total,
        slide_ticks_hit=slide_ticks_hit,
        slide_ticks_total=slide_ticks_total,
        slide_frames_ok=slide_frames_ok,
        slide_frames_total=slide_frames_total,
        slide_starts_hit=slide_starts_hit,
        slide_starts_total=slide_starts_total,
        slide_ends_hit=slide_ends_hit,
        slide_ends_total=slide_ends_total,
        slide_end_flicks_hit=slide_end_flicks_hit,
        slide_end_flicks_total=slide_end_flicks_total,
        max_simultaneous_keys=max_keys,
        warnings=warnings,
        early_steals=early_steals,
        swallowed_events=plan.swallowed_events,
        short_holds=short_holds,
        mouse_slides=plan.mouse_slides,
        premature_end_releases=premature_end_releases,
        flick_hold_blocks=flick_hold_blocks,
    )
