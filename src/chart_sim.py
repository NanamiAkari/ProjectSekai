"""Chart simulation payload builder for the real-time PJSK chart visualizer.

Converts a parsed SUS chart (+ raw measure/guide metadata and optional 10-finger
NativeTouchPlan overlay) into a compact JSON-serializable payload with exact
#TIL timeScale scaledTime mapping matching official Project Sekai / sonolus-pjsekai-engine.
"""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import AppConfig
from .native_touch import (
    PHASE_BEGAN,
    PHASE_CANCELLED,
    PHASE_ENDED,
    build_native_touch_plan,
)
from .sus_parser import ParsedChart, RawNote, _TickToTime, _b36, _note_key, parse_sus

_FLICK_CODE = {"up": 1, "left": 2, "right": 3}
_KIND_CODE = {"start": 0, "end": 1, "tick": 2, "step": 3, "attach": 4, "ignore": 5}
_EASE_CODE = {"linear": 0, "in": 1, "out": 2}


class ScaledTimeMapper:
    """Piecewise-linear mapper from real chart time (seconds) to #TIL scaledTime."""

    def __init__(
        self,
        converter: _TickToTime,
        time_scale_changes: List[Tuple[int, float]],
    ) -> None:
        # Each segment: (t_start_sec, scale, scaled_t_at_start)
        self.segments: List[Tuple[float, float, float]] = []
        if not time_scale_changes:
            self.segments = [(0.0, 1.0, 0.0)]
            return

        dedup: List[Tuple[float, float]] = []
        for tk, ts in time_scale_changes:
            sec = converter.to_sec(tk)
            val = float(ts)
            if dedup and abs(dedup[-1][0] - sec) < 1e-9:
                dedup[-1] = (sec, val)
            else:
                dedup.append((sec, val))

        first_tk = time_scale_changes[0][0]
        if first_tk <= 0:
            # Opening #TIL defined at tick 0 applies before and from sec_0.
            t0, s0 = dedup[0]
            self.segments.append((t0, s0, t0 * s0))
            start_idx = 1
        else:
            t0 = dedup[0][0]
            # Default 1.0x speed up to the first change.
            self.segments.append((0.0, 1.0, 0.0))
            start_idx = 0

        for sec, scale in dedup[start_idx:]:
            prev_t, prev_s, prev_st = self.segments[-1]
            st = prev_st + (sec - prev_t) * prev_s
            self.segments.append((sec, scale, st))

    def to_scaled(self, t: float) -> float:
        segs = self.segments
        if len(segs) == 1:
            t0, s0, st0 = segs[0]
            return st0 + (t - t0) * s0
        if t <= segs[0][0]:
            t0, s0, st0 = segs[0]
            return st0 + (t - t0) * s0
        lo, hi = 0, len(segs) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if segs[mid][0] <= t:
                lo = mid
            else:
                hi = mid - 1
        t0, s0, st0 = segs[lo]
        return st0 + (t - t0) * s0

    def serialize(self) -> List[List[float]]:
        return [
            [round(t0, 5), round(s0, 5), round(st0, 5)]
            for t0, s0, st0 in self.segments
        ]


