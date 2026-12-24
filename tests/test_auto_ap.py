"""Unit tests for Vision OCR, Song/Difficulty recognition, empty-list detection, and settlement parsing."""
from __future__ import annotations

import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from src.auto_ap import AutoAPConfig, AutoAPRunner, decide_retry_timing_adjustment
from src.catalog import MusicCatalog
from src.screen_ocr import (
    OCRBox,
    ResultJudgmentInfo,
    VisionOCR,
    detect_selected_difficulty,
    find_button_box,
    find_unit_confirm_play_button,
    has_dangerous_dialog,
    parse_result_judgments,
    recognize_song_select,
    strip_macos_titlebar,
    text_similarity,
)


def _dummy_song_select_img(selected: str = "master") -> np.ndarray:
    """Synthetic 960x540 image with a brightly highlighted circle at the selected difficulty."""
    img = np.full((540, 960, 3), 105, dtype=np.uint8)
    centers = {
        "easy": (0.668, 0.679, (80, 220, 120)),
        "normal": (0.731, 0.685, (70, 195, 240)),
        "hard": (0.793, 0.690, (245, 180, 65)),
        "expert": (0.856, 0.696, (240, 85, 130)),
        "master": (0.918, 0.701, (195, 85, 240)),
    }
    cx, cy, rgb = centers[selected]
    px, py = int(cx * 960), int(cy * 540)
    img[py - 22 : py + 22, px - 22 : px + 22] = rgb
    return img


def _standard_diff_boxes(levels: tuple[int, int, int, int, int]) -> list[OCRBox]:
    xs = [0.658, 0.712, 0.775, 0.838, 0.900]
    names = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER"]
    out = []
    for x, lv, nm in zip(xs, levels, names):
        out.append(OCRBox(str(lv), 0.95, x, 0.66, 0.03, 0.04))
        out.append(OCRBox(nm, 0.95, x - 0.008, 0.73, 0.05, 0.025))
    out.append(OCRBox("決定", 0.95, 0.768, 0.807, 0.036, 0.037))
    out.append(OCRBox("曲名・クリエイター名から探す", 0.99, 0.125, 0.048, 0.23, 0.03))
    out.append(OCRBox("楽曲Lv.順", 0.90, 0.806, 0.048, 0.07, 0.03))
    return out


