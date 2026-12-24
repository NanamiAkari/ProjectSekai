"""Unit & API tests for catalog unit/difficulty filtering and level/release sorting."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from unittest.mock import patch

from src.catalog import (
    DIFFICULTY_ORDER,
    UNIT_ORDER,
    MusicCatalog,
    format_level_value,
    normalize_config_level,
    parse_level_value,
)
from src.web_server import EngineController, make_handler


class TestCatalogFilterSort(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = MusicCatalog()
        cls.catalog.load()

    def test_units_and_release_metadata_loaded(self) -> None:
        self.assertGreater(len(self.catalog.musics), 500)
        tyw = self.catalog.musics[1]
        self.assertIn("vocaloid", tyw.units)
        self.assertGreater(tyw.published_at, 0)
        self.assertGreater(tyw.seq, 0)

        # Every song should have at least one unit tag from musicTags.json
        missing_units = [m.id for m in self.catalog.musics.values() if not m.units]
        self.assertEqual(missing_units, [], f"Songs missing unit tags: {missing_units[:10]}")

    def test_filter_by_unit(self) -> None:
        for unit in UNIT_ORDER:
            hits = self.catalog.search("", limit=0, unit=unit)
            self.assertGreater(len(hits), 0, f"Unit {unit} returned 0 songs")
            self.assertTrue(
                all(unit in m.units for m in hits),
                f"Unit filter {unit} returned song without tag",
            )

    def test_filter_by_difficulty(self) -> None:
        total = len(self.catalog.musics)
        for diff in DIFFICULTY_ORDER:
            hits = self.catalog.search("", limit=0, difficulty=diff)
            self.assertGreater(len(hits), 0, f"Difficulty {diff} returned 0 songs")
            self.assertTrue(
                all(diff in m.difficulties for m in hits),
                f"Difficulty filter {diff} returned song without {diff}",
            )
        append_hits = self.catalog.search("", limit=0, difficulty="append")
        self.assertLess(len(append_hits), total)

    def test_sort_by_release_order(self) -> None:
        asc = self.catalog.search("", limit=0, sort_by="release", sort_dir="asc")
        desc = self.catalog.search("", limit=0, sort_by="release", sort_dir="desc")
        self.assertEqual(len(asc), len(self.catalog.musics))
        self.assertEqual(len(desc), len(self.catalog.musics))

        asc_keys = [(m.published_at, m.seq, m.id) for m in asc]
        desc_keys = [(m.published_at, m.seq, m.id) for m in desc]
        self.assertEqual(asc_keys, sorted(asc_keys))
        self.assertEqual(desc_keys, sorted(desc_keys, reverse=True))
        # Tell Your World is the first launch song in release order
        self.assertEqual(asc[0].id, 1)

    def test_sort_by_level_all_and_specific_difficulties(self) -> None:
        for diff in ["all", *DIFFICULTY_ORDER]:
            for direction in ("desc", "asc"):
                hits = self.catalog.search(
                    "",
                    limit=0,
                    difficulty=diff,
                    sort_by="level",
                    sort_dir=direction,
                )
                self.assertGreater(len(hits), 0)
                levels = [m.level_for(diff) for m in hits]
                expected = sorted(levels, reverse=(direction == "desc"))
                self.assertEqual(
                    levels,
                    expected,
                    f"Level sort mismatch for diff={diff}, dir={direction}",
                )

    def test_combined_unit_difficulty_and_query_sort(self) -> None:
        # Unit + difficulty + level sort
        hits = self.catalog.search(
            "",
            limit=0,
            unit="school_refusal",
            difficulty="append",
            sort_by="level",
            sort_dir="desc",
        )
        self.assertGreater(len(hits), 0)
        self.assertTrue(all("school_refusal" in m.units and "append" in m.difficulties for m in hits))
        levels = [m.difficulties["append"].play_level for m in hits]
        self.assertEqual(levels, sorted(levels, reverse=True))

        # Exact alias search remains #1 even when sort_by="level"
        alias_hits = self.catalog.search("大怪兽", limit=20, sort_by="level", sort_dir="asc")
        self.assertGreater(len(alias_hits), 0)
        self.assertEqual(alias_hits[0].id, 671)

        # Composer search with sort_by="level" sorts strong matches by level
        comp_hits = self.catalog.search("暴走p", limit=50, difficulty="master", sort_by="level", sort_dir="desc")
        self.assertGreaterEqual(len(comp_hits), 3)
        top_levels = [m.difficulties["master"].play_level for m in comp_hits[:5]]
        self.assertEqual(top_levels, sorted(top_levels, reverse=True))

    def test_plus_difficulty_parsing_and_sorting(self) -> None:
        # Level helper functions
        self.assertEqual(parse_level_value("30+"), 30.5)
        self.assertEqual(parse_level_value("30＋"), 30.5)
        self.assertEqual(parse_level_value("Lv.30+"), 30.5)
        self.assertEqual(parse_level_value(30), 30.0)
        self.assertEqual(format_level_value(30.5), "30+")
        self.assertEqual(format_level_value(30.0), "30")
        self.assertEqual(normalize_config_level("30+"), "30+")
        self.assertEqual(normalize_config_level(30.5), "30+")
        self.assertEqual(normalize_config_level("30"), 30)
        self.assertEqual(normalize_config_level(0), 0)

        # Cached JP master DB contains '+' charts (e.g. master 30+ / 37+, append 37+)
        plus_masters = [
            m for m in self.catalog.musics.values()
            if "master" in m.difficulties and m.difficulties["master"].is_plus
        ]
        self.assertGreater(len(plus_masters), 100)
        sample_30p = next(
            (m for m in plus_masters if m.difficulties["master"].play_level == 30),
            None,
        )
        self.assertIsNotNone(sample_30p)
        assert sample_30p is not None
        self.assertEqual(sample_30p.difficulties["master"].level_label, "30+")
        self.assertEqual(sample_30p.difficulties["master"].sort_level, 30.5)

        # Verify strict ordering: 30 < 30+ < 31 in ascending level sort
        hits_asc = self.catalog.search("", limit=0, difficulty="master", sort_by="level", sort_dir="asc")
        labels_asc = [m.difficulties["master"].level_label for m in hits_asc]
        self.assertIn("30", labels_asc)
        self.assertIn("30+", labels_asc)
        self.assertIn("31", labels_asc)
        last_30 = len(labels_asc) - 1 - labels_asc[::-1].index("30")
        first_30p = labels_asc.index("30+")
        last_30p = len(labels_asc) - 1 - labels_asc[::-1].index("30+")
        first_31 = labels_asc.index("31")
        self.assertLess(last_30, first_30p)
        self.assertLess(last_30p, first_31)

        # Available level options include '+' levels in sorted order
        opts = self.catalog.available_level_labels(min_level=10)
        self.assertIn("30", opts)
        self.assertIn("30+", opts)
        self.assertIn("37+", opts)
        self.assertLess(opts.index("30"), opts.index("30+"))
        self.assertLess(opts.index("30+"), opts.index("31"))

    def test_web_api_songs_endpoint(self) -> None:
        ctrl = EngineController()
        ctrl.catalog = self.catalog
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(ctrl))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            url = (
                f"http://127.0.0.1:{port}/api/songs"
                "?unit=light_music_club&difficulty=expert&sort_by=level&sort_dir=asc&limit=0"
            )
            with urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))

            self.assertEqual(payload["catalog_total"], len(self.catalog.musics))
            self.assertEqual(payload["total"], len(payload["songs"]))
            self.assertGreater(payload["total"], 50)
            self.assertEqual(payload["difficulties"], DIFFICULTY_ORDER)
            self.assertEqual([u["id"] for u in payload["units"]], UNIT_ORDER)

            levels = []
            for s in payload["songs"]:
                self.assertIn("light_music_club", s["units"])
                self.assertIn("published_at", s)
                exp = next((d for d in s["difficulties"] if d["name"] == "expert"), None)
                self.assertIsNotNone(exp)
                self.assertIn("is_plus", exp)
                self.assertIn("level_label", exp)
                levels.append(exp["level"])
            self.assertEqual(levels, sorted(levels))

            # Verify MASTER '+' levels serialize and sort properly over HTTP
            with urlopen(
                f"http://127.0.0.1:{port}/api/songs?difficulty=master&sort_by=level&sort_dir=desc&limit=0",
                timeout=5,
            ) as resp:
                master_payload = json.loads(resp.read().decode("utf-8"))
            master_diffs = [
                next(d for d in s["difficulties"] if d["name"] == "master")
                for s in master_payload["songs"]
            ]
            self.assertTrue(any(d["is_plus"] and d["level_label"].endswith("+") for d in master_diffs))
            sort_vals = [d["sort_level"] for d in master_diffs]
            self.assertEqual(sort_vals, sorted(sort_vals, reverse=True))

            # Verify /api/state exposes level_options with '+' levels and /api/config accepts "30+"
            with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as resp:
                state_payload = json.loads(resp.read().decode("utf-8"))
            self.assertIn("30+", state_payload["level_options"])
            self.assertIn("catalog_version", state_payload)

            with patch("src.web_server.save_config"):
                req = Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps({"auto_ap_max_level": "30+"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=5) as resp:
                    cfg_res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(cfg_res["ok"])
            self.assertEqual(cfg_res["config"]["auto_ap_max_level"], "30+")

            # Also verify HTML page is served cleanly
            with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
            self.assertIn('id="filterUnit"', html)
            self.assertIn('id="sortBy"', html)
            self.assertIn('id="diffFilterBar"', html)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