def _extract_measures_and_guides(
    raw_text: str,
    chart: ParsedChart,
    converter: _TickToTime,
    st_mapper: ScaledTimeMapper,
) -> Tuple[List[List[float]], List[Dict[str, Any]]]:
    """Extract measure barline timestamps and Ch9 decorative guide ribbons from raw SUS text."""
    ticks_per_beat = chart.ticks_per_beat
    measure_base = 0
    bar_lengths: Dict[int, float] = {}
    max_measure = 0
    raw_guide_lines: List[Tuple[int, str, str]] = []
    raw_mod_lines: List[Tuple[int, str, str]] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line.startswith("#"):
            continue
        body = line[1:]
        upper = body.upper()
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
        if len(header) >= 5 and header[:3].isdigit():
            m_idx = int(header[:3]) + measure_base
            if m_idx > max_measure:
                max_measure = m_idx
            rest = header[3:].lower()
            data_clean = data.strip().replace(" ", "")
            if rest == "02":
                try:
                    bar_lengths[m_idx] = float(data_clean)
                except ValueError:
                    pass
            elif rest[0] == "9" and len(rest) >= 3:
                raw_guide_lines.append((m_idx, rest, data_clean))
            elif rest[0] in ("1", "5") and len(rest) == 2:
                raw_mod_lines.append((m_idx, rest, data_clean))

    measure_start_tick: List[int] = [0] * (max_measure + 3)
    measure_ticks: List[int] = [0] * (max_measure + 3)
    cur_beats = 4.0
    acc_tick = 0
    for m_idx in range(max_measure + 3):
        if m_idx in bar_lengths:
            cur_beats = bar_lengths[m_idx]
        m_ticks = int(round(cur_beats * ticks_per_beat))
        measure_start_tick[m_idx] = acc_tick
        measure_ticks[m_idx] = m_ticks
        acc_tick += m_ticks

    # Measure barlines: [time_s, scaled_time_s, measure_idx]
    max_t = chart.last_note_time + 2.0
    measures: List[List[float]] = []
    for m_idx in range(max_measure + 3):
        sec = converter.to_sec(measure_start_tick[m_idx])
        if sec > max_t and m_idx > 0:
            break
        measures.append([round(sec, 4), round(st_mapper.to_scaled(sec), 4), m_idx])

    # Ch9 decorative guide ribbons (only parse if present)
    guides: List[Dict[str, Any]] = []
    if raw_guide_lines:
        crit_keys = set()
        ease_mods: Dict[Tuple[int, int], int] = {}
        for m_idx, rest, data_clean in raw_mod_lines:
            m_start = measure_start_tick[m_idx]
            m_len = measure_ticks[m_idx]
            n_chunks = len(data_clean) // 2
            if n_chunks == 0:
                continue
            lane = _b36(rest[1])
            ch = rest[0]
            for i in range(n_chunks):
                tok = data_clean[2 * i : 2 * i + 2].lower()
                if tok == "00":
                    continue
                tick = m_start + int(round(i * m_len / n_chunks))
                nt = _b36(tok[0])
                k = (tick, lane)
                if ch == "1":
                    if nt in (2, 6, 8):
                        crit_keys.add(k)
                elif ch == "5":
                    if nt == 2:
                        ease_mods[k] = 1  # in
                    elif nt in (5, 6):
                        ease_mods[k] = 2  # out

        streams: Dict[str, List[RawNote]] = defaultdict(list)
        for m_idx, rest, data_clean in raw_guide_lines:
            lane = _b36(rest[1])
            if lane <= 1 or lane >= 14:
                continue
            sid = rest[2:]
            m_start = measure_start_tick[m_idx]
            m_len = measure_ticks[m_idx]
            n_chunks = len(data_clean) // 2
            if n_chunks == 0:
                continue
            for i in range(n_chunks):
                tok = data_clean[2 * i : 2 * i + 2].lower()
                if tok == "00":
                    continue
                tick = m_start + int(round(i * m_len / n_chunks))
                streams[sid].append(
                    RawNote(tick=tick, lane=lane, width=_b36(tok[1]), note_type=_b36(tok[0]))
                )

        type_order = {2: 0, 3: 1, 5: 1, 1: 2}
        for _sid, notes in streams.items():
            notes.sort(key=lambda x: (x.tick, type_order.get(x.note_type, 1)))
            chunks: List[List[RawNote]] = []
            cur: Optional[List[RawNote]] = None
            for n in notes:
                if n.note_type == 1:
                    if cur:
                        chunks.append(cur)
                    cur = [n]
                elif n.note_type == 2:
                    if cur is not None:
                        cur.append(n)
                        chunks.append(cur)
                        cur = None
                else:
                    if cur is not None:
                        cur.append(n)
            if cur:
                chunks.append(cur)

            for ch_notes in chunks:
                valid = [n for n in ch_notes if 2 <= n.lane <= 13]
                if len(valid) < 2:
                    continue
                is_crit = 1 if _note_key(valid[0]) in crit_keys else 0
                pts: List[List[float]] = []
                for n in valid:
                    sec = converter.to_sec(n.tick)
                    lane0 = max(0, min(11, n.lane - 2))
                    width = max(1, min(12 - lane0, n.width))
                    ease = ease_mods.get(_note_key(n), 0)
                    pts.append([round(sec, 4), round(st_mapper.to_scaled(sec), 4), lane0, width, ease])
                guides.append(
                    {
                        "c": is_crit,
                        "t0": pts[0][0],
                        "t1": pts[-1][0],
                        "pts": pts,
                    }
                )
        guides.sort(key=lambda g: g["t0"])

    return measures, guides


