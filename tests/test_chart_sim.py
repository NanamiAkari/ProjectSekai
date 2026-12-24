"""Unit tests for the real-time PJSK chart simulator serializer & clock sync."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from src.chart_sim import ScaledTimeMapper, build_chart_sim_payload
from src.config import AppConfig, CHARTS_DIR
from src.sus_parser import _TickToTime
from src.web_server import EngineController, make_handler
from http.server import ThreadingHTTPServer
import threading


class ChartSimTests(unittest.TestCase):
    def test_scaled_time_mapper_opening_and_mid_changes(self) -> None:
        conv = _TickToTime(480, [(0, 120.0)], 0.0)  # 1 beat = 0.5s, 480 ticks = 0.5s
        # Opening 0.5x from tick 0, then 1.0x at tick 960 (t=1.0s), then 2.0x at tick 1920 (t=2.0s)
        mapper = ScaledTimeMapper(conv, [(0, 0.5), (960, 1.0), (1920, 2.0)])
        self.assertAlmostEqual(mapper.to_scaled(0.0), 0.0, places=5)
        self.assertAlmostEqual(mapper.to_scaled(1.0), 0.5, places=5)
        self.assertAlmostEqual(mapper.to_scaled(2.0), 1.5, places=5)
        self.assertAlmostEqual(mapper.to_scaled(2.5), 2.5, places=5)

    def test_build_payload_real_charts(self) -> None:
        # Test a high-difficulty chart (0315_master), a #TIL opening chart (0745_append),
        # and an APPEND chart with Ch9 guides (0001_append) if present locally.
        cfg = AppConfig()
        sample_cases = [
            ("0315_master.sus", 315, "master"),
            ("0745_append.sus", 745, "append"),
            ("0001_append.sus", 1, "append"),
        ]
        tested = 0
        for fname, mid, diff in sample_cases:
            path = CHARTS_DIR / fname
            if not path.exists():
                continue
            tested += 1
            payload = build_chart_sim_payload(
                sus_path=path,
                music_id=mid,
                difficulty=diff,
                title=f"Song {mid}",
                level=36 if mid == 745 else 30,
                is_plus=(mid == 745),
                cfg=cfg,
                include_touches=(mid == 315),
            )
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["music_id"], mid)
            self.assertEqual(payload["difficulty"], diff)
            self.assertEqual(payload["is_plus"], (mid == 745))
            self.assertEqual(payload["level_label"], "36+" if mid == 745 else "30")
            self.assertGreater(len(payload["taps"]) + len(payload["slides"]), 10)
            self.assertGreater(payload["max_combo"], 10)
            self.assertEqual(len(payload["density_bins"]), 120)
            self.assertGreater(len(payload["measures"]), 5)
            # Ensure strictly JSON-serializable
            raw = json.dumps(payload, ensure_ascii=False)
            self.assertGreater(len(raw), 500)
            if mid == 745:
                # ANiMA APPEND starts with #TIL 0.5x
                self.assertAlmostEqual(payload["time_scales"][0][1], 0.5, places=3)
            if mid == 315:
                self.assertIn("touch_segments", payload)
                self.assertGreater(len(payload["touch_segments"]), 50)
            if mid == 1:
                self.assertGreater(len(payload["guides"]), 0)
        self.assertGreater(tested, 0, "Expected at least one cached chart in data/charts")

    def test_http_chart_and_sim_clock_endpoints(self) -> None:
        ctrl = EngineController()
        # Wait briefly for catalog thread if needed (not strictly required for local cached SUS)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(ctrl))
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            # 1. Idle sim_clock
            with urlopen(f"http://127.0.0.1:{port}/api/sim_clock", timeout=5) as resp:
                clk = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(clk["active"])

            # 2. Active sim_clock advances monotonically in real time
            anchor_ns = time.perf_counter_ns() - 250_000_000  # 250ms ago
            with ctrl.lock:
                ctrl.status = "playing"
                ctrl.playback_clock = {
                    "active": True,
                    "music_id": 315,
                    "difficulty": "master",
                    "anchor_perf_ns": anchor_ns,
                    "chart_time_at_anchor": 10.0,
                    "total_s": 135.0,
                }
            with urlopen(f"http://127.0.0.1:{port}/api/sim_clock", timeout=5) as resp:
                clk2 = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(clk2["active"])
            self.assertEqual(clk2["music_id"], 315)
            self.assertEqual(clk2["difficulty"], "master")
            self.assertGreaterEqual(clk2["chart_s"], 10.20)
            self.assertLess(clk2["chart_s"], 12.0)

            # 3. /sim.js serves cleanly
            with urlopen(f"http://127.0.0.1:{port}/sim.js", timeout=5) as resp:
                js = resp.read().decode("utf-8")
            self.assertIn("PjskChartSimulator", js)

            # 4. /api/chart returns valid chart payload for cached chart
            if (CHARTS_DIR / "0315_master.sus").exists():
                with urlopen(
                    f"http://127.0.0.1:{port}/api/chart?music_id=315&difficulty=master&touches=1",
                    timeout=10,
                ) as resp:
                    ch = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ch["ok"])
                self.assertEqual(ch["music_id"], 315)
                self.assertIn("touch_segments", ch)
        finally:
            server.shutdown()
            server.server_close()

    def test_chart_cache_status_and_local_import(self) -> None:
        ctrl = EngineController()
        with tempfile.TemporaryDirectory() as td:
            ctrl.catalog.charts_dir = Path(td)
            # Empty cache initially
            st0 = ctrl.get_chart_cache_status(music_id=1)
            self.assertTrue(st0["ok"])
            self.assertEqual(st0["cached_count"], 0)

            # Reject invalid SUS
            bad = ctrl.import_local_sus(1, "master", "not a sus chart at all", filename="bad.sus")
            self.assertFalse(bad["ok"])

            # Import valid minimal SUS
            valid_sus = (
                '#TITLE "Synthetic"\n'
                '#REQUEST "ticks_per_beat 480"\n'
                "#BPM01: 120\n"
                "#00008: 01\n"
                "#00112: 12000000\n"
                "#00114: 00001200\n"
            )
            res = ctrl.import_local_sus(1, "master", valid_sus, filename="custom.sus")
            self.assertTrue(res["ok"])
            self.assertEqual(res["filename"], "0001_master.sus")
            self.assertEqual(res["summary"]["taps"], 2)

            # Cache count increments and file exists
            st1 = ctrl.get_chart_cache_status(music_id=1)
            self.assertEqual(st1["cached_count"], 1)
            self.assertTrue((Path(td) / "0001_master.sus").exists())


if __name__ == "__main__":
    unittest.main()
