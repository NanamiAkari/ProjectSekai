"""Complete Project Sekai SUS (Sliding Universal Score) parser.

Implements Project Sekai's official SUS semantics (aligned with sonolus-pjsekai-engine):
- #REQUEST "ticks_per_beat N", #MEASUREBS, #MMM02 (beats per measure), #BPMxx, #MMM08, #WAVEOFFSET
- Channel 1: tap(1), critical(2), tick-remove(3), skill(4), trace(5), critical-trace(6),
             slide-start/end-remove(7), critical+slide-start/end-remove(8)
- Channel 3: playable slides (start=1, end=2, visible tick=3, hidden step=5)
- Channel 5: directional/curve modifiers (up=1, ease-in=2, left=3, right=4, ease-out=5/6)
- Channel 9: visual-only guide ribbons (ignored for gameplay)
- Lanes 2..13 (base36 '2'..'d') map to playable lanes 0..11; lanes 0, 1, 14, 15 are ignored.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def _b36(ch: str) -> int:
    return int(ch, 36)


@dataclass
class RawNote:
    tick: int
    lane: int   # SUS raw lane (playable: 2..13 -> 0..11 after shift)
    width: int  # in lanes (1..12)
    note_type: int


@dataclass
class TapNote:
    note_id: int
    tick: int
    time: float
    lane: int        # 0..11 (leftmost lane index)
    width: int       # 1..12
    critical: bool = False
    trace: bool = False
    flick: Optional[str] = None  # None | 'up' | 'left' | 'right'

    @property
    def center_lane(self) -> float:
        return self.lane + self.width / 2.0


@dataclass
class SlidePoint:
    tick: int
    time: float
    lane: int        # 0..11
    width: int       # 1..12
    kind: str        # 'start' | 'end' | 'tick' | 'step' | 'attach' | 'ignore'
    ease: str = "linear"  # 'linear' | 'in' | 'out'
    critical: bool = False
    trace: bool = False
    flick: Optional[str] = None


@dataclass
class SlideNote:
    note_id: int
    critical: bool
    points: List[SlidePoint] = field(default_factory=list)

    @property
    def start_time(self) -> float:
        return self.points[0].time

    @property
    def end_time(self) -> float:
        return self.points[-1].time

    @property
    def start_point(self) -> SlidePoint:
        return self.points[0]

    @property
    def end_point(self) -> SlidePoint:
        return self.points[-1]

    def bounds_at(self, t: float) -> Tuple[float, float]:
        """Return interpolated (left_lane, right_lane) in [0, 12] at time t."""
        # Use only geometric control points (exclude 'attach' which inherits curve position)
        geom = [p for p in self.points if p.kind != "attach"]
        if not geom:
            geom = self.points
        if t <= geom[0].time:
            return float(geom[0].lane), float(geom[0].lane + geom[0].width)
        if t >= geom[-1].time:
            return float(geom[-1].lane), float(geom[-1].lane + geom[-1].width)

        for i in range(len(geom) - 1):
            a = geom[i]
            b = geom[i + 1]
            if a.time <= t <= b.time:
                dt = b.time - a.time
                if dt <= 1e-9:
                    return float(b.lane), float(b.lane + b.width)
                ratio = (t - a.time) / dt
                u = _apply_ease(ratio, a.ease)
                left = a.lane + (b.lane - a.lane) * u
                right = (a.lane + a.width) + ((b.lane + b.width) - (a.lane + a.width)) * u
                return left, right
        return float(geom[-1].lane), float(geom[-1].lane + geom[-1].width)


def _apply_ease(ratio: float, ease: str) -> float:
    r = max(0.0, min(1.0, ratio))
    if ease == "in":
        return r * r
    if ease == "out":
        return 1.0 - (1.0 - r) * (1.0 - r)
    return r


@dataclass
class ParsedChart:
    title: str
    ticks_per_beat: int
    wave_offset: float
    bpm_changes: List[Tuple[int, float]]  # (tick, bpm)
    taps: List[TapNote]
    slides: List[SlideNote]
    guide_count: int = 0
    time_scale_changes: List[Tuple[int, float]] = field(default_factory=list)  # (tick, time_scale)

    @property
    def first_note_time(self) -> float:
        times = [n.time for n in self.taps] + [s.start_time for s in self.slides]
        return min(times) if times else 0.0

    @property
    def last_note_time(self) -> float:
        times = [n.time for n in self.taps] + [s.end_time for s in self.slides]
        return max(times) if times else 0.0

    def first_note_bounds(self) -> Tuple[float, float, float]:
        """Return (time, left_lane, right_lane) of the earliest playable note."""
        t, l, r, _ = self.first_note_visual_info()
        return t, l, r

    def first_note_visual_info(self) -> Tuple[float, float, float, str]:
        """Return (time, left_lane, right_lane, kind) of the best earliest note for visual sync.

        When multiple notes share the earliest timestamp (within 2ms), prefer bright solid notes
        (tap > slide/flick > trace) and notes closer to the highway center (less perspective skew).
        """
        cands: List[Tuple[float, int, float, float, float, str]] = []
        # priority: 0=tap, 1=flick, 2=slide, 3=trace
        for n in self.taps:
            if n.trace:
                prio, kind = 3, "trace"
            elif n.flick is not None:
                prio, kind = 1, "flick"
            else:
                prio, kind = 0, "tap"
            center_dist = abs((n.lane + n.width * 0.5) - 6.0)
            cands.append((n.time, prio, center_dist, float(n.lane), float(n.lane + n.width), kind))
        for s in self.slides:
            p = s.start_point
            if p.kind == "ignore":
                continue
            prio, kind = (3, "trace") if p.trace else (2, "slide")
            center_dist = abs((p.lane + p.width * 0.5) - 6.0)
            cands.append((p.time, prio, center_dist, float(p.lane), float(p.lane + p.width), kind))
        if not cands:
            return 0.0, 0.0, 12.0, "tap"
        min_t = min(c[0] for c in cands)
        earliest = [c for c in cands if c[0] <= min_t + 0.002]
        earliest.sort(key=lambda c: (c[1], c[2], c[0]))
        best = earliest[0]
        return best[0], best[3], best[4], best[5]

    def first_note_approach_time_scale(self, window_s: float = 0.045) -> float:
        """Return effective scroll-speed multiplier (#TIL timeScale) during the visual approach
        strictly BEFORE the earliest playable note (`[first_t - window_s, first_t)`).

        Notes at `first_t` approach from above while `t < first_t`, so any #TIL spike placed AT
        or AFTER `first_note_tick` (e.g. `1'0:10000` warps in 0588_master / 0814_master) does NOT
        affect the first note's approach speed. Charts with slow openings like ANiMA APPEND
        (`0745_append`: `0'0:0.5`), `0813_append` (`0.5`), `0671_append` (`0.6`), `0449_master`
        (`0.72`), and `0671_master`/`0813_master` (`0.75`) return their exact opening speed.
        """
        if not self.time_scale_changes:
            return 1.0

        # Find earliest playable note tick & time
        first_tick: Optional[int] = None
        for n in self.taps:
            if first_tick is None or n.tick < first_tick:
                first_tick = n.tick
        for s in self.slides:
            if s.start_point.kind == "ignore":
                continue
            if first_tick is None or s.start_point.tick < first_tick:
                first_tick = s.start_point.tick
        if first_tick is None:
            return 1.0

        converter = _TickToTime(self.ticks_per_beat, self.bpm_changes, self.wave_offset)
        first_t = converter.to_sec(first_tick)

        # Keep only timeScale changes strictly BEFORE first_tick (or at tick 0 if first_tick == 0).
        if first_tick == 0:
            at_zero = [ts for tk, ts in self.time_scale_changes if tk <= 0]
            if not at_zero:
                return 1.0
            ts0 = float(at_zero[-1])
            return ts0 if (0.0 < ts0 < 50.0) else 1.0

        prior = [(tk, ts) for tk, ts in self.time_scale_changes if tk < first_tick]
        if not prior:
            return 1.0

        # Build piecewise-constant timeScale segments over (-inf, first_t)
        t_win0 = first_t - max(0.010, window_s)
        # Speed active before the earliest change with tk > 0 is 1.0 unless tk == 0 sets it
        segs: List[Tuple[float, float]] = []
        for tk, ts in prior:
            sec = converter.to_sec(tk)
            if segs and abs(segs[-1][0] - sec) < 1e-9:
                segs[-1] = (sec, ts)
            else:
                segs.append((sec, ts))

        # Determine initial speed at t_win0
        cur_ts = 1.0
        idx = 0
        # If tick 0 defined an opening timeScale, it applies for all t <= segs[0][0] as well
        if prior[0][0] <= 0:
            cur_ts = segs[0][1]
            idx = 1
        while idx < len(segs) and segs[idx][0] <= t_win0:
            cur_ts = segs[idx][1]
            idx += 1

        # Integrate valid (non-warp) timeScale over [t_win0, first_t)
        acc_weighted = 0.0
        acc_dur = 0.0
        cur_t = t_win0
        while idx < len(segs) and segs[idx][0] < first_t:
            nxt_t = segs[idx][0]
            dt = max(0.0, nxt_t - cur_t)
            if dt > 0.0 and 0.0 < cur_ts < 50.0:
                acc_weighted += cur_ts * dt
                acc_dur += dt
            cur_t = nxt_t
            cur_ts = segs[idx][1]
            idx += 1
        dt_tail = max(0.0, first_t - cur_t)
        if dt_tail > 0.0 and 0.0 < cur_ts < 50.0:
            acc_weighted += cur_ts * dt_tail
            acc_dur += dt_tail

        if acc_dur <= 1e-6:
            return 1.0
        return acc_weighted / acc_dur

    def summary(self) -> Dict[str, object]:
        flick_taps = sum(1 for n in self.taps if n.flick is not None)
        trace_taps = sum(1 for n in self.taps if n.trace)
        crit_taps = sum(1 for n in self.taps if n.critical)
        slide_end_flicks = sum(1 for s in self.slides if s.end_point.flick is not None)
        return {
            "taps": len(self.taps),
            "flick_taps": flick_taps,
            "trace_taps": trace_taps,
            "critical_taps": crit_taps,
            "slides": len(self.slides),
            "slide_end_flicks": slide_end_flicks,
            "guides_ignored": self.guide_count,
            "bpm_changes": len(self.bpm_changes),
            "time_scale_changes": len(self.time_scale_changes),
            "first_note_time_scale": round(self.first_note_approach_time_scale(), 4),
            "first_note_s": round(self.first_note_time, 3),
            "last_note_s": round(self.last_note_time, 3),
        }


class _TickToTime:
    """Converts integer SUS ticks to exact seconds under arbitrary BPM changes."""

    def __init__(self, ticks_per_beat: int, bpm_changes: List[Tuple[int, float]], wave_offset: float) -> None:
        self.tpb = ticks_per_beat
        self.wave_offset = wave_offset
        # Sort and deduplicate BPM changes (last definition at same tick wins)
        dedup: Dict[int, float] = {}
        for tick, bpm in bpm_changes:
            if bpm > 0:
                dedup[tick] = bpm
        if 0 not in dedup:
            first_bpm = dedup[min(dedup)] if dedup else 120.0
            dedup[0] = first_bpm
        ordered = sorted(dedup.items())

        # Precompute cumulative time at each BPM anchor
        self.segments: List[Tuple[int, float, float]] = []  # (start_tick, start_sec, bpm)
        cur_sec = 0.0
        prev_tick, prev_bpm = ordered[0]
        self.segments.append((prev_tick, 0.0, prev_bpm))
        for tick, bpm in ordered[1:]:
            dt = ((tick - prev_tick) / self.tpb) * (60.0 / prev_bpm)
            cur_sec += dt
            self.segments.append((tick, cur_sec, bpm))
            prev_tick, prev_bpm = tick, bpm

    def to_sec(self, tick: int) -> float:
        # Binary search rightmost segment with start_tick <= tick
        lo, hi = 0, len(self.segments) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.segments[mid][0] <= tick:
                lo = mid
            else:
                hi = mid - 1
        s_tick, s_sec, bpm = self.segments[lo]
        return s_sec + ((tick - s_tick) / self.tpb) * (60.0 / bpm) - self.wave_offset


def _note_key(n: RawNote) -> Tuple[int, int]:
    """Match sonolus-pjsekai-engine susToUSC getKey (`${lane}-${tick}`)."""
    return (n.tick, n.lane)


def parse_sus(text: str) -> ParsedChart:
    """Parse raw SUS text into a structured ParsedChart ready for scheduling."""
    title = ""
    ticks_per_beat = 480
    wave_offset = 0.0
    measure_base = 0

    bpm_defs: Dict[str, float] = {}
    bar_lengths: Dict[int, float] = {}  # measure_idx -> beats
    raw_lines: List[Tuple[int, str, str]] = []  # (measure_idx, header_rest, data)
    raw_til_entries: List[Tuple[int, int, float]] = []  # (measure_idx, tick_offset, time_scale)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("#"):
            continue
        body = line[1:]

        # Metadata directives
        upper = body.upper()
        if upper.startswith("TITLE"):
            m = re.search(r'"(.*)"', body)
            if m:
                title = m.group(1)
            continue
        if upper.startswith("WAVEOFFSET"):
            parts = body.split()
            if len(parts) >= 2:
                try:
                    wave_offset = float(parts[1])
                except ValueError:
                    pass
            continue
        if upper.startswith("REQUEST"):
            m = re.search(r'ticks_per_beat\s+(\d+)', body, re.IGNORECASE)
            if m:
                ticks_per_beat = int(m.group(1))
            continue
        if upper.startswith("MEASUREBS"):
            parts = body.split()
            if len(parts) >= 2:
                try:
                    measure_base = int(parts[1])
                except ValueError:
                    pass
            continue

        if ":" not in body:
            continue

        header, data = body.split(":", 1)
        header = header.strip()
        data = data.strip().replace(" ", "")

        # Hi-speed / time-scale definition: #TIL00: "0'0:0.5, 8'0:0.5, ..."
        if header.upper().startswith("TIL"):
            m_q = re.search(r'"([^"]*)"', body.split(":", 1)[1])
            if m_q:
                for seg in m_q.group(1).split(","):
                    seg = seg.strip()
                    if not seg or "'" not in seg or ":" not in seg:
                        continue
                    m_part, rest_part = seg.split("'", 1)
                    tk_part, ts_part = rest_part.split(":", 1)
                    try:
                        raw_til_entries.append((int(m_part.strip()), int(tk_part.strip()), float(ts_part.strip())))
                    except ValueError:
                        pass
            continue

        # BPM definition: #BPM01: 150
        if header.upper().startswith("BPM"):
            bpm_id = header[3:].lower()
            try:
                bpm_defs[bpm_id] = float(data)
            except ValueError:
                pass
            continue

        # Measure-based line: #MMM...
        if len(header) >= 5 and header[:3].isdigit():
            measure_idx = int(header[:3]) + measure_base
            rest = header[3:].lower()
            if rest == "02":
                try:
                    bar_lengths[measure_idx] = float(data)
                except ValueError:
                    pass
            else:
                raw_lines.append((measure_idx, rest, data))

    # Build measure start ticks up to max measure present
    max_measure = 0
    if bar_lengths:
        max_measure = max(max_measure, max(bar_lengths.keys()))
    if raw_lines:
        max_measure = max(max_measure, max(m for m, _, _ in raw_lines))
    if raw_til_entries:
        max_measure = max(max_measure, max(m for m, _, _ in raw_til_entries))

    measure_start_tick: List[int] = [0] * (max_measure + 2)
    measure_ticks: List[int] = [0] * (max_measure + 2)
    cur_beats = 4.0
    acc_tick = 0
    for m_idx in range(max_measure + 2):
        if m_idx in bar_lengths:
            cur_beats = bar_lengths[m_idx]
        m_ticks = int(round(cur_beats * ticks_per_beat))
        measure_start_tick[m_idx] = acc_tick
        measure_ticks[m_idx] = m_ticks
        acc_tick += m_ticks

    til_dedup: Dict[int, float] = {}
    for m_idx, tk_off, ts_val in raw_til_entries:
        if m_idx >= 0:
            abs_tick = measure_start_tick[m_idx] + tk_off
            til_dedup[abs_tick] = ts_val
    time_scale_changes: List[Tuple[int, float]] = sorted(til_dedup.items())

    bpm_changes: List[Tuple[int, float]] = []
    tap_raw: List[RawNote] = []
    dir_raw: List[RawNote] = []
    slide_streams: Dict[Tuple[int, str], List[RawNote]] = defaultdict(list)  # (channel 2/3/9, stream_id)

    for m_idx, rest, data in raw_lines:
        m_start = measure_start_tick[m_idx]
        m_len = measure_ticks[m_idx]
        n_chunks = len(data) // 2
        if n_chunks == 0:
            continue

        if rest == "08":
            for i in range(n_chunks):
                tok = data[2 * i : 2 * i + 2].lower()
                if tok != "00" and tok in bpm_defs:
                    tick = m_start + int(round(i * m_len / n_chunks))
                    bpm_changes.append((tick, bpm_defs[tok]))
            continue

        ch = rest[0]
        if ch == "1" and len(rest) == 2:
            lane = _b36(rest[1])
            for i in range(n_chunks):
                tok = data[2 * i : 2 * i + 2].lower()
                if tok == "00":
                    continue
                tick = m_start + int(round(i * m_len / n_chunks))
                tap_raw.append(RawNote(tick=tick, lane=lane, width=_b36(tok[1]), note_type=_b36(tok[0])))
        elif ch == "5" and len(rest) == 2:
            lane = _b36(rest[1])
            for i in range(n_chunks):
                tok = data[2 * i : 2 * i + 2].lower()
                if tok == "00":
                    continue
                tick = m_start + int(round(i * m_len / n_chunks))
                dir_raw.append(RawNote(tick=tick, lane=lane, width=_b36(tok[1]), note_type=_b36(tok[0])))
        elif ch in ("2", "3", "9") and len(rest) >= 3:
            lane = _b36(rest[1])
            if lane <= 1 or lane >= 14:
                continue
            stream_id = rest[2:]
            ch_num = int(ch)
            for i in range(n_chunks):
                tok = data[2 * i : 2 * i + 2].lower()
                if tok == "00":
                    continue
                tick = m_start + int(round(i * m_len / n_chunks))
                slide_streams[(ch_num, stream_id)].append(
                    RawNote(tick=tick, lane=lane, width=_b36(tok[1]), note_type=_b36(tok[0]))
                )

    converter = _TickToTime(ticks_per_beat, bpm_changes, wave_offset)

    # Split each slide stream into individual slides (1 = start .. 2 = end)
    active_slides_raw: List[List[RawNote]] = []
    guide_count = 0
    for (ch_num, _sid), notes in slide_streams.items():
        # Sort by tick; at identical tick, end(2) before start(1) so back-to-back slides split cleanly
        is_playable = ch_num in (2, 3)
        type_order = {2: 0, 3: 1, 5: 1, 1: 2}
        notes.sort(key=lambda x: (x.tick, type_order.get(x.note_type, 1)))
        current: Optional[List[RawNote]] = None
        for n in notes:
            if n.note_type == 1:
                if current:
                    if is_playable:
                        active_slides_raw.append(current)
                    else:
                        guide_count += 1
                current = [n]
            elif n.note_type == 2:
                if current is not None:
                    current.append(n)
                    if is_playable:
                        active_slides_raw.append(current)
                    else:
                        guide_count += 1
                    current = None
            else:
                if current is not None:
                    current.append(n)
        if current:
            if is_playable:
                active_slides_raw.append(current)
            else:
                guide_count += 1

    # Build modifier lookup maps matching sonolus-pjsekai-engine susToUSC
    flick_mods: Dict[Tuple[int, int], str] = {}
    ease_mods: Dict[Tuple[int, int], str] = {}
    for n in dir_raw:
        k = _note_key(n)
        if n.note_type == 1:
            flick_mods[k] = "up"
        elif n.note_type == 3:
            flick_mods[k] = "left"
        elif n.note_type == 4:
            flick_mods[k] = "right"
        elif n.note_type == 2:
            ease_mods[k] = "in"
        elif n.note_type in (5, 6):
            ease_mods[k] = "out"

    # Slide endpoints/ticks (type 1, 2, 3) always consume matching ch1 modifier notes.
    # Hidden curve steps (type 5) only consume Ched's dummy ease-anchor (ch1 type 1/2 with ch5 ease);
    # real trace/tap notes (e.g. ch1 type 5/6) that coincide with a hidden step must NOT be suppressed.
    prevent_singles_all = set()
    prevent_singles_ease_dummy = set()
    for s_notes in active_slides_raw:
        for n in s_notes:
            k = _note_key(n)
            if n.note_type in (1, 2, 3):
                prevent_singles_all.add(k)
            elif n.note_type == 5 and k in ease_mods:
                prevent_singles_ease_dummy.add(k)

    critical_mods = set()
    trace_mods = set()
    tick_remove_mods = set()
    slide_end_remove_mods = set()
    for n in tap_raw:
        k = _note_key(n)
        if n.note_type == 2:
            critical_mods.add(k)
        elif n.note_type == 5:
            trace_mods.add(k)
        elif n.note_type == 6:
            trace_mods.add(k)
            critical_mods.add(k)
        elif n.note_type == 3:
            tick_remove_mods.add(k)
        elif n.note_type == 7:
            slide_end_remove_mods.add(k)
        elif n.note_type == 8:
            critical_mods.add(k)
            slide_end_remove_mods.add(k)

    # Assemble playable single notes
    taps: List[TapNote] = []
    dedupe_singles = set()
    next_id = 1
    for n in sorted(tap_raw, key=lambda x: (x.tick, x.lane)):
        if n.lane <= 1 or n.lane >= 14:
            continue
        if n.note_type not in (1, 2, 5, 6):
            continue
        k = _note_key(n)
        if k in prevent_singles_all or k in dedupe_singles:
            continue
        if k in prevent_singles_ease_dummy and n.note_type in (1, 2):
            continue
        dedupe_singles.add(k)
        lane0 = max(0, min(11, n.lane - 2))
        width = max(1, min(12 - lane0, n.width))
        taps.append(
            TapNote(
                note_id=next_id,
                tick=n.tick,
                time=converter.to_sec(n.tick),
                lane=lane0,
                width=width,
                critical=(n.note_type in (2, 6)),
                trace=(n.note_type in (5, 6)),
                flick=flick_mods.get(k),
            )
        )
        next_id += 1

    # Newer official PJSK SUS charts (e.g. 0797_hard / 0797_normal) emit normal
    # non-critical, non-trace flicks as standalone ch5 directional notes (type 1/3/4)
    # without a redundant ch1 tap underneath.
    added_standalone_flick = False
    for n in sorted(dir_raw, key=lambda x: (x.tick, x.lane)):
        if n.lane <= 1 or n.lane >= 14:
            continue
        if n.note_type not in (1, 3, 4):
            continue
        k = _note_key(n)
        if k in prevent_singles_all or k in dedupe_singles:
            continue
        dedupe_singles.add(k)
        lane0 = max(0, min(11, n.lane - 2))
        width = max(1, min(12 - lane0, n.width))
        taps.append(
            TapNote(
                note_id=next_id,
                tick=n.tick,
                time=converter.to_sec(n.tick),
                lane=lane0,
                width=width,
                critical=(k in critical_mods),
                trace=(k in trace_mods),
                flick=flick_mods[k],
            )
        )
        next_id += 1
        added_standalone_flick = True
    if added_standalone_flick:
        taps.sort(key=lambda t: (t.tick, t.lane))

    # Assemble playable slides (matching sonolus-pjsekai-engine susToUSC)
    slides: List[SlideNote] = []
    dedupe_slides: Dict[Tuple[int, int], SlideNote] = {}
    for s_notes in active_slides_raw:
        # Filter to valid playable lanes
        valid = [n for n in s_notes if 2 <= n.lane <= 13]
        if len(valid) < 2:
            continue
        start_n = valid[0]
        is_slide_crit = _note_key(start_n) in critical_mods
        pts: List[SlidePoint] = []
        for n in valid:
            k = _note_key(n)
            lane0 = max(0, min(11, n.lane - 2))
            width = max(1, min(12 - lane0, n.width))
            sec = converter.to_sec(n.tick)
            ease = ease_mods.get(k, "linear")
            is_trace = k in trace_mods
            is_crit = is_slide_crit or (k in critical_mods)
            if n.note_type == 1:
                kind = "ignore" if k in slide_end_remove_mods else "start"
                pts.append(SlidePoint(n.tick, sec, lane0, width, kind, ease, is_crit, is_trace, None))
            elif n.note_type == 2:
                kind = "ignore" if k in slide_end_remove_mods else "end"
                flick = None if kind == "ignore" else flick_mods.get(k)
                pts.append(SlidePoint(n.tick, sec, lane0, width, kind, ease, is_crit, is_trace, flick))
            elif n.note_type == 3:
                kind = "attach" if k in tick_remove_mods else "tick"
                pts.append(SlidePoint(n.tick, sec, lane0, width, kind, ease, is_crit, False, None))
            elif n.note_type == 5:
                if k in tick_remove_mods:
                    continue
                pts.append(SlidePoint(n.tick, sec, lane0, width, "step", ease, is_crit, False, None))
        if len(pts) >= 2:
            pts.sort(key=lambda p: p.tick)
            sn = SlideNote(note_id=next_id, critical=is_slide_crit, points=pts)
            next_id += 1
            sk = _note_key(start_n)
            if sk in dedupe_slides:
                slides.remove(dedupe_slides[sk])
            dedupe_slides[sk] = sn
            slides.append(sn)

    slides.sort(key=lambda s: (s.start_time, s.start_point.lane))
    return ParsedChart(
        title=title,
        ticks_per_beat=ticks_per_beat,
        wave_offset=wave_offset,
        bpm_changes=sorted(bpm_changes),
        taps=taps,
        slides=slides,
        guide_count=guide_count,
        time_scale_changes=time_scale_changes,
    )


def parse_sus_file(path: Path) -> ParsedChart:
    return parse_sus(path.read_text(encoding="utf-8", errors="ignore"))
