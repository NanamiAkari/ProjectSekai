"""End-to-end tests and 120Hz offline replay verification against real JP charts."""
from __future__ import annotations

import plistlib
import tempfile
import time
import unittest
from pathlib import Path

from src.catalog import MusicCatalog
from src.config import AppConfig
from src.contact_plan import build_contact_plan, simulate_plan
from src.input_driver import PlaybackRunner
from src.native_touch import build_native_touch_plan
from src.playmap_gen import KEY_BY_NAME, build_playmap_dict, export_playmap
from src.sus_parser import parse_sus, parse_sus_file
from src.sync_detector import (
    PJSK_NOTE_EDGE_H,
    PJSK_VANISH_Y,
    _ScreenSampler,
    compute_adjusted_watch_y,
)


SYNTHETIC_SUS = """
#TITLE "Synthetic Verification"
#WAVEOFFSET 0
#REQUEST "ticks_per_beat 480"
#00002: 4
#BPM01: 120
#BPM02: 240
#00008: 01000200
#00112:12002200
#00152:00003200
#00116:53000000
#00134a:12000000
#00154:22000000
#00238a:00002200
#00258:00004200
#00292b:14000000
#00392b:24000000
"""


class TestPjskEngine(unittest.TestCase):
    def test_synthetic_sus_and_simulation(self) -> None:
        chart = parse_sus(SYNTHETIC_SUS)
        self.assertEqual(chart.guide_count, 1)
        self.assertEqual(len(chart.slides), 1)
        # Sorted by (tick, lane): [0]=beat0 lane0 Tap, [1]=beat0 lane4 Trace, [2]=beat2 lane0 Crit Left-Flick
        self.assertEqual(len(chart.taps), 3)
        self.assertTrue(chart.taps[1].trace)
        self.assertEqual(chart.taps[2].flick, "left")
        self.assertTrue(chart.taps[2].critical)
        self.assertEqual(chart.slides[0].start_point.ease, "in")
        self.assertEqual(chart.slides[0].end_point.flick, "right")

        cfg = AppConfig()
        plan = build_contact_plan(chart, cfg)
        report = simulate_plan(chart, plan, cfg)
        self.assertTrue(report.is_clean, report.format_summary())

    def test_playmap_generation_valid_plist(self) -> None:
        cfg = AppConfig()
        data = build_playmap_dict(cfg)
        self.assertEqual(data["bundleIdentifier"], "com.sega.pjsekai")
        self.assertEqual(data["version"], "2.0.0")
        self.assertEqual(len(data["buttonModels"]), 12)
        self.assertEqual(len(data["joystickModel"]), 12)
        for j in data["joystickModel"]:
            self.assertEqual(j["mode"], 1)  # FLOATING
            self.assertEqual(j["keyName"], "Keyboard")

        with tempfile.TemporaryDirectory() as td:
            p = export_playmap(cfg, Path(td) / "test.playmap")
            with p.open("rb") as fp:
                loaded = plistlib.load(fp)
            self.assertEqual(len(loaded["buttonModels"]), 12)

        # Ensure all 48+ mapped keys have distinct macOS CGKeyCodes
        used_cg = set()
        for b in data["buttonModels"]:
            spec = KEY_BY_NAME[b["keyName"]]
            self.assertNotIn(spec.cg_code, used_cg)
            used_cg.add(spec.cg_code)

    def test_dry_run_clock_precision(self) -> None:
        chart = parse_sus(SYNTHETIC_SUS)
        cfg = AppConfig()
        plan = build_contact_plan(chart, cfg)
        # Compress plan timestamps into 0.25s for fast timing jitter test
        t0 = plan.events[0].time_s
        for ev in plan.events:
            ev.time_s = (ev.time_s - t0) * 0.05
        runner = PlaybackRunner()
        start_ns = time.perf_counter_ns() + 20_000_000
        dispatched, max_jitter = runner.execute_plan(
            plan, anchor_perf_ns=start_ns, chart_time_at_anchor=0.0, lead_ms=0.0, dry_run=True
        )
        self.assertEqual(dispatched, len(plan.events))
        self.assertLess(max_jitter, 5.0, f"Clock jitter too high: {max_jitter:.2f}ms")

    def test_real_jp_charts_120hz_replay(self) -> None:
        cat = MusicCatalog()
        cat.load()
        cfg = AppConfig()
        # Verify Tell Your World MASTER, Kaiju ni Naritai APPEND LV38 (from user screenshot), and one more
        targets = [
            (1, "master"),
            (1, "append"),
            (671, "append"),
        ]
        for mid, diff in targets:
            sus_path = cat.fetch_sus(mid, diff)
            chart = parse_sus_file(sus_path)
            plan = build_contact_plan(chart, cfg)
            report = simulate_plan(chart, plan, cfg)
            print(f"\n--- [{mid}] {cat.musics[mid].title} ({diff.upper()}) ---")
            print(report.format_summary())
            # Expect >= 99.5% coverage on even LV38 APPEND boss charts
            tap_rate = report.taps_hit / max(1, report.taps_total)
            flick_rate = report.flicks_hit / max(1, report.flicks_total)
            slide_rate = report.slide_frames_ok / max(1, report.slide_frames_total)
            self.assertGreaterEqual(tap_rate, 0.995, report.format_summary())
            self.assertGreaterEqual(flick_rate, 0.99, report.format_summary())
            self.assertGreaterEqual(slide_rate, 0.995, report.format_summary())

    def test_native_touch_plan_real_charts(self) -> None:
        cat = MusicCatalog()
        cat.load()
        cfg = AppConfig()
        for mid, diff in [
            (1, "master"),
            (131, "master"),
            (186, "master"),
            (250, "master"),
            (449, "append"),
            (668, "append"),
            (669, "master"),
            (671, "master"),
            (671, "append"),
            (745, "append"),
            (755, "master"),
            (755, "append"),
            (793, "master"),
            (813, "append"),
            (814, "master"),
            (814, "append"),
        ]:
            sus_path = cat.fetch_sus(mid, diff)
            chart = parse_sus_file(sus_path)
            nplan = build_native_touch_plan(chart, cfg)
            self.assertEqual(len(nplan.warnings), 0, f"[{mid} {diff}] warnings: {nplan.warnings[:5]}")
            self.assertLessEqual(nplan.max_simultaneous_fingers, 10)
            self.assertGreater(len(nplan.batches), 0)
            # Invariant: every judged SlideStartNote must land strictly inside its own [lane, lane+width]
            span = cfg.lane_right - cfg.lane_left
            slide_map = {s.note_id: s for s in chart.slides}
            for b in nplan.batches:
                for op in b.ops:
                    if op.phase == 0 and op.kind == "slide_start" and op.note_id in slide_map:
                        s = slide_map[op.note_id]
                        if s.start_point.kind != "ignore" and not s.start_point.trace:
                            lf = ((op.norm_x - cfg.lane_left) / span) * 12.0
                            l0 = float(s.start_point.lane)
                            r0 = float(s.start_point.lane + s.start_point.width)
                            self.assertGreaterEqual(lf, l0 - 0.01, f"[{mid} {diff}] slide#{s.note_id} start outside left")
                            self.assertLessEqual(lf, r0 + 0.01, f"[{mid} {diff}] slide#{s.note_id} start outside right")

        # Verify zero trace/guard PHASE_BEGAN steals AND zero same-frame BEGAN->MOVED (<22ms)
        # fold steals on 370 MASTER, 814 MASTER, 814 APPEND, and 186 MASTER
        for mid, diff in [(370, "master"), (814, "master"), (814, "append"), (186, "master")]:
            chart_c = parse_sus_file(cat.fetch_sus(mid, diff))
            nplan_c = build_native_touch_plan(chart_c, cfg)
            began_targets = []
            for n in chart_c.taps:
                if not n.trace:
                    began_targets.append((n.time, float(n.lane) - 1.55, float(n.lane + n.width) + 1.55))
            for s in chart_c.slides:
                if s.start_point.kind != "ignore" and not s.start_point.trace:
                    began_targets.append(
                        (
                            s.start_point.time,
                            float(s.start_point.lane) - 1.55,
                            float(s.start_point.lane + s.start_point.width) + 1.55,
                        )
                    )
            span = cfg.lane_right - cfg.lane_left
            steals = 0
            fold_steals = 0
            last_unconsumed: dict[int, float] = {}
            for b in nplan_c.batches:
                for op in b.ops:
                    lf = ((op.norm_x - cfg.lane_left) / span) * 12.0
                    if op.phase == 0:
                        if op.kind in ("trace_began", "slide_guard_start"):
                            last_unconsumed[op.finger_id] = op.time_s
                            for tt, tl, tr in began_targets:
                                if 0.008 <= (tt - op.time_s) <= 0.168 and tl <= lf <= tr:
                                    steals += 1
                                    break
                        else:
                            last_unconsumed.pop(op.finger_id, None)
                    elif op.phase == 1 and op.finger_id in last_unconsumed:
                        if (op.time_s - last_unconsumed[op.finger_id]) <= 0.035:
                            for tt, tl, tr in began_targets:
                                if 0.008 <= (tt - op.time_s) <= 0.168 and tl <= lf <= tr:
                                    fold_steals += 1
                                    break
                    elif op.phase == 3:
                        last_unconsumed.pop(op.finger_id, None)
            self.assertEqual(steals, 0, f"[{mid} {diff}] has {steals} trace/guard PHASE_BEGAN steals!")
            self.assertEqual(fold_steals, 0, f"[{mid} {diff}] has {fold_steals} same-frame BEGAN->MOVED fold steals!")

    def test_seven_chart_root_cause_regressions(self) -> None:
        """Regression suite locking in all root causes found across 7 real-device Lv.34-37 tests."""
        cat = MusicCatalog()
        cat.load()
        cfg = AppConfig()
        span = cfg.lane_right - cfg.lane_left
        focus = [
            (248, "master"),
            (250, "master"),
            (285, "master"),
            (396, "append"),
            (487, "master"),
            (499, "append"),
            (503, "append"),
            (543, "append"),
            (555, "append"),
            (647, "master"),
            (668, "master"),
            (668, "append"),
            (669, "master"),
            (671, "master"),
            (676, "append"),
            (697, "master"),
            (745, "append"),
            (755, "master"),
            (755, "append"),
            (766, "master"),
            (793, "master"),
            (813, "append"),
            (814, "append"),
        ]
        for mid, diff in focus:
            chart = parse_sus_file(cat.fetch_sus(mid, diff))
            plan = build_native_touch_plan(chart, cfg)
            self.assertEqual(len(plan.warnings), 0, f"[{mid} {diff}] warnings: {plan.warnings}")
            self.assertLessEqual(plan.max_simultaneous_fingers, 10)

            # 1. Build ±1.85 lane began_targets (empirically proven d=1.70 steals, d=1.92 safe)
            began_targets = []
            for n in chart.taps:
                if not n.trace:
                    began_targets.append((n.time, float(n.lane) - 1.85, float(n.lane + n.width) + 1.85))
            for s in chart.slides:
                if s.start_point.kind != "ignore" and not s.start_point.trace:
                    began_targets.append(
                        (
                            s.start_point.time,
                            float(s.start_point.lane) - 1.85,
                            float(s.start_point.lane + s.start_point.width) + 1.85,
                        )
                    )

            uncons_slide_ids = {s.note_id for s in chart.slides if s.start_point.kind == "ignore" or s.start_point.trace}
            unc_began_steals = 0
            guard_mov_steals = 0
            active_guards: dict[int, float] = {}
            finger_segs: dict[int, list[tuple[float, float, float]]] = {}
            open_f: dict[int, list[tuple[float, float]]] = {}

            for b in plan.batches:
                for op in b.ops:
                    lf = ((op.norm_x - cfg.lane_left) / span) * 12.0
                    if op.phase == 0:
                        open_f[op.finger_id] = [(op.time_s, lf)]
                        if op.kind in ("trace_began", "slide_guard_start") or (
                            op.kind == "slide_start" and op.note_id in uncons_slide_ids
                        ):
                            for tt, tl, tr in began_targets:
                                if 0.008 <= (tt - op.time_s) <= 0.168 and tl <= lf <= tr:
                                    unc_began_steals += 1
                                    break
                        if op.kind == "slide_guard_start":
                            active_guards[op.finger_id] = op.time_s
                        else:
                            active_guards.pop(op.finger_id, None)
                    elif op.phase == 1:
                        if op.finger_id in open_f:
                            open_f[op.finger_id].append((op.time_s, lf))
                        if op.finger_id in active_guards and (op.time_s - active_guards[op.finger_id]) <= 0.160:
                            for tt, tl, tr in began_targets:
                                if 0.008 <= (tt - op.time_s) <= 0.168 and tl <= lf <= tr:
                                    guard_mov_steals += 1
                                    break
                    elif op.phase == 3:
                        pts = open_f.pop(op.finger_id, [])
                        pts.append((op.time_s, lf))
                        if len(pts) >= 2:
                            finger_segs.setdefault(op.finger_id, []).append((pts[0][0], pts[-1][0], pts))
                        active_guards.pop(op.finger_id, None)

            self.assertEqual(unc_began_steals, 0, f"[{mid} {diff}] had {unc_began_steals} unconsumed BEGAN steals")
            self.assertEqual(guard_mov_steals, 0, f"[{mid} {diff}] had {guard_mov_steals} guard MOVED Tap steals")

            # 1b. Verify ZERO non-primary early SlideEndNote release steals (e.g. 0248_master M34/M35
            #     4x 161ms chained relays all ending on [4,8] where a 0.36s cap previously dropped
            #     slide_guard_end & tap_end at -111.9ms / -85.9ms inside the 4th slide's tail window!)
            normal_ends = []
            for s in chart.slides:
                ep = s.end_point
                if ep.kind != "ignore" and not ep.trace and ep.flick not in ("up", "left", "right"):
                    el_e, er_e = s.bounds_at(s.end_time)
                    normal_ends.append((s.end_time, el_e - 1.25, er_e + 1.25))
            early_end_steals = 0
            for b in plan.batches:
                for op in b.ops:
                    if op.phase == 3 and op.kind in ("tap_end", "trace_end", "flick_end", "slide_guard_end"):
                        lf = ((op.norm_x - cfg.lane_left) / span) * 12.0
                        for et, el_e, er_e in normal_ends:
                            if 0.006 <= (et - op.time_s) <= 0.125 and el_e <= lf <= er_e:
                                early_end_steals += 1
                                break
            self.assertEqual(early_end_steals, 0, f"[{mid} {diff}] had {early_end_steals} early SlideEnd release steals")

            # 2. Verify every pure Trace (including ignore-end seam Traces) is genuinely covered at [t, t+4ms]
            def _finger_covers(t_q: float, l_min: float, l_max: float) -> bool:
                for segs in finger_segs.values():
                    for t_a, t_b, pts in segs:
                        if t_a <= t_q + 0.002 and t_b >= t_q + 0.004:
                            # Linear interp lane at t_q (clamp to start/end within the ±2ms boundary)
                            lq = pts[0][1] if t_q <= pts[0][0] else pts[-1][1]
                            for i in range(len(pts) - 1):
                                if pts[i][0] <= t_q <= pts[i + 1][0]:
                                    dt_s = pts[i + 1][0] - pts[i][0]
                                    f = (t_q - pts[i][0]) / dt_s if dt_s > 1e-6 else 0.0
                                    lq = pts[i][1] + (pts[i + 1][1] - pts[i][1]) * f
                                    break
                            if l_min <= lq <= l_max:
                                return True
                return False

            uncov_tr = 0
            for n in chart.taps:
                if n.trace and not n.flick:
                    if not _finger_covers(n.time, float(n.lane) - 0.85, float(n.lane + n.width) + 0.85):
                        uncov_tr += 1
            self.assertEqual(uncov_tr, 0, f"[{mid} {diff}] had {uncov_tr} uncovered pure/seam Traces")

            # 2b. Verify EVERY non-trace TapNote emits a real PHASE_BEGAN at its exact timestamp
            #     (prevents silent sweep_chain drop bugs like 0499_append TAP#562 @ 66.000s!).
            missing_taps = []
            for n in chart.taps:
                if not n.trace and n.flick is None:
                    has_began = any(
                        abs(pts[0][0] - n.time) <= 0.015
                        and (float(n.lane) - 0.85) <= pts[0][1] <= (float(n.lane + n.width) + 0.85)
                        for segs in finger_segs.values()
                        for _ta, _tb, pts in segs
                    )
                    if not has_began:
                        missing_taps.append((n.note_id, round(n.time, 4), n.lane, n.width))
            self.assertEqual(missing_taps, [], f"[{mid} {diff}] dropped non-trace Taps: {missing_taps}")
            # 3. Verify 0755_master TAP#374 merges cleanly into ignore-start SL#1590
            if mid == 755 and diff == "master":
                has_merged = any(
                    op.phase == 0 and op.kind == "tap_slide_start" and op.note_id == 374
                    for b in plan.batches
                    for op in b.ops
                )
                self.assertTrue(has_merged, "[755 master] TAP#374 should merge onto ignore-start SL#1590")

            # 4. Verify 0671_master SL#1224 + SL#1164 simultaneous SlideEndFlick clean separation
            if mid == 671 and diff == "master":
                sl1224_ops = [
                    (op.time_s, ((op.norm_x - cfg.lane_left) / span) * 12.0, op.kind)
                    for b in plan.batches
                    for op in b.ops
                    if op.note_id == 1224 and 116.55 <= op.time_s <= 116.76
                ]
                flick_ops = [o for o in sl1224_ops if "flick" in o[2]]
                self.assertGreaterEqual(len(flick_ops), 2)
                # Flick must start strictly left of SL#1164 [7..12] with >= 1.80 lane clearance
                self.assertLessEqual(flick_ops[0][1], 5.20, f"SL#1224 flick too close to SL#1164: {flick_ops[0]}")
                # Pre-flick ramp must stay sub-flick (no sudden >1.5 lane single-step jump)
                move_ops = [o for o in sl1224_ops if o[2] == "slide_move"]
                for (t_a, l_a, _), (t_b, l_b, _) in zip(move_ops, move_ops[1:]):
                    self.assertLessEqual(abs(l_b - l_a), 1.0, f"SL#1224 sudden pre-flick jump: {l_a:.2f}->{l_b:.2f}")

            # 5. Verify EVERY flick touch (including single-step flicks like 0669_master SL#731..849)
            #    keeps >= 18ms (> 1 full 60fps Unity frame) between MOVED#1 and PHASE_ENDED so Unity
            #    never collapses MOVED + ENDED into the same frame and wipes deltaPosition to (0, 0).
            by_fid: dict[int, list] = {}
            for b in plan.batches:
                for op in b.ops:
                    by_fid.setdefault(op.finger_id, []).append(op)
            short_flicks = []
            short_touches = []
            wrong_dir_flicks = []
            for fid_k, ops_k in by_fid.items():
                cur_t: list = []
                for op in ops_k:
                    if op.phase == 0:
                        cur_t = [op]
                    else:
                        cur_t.append(op)
                    if op.phase == 3:
                        if len(cur_t) >= 2 and (cur_t[-1].time_s - cur_t[0].time_s) < 0.018 - 1e-6:
                            short_touches.append((fid_k, cur_t[0].note_id, cur_t[0].kind, round((cur_t[-1].time_s - cur_t[0].time_s) * 1000, 1)))
                        f_moves = [o for o in cur_t if o.phase == 1 and "flick" in o.kind]
                        if f_moves:
                            dt_m1_end = cur_t[-1].time_s - f_moves[0].time_s
                            if dt_m1_end < 0.018 - 1e-6:
                                short_flicks.append((fid_k, f_moves[0].note_id, f_moves[0].kind, round(dt_m1_end * 1000, 1)))
                            if mid == 793 and diff == "master":
                                idx_m1 = cur_t.index(f_moves[0])
                                prev_op = cur_t[idx_m1 - 1]
                                dx_f = f_moves[0].norm_x - prev_op.norm_x
                                dy_f = f_moves[0].norm_y - prev_op.norm_y
                                if (
                                    ("left" in f_moves[0].kind and dx_f >= -0.005)
                                    or ("right" in f_moves[0].kind and dx_f <= 0.005)
                                    or ("up" in f_moves[0].kind and dy_f >= -0.005)
                                ):
                                    wrong_dir_flicks.append((fid_k, f_moves[0].note_id, f_moves[0].kind, round(dx_f, 4), round(dy_f, 4)))
                            if mid == 669 and diff == "master" and f_moves[0].note_id in (731, 780, 811, 849, 866):
                                # Every stacked 敷 Trace-Flick end must keep >= 18ms from final MOVED to ENDED
                                # AND <= 22ms from preceding slide_move to MOVED#1 (avoiding 37.5ms vr1 drop!)
                                idx_m1 = cur_t.index(f_moves[0])
                                prev_op = cur_t[idx_m1 - 1]
                                dt_prev = f_moves[0].time_s - prev_op.time_s
                                dt_last_end = cur_t[-1].time_s - f_moves[-1].time_s
                                self.assertLessEqual(
                                    dt_prev, 0.0225,
                                    f"[669 master] SL#{f_moves[0].note_id} stale pre-flick gap {dt_prev*1000:.1f}ms"
                                )
                                self.assertGreaterEqual(
                                    dt_last_end, 0.018 - 1e-6,
                                    f"[669 master] SL#{f_moves[0].note_id} last MOVED->ENDED too short {dt_last_end*1000:.1f}ms"
                                )
                        cur_t = []
            self.assertEqual(short_touches, [], f"[{mid} {diff}] has <18ms touches: {short_touches[:5]}")
            self.assertEqual(short_flicks, [], f"[{mid} {diff}] has <18ms MOVED->ENDED flicks: {short_flicks[:5]}")
            self.assertEqual(wrong_dir_flicks, [], f"[{mid} {diff}] has wrong-direction flicks: {wrong_dir_flicks[:5]}")

            # 5b. Verify EVERY flick MOVED step stays strictly inside PJSK's [0.65, 0.88] judge Y band,
            #     and that 0755_master TAP#1030 & 0668_master TAP#1240 (followed by overlapping Trace-Flicks)
            #     each emit 3 in-band flick steps (and 0755 TAP#1033 uses a fresh flick finger).
            oob_flick_y = [
                (op.time_s, op.finger_id, op.kind, op.note_id, round(op.norm_y, 3))
                for b in plan.batches
                for op in b.ops
                if op.phase == 1 and "flick" in op.kind and not (0.65 - 1e-6 <= op.norm_y <= 0.88 + 1e-6)
            ]
            self.assertEqual(oob_flick_y, [], f"[{mid} {diff}] flick MOVED escaped [0.65, 0.88]: {oob_flick_y[:5]}")
            if (mid, diff) == (755, "master"):
                m1030 = [op for b in plan.batches for op in b.ops if op.note_id == 1030 and op.phase == 1 and "flick" in op.kind]
                self.assertEqual(len(m1030), 3, f"[755 master] TAP#1030 expected 3 in-band flick steps, got {len(m1030)}")
                b1033 = [op for b in plan.batches for op in b.ops if op.note_id == 1033 and op.phase == 0]
                self.assertTrue(b1033, "[755 master] TAP#1033 should get a fresh BEGAN finger (not glued 159ms to TAP#1029)")
            if (mid, diff) == (668, "master"):
                m1240 = [op for b in plan.batches for op in b.ops if op.note_id == 1240 and op.phase == 1 and "flick" in op.kind]
                self.assertEqual(len(m1240), 3, f"[668 master] TAP#1240 expected 3 in-band flick steps, got {len(m1240)}")

            # 6. Verify 0766_master stacked Trace-Flick UP streams (63.84..64.09s 12x & 105.84..107.73s 84x)
            #    are handled as continuous moving-slide trace_flick_rub strictly inside judge Y [0.72, 0.87]
            #    with crisp 2D velocity >= 3.5 screen_H/s and zero stale pre-flick gaps, AND slow 1-rev
            #    V-curve SL#1091 tracks dead-center through its 56.591s hidden tick [4,8] (L ~ 6.0).
            if mid == 766 and diff == "master":
                import math as _m
                sl1091_mid = [
                    ((op.norm_x - cfg.lane_left) / span) * 12.0
                    for b in plan.batches
                    for op in b.ops
                    if op.note_id == 1091 and op.kind == "slide_move" and abs(op.time_s - 56.5909) <= 0.012
                ]
                self.assertTrue(sl1091_mid, "[766 master] SL#1091 missing mid-tick slide_move")
                self.assertTrue(
                    all(4.5 <= lf <= 7.5 for lf in sl1091_mid),
                    f"[766 master] SL#1091 mid-tick not centered inside [4,8]: {sl1091_mid}",
                )
                rub_ops_766 = [
                    op for b in plan.batches for op in b.ops if op.kind == "trace_flick_rub"
                ]
                self.assertGreaterEqual(len(rub_ops_766), 300)
                for fid_k, ops_k in by_fid.items():
                    for idx_o, op in enumerate(ops_k):
                        if op.phase == 1 and op.kind == "trace_flick_rub" and idx_o > 0:
                            prev_o = ops_k[idx_o - 1]
                            dt_o = op.time_s - prev_o.time_s
                            self.assertGreaterEqual(op.norm_y, 0.72)
                            self.assertLessEqual(op.norm_y, 0.87)
                            vr_o = _m.hypot((op.norm_x - prev_o.norm_x) * (16.0 / 9.0), op.norm_y - prev_o.norm_y) / max(1e-6, dt_o)
                            self.assertGreaterEqual(vr_o, 3.5, f"[766 master] slow rub step vr={vr_o:.2f} @ {op.time_s:.4f}s")
                        elif op.phase == 1 and "flick" in op.kind and "guard" not in op.kind and idx_o > 0:
                            prev_o = ops_k[idx_o - 1]
                            self.assertLessEqual(
                                op.time_s - prev_o.time_s, 0.025,
                                f"[766 master] stale pre-flick gap {(op.time_s - prev_o.time_s)*1000:.1f}ms on {op.kind} #{op.note_id}"
                            )

            # 7. Verify 0647_master (M34 #461), 0697_master (#785..#793), and 0487_master (118.1ms #787..#795)
            #    all use 2-finger anti-phase perimeter-aligned trace_flick_rub with crisp 1/2/3-step startup
            #    velocity >= 3.0 screen_H/s (no center-jump X-reversal dip to 1.51/s!).
            if (mid, diff) in ((647, "master"), (697, "master"), (487, "master")):
                import math as _m
                win_map = {
                    647: (49.30, 50.00),
                    697: (97.70, 98.10),
                    487: (114.70, 115.35),
                }
                wt0, wt1 = win_map[mid]
                rub_fids = sorted({
                    op.finger_id
                    for b in plan.batches
                    for op in b.ops
                    if wt0 <= op.time_s <= wt1 and op.kind == "trace_flick_rub"
                })
                self.assertGreaterEqual(
                    len(rub_fids), 2,
                    f"[{mid} {diff}] expected >= 2 anti-phase trace_flick_rub fingers in [{wt0},{wt1}], got {rub_fids}",
                )
                for rf in rub_fids:
                    r_ops = [
                        op for op in by_f_all[rf]
                        if wt0 - 0.04 <= op.time_s <= wt1 + 0.04
                        and op.kind in ("trace_began", "trace_flick_rub", "flick_end")
                    ] if (by_f_all := by_fid) else []
                    self.assertGreaterEqual(len(r_ops), 4)
                    for i_r in range(1, min(6, len(r_ops))):
                        if r_ops[i_r].phase != 1:
                            continue
                        for k_r in (1, 2, 3):
                            if i_r - k_r >= 0:
                                dt_r = r_ops[i_r].time_s - r_ops[i_r - k_r].time_s
                                dx_r = r_ops[i_r].norm_x - r_ops[i_r - k_r].norm_x
                                dy_r = r_ops[i_r].norm_y - r_ops[i_r - k_r].norm_y
                                vr_r = _m.hypot(dx_r * (16.0 / 9.0), dy_r) / max(1e-6, dt_r)
                                self.assertGreaterEqual(
                                    vr_r, 3.0,
                                    f"[{mid} {diff}] F{rf} startup k={k_r} low vr={vr_r:.2f} @ {r_ops[i_r].time_s:.4f}s",
                                )

            # 8. Verify 0668_append overlay SlideEndFlick UP slides (SL#1361 61.89..62.36s 16x TF,
            #    SL#1595 109.32..109.79s 31x TF @ 14.76ms) keep ALL Trace-Flicks inside continuous
            #    trace_flick_rub (0 amputated single-step flicks!) with vr1 >= 3.5 and 2-step vr2 >= 2.8.
            if (mid, diff) == (668, "append"):
                import math as _m
                by_nid_668: dict[int, list] = {}
                for b in plan.batches:
                    for op in b.ops:
                        by_nid_668.setdefault(op.note_id, []).append(op)
                ss_tfs = [
                    n.note_id
                    for n in chart.taps
                    if n.trace
                    and n.flick
                    and sum(1 for o in by_nid_668.get(n.note_id, []) if o.phase == 1) == 1
                    and any(o.kind.endswith("_began") for o in by_nid_668.get(n.note_id, []))
                ]
                self.assertEqual(ss_tfs, [], f"[668 append] amputated single-step Trace-Flicks: {ss_tfs}")
                for wt0, wt1, min_rf in ((61.88, 62.38, 2), (109.31, 109.81, 3)):
                    rfids = sorted({
                        op.finger_id
                        for b in plan.batches
                        for op in b.ops
                        if wt0 <= op.time_s <= wt1 and op.kind == "trace_flick_rub"
                    })
                    self.assertGreaterEqual(
                        len(rfids), min_rf,
                        f"[668 append] expected >= {min_rf} rub fingers in [{wt0},{wt1}], got {rfids}",
                    )
                    for rf in rfids:
                        rops = [
                            op for op in by_fid[rf]
                            if wt0 - 0.04 <= op.time_s <= wt1 + 0.04
                            and op.kind in ("trace_began", "trace_flick_rub")
                        ]
                        self.assertGreaterEqual(len(rops), 35)
                        for i_r in range(1, len(rops)):
                            if rops[i_r].phase != 1:
                                continue
                            for k_r, min_vr in ((1, 3.5), (2, 2.8)):
                                if i_r - k_r >= 0:
                                    dt_r = rops[i_r].time_s - rops[i_r - k_r].time_s
                                    dx_r = rops[i_r].norm_x - rops[i_r - k_r].norm_x
                                    dy_r = rops[i_r].norm_y - rops[i_r - k_r].norm_y
                                    vr_r = _m.hypot(dx_r * (16.0 / 9.0), dy_r) / max(1e-6, dt_r)
                                    self.assertGreaterEqual(
                                        vr_r, min_vr,
                                        f"[668 append] F{rf} k={k_r} low vr={vr_r:.2f} @ {rops[i_r].time_s:.4f}s",
                                    )

            # 9. Verify 0396_append (Tokyo Teddy Bear APPEND Lv.34):
            #    (a) All directional flicks (incl. shifted curve-flicks SL#953/#1094/#980/#1065)
            #        maintain clean 1-step AND 2-step 60fps-collapsed angles (no 94° UP / inverted FLICK GREAT).
            #    (b) All 8 square-wave zigzag slides (SL#1035/#962/#1059/#899/#996/#1080/#927/#1039)
            #        use motionless vib_pad anchors with 0 missed ticks across -25ms / 0ms / +25ms drift.
            if (mid, diff) == (396, "append"):
                import math as _m
                from src.native_touch import _analyze_human_slide_strategy
                for fid_k, ops_k in by_fid.items():
                    for idx_o, op in enumerate(ops_k):
                        if op.phase == 1 and "flick" in op.kind and "rub" not in op.kind and "guard" not in op.kind and idx_o > 0:
                            prev_o = ops_k[idx_o - 1]
                            ang1 = _m.degrees(_m.atan2(-(op.norm_y - prev_o.norm_y), (op.norm_x - prev_o.norm_x) * (16.0 / 9.0)))
                            if "_left" in op.kind:
                                self.assertGreater(ang1, 105.0, f"[396 append] 1-step left flick #{op.note_id} ang={ang1:.1f}°")
                            elif "_right" in op.kind:
                                self.assertLess(ang1, 75.0, f"[396 append] 1-step right flick #{op.note_id} ang={ang1:.1f}°")
                            if idx_o >= 2 and prev_o.phase == 1 and prev_o.kind == "slide_move" and (op.time_s - prev_o.time_s) <= 0.0167:
                                p2 = ops_k[idx_o - 2]
                                if p2.phase in (0, 1) and (op.time_s - p2.time_s) <= 0.030:
                                    ang2 = _m.degrees(_m.atan2(-(op.norm_y - p2.norm_y), (op.norm_x - p2.norm_x) * (16.0 / 9.0)))
                                    if "_left" in op.kind:
                                        self.assertGreater(ang2, 105.0, f"[396 append] 2-step left flick #{op.note_id} ang={ang2:.1f}°")
                                    elif "_right" in op.kind:
                                        self.assertLess(ang2, 75.0, f"[396 append] 2-step right flick #{op.note_id} ang={ang2:.1f}°")
                step_396 = max(1, chart.ticks_per_beat // 2)
                for nid_z in (1035, 962, 1059, 899, 996, 1080, 927, 1039):
                    s_z = next(x for x in chart.slides if x.note_id == nid_z)
                    st_z = _analyze_human_slide_strategy(s_z)
                    self.assertEqual(st_z.mode, "vib_pad", f"[396 append] SL#{nid_z} expected vib_pad, got {st_z.mode}")
                    sec_pt = (s_z.end_time - s_z.start_time) / max(1, s_z.end_point.tick - s_z.start_point.tick)
                    tk = (s_z.start_point.tick // step_396 + 1) * step_396
                    while tk < s_z.end_point.tick:
                        tt = s_z.start_time + (tk - s_z.start_point.tick) * sec_pt
                        lz, rz = s_z.bounds_at(tt)
                        for drift_s in (-0.025, 0.0, 0.025):
                            self.assertTrue(
                                _finger_covers(tt + drift_s, lz - 0.8, rz + 0.8),
                                f"[396 append] SL#{nid_z} missed tick @ {tt:.4f}s (drift={drift_s*1000:+.0f}ms)",
                            )
                        tk += step_396

            # 10. Verify 0555_append (Fusion APPEND Lv.34):
            #     (a) All 4-chord SlideEndFlick UPs @ 100.5319s & 105.6383s (plus SL#1136 @ 96.0638s)
            #         emit a fresh t1-6ms pre-anchor (pre_dt <= 9.5ms, vr1 >= 9.5/s, ft_end <= t1+39ms).
            #     (b) Fast curved SlideEndFlicks (SL#1086/#1038/#1138/#1141/#1142) track smoothly without
            #         width-expansion damping lag or >1.0L single-step pre-flick teleports.
            if (mid, diff) == (555, "append"):
                import math as _m
                for nid_ef in (1087, 1107, 1137, 1039, 1049, 1108, 1088, 1139, 1136):
                    s_ef = next(x for x in chart.slides if x.note_id == nid_ef)
                    ef_ops = [op for b in plan.batches for op in b.ops if op.note_id == nid_ef and "flick" in op.kind and "guard" not in op.kind]
                    self.assertTrue(ef_ops, f"[555 append] SL#{nid_ef} missing flick ops")
                    f_seq = [op for op in by_fid[ef_ops[0].finger_id] if s_ef.start_time - 0.01 <= op.time_s <= s_ef.end_time + 0.06]
                    idx1 = next(i for i, o in enumerate(f_seq) if o.note_id == nid_ef and "flick" in o.kind)
                    pre_dt = f_seq[idx1].time_s - f_seq[idx1 - 1].time_s
                    vr1 = _m.hypot((f_seq[idx1].norm_x - f_seq[idx1 - 1].norm_x) * (16.0 / 9.0), f_seq[idx1].norm_y - f_seq[idx1 - 1].norm_y) / max(1e-6, pre_dt)
                    end_op = next(o for o in f_seq if o.phase == 3 and o.note_id == nid_ef)
                    self.assertLessEqual(pre_dt, 0.0095, f"[555 append] SL#{nid_ef} stale pre_dt={pre_dt*1000:.1f}ms")
                    self.assertGreaterEqual(vr1, 9.5, f"[555 append] SL#{nid_ef} weak vr1={vr1:.2f}/s")
                    self.assertLessEqual(end_op.time_s - s_ef.end_time, 0.039, f"[555 append] SL#{nid_ef} late ft_end=+{(end_op.time_s - s_ef.end_time)*1000:.1f}ms")
                for nid_c in (1086, 1038, 1138, 1141, 1142):
                    s_c = next(x for x in chart.slides if x.note_id == nid_c)
                    ef_ops = [op for b in plan.batches for op in b.ops if op.note_id == nid_c and "flick" in op.kind and "guard" not in op.kind]
                    f_seq = [op for op in by_fid[ef_ops[0].finger_id] if s_c.end_time - 0.04 <= op.time_s <= s_c.end_time + 0.05]
                    idx1 = next(i for i, o in enumerate(f_seq) if o.note_id == nid_c and "flick" in o.kind)
                    for j in range(1, idx1):
                        dl_j = abs(f_seq[j].norm_x - f_seq[j - 1].norm_x) / span * 12.0
                        self.assertLessEqual(dl_j, 1.0, f"[555 append] SL#{nid_c} pre-flick jump {dl_j:.2f}L @ {f_seq[j].time_s:.4f}s")

            # 11. Verify 0503_append (Cho Saishuu Kichiku Imouto APPEND M29-M30 33.75..34.29s):
            #     Both 8-note critical Trace-Flick RIGHT staircases (#312..#320 and #321..#329) use
            #     2-finger phase-staggered continuous directional sweeps (`trace_flick_sweep_right`)
            #     with crisp 1-step & 2-step velocity >= 3.0/s, strict right angle [-15°, 65°],
            #     and zero flattened/reversed standalone flicks (previously #315 collapsed to 78.8°).
            if (mid, diff) == (503, "append"):
                import math as _m
                for wt0, wt1 in ((33.74, 34.005), (34.035, 34.31)):
                    sw_fids = sorted({
                        op.finger_id
                        for b in plan.batches
                        for op in b.ops
                        if wt0 <= op.time_s <= wt1 and op.kind == "trace_flick_sweep_right"
                    })
                    self.assertEqual(
                        len(sw_fids), 2,
                        f"[503 append] expected 2 directional sweep fingers in [{wt0},{wt1}], got {sw_fids}",
                    )
                    for sf in sw_fids:
                        sops = [
                            op for op in by_fid[sf]
                            if wt0 - 0.03 <= op.time_s <= wt1 + 0.03
                            and op.kind in ("trace_began", "trace_flick_sweep_right")
                        ]
                        self.assertGreaterEqual(len(sops), 20)
                        for i_s in range(1, len(sops)):
                            if sops[i_s].phase != 1:
                                continue
                            for k_s in (1, 2):
                                if i_s - k_s >= 0:
                                    dt_s = sops[i_s].time_s - sops[i_s - k_s].time_s
                                    dx_s = (sops[i_s].norm_x - sops[i_s - k_s].norm_x) * (16.0 / 9.0)
                                    dy_s = -(sops[i_s].norm_y - sops[i_s - k_s].norm_y)
                                    vr_s = _m.hypot(dx_s, dy_s) / max(1e-6, dt_s)
                                    ang_s = _m.degrees(_m.atan2(dy_s, dx_s))
                                    self.assertGreaterEqual(
                                        vr_s, 3.0,
                                        f"[503 append] F{sf} k={k_s} low vr={vr_s:.2f} @ {sops[i_s].time_s:.4f}s",
                                    )
                                    self.assertTrue(
                                        -15.0 <= ang_s <= 65.0,
                                        f"[503 append] F{sf} k={k_s} bad right angle={ang_s:.1f}° @ {sops[i_s].time_s:.4f}s",
                                    )
                # Also verify M58-M60 SL#1407 [5..9]->[5..7] @ 68.5714s (adjacent to SL#1326 [7..12])
                # and SL#1327 [4..8] @ 90.2857s: both glide smoothly inside [el, er] well clear of
                # their simultaneous SlideEndFlick neighbors with zero pre-flick guard teleports!
                for nid_ef, lo_ef, hi_ef, max_pre_vr in (
                    (1407, 5.05, 5.60, 2.0),
                    (1326, 8.50, 11.75, 2.0),
                    (1327, 4.20, 7.80, 3.0),
                ):
                    ef_list = [
                        op for b in plan.batches for op in b.ops
                        if op.note_id == nid_ef and op.phase == 1 and op.kind.startswith("slide_flick_")
                    ]
                    self.assertTrue(ef_list, f"[503 append] SL#{nid_ef} missing primary slide_flick")
                    f_ops = by_fid[ef_list[0].finger_id]
                    idx_f = f_ops.index(ef_list[0])
                    prev_l = ((f_ops[idx_f - 1].norm_x - cfg.lane_left) / span) * 12.0
                    self.assertTrue(
                        lo_ef <= prev_l <= hi_ef,
                        f"[503 append] SL#{nid_ef} flick start L={prev_l:.2f} outside [{lo_ef}, {hi_ef}]",
                    )
                    if nid_ef == 1407:
                        for fid_g, g_ops in by_fid.items():
                            g1407 = [o for o in g_ops if o.note_id == 1407 and o.kind == "slide_guard_move" and 68.40 <= o.time_s <= 68.575]
                            for gi in range(1, len(g1407)):
                                dt_g = g1407[gi].time_s - g1407[gi - 1].time_s
                                dx_g = (g1407[gi].norm_x - g1407[gi - 1].norm_x) * (16.0 / 9.0)
                                dy_g = g1407[gi].norm_y - g1407[gi - 1].norm_y
                                vr_g = _m.hypot(dx_g, dy_g) / max(1e-6, dt_g)
                                self.assertLessEqual(
                                    vr_g, max_pre_vr,
                                    f"[503 append] SL#1407 F{fid_g} guard pre-flick jump vr={vr_g:.2f} @ {g1407[gi].time_s:.4f}s",
                                )

            # 12. Verify 0499_append (Konton Boogie APPEND Lv.33 M51.5-M53.5 65.05..68.25s):
            #     (a) M51.5 25x Critical Trace-Flick UP @ 13.16ms (#532..#556) uses 3-finger rub.
            #     (b) M52.25 TAP#562 @ 66.000s [0..5] sweeps cohesively through #563->#564->#565
            #         on one finger (not ripped apart by 316ms-stale #561 or starved by round-robin
            #         short slides SL#1187..#1198, which previously caused 1 MISS at Combo 0914!).
            if (mid, diff) == (499, "append"):
                rub_499 = {
                    op.finger_id
                    for b in plan.batches
                    for op in b.ops
                    if 65.03 <= op.time_s <= 65.40 and op.kind == "trace_flick_rub"
                }
                self.assertGreaterEqual(len(rub_499), 3, f"[499 append] expected 3 rub fingers on #532..#556, got {rub_499}")
                ops_562 = [
                    op for b in plan.batches for op in b.ops
                    if op.note_id == 562 and op.phase == 0 and op.kind == "tap"
                ]
                self.assertEqual(len(ops_562), 1, f"[499 append] TAP#562 missing PHASE_BEGAN: {ops_562}")
                fid_562 = ops_562[0].finger_id
                phrase_nids = {
                    op.note_id
                    for op in by_fid[fid_562]
                    if 65.99 <= op.time_s <= 66.12
                }
                self.assertTrue(
                    {562, 563, 564, 565}.issubset(phrase_nids),
                    f"[499 append] TAP#562..#565 should stay on F{fid_562}, got {phrase_nids}",
                )
                sl_fids_499 = {
                    op.finger_id
                    for b in plan.batches
                    for op in b.ops
                    if op.phase == 0 and op.kind == "slide_start" and 1187 <= op.note_id <= 1198
                }
                self.assertLessEqual(
                    len(sl_fids_499), 3,
                    f"[499 append] sequential slides SL#1187..#1198 fragmented across {sl_fids_499}",
                )

            # 13. Verify 0543_append (Seimeisei Syndrome APPEND Lv.37 @ 81.7333s, Combo 1401 2 MISS):
            #     SL#1728 [0..3] and SL#1698 [9..12] end with 1-tick ignore tails at 81.7339s (+0.56ms
            #     after their final hidden 1/8-beat tick at 81.7333s inside a #TIL 10000x warp).
            #     Previously t1 - 4ms released both fingers at 81.7299s (-3.4ms early -> 2 MISS!).
            #     Both must now hold >= +20ms past 81.7333s so -20ms / 0ms / +20ms drift all hit 100%.
            if (mid, diff) == (543, "append"):
                from src.sus_parser import _TickToTime
                conv_543 = _TickToTime(chart.ticks_per_beat, chart.bpm_changes, chart.wave_offset)
                step_543 = max(1, chart.ticks_per_beat // 2)
                for s_543 in chart.slides:
                    t_checks = []
                    for pt in s_543.points[1:-1]:
                        if pt.kind in ("tick", "attach"):
                            t_checks.append((pt.time, *s_543.bounds_at(pt.time)))
                    gt_543 = ((s_543.start_point.tick // step_543) + 1) * step_543
                    while gt_543 < s_543.end_point.tick:
                        th_543 = conv_543.to_sec(gt_543)
                        t_checks.append((th_543, *s_543.bounds_at(th_543)))
                        gt_543 += step_543
                    for tq, lq, rq in t_checks:
                        for drift_s in (-0.020, 0.0, 0.020):
                            self.assertTrue(
                                _finger_covers(tq + drift_s, lq - 1.0, rq + 1.0),
                                f"[543 append] SL#{s_543.note_id} missed tick @ {tq:.4f}s (drift={drift_s*1000:+.0f}ms)",
                            )

            # 14. Verify 0755_append (Hatsune Kyousoukyoku APPEND Lv.37+ M117 127.63..128.45s,
            #     Combo 2198 1 MISS): SL#1974 and SL#2008 sweep 10 lanes in 66.5ms (150 lanes/s)
            #     at 2-lane width right across 127.977..128.114s.
            #     (a) Primary finger F0 must NOT be thrown outside [0, 2.05] to L=2.74 at 128.036s
            #         by _human_slide_lane false-zigzag detection.
            #     (b) Both SL#1974 and SL#2008 must receive lead+lag Phase-5b guard fingers (with
            #         SL#1974 cleanly releasing before its late flick whip) so continuous connector
            #         coverage across the entire 127.95..128.15s crossover stays 100% under ±20ms drift!
            if (mid, diff) == (755, "append"):
                s1974 = next(x for x in chart.slides if x.note_id == 1974)
                s2008 = next(x for x in chart.slides if x.note_id == 2008)
                # (a) No out-of-bounds jump on SL#1974 primary finger around 128.01..128.044s
                for b in plan.batches:
                    for op in b.ops:
                        if op.note_id == 1974 and op.kind == "slide_move" and 128.01 <= op.time_s <= 128.044:
                            lf_op = ((op.norm_x - cfg.lane_left) / span) * 12.0
                            self.assertLessEqual(
                                lf_op, 1.50,
                                f"[755 append] SL#1974 primary jumped out of [0,2] corner: L={lf_op:.2f} @ {op.time_s:.4f}s",
                            )
                # (b) Both SL#1974 and SL#2008 receive >= 2 guard fingers and maintain 100% continuous
                #     coverage across the 150 lanes/s crossover [127.97..128.13] under -20ms / 0ms / +20ms
                for sl_m117 in (s1974, s2008):
                    gfids_m = {
                        op.finger_id
                        for b in plan.batches
                        for op in b.ops
                        if op.note_id == sl_m117.note_id and op.kind == "slide_guard_start"
                    }
                    self.assertGreaterEqual(
                        len(gfids_m), 2,
                        f"[755 append] SL#{sl_m117.note_id} expected 2 guard fingers, got {gfids_m}",
                    )
                    t_chk = 127.970
                    while t_chk <= 128.130:
                        l_c, r_c = sl_m117.bounds_at(t_chk)
                        for drift_s in (-0.020, 0.0, 0.020):
                            self.assertTrue(
                                _finger_covers(t_chk + drift_s, l_c - 1.0, r_c + 1.0),
                                f"[755 append] SL#{sl_m117.note_id} uncovered @ {t_chk:.4f}s (drift={drift_s*1000:+.0f}ms)",
                            )
                        t_chk += 0.004

            # 15. Verify 0285_master SL#1106 & 0676_append SL#3189 fast stepped slides (138 lanes/s)
            #     get safe in-bounds nudged Phase-5b guards with 100% ±20ms tick coverage!
            if (mid, diff) in ((285, "master"), (676, "append")):
                from src.sus_parser import _TickToTime
                conv_s = _TickToTime(chart.ticks_per_beat, chart.bpm_changes, chart.wave_offset)
                step_s = max(1, chart.ticks_per_beat // 2)
                for s_chk in chart.slides:
                    t_checks = [(pt.time, *s_chk.bounds_at(pt.time)) for pt in s_chk.points[1:-1] if pt.kind in ("tick", "attach")]
                    gt_s = ((s_chk.start_point.tick // step_s) + 1) * step_s
                    while gt_s < s_chk.end_point.tick:
                        th_s = conv_s.to_sec(gt_s)
                        t_checks.append((th_s, *s_chk.bounds_at(th_s)))
                        gt_s += step_s
                    for tq, lq, rq in t_checks:
                        for drift_s in (-0.020, 0.0, 0.020):
                            self.assertTrue(
                                _finger_covers(tq + drift_s, lq - 1.0, rq + 1.0),
                                f"[{mid} {diff}] SL#{s_chk.note_id} missed tick @ {tq:.4f}s (drift={drift_s*1000:+.0f}ms)",
                            )

    def test_til_opening_speed_visual_sync(self) -> None:
        """Verify #TIL parsing, left-continuous opening timeScale extraction, and note-speed-invariant
        visual_watch_y adaptation (fixing ANiMA APPEND 0.5x & other slow-opening charts)."""
        import math as _m

        # 1. Synthetic SUS with unsorted #TIL and a warp spike AT first note tick (must be ignored!)
        syn_til = """
#REQUEST "ticks_per_beat 480"
#00002: 4
#BPM01: 180
#00008: 01
#TIL00: "8'0:1, 0'0:0.5, 1'0:10000, 1'1:0.5"
#00112:12000000
"""
        ch_syn = parse_sus(syn_til)
        self.assertAlmostEqual(ch_syn.first_note_approach_time_scale(), 0.5, places=4)

        # 2. Real JP charts: slow openings vs normal openings with post-first-note warps
        cat = MusicCatalog()
        cat.load()
        expected = [
            (745, "append", 0.50),  # ANiMA APPEND: 0'0:0.5
            (745, "master", 1.00),  # ANiMA MASTER: 0'0:1
            (813, "append", 0.50),  # at APPEND: 0'0:0.5
            (813, "master", 0.75),  # at MASTER: 0'0:0.75
            (671, "append", 0.60),  # Kaiju APPEND: 0'0:0.6
            (671, "master", 0.75),  # Kaiju MASTER: 0'0:0.75
            (449, "master", 0.72),  # 0'0:0.72
            (588, "master", 1.00),  # 1'0:10000 right AT first note must NOT corrupt approach!
            (814, "master", 1.00),  # 1'0:10000 right AT first note must NOT corrupt approach!
            (697, "master", 1.00),  # 0'1:10000 right AFTER first note at tick 0!
        ]
        for mid, diff, exp_ts in expected:
            ch = parse_sus_file(cat.fetch_sus(mid, diff))
            got_ts = ch.first_note_approach_time_scale()
            self.assertAlmostEqual(
                got_ts, exp_ts, places=2,
                msg=f"[{mid} {diff}] expected first_note_approach_time_scale={exp_ts}, got {got_ts}",
            )

        # 3. Verify note-speed invariance of compute_adjusted_watch_y across all practical speeds
        base_y = 0.68
        judge_y = 0.795
        k_app = 45.0 * _m.log(1.06)

        def _travel_ms(wy: float, ts: float, spd: float) -> float:
            a_e = (wy - PJSK_VANISH_Y) / (judge_y - PJSK_VANISH_Y)
            a_c = a_e / (1.0 + PJSK_NOTE_EDGE_H)
            u = _m.log(a_c) / k_app
            dur = 0.35 + (4.0 - 0.35) * (((12.0 - spd) / 11.0) ** 1.31)
            return (-u * dur / ts) * 1000.0

        for ts in (0.5, 0.6, 0.72, 0.75, 1.0, 1.5, 2.0):
            y_adj, extra_ms = compute_adjusted_watch_y(base_y, judge_y, ts)
            self.assertEqual(extra_ms, 0.0, f"ts={ts} should not clamp")
            for spd in (6.0, 9.0, 10.5, 11.5):
                t_1x = _travel_ms(base_y, 1.0, spd)
                t_s = _travel_ms(y_adj, ts, spd)
                self.assertAlmostEqual(
                    t_s, t_1x, places=2,
                    msg=f"ts={ts}, spd={spd}: travel time mismatch {t_s:.2f}ms vs {t_1x:.2f}ms",
                )

        # 4. Extreme slow speed clamps safely >= 0.030 above judge_y and supplies positive extra_lead_ms
        y_ext, extra_ext = compute_adjusted_watch_y(base_y, judge_y, 0.20)
        self.assertLessEqual(y_ext, judge_y - 0.030 + 1e-6)
        self.assertGreater(extra_ext, 10.0)

    def test_standalone_flick_centered_timing_and_velocity(self) -> None:
        """Verify standalone non-trace FlickNotes keep >=18ms BEGAN->MOVED#1, stay clear of
        preceding overlapping Taps (e.g. 0671_append TAP#927 -> FL#928 >= 15ms gap), and
        deliver >=2.0/s even under a 33.3ms 2-frame Unity stretch."""
        import math as _m

        path = Path(__file__).resolve().parent.parent / "data" / "charts" / "0671_append.sus"
        if not path.exists():
            self.skipTest("0671_append.sus not cached")
        cfg = AppConfig()
        chart = parse_sus_file(path)
        plan = build_native_touch_plan(chart, cfg)
        self.assertEqual(plan.warnings, [])

        nt_flicks = {n.note_id: n for n in chart.taps if not n.trace and n.flick in ("up", "left", "right")}
        self.assertGreater(len(nt_flicks), 0)
        by_fid = {}
        for b in plan.batches:
            for op in b.ops:
                by_fid.setdefault(op.finger_id, []).append(op)

        checked = 0
        fl928_lane = None
        for ops in by_fid.values():
            for i, op in enumerate(ops):
                if op.note_id == 928 and op.phase == 0:
                    fl928_lane = ((op.norm_x - cfg.lane_left) / (cfg.lane_right - cfg.lane_left)) * 12.0
                if i == 0:
                    continue
                prev = ops[i - 1]
                if op.note_id in nt_flicks and op.phase == 1 and prev.phase == 0 and op.kind.startswith("flick_"):
                    n = nt_flicks[op.note_id]
                    dt_ms = (op.time_s - prev.time_s) * 1000.0
                    dist = _m.hypot(op.norm_x - prev.norm_x, op.norm_y - prev.norm_y)
                    vr33 = dist / 0.0333
                    self.assertGreaterEqual(dt_ms, 17.5, f"Flick #{n.note_id} BEGAN->M1 dt={dt_ms:.1f}ms too tight")
                    self.assertLessEqual(dt_ms, 25.0, f"Flick #{n.note_id} BEGAN->M1 dt={dt_ms:.1f}ms stale")
                    self.assertGreaterEqual(vr33, 2.0, f"Flick #{n.note_id} vr@33ms={vr33:.2f}/s < 2.0/s")
                    checked += 1
        self.assertEqual(checked, len(nt_flicks))
        # M74 FL#928 [0,12) after TAP#927 [6,12) must anchor strictly outside TAP#927's ±1.85 hitbox
        self.assertIsNotNone(fl928_lane)
        self.assertLessEqual(fl928_lane, 4.15, f"FL#928 L={fl928_lane:.2f} overlaps TAP#927 [6,12) hitbox")
        # M58 SL#1647 & M60 SL#1648 100Hz glitch slides must use motionless multi-finger vib_pad
        from src.native_touch import _analyze_human_slide_strategy
        for nid in (1647, 1648):
            s = next(x for x in chart.slides if x.note_id == nid)
            self.assertEqual(_analyze_human_slide_strategy(s).mode, "vib_pad", f"SL#{nid} must use vib_pad")

    def test_ch2_fever_marker_does_not_truncate_ch3_slide(self) -> None:
        # Regression: 0429_normal.sus has ch2 lane-f fever markers (#0272f0:21 / #0512f0:21)
        # sharing stream_id='0' and exact end tick with real ch3 slides (#027380:24 / #051340:24).
        sus = """
        #REQUEST "ticks_per_beat 480"
        #00002: 4
        #BPM01: 120
        #00008: 01
        #0012f0:11
        #0022f0:21
        #001380:0014
        #0013a0:00000034
        #002380:24
        #00218:24
        #00258:14
        #001220:14
        #002220:24
        """
        chart = parse_sus(sus)
        # Ch2 lane-f marker must be ignored; playable ch2 hold and ch3 slide stay isolated.
        self.assertEqual(len(chart.taps), 0, "Ch3 slide end critical/flick must not leak as standalone tap")
        self.assertEqual(len(chart.slides), 2)
        ch3_slide = next(s for s in chart.slides if s.start_point.lane == 6)
        self.assertEqual(len(ch3_slide.points), 3)
        self.assertEqual(ch3_slide.end_point.kind, "end")
        self.assertEqual(ch3_slide.end_point.tick, 3840)
        self.assertTrue(ch3_slide.end_point.critical)
        self.assertEqual(ch3_slide.end_point.flick, "up")

        chart_path = Path("data/charts/0429_normal.sus")
        if chart_path.exists():
            real_chart = parse_sus_file(chart_path)
            self.assertEqual(len(real_chart.slides), 33)
            self.assertEqual(len(real_chart.taps), 142)
            for s in real_chart.slides:
                self.assertIn(s.start_point.kind, ("start", "ignore"))
                self.assertIn(s.end_point.kind, ("end", "ignore"))
            # Both previously truncated slides must reach their true endpoints (m27.0 and m51.0) with up-flick
            s26 = next(s for s in real_chart.slides if s.start_point.tick == 26 * 1920 + 960)
            self.assertEqual(s26.end_point.tick, 27 * 1920)
            self.assertEqual(s26.end_point.flick, "up")
            self.assertTrue(s26.end_point.critical)
            s50 = next(s for s in real_chart.slides if s.start_point.tick == 50 * 1920 + 960)
            self.assertEqual(s50.end_point.tick, 51 * 1920)
            self.assertEqual(s50.end_point.flick, "up")
            self.assertTrue(s50.end_point.critical)
            # Ensure no leaked standalone taps at m27.0 or m51.0
            tap_ticks = {t.tick for t in real_chart.taps}
            self.assertNotIn(27 * 1920, tap_ticks)
            self.assertNotIn(51 * 1920, tap_ticks)
            # Compiled native touch plan must keep holding across m26.75 -> m27.0 and m50.75 -> m51.0
            cfg = AppConfig()
            plan = build_native_touch_plan(real_chart, cfg)
            s26_ops = [op for b in plan.batches for op in b.ops if op.note_id == s26.note_id]
            self.assertGreaterEqual(max(op.time_s for op in s26_ops), 54.0)
            s50_ops = [op for b in plan.batches for op in b.ops if op.note_id == s50.note_id]
            self.assertGreaterEqual(max(op.time_s for op in s50_ops), 102.0)

    def test_standalone_ch5_flick_without_ch1_tap(self) -> None:
        # Regression: newer official SUS charts (e.g. [797] ラプラスショコラ HARD/NORMAL)
        # encode normal non-critical flicks using ch5 (type 1/3/4) alone without ch1.
        sus = """
        #REQUEST "ticks_per_beat 480"
        #00002: 4
        #BPM01: 130
        #00008: 01
        #00112:14
        #00152:0013
        #00156:00003400
        #0015a:00000043
        #002320:14002400
        #00252:00001400
        """
        chart = parse_sus(sus)
        # 1 tap at m1.0 + 3 standalone ch5 flicks (up/left/right); slide-end flick at m2.5 stays on slide.
        self.assertEqual(len(chart.taps), 4)
        self.assertEqual([t.tick for t in chart.taps], sorted(t.tick for t in chart.taps))
        flick_taps = [t for t in chart.taps if t.flick is not None]
        self.assertEqual(
            [(t.tick, t.lane, t.width, t.flick, t.critical, t.trace) for t in flick_taps],
            [
                (2880, 0, 3, "up", False, False),
                (2880, 4, 4, "left", False, False),
                (3360, 8, 3, "right", False, False),
            ],
        )
        self.assertEqual(len(chart.slides), 1)
        self.assertEqual(chart.slides[0].end_point.flick, "up")

        hard_path = Path("data/charts/0797_hard.sus")
        if hard_path.exists():
            real_chart = parse_sus_file(hard_path)
            flick_taps = [t for t in real_chart.taps if t.flick is not None]
            # 3 ch1+ch5 flicks (1 crit + 2 trace) + 9 standalone ch5 flicks = 12
            self.assertEqual(len(flick_taps), 12)
            # All 9 standalone ch5 flicks in measures 3.5..24.25 must be present
            expected_ticks = {6720, 11520, 14400, 18240, 27840, 37440, 41280, 45120, 46560}
            self.assertTrue(expected_ticks.issubset({t.tick for t in flick_taps}))
            # Compiled native touch plan must emit flick gestures for all 9 standalone flicks
            plan = build_native_touch_plan(real_chart, AppConfig())
            expected_ids = {t.note_id for t in flick_taps if t.tick in expected_ticks}
            emitted_flick_ids = {
                op.note_id for b in plan.batches for op in b.ops if op.kind.startswith("flick_")
            }
            self.assertTrue(expected_ids.issubset(emitted_flick_ids))

        normal_path = Path("data/charts/0797_normal.sus")
        if normal_path.exists():
            norm_chart = parse_sus_file(normal_path)
            norm_flick_ticks = {t.tick for t in norm_chart.taps if t.flick is not None}
            self.assertTrue({37440, 41280, 45120}.issubset(norm_flick_ticks))

    def test_ignore_end_slide_holds_past_last_interior_tick(self) -> None:
        """Ignore-end slides whose endpoint sits <22ms after their final hidden 1/8-beat tick
        (e.g. 1-tick warp tails in 0543_append SL#1728/#1698, 0022_append, 0095_append, 0398_append,
        0676_append) must hold +22ms past that tick instead of cutting off at t1 - 4ms."""
        from src.sus_parser import _TickToTime

        # Synthetic 1-tick ignore-end slide: start @ beat 4 (1920), step @ beat 6 (2880),
        # ignore-end @ tick 2881 (BPM 120 -> tick 2880 = 3.0000s, tick 2881 = 3.0010s).
        # Must NOT release at 3.0010 - 0.004 = 2.9970s; must hold past 3.020s (+20ms drift).
        sus_1tick = (
            '#REQUEST "ticks_per_beat 480"\n'
            "#00002: 4\n"
            "#BPM01: 120\n"
            "#00008: 01\n"
            "#00132a:1300\n"
            "#00132a:" + "00" * 960 + "53" + "00" * 959 + "\n"
            "#00132a:" + "00" * 961 + "23" + "00" * 958 + "\n"
            "#00112:" + "00" * 961 + "73" + "00" * 958 + "\n"
        )
        syn_chart = parse_sus(sus_1tick)
        self.assertEqual(len(syn_chart.slides), 1)
        sl = syn_chart.slides[0]
        self.assertEqual(sl.end_point.kind, "ignore")
        self.assertEqual(sl.end_point.tick, 2881)
        cfg = AppConfig()
        syn_plan = build_native_touch_plan(syn_chart, cfg)
        end_ops = [op for b in syn_plan.batches for op in b.ops if op.note_id == sl.note_id and op.phase == 3]
        self.assertEqual(len(end_ops), 1)
        self.assertGreaterEqual(end_ops[0].time_s, 3.020, f"Released too early: {end_ops[0].time_s:.4f}s")

        # Also verify real cached charts affected by 1-tick / <22ms ignore-end tails
        charts_dir = Path(__file__).resolve().parent.parent / "data" / "charts"
        span = cfg.lane_right - cfg.lane_left
        for fname in ("0022_append.sus", "0095_append.sus", "0398_append.sus", "0543_append.sus", "0676_append.sus"):
            p = charts_dir / fname
            if not p.exists():
                continue
            ch = parse_sus_file(p)
            pl = build_native_touch_plan(ch, cfg)
            self.assertEqual(pl.warnings, [], f"[{fname}] warnings: {pl.warnings}")
            conv = _TickToTime(ch.ticks_per_beat, ch.bpm_changes, ch.wave_offset)
            step = max(1, ch.ticks_per_beat // 2)
            segs: dict[int, list[tuple[float, float, list[tuple[float, float]]]]] = {}
            open_f: dict[int, list[tuple[float, float]]] = {}
            for b in pl.batches:
                for op in b.ops:
                    lf = ((op.norm_x - cfg.lane_left) / span) * 12.0
                    if op.phase == 0:
                        open_f[op.finger_id] = [(op.time_s, lf)]
                    elif op.phase == 1 and op.finger_id in open_f:
                        open_f[op.finger_id].append((op.time_s, lf))
                    elif op.phase == 3:
                        pts = open_f.pop(op.finger_id, [])
                        pts.append((op.time_s, lf))
                        if len(pts) >= 2:
                            segs.setdefault(op.finger_id, []).append((pts[0][0], pts[-1][0], pts))

            def _cov(tq: float, lmin: float, lmax: float) -> bool:
                for f_segs in segs.values():
                    for ta, tb, pts in f_segs:
                        if ta <= tq + 0.002 and tb >= tq:
                            lq = pts[0][1] if tq <= pts[0][0] else pts[-1][1]
                            for i in range(len(pts) - 1):
                                if pts[i][0] <= tq <= pts[i + 1][0]:
                                    dt = pts[i + 1][0] - pts[i][0]
                                    lq = pts[i][1] + (pts[i + 1][1] - pts[i][1]) * ((tq - pts[i][0]) / dt if dt > 1e-6 else 0.0)
                                    break
                            if lmin <= lq <= lmax:
                                return True
                return False

            for s in ch.slides:
                if s.end_point.kind != "ignore":
                    continue
                gt = ((s.start_point.tick // step) + 1) * step
                while gt < s.end_point.tick:
                    th = conv.to_sec(gt)
                    l_h, r_h = s.bounds_at(th)
                    for drift_s in (-0.020, 0.0, 0.020):
                        self.assertTrue(
                            _cov(th + drift_s, l_h - 1.0, r_h + 1.0),
                            f"[{fname}] ignore-end SL#{s.note_id} missed htick @ {th:.4f}s (drift={drift_s*1000:+.0f}ms)",
                        )
                    gt += step

    def test_screen_sampler_page_aligned_grab(self) -> None:
        sampler = _ScreenSampler()
        if not sampler.has_permission():
            self.skipTest("Screen recording permission not granted")
        # Grab odd/fractional rects that trigger 16KB page-aligned CFData buffers on Apple Silicon
        for rect in [(380.4, 646.2, 725.3, 12.0), (100.0, 100.0, 64.0, 16.0)]:
            frame = sampler.grab_rgb(*rect)
            self.assertIsNotNone(frame)
            self.assertEqual(frame.ndim, 3)
            self.assertEqual(frame.shape[2], 3)
            self.assertGreater(frame.shape[0], 0)
            self.assertGreater(frame.shape[1], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