def _build_combo_times(chart: ParsedChart, converter: _TickToTime) -> List[float]:
    """Compute sorted timestamps of all combo-incrementing note/tick judgments."""
    times: List[float] = []
    for n in chart.taps:
        times.append(round(n.time, 4))

    eighth_ticks = max(1, chart.ticks_per_beat // 2)
    for s in chart.slides:
        explicit_ticks = set()
        for p in s.points:
            if p.kind == "start":
                times.append(round(p.time, 4))
            elif p.kind == "end":
                times.append(round(p.time, 4))
            elif p.kind in ("tick", "attach"):
                times.append(round(p.time, 4))
                explicit_ticks.add(p.tick)
        # Hidden 1/8-beat ticks strictly between start.tick and end.tick
        t_start = s.start_point.tick
        t_end = s.end_point.tick
        gt = ((t_start // eighth_ticks) + 1) * eighth_ticks
        while gt < t_end:
            if gt not in explicit_ticks:
                times.append(round(converter.to_sec(gt), 4))
            gt += eighth_ticks

    times.sort()
    return times


def _build_density_bins(chart: ParsedChart, num_bins: int = 120) -> List[int]:
    t_end = max(1.0, chart.last_note_time)
    bins = [0] * num_bins
    for n in chart.taps:
        idx = min(num_bins - 1, max(0, int((n.time / t_end) * num_bins)))
        bins[idx] += 1
    for s in chart.slides:
        for p in s.points:
            if p.kind in ("start", "end", "tick", "attach"):
                idx = min(num_bins - 1, max(0, int((p.time / t_end) * num_bins)))
                bins[idx] += 1
    return bins


def _build_touch_segments(chart: ParsedChart, cfg: AppConfig) -> List[Dict[str, Any]]:
    """Convert the 10-finger NativeTouchPlan into compact per-finger trajectory segments."""
    plan = build_native_touch_plan(chart, cfg)
    span = max(0.05, cfg.lane_right - cfg.lane_left)
    active: Dict[int, List[List[float]]] = {}
    segments: List[Dict[str, Any]] = []

    def _x_to_lane(nx: float) -> float:
        return round(((nx - cfg.lane_left) / span) * 12.0, 3)

    for batch in plan.batches:
        for op in batch.ops:
            fid = int(op.finger_id)
            t = round(op.time_s, 4)
            lf = _x_to_lane(op.norm_x)
            ny = round(op.norm_y, 3)
            ph = int(op.phase)

            if ph == PHASE_BEGAN:
                if fid in active and active[fid]:
                    pts = active[fid]
                    segments.append({"f": fid, "t0": pts[0][0], "t1": pts[-1][0], "pts": pts})
                active[fid] = [[t, lf, ny, ph]]
            elif ph in (PHASE_ENDED, PHASE_CANCELLED):
                pts = active.pop(fid, None)
                if pts is None:
                    pts = [[t, lf, ny, ph]]
                else:
                    pts.append([t, lf, ny, ph])
                segments.append({"f": fid, "t0": pts[0][0], "t1": pts[-1][0], "pts": pts})
            else:
                pts = active.get(fid)
                if pts is None:
                    active[fid] = [[t, lf, ny, ph]]
                else:
                    # Deduplicate stationary keepalive heartbeats to keep JSON compact
                    prev = pts[-1]
                    if abs(prev[1] - lf) < 0.04 and abs(prev[2] - ny) < 0.008 and (t - prev[0]) < 0.08:
                        continue
                    pts.append([t, lf, ny, ph])

    for fid, pts in active.items():
        if pts:
            segments.append({"f": fid, "t0": pts[0][0], "t1": pts[-1][0], "pts": pts})

    segments.sort(key=lambda seg: (seg["t0"], seg["f"]))
    return segments


def build_chart_sim_payload(
    sus_path: Path,
    music_id: int,
    difficulty: str,
    title: str = "",
    title_zh: str = "",
    composer: str = "",
    level: int = 0,
    is_plus: bool = False,
    level_label: str = "",
    cfg: Optional[AppConfig] = None,
    include_touches: bool = False,
) -> Dict[str, Any]:
    """Build a complete chart-simulator payload from a local SUS chart file."""
    raw_text = sus_path.read_text(encoding="utf-8", errors="ignore")
    chart = parse_sus(raw_text)
    converter = _TickToTime(chart.ticks_per_beat, chart.bpm_changes, chart.wave_offset)
    st_mapper = ScaledTimeMapper(converter, chart.time_scale_changes)

    measures, guides = _extract_measures_and_guides(raw_text, chart, converter, st_mapper)

    # Compact tap list: [time_s, scaled_time_s, lane, width, flags(1=crit,2=trace), flick(0/1/2/3)]
    taps_out: List[List[float]] = []
    for n in chart.taps:
        flags = (1 if n.critical else 0) | (2 if n.trace else 0)
        fl = _FLICK_CODE.get(n.flick or "", 0)
        taps_out.append(
            [
                round(n.time, 4),
                round(st_mapper.to_scaled(n.time), 4),
                n.lane,
                n.width,
                flags,
                fl,
            ]
        )

    # Compact slide list
    slides_out: List[Dict[str, Any]] = []
    for s in chart.slides:
        pts_out: List[List[float]] = []
        for p in s.points:
            if p.kind == "attach":
                al, ar = s.bounds_at(p.time)
                lane_val: float = round(al, 3)
                width_val: float = round(max(0.5, ar - al), 3)
            else:
                lane_val = p.lane
                width_val = p.width
            flags = (1 if p.critical else 0) | (2 if p.trace else 0)
            fl = _FLICK_CODE.get(p.flick or "", 0)
            pts_out.append(
                [
                    round(p.time, 4),
                    round(st_mapper.to_scaled(p.time), 4),
                    lane_val,
                    width_val,
                    _KIND_CODE.get(p.kind, 3),
                    _EASE_CODE.get(p.ease, 0),
                    flags,
                    fl,
                ]
            )
        slides_out.append(
            {
                "c": 1 if s.critical else 0,
                "t0": round(s.start_time, 4),
                "t1": round(s.end_time, 4),
                "pts": pts_out,
            }
        )

    bpm_out: List[List[float]] = []
    if chart.bpm_changes:
        for tk, bpm in chart.bpm_changes:
            sec = round(converter.to_sec(tk), 4)
            if bpm_out and abs(bpm_out[-1][0] - sec) < 1e-4:
                bpm_out[-1][1] = round(bpm, 2)
            else:
                bpm_out.append([sec, round(bpm, 2)])
    else:
        bpm_out.append([0.0, 120.0])

    combo_times = _build_combo_times(chart, converter)
    duration_s = round(max(1.0, chart.last_note_time + 1.2), 3)

    resolved_level_label = level_label or (
        f"{level}+" if level and is_plus else (str(level) if level else "")
    )

    payload: Dict[str, Any] = {
        "ok": True,
        "music_id": music_id,
        "difficulty": difficulty.lower(),
        "title": title or chart.title or f"Music {music_id}",
        "title_zh": title_zh,
        "composer": composer,
        "level": level,
        "is_plus": bool(is_plus),
        "level_label": resolved_level_label,
        "first_note_s": round(chart.first_note_time, 4),
        "last_note_s": round(chart.last_note_time, 4),
        "duration_s": duration_s,
        "max_combo": len(combo_times),
        "summary": chart.summary(),
        "bpm_changes": bpm_out,
        "time_scales": st_mapper.serialize(),
        "measures": measures,
        "taps": taps_out,
        "slides": slides_out,
        "guides": guides,
        "combo_times": combo_times,
        "density_bins": _build_density_bins(chart, 120),
    }

    if include_touches and cfg is not None:
        payload["touch_segments"] = _build_touch_segments(chart, cfg)

    return payload
