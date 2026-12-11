"""Unit tests for P-master Chinese translation / alias fuzzy search and auto-discovery."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.catalog import MusicCatalog
from src.composer_aliases import (
    AUTO_CACHE_FILENAME,
    ComposerAliasStore,
    normalize_creator_key,
    primary_lookup_names,
    split_creator_names,
)


class TestComposerAliases(unittest.TestCase):
    def test_split_creator_names_and_primary_lookup(self) -> None:
        self.assertIn("Giga", split_creator_names("Giga & Mitchie M"))
        self.assertIn("Mitchie M", split_creator_names("Giga & Mitchie M"))

        self.assertIn("和田たけあき", split_creator_names("和田たけあき(くらげP)"))
        self.assertIn("くらげP", split_creator_names("和田たけあき(くらげP)"))

        # Full-width parentheses & P
        toks = split_creator_names("加賀（ネギシャワーＰ）")
        self.assertIn("加賀", toks)
        self.assertTrue(any(normalize_creator_key(t) == "ねぎしゃわーp" for t in toks))

        # Do not split 't+pazolite'
        self.assertEqual(primary_lookup_names("t+pazolite"), ["t+pazolite"])

        # Strip 'from' prefix in parenthetical group name
        self.assertIn("ツユ", split_creator_names("ぷす(fromツユ)"))
        self.assertIn("堀江晶太", split_creator_names("堀江 晶太(kemu)"))

    def test_catalog_fuzzy_search_by_chinese_and_alias_p_masters(self) -> None:
        cat = MusicCatalog()
        cat.load(sync_new_composers=False)

        expected_hits = {
            "暴走p": "cosMo",
            "恶之p": "mothy",
            "蝴蝶p": "蝶々P",
            "触手猴": "まらしぃ",
            "春卷饭": "はるまきごはん",
            "神崎伊织": "カンザキイオリ",
            "水母p": "和田たけあき",
            "梅虎": "梅とら",
            "神山羊": "有機酸",
            "葱花p": "加賀",
            "萨莉亚p": "カルロス袴田",
            "涂油": "ぷす",
            "伞村托塔": "傘村トータ",
            "木谷龙也": "キタニタツヤ",
            "椎名茂田": "椎名もた",
            "极恶p": "MARETU",
        }
        for query, expected_substr in expected_hits.items():
            hits = cat.search(query, limit=10)
            self.assertGreater(len(hits), 0, f"Query {query!r} returned no hits")
            # Top hit should match expected composer/lyricist/arranger
            top = hits[0]
            credits = f"{top.composer} {top.lyricist} {top.arranger}"
            self.assertIn(
                expected_substr,
                credits,
                f"Query {query!r} top hit was {top.title} ({credits}), expected {expected_substr!r}",
            )

    def test_auto_lookup_new_unknown_composer_on_new_song(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir) / "cache"
            charts_dir = Path(tmpdir) / "charts"
            cache_dir.mkdir(parents=True, exist_ok=True)
            charts_dir.mkdir(parents=True, exist_ok=True)

            # Seed a synthetic musics.json containing a brand-new song with an unknown P-master
            musics = [
                {
                    "id": 9999,
                    "seq": 999901,
                    "title": "テスト新曲",
                    "pronunciation": "てすとしんきょく",
                    "composer": "架空ボカロP太郎",
                    "lyricist": "架空ボカロP太郎",
                    "arranger": "架空ボカロP太郎",
                    "fillerSec": 9.0,
                    "publishedAt": 1765000000000,
                }
            ]
            diffs = [
                {
                    "musicId": 9999,
                    "musicDifficulty": "master",
                    "playLevel": 31,
                    "totalNoteCount": 1200,
                }
            ]
            (cache_dir / "musics.json").write_text(json.dumps(musics, ensure_ascii=False), encoding="utf-8")
            (cache_dir / "musicDifficulties.json").write_text(json.dumps(diffs, ensure_ascii=False), encoding="utf-8")
            (cache_dir / "musicTags.json").write_text("[]", encoding="utf-8")
            (cache_dir / "i18n_zh_cn_music_titles.json").write_text("{}", encoding="utf-8")
            (cache_dir / "i18n_zh_tw_music_titles.json").write_text("{}", encoding="utf-8")
            (cache_dir / "i18n_en_music_titles.json").write_text("{}", encoding="utf-8")
            (cache_dir / "en_musics.json").write_text("[]", encoding="utf-8")

            calls = []

            def fake_lookup(name: str, session=None, timeout: float = 8.0):
                calls.append(name)
                if name == "架空ボカロP太郎":
                    return ["架空太郎P", "FakeTaroP"], ["vocadb", "zhwiki"]
                return [], []

            with patch("src.composer_aliases.lookup_composer_online", side_effect=fake_lookup):
                cat = MusicCatalog(cache_dir=cache_dir, charts_dir=charts_dir)
                cat.load(sync_new_composers=True, background_composer_sync=False)

                # Must have queried the unknown P-master once
                self.assertEqual(calls, ["架空ボカロP太郎"])

                # Auto cache file must be written
                auto_cache_file = cache_dir / AUTO_CACHE_FILENAME
                self.assertTrue(auto_cache_file.exists())

                # Now searching by the newly fetched Chinese name & English alias must hit song 9999
                zh_hits = cat.search("架空太郎p", limit=5)
                self.assertEqual([h.id for h in zh_hits], [9999])
                en_hits = cat.search("faketarop", limit=5)
                self.assertEqual([h.id for h in en_hits], [9999])

                # Reloading catalog should NOT re-query the already-cached P-master
                cat2 = MusicCatalog(cache_dir=cache_dir, charts_dir=charts_dir)
                cat2.load(sync_new_composers=True, background_composer_sync=False)
                self.assertEqual(calls, ["架空ボカロP太郎"])
                self.assertEqual([h.id for h in cat2.search("架空太郎p", limit=5)], [9999])


if __name__ == "__main__":
    unittest.main()
