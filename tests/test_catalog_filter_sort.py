"""Unit & API tests for catalog unit/difficulty filtering and level/release sorting."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

from src.catalog import DIFFICULTY_ORDER, UNIT_ORDER, MusicCatalog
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
                levels.append(exp["level"])
            self.assertEqual(levels, sorted(levels))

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