class TestAutoAPRecognition(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = MusicCatalog()
        cls.catalog.load()

    def test_dakuten_and_scrolling_title_matching(self) -> None:
        self.assertGreaterEqual(text_similarity("すんだパーリナイ", "ずんだパーリナイ"), 0.95)
        self.assertGreaterEqual(text_similarity("初音ミクの消失", "初音ミクの消失"), 1.0)
        # Marquee-truncated long title prefix still scores high
        self.assertGreaterEqual(text_similarity("初音天地開闢", "初音天地開闢神話"), 0.85)

    def test_recognize_song_with_dakuten_slip(self) -> None:
        img = _dummy_song_select_img("master")
        boxes = [
            OCRBox("すんだパーリナイ", 0.8, 0.642, 0.475, 0.15, 0.055),
            OCRBox("なみぐる", 0.9, 0.641, 0.525, 0.06, 0.033),
            OCRBox("Vo. すんだもん", 0.7, 0.638, 0.560, 0.11, 0.035),
            OCRBox("S", 0.8, 0.902, 0.522, 0.035, 0.075),
        ] + _standard_diff_boxes((7, 13, 19, 27, 31))

        rec = recognize_song_select(img, boxes, self.catalog)
        self.assertTrue(rec.on_song_select)
        self.assertFalse(rec.is_empty_list)
        self.assertIsNotNone(rec.music)
        self.assertEqual(rec.music.id, 379)
        self.assertEqual(rec.difficulty, "master")
        self.assertGreater(rec.confidence, 0.85)

    def test_recognize_song_with_plus_difficulty_ocr(self) -> None:
        img = _dummy_song_select_img("master")
        base_card = [
            OCRBox("ずんだパーリナイ", 0.95, 0.642, 0.475, 0.15, 0.055),
            OCRBox("なみぐる", 0.92, 0.641, 0.525, 0.06, 0.033),
        ]

        # 1. Combined "31+" and fullwidth "31＋" OCR tokens
        for master_tok in ("31+", "31＋"):
            boxes = base_card + _standard_diff_boxes((7, 13, 19, 27, 31))
            boxes = [
                OCRBox(master_tok, b.confidence, b.x, b.y, b.w, b.h) if b.text == "31" else b
                for b in boxes
            ]
            rec = recognize_song_select(img, boxes, self.catalog)
            self.assertIsNotNone(rec.music)
            self.assertEqual(rec.music.id, 379)
            self.assertEqual(rec.ocr_levels.get("master"), "31+")
            self.assertGreater(rec.confidence, 0.90)

        # 2. Split superscript "+" box right next to "31"
        split_boxes = base_card + _standard_diff_boxes((7, 13, 19, 27, 31)) + [
            OCRBox("+", 0.88, 0.926, 0.655, 0.014, 0.020),
        ]
        rec_split = recognize_song_select(img, split_boxes, self.catalog)
        self.assertIsNotNone(rec_split.music)
        self.assertEqual(rec_split.music.id, 379)
        self.assertEqual(rec_split.ocr_levels.get("master"), "31+")

    def test_duplicate_title_disambiguated_by_difficulty(self) -> None:
        # 131 = 初音ミクの激唱 (easy..master), 388 = 初音ミクの激唱 (append only)
        img = _dummy_song_select_img("master")
        boxes = [
            OCRBox("初音ミクの激唱", 0.98, 0.64, 0.48, 0.18, 0.045),
            OCRBox("cosMo@暴走P", 0.95, 0.64, 0.53, 0.12, 0.03),
        ] + _standard_diff_boxes((9, 14, 20, 30, 34))
        rec_m = recognize_song_select(img, boxes, self.catalog, override_difficulty="master")
        self.assertEqual(rec_m.music.id, 131)

        rec_a = recognize_song_select(img, boxes, self.catalog, override_difficulty="append")
        self.assertEqual(rec_a.music.id, 388)

    def test_empty_list_detection(self) -> None:
        img = np.full((540, 960, 3), 120, dtype=np.uint8)
        boxes_msg = [
            OCRBox("曲名・クリエイター名から探す", 0.99, 0.12, 0.05, 0.24, 0.03),
            OCRBox("リスト", 0.99, 0.54, 0.05, 0.04, 0.03),
            OCRBox("条件に一致する楽曲がありません", 0.98, 0.25, 0.45, 0.30, 0.04),
        ]
        rec1 = recognize_song_select(img, boxes_msg, self.catalog)
        self.assertTrue(rec1.on_song_select)
        self.assertTrue(rec1.is_empty_list)

        # Also detect empty list when top Song Select bar is present but no 決定 / no difficulty circles
        boxes_blank = [
            OCRBox("曲名・クリエイター名から探す", 0.99, 0.12, 0.05, 0.24, 0.03),
            OCRBox("リスト", 0.99, 0.54, 0.05, 0.04, 0.03),
            OCRBox("楽曲Lv.順", 0.95, 0.80, 0.05, 0.07, 0.03),
        ]
        rec2 = recognize_song_select(img, boxes_blank, self.catalog)
        self.assertTrue(rec2.on_song_select)
        self.assertTrue(rec2.is_empty_list)

    def test_settlement_judgment_and_crystal_guard(self) -> None:
        ap_boxes = [
            OCRBox("ALL PERFECT", 0.99, 0.35, 0.18, 0.25, 0.05),
            OCRBox("次へ", 0.99, 0.80, 0.86, 0.08, 0.04),
        ]
        res_ap = parse_result_judgments(ap_boxes)
        self.assertTrue(res_ap.is_result_screen)
        self.assertTrue(res_ap.is_all_perfect)

        non_ap_boxes = [
            OCRBox("PERFECT", 0.99, 0.55, 0.40, 0.08, 0.03),
            OCRBox("1021", 0.99, 0.68, 0.40, 0.05, 0.03),
            OCRBox("GREAT", 0.99, 0.55, 0.44, 0.08, 0.03),
            OCRBox("2", 0.99, 0.68, 0.44, 0.02, 0.03),
            OCRBox("GOOD", 0.99, 0.55, 0.48, 0.08, 0.03),
            OCRBox("0", 0.99, 0.68, 0.48, 0.02, 0.03),
            OCRBox("BAD", 0.99, 0.55, 0.52, 0.08, 0.03),
            OCRBox("0", 0.99, 0.68, 0.52, 0.02, 0.03),
            OCRBox("MISS", 0.99, 0.55, 0.56, 0.08, 0.03),
            OCRBox("0", 0.99, 0.68, 0.56, 0.02, 0.03),
        ]
        res_non = parse_result_judgments(non_ap_boxes)
        self.assertTrue(res_non.is_result_screen)
        self.assertFalse(res_non.is_all_perfect)
        self.assertEqual(res_non.great, 2)

        danger_boxes = [
            OCRBox("クリスタルを消費してライブボーナス回復しますか？", 0.95, 0.30, 0.40, 0.40, 0.05),
            OCRBox("キャンセル", 0.99, 0.35, 0.68, 0.10, 0.04),
            OCRBox("OK", 0.99, 0.58, 0.68, 0.06, 0.04),
        ]
        self.assertTrue(has_dangerous_dialog(danger_boxes))
        cancel = find_button_box(danger_boxes, ("キャンセル", "閉じる"))
        self.assertIsNotNone(cancel)
        self.assertEqual(cancel.text, "キャンセル")

    def test_unit_confirm_play_button_and_note_speed_modal(self) -> None:
        confirm_boxes = [
            OCRBox("おすすめ編成", 1.0, 0.477, 0.129, 0.100, 0.031),
            OCRBox("ユニット02", 1.0, 0.048, 0.197, 0.089, 0.031),
            OCRBox("総合力", 1.0, 0.048, 0.263, 0.051, 0.031),
            OCRBox("キズナランク", 0.5, 0.298, 0.266, 0.087, 0.026),
            OCRBox("MASTER", 0.5, 0.763, 0.629, 0.059, 0.025),
        ]
        play = find_unit_confirm_play_button(confirm_boxes)
        self.assertIsNotNone(play)
        px, py, _ = play
        self.assertAlmostEqual(px, 0.7925, delta=0.01)
        self.assertAlmostEqual(py, 0.7815, delta=0.01)

        # When ノーツの速さ modal is covering the Unit Confirm screen, do not click behind it
        modal_boxes = confirm_boxes + [
            OCRBox("ノーツの速さ", 1.0, 0.233, 0.243, 0.100, 0.028),
            OCRBox("次回から表示しない", 1.0, 0.445, 0.573, 0.151, 0.034),
            OCRBox("決定", 1.0, 0.577, 0.733, 0.035, 0.032),
        ]
        self.assertIsNone(find_unit_confirm_play_button(modal_boxes))

    def test_fast_late_parsing_and_adaptive_retry_tuning(self) -> None:
        # 1. Right-adjacent FAST/LATE/FLICK layout
        boxes_right = [
            OCRBox("PERFECT", 0.99, 0.45, 0.40, 0.08, 0.03),
            OCRBox("1020", 0.99, 0.56, 0.40, 0.05, 0.03),
            OCRBox("GREAT", 0.99, 0.45, 0.44, 0.08, 0.03),
            OCRBox("4", 0.99, 0.56, 0.44, 0.02, 0.03),
            OCRBox("GOOD", 0.99, 0.45, 0.48, 0.08, 0.03),
            OCRBox("0", 0.99, 0.56, 0.48, 0.02, 0.03),
            OCRBox("BAD", 0.99, 0.45, 0.52, 0.08, 0.03),
            OCRBox("0", 0.99, 0.56, 0.52, 0.02, 0.03),
            OCRBox("MISS", 0.99, 0.45, 0.56, 0.08, 0.03),
            OCRBox("0", 0.99, 0.56, 0.56, 0.02, 0.03),
            OCRBox("LATE", 0.99, 0.65, 0.44, 0.05, 0.025),
            OCRBox("3", 0.99, 0.72, 0.44, 0.02, 0.025),
            OCRBox("FAST", 0.99, 0.65, 0.48, 0.05, 0.025),
            OCRBox("1", 0.99, 0.72, 0.48, 0.02, 0.025),
            OCRBox("FLICK", 0.99, 0.65, 0.52, 0.05, 0.025),
            OCRBox("0", 0.99, 0.72, 0.52, 0.02, 0.025),
        ]
        info_r = parse_result_judgments(boxes_right)
        self.assertFalse(info_r.is_all_perfect)
        self.assertEqual(info_r.late, 3)
        self.assertEqual(info_r.fast, 1)
        self.assertEqual(info_r.flick, 0)

        # 2. Below-adjacent FAST/LATE/FLICK layout
        boxes_below = boxes_right[:10] + [
            OCRBox("LATE", 0.99, 0.45, 0.64, 0.05, 0.025),
            OCRBox("2", 0.99, 0.46, 0.675, 0.02, 0.025),
            OCRBox("FAST", 0.99, 0.53, 0.64, 0.05, 0.025),
            OCRBox("0", 0.99, 0.54, 0.675, 0.02, 0.025),
        ]
        info_b = parse_result_judgments(boxes_below)
        self.assertEqual(info_b.late, 2)
        self.assertEqual(info_b.fast, 0)

        # 3. Many LATE (>= 15): 1st time -> retry as-is; 2nd consecutive -> aggressive negative shift!
        many_late = ResultJudgmentInfo(True, False, perfect=950, great=30, good=5, bad=0, miss=0, fast=0, late=35)
        adj_many = decide_retry_timing_adjustment(
            many_late, current_lead_ms=30.0, baseline_lead_ms=30.0, consecutive_many_same_dir=1
        )
        self.assertFalse(adj_many.adjusted)
        self.assertEqual(adj_many.new_lead_ms, 30.0)

        adj_many2 = decide_retry_timing_adjustment(
            many_late, current_lead_ms=20.0, baseline_lead_ms=20.0, consecutive_many_same_dir=2
        )
        self.assertTrue(adj_many2.adjusted)
        self.assertEqual(adj_many2.delta_ms, -12.0)
        self.assertEqual(adj_many2.new_lead_ms, 8.0)

        # Negative visual_trigger_lead_ms supported for high note speed (>= 10.0)
        huge_late = ResultJudgmentInfo(True, False, perfect=650, great=500, good=0, bad=0, miss=0, fast=0, late=None)
        adj_neg = decide_retry_timing_adjustment(
            huge_late, current_lead_ms=10.0, baseline_lead_ms=10.0, consecutive_many_same_dir=2
        )
        self.assertTrue(adj_neg.adjusted)
        self.assertEqual(adj_neg.new_lead_ms, -12.0)

        # 4. Few LATE -> DECREASE visual_trigger_lead_ms (fires earlier)
        few_late = ResultJudgmentInfo(True, False, perfect=1020, great=4, good=0, bad=0, miss=0, fast=0, late=4)
        adj_late = decide_retry_timing_adjustment(few_late, current_lead_ms=30.0, baseline_lead_ms=30.0)
        self.assertTrue(adj_late.adjusted)
        self.assertEqual(adj_late.delta_ms, -5.0)
        self.assertEqual(adj_late.new_lead_ms, 25.0)

        # 5. Few FAST -> INCREASE visual_trigger_lead_ms (fires later)
        few_fast = ResultJudgmentInfo(True, False, perfect=1022, great=2, good=0, bad=0, miss=0, fast=2, late=0)
        adj_fast = decide_retry_timing_adjustment(few_fast, current_lead_ms=30.0, baseline_lead_ms=30.0)
        self.assertTrue(adj_fast.adjusted)
        self.assertEqual(adj_fast.delta_ms, 3.0)
        self.assertEqual(adj_fast.new_lead_ms, 33.0)

        # 6. Oscillation damping when direction reverses (-5.0 then FAST=2 -> +1.5 instead of +3.0)
        adj_damp = decide_retry_timing_adjustment(
            few_fast, current_lead_ms=25.0, baseline_lead_ms=30.0, last_delta_ms=-5.0
        )
        self.assertTrue(adj_damp.adjusted)
        self.assertEqual(adj_damp.delta_ms, 1.5)
        self.assertEqual(adj_damp.new_lead_ms, 26.5)

        # 7. Balanced LATE == FAST -> no adjustment
        balanced = ResultJudgmentInfo(True, False, perfect=1020, great=4, good=0, bad=0, miss=0, fast=2, late=2)
        adj_bal = decide_retry_timing_adjustment(balanced, current_lead_ms=30.0, baseline_lead_ms=30.0)
        self.assertFalse(adj_bal.adjusted)

        # 8. Single LATE=1 occluded inside pink bar (OCR returns fast=0, flick=0, late=None, great=1)
        one_late_occluded = ResultJudgmentInfo(
            True, False, perfect=1323, great=1, good=0, bad=0, miss=0, fast=0, late=None, flick=0
        )
        adj_one = decide_retry_timing_adjustment(one_late_occluded, current_lead_ms=-16.0, baseline_lead_ms=-10.0)
        self.assertTrue(adj_one.adjusted)
        self.assertEqual(adj_one.delta_ms, -3.0)
        self.assertEqual(adj_one.new_lead_ms, -19.0)

    def test_settlement_neutral_tap_avoids_center_reward_area(self) -> None:
        """Settlement fallback tap must not hit screen center where event reward icons sit."""
        cfg = AutoAPConfig()
        nx, ny = cfg.neutral_skip_pos
        self.assertGreaterEqual(nx, 0.25)
        self.assertLessEqual(nx, 0.75)
        # Must stay outside the center event/drop reward band [0.30, 0.72]
        self.assertTrue(ny <= 0.25 or ny >= 0.78, f"neutral_skip_pos y={ny} is too close to center")
        # Must also stay clear of the top navigation bar and screen bottom edge
        self.assertGreaterEqual(ny, 0.10)
        self.assertLessEqual(ny, 0.96)

        # Verify _handle_settlement actually taps neutral_skip_pos when no buttons are visible
        runner = AutoAPRunner(
            loop_cfg=AutoAPConfig(post_song_wait_s=0.0, poll_interval_s=0.01, settlement_timeout_s=50.0),
            catalog=self.catalog,
        )
        tapped: list[tuple[float, float, str]] = []
        dummy_img = np.full((540, 960, 3), 100, dtype=np.uint8)
        song_select_boxes = _standard_diff_boxes((7, 13, 19, 27, 31))

        def fake_capture(crop=None, include_offscreen=False):
            if len(tapped) >= 1:
                return None, dummy_img, song_select_boxes
            return None, dummy_img, []

        def fake_tap(x: float, y: float, label: str = "") -> bool:
            tapped.append((x, y, label))
            return True

        runner._capture_and_ocr = fake_capture  # type: ignore[method-assign]
        runner._tap_norm = fake_tap  # type: ignore[method-assign]
        runner._sleep = lambda _s: True  # type: ignore[method-assign]

        # Advance perf_counter threshold cleanly via monkeypatch on time.perf_counter
        import src.auto_ap as auto_ap_mod
        orig_perf = auto_ap_mod.time.perf_counter
        tick = {"t": 100.0}

        def fake_perf() -> float:
            tick["t"] += 0.8
            return tick["t"]

        auto_ap_mod.time.perf_counter = fake_perf
        try:
            music = next(iter(self.catalog.musics.values()))
            action, _, _, _ = runner._handle_settlement(music, "master", can_retry_again=False)
        finally:
            auto_ap_mod.time.perf_counter = orig_perf

        self.assertEqual(action, "song_select")
        self.assertEqual(len(tapped), 1)
        self.assertEqual(tapped[0], (nx, ny, "neutral_skip"))
        self.assertNotEqual((tapped[0][0], tapped[0][1]), (0.50, 0.50))

    def test_vision_ocr_on_real_screenshot_if_available(self) -> None:
        sample = Path(
            "/Users/dengdeng/.gemini/antigravity-cli/brain/95a154b9-3646-473e-977b-7caafc1421e1/scratch/pjsk_window.jpg"
        )
        if not sample.exists():
            self.skipTest("No saved sample screenshot")
        arr = np.array(Image.open(sample).convert("RGB"))
        content = strip_macos_titlebar(arr)
        ocr = VisionOCR()
        try:
            boxes = ocr.recognize_rgb(content)
        finally:
            ocr.close()
        rec = recognize_song_select(content, boxes, self.catalog)
        self.assertTrue(rec.on_song_select)
        self.assertFalse(rec.is_empty_list)
        self.assertIsNotNone(rec.music)
        self.assertEqual(rec.music.id, 379)
        self.assertEqual(rec.difficulty, "master")


if __name__ == "__main__":
    unittest.main(verbosity=2)
