"""Unit tests for Auto Story Reader detection and Auto-AP max_level filter."""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from src.auto_ap import AutoAPConfig, AutoAPRunner
from src.auto_story import (
    AutoStoryConfig,
    AutoStoryRunner,
    detect_story_chapter_select,
    detect_story_episode_list,
    detect_story_reward_popup,
    detect_story_voice_dialog,
    find_story_safe_popup_button,
)
from src.catalog import MusicCatalog
from src.config import AppConfig
from src.screen_ocr import OCRBox, SongRecognitionResult, VisionOCR


class TestAutoStoryDetection(unittest.TestCase):
    def test_chapter_select_detection(self) -> None:
        boxes = [
            OCRBox("ストーリー完読率", 1.0, 0.427, 0.021, 0.092, 0.023),
            OCRBox("69.2%", 1.0, 0.427, 0.054, 0.090, 0.049),
            OCRBox("開催順", 0.5, 0.836, 0.041, 0.045, 0.029),
            OCRBox("ユニット", 1.0, 0.006, 0.502, 0.047, 0.024),
            OCRBox("決定", 0.5, 0.869, 0.917, 0.035, 0.032),
        ]
        info = detect_story_chapter_select(boxes)
        self.assertTrue(info.is_visible)
        self.assertFalse(info.is_empty)
        self.assertIsNotNone(info.decide_pos)
        self.assertAlmostEqual(info.decide_pos[0], 0.8865, places=2)
        self.assertAlmostEqual(info.decide_pos[1], 0.933, places=2)

    def test_chapter_select_empty_detection(self) -> None:
        boxes = [
            OCRBox("ストーリー完読率", 1.0, 0.427, 0.021, 0.092, 0.023),
            OCRBox("開催順", 0.8, 0.836, 0.041, 0.045, 0.029),
            OCRBox("条件に一致するストーリーがありません", 0.95, 0.30, 0.45, 0.40, 0.04),
        ]
        info = detect_story_chapter_select(boxes)
        self.assertTrue(info.is_visible)
        self.assertTrue(info.is_empty)

    def test_episode_list_before_and_after_scroll(self) -> None:
        # Before scroll: 第8話..第4話 (no 第1話 yet)
        boxes_top = [
            OCRBox("イベントストーリー", 1.0, 0.573, 0.132, 0.138, 0.027),
            OCRBox("サイドストーリー", 1.0, 0.808, 0.132, 0.121, 0.027),
            OCRBox("第8話", 0.5, 0.547, 0.272, 0.047, 0.035),
            OCRBox("第7話", 0.5, 0.547, 0.436, 0.047, 0.032),
            OCRBox("第6話", 0.3, 0.547, 0.598, 0.047, 0.034),
            OCRBox("第5話", 0.5, 0.547, 0.759, 0.047, 0.035),
            OCRBox("第4話", 0.3, 0.547, 0.923, 0.047, 0.032),
        ]
        ep_top = detect_story_episode_list(boxes_top)
        self.assertTrue(ep_top.is_visible)
        self.assertIsNone(ep_top.first_episode)
        self.assertIsNotNone(ep_top.lowest_episode)
        self.assertEqual(ep_top.lowest_episode.number, 4)

        # After scroll: 第4話..第1話
        boxes_bot = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("サイドストーリー", 1.0, 0.804, 0.134, 0.125, 0.027),
            OCRBox("SKIP", 1.0, 0.885, 0.348, 0.045, 0.032),
            OCRBox("第4話", 0.5, 0.544, 0.383, 0.047, 0.034),
            OCRBox("SKIP", 1.0, 0.885, 0.511, 0.045, 0.030),
            OCRBox("第3話", 1.0, 0.544, 0.546, 0.048, 0.032),
            OCRBox("SKIP", 1.0, 0.885, 0.675, 0.044, 0.030),
            OCRBox("第2話", 0.3, 0.544, 0.707, 0.047, 0.032),
            OCRBox("SKIP", 1.0, 0.885, 0.836, 0.045, 0.030),
            OCRBox("第1話", 0.3, 0.544, 0.868, 0.047, 0.034),
        ]
        ep_bot = detect_story_episode_list(boxes_bot)
        self.assertTrue(ep_bot.is_visible)
        self.assertIsNotNone(ep_bot.first_episode)
        self.assertEqual(ep_bot.first_episode.number, 1)
        self.assertIsNotNone(ep_bot.lowest_unread)
        self.assertEqual(ep_bot.lowest_unread.number, 1)
        self.assertEqual(ep_bot.lowest_unread.badge, "SKIP")
        self.assertFalse(ep_bot.should_scroll_down)
        # Ensure tap_pos is safely away from SKIP (x≈0.91) and info (x≈0.96)
        self.assertLess(ep_bot.first_episode.tap_pos[0], 0.75)
        self.assertGreater(ep_bot.first_episode.tap_pos[0], 0.55)

    def test_episode_list_picks_lowest_skip_over_new_without_scrolling(self) -> None:
        # 第8/6話 have SKIP, 第7/5話 have NEW, while 第4話 is already read (no badge)
        # -> prioritize bottom-most SKIP (第6話), not NEW (第5話)!
        boxes_partial = [
            OCRBox("イベントストーリー", 1.0, 0.573, 0.132, 0.138, 0.027),
            OCRBox("SKIP", 1.0, 0.885, 0.240, 0.048, 0.030),
            OCRBox("第8話", 0.8, 0.547, 0.272, 0.047, 0.035),
            OCRBox("NEW", 1.0, 0.887, 0.402, 0.047, 0.030),
            OCRBox("第7話", 0.8, 0.547, 0.436, 0.047, 0.032),
            OCRBox("SKIP", 1.0, 0.888, 0.563, 0.045, 0.033),
            OCRBox("第6話", 0.8, 0.547, 0.598, 0.047, 0.034),
            OCRBox("NEW", 1.0, 0.884, 0.728, 0.049, 0.029),
            OCRBox("第5話", 0.8, 0.547, 0.759, 0.047, 0.035),
            # 第4話 has NO SKIP/NEW badge -> already read!
            OCRBox("第4話", 0.8, 0.547, 0.900, 0.047, 0.032),
        ]
        ep = detect_story_episode_list(boxes_partial)
        self.assertTrue(ep.is_visible)
        self.assertIsNotNone(ep.lowest_skip)
        self.assertEqual(ep.lowest_skip.number, 6)
        self.assertIsNotNone(ep.lowest_unread)
        self.assertEqual(ep.lowest_unread.number, 6)
        self.assertEqual(ep.lowest_unread.badge, "SKIP")
        self.assertIsNotNone(ep.lowest_other_unread)
        self.assertEqual(ep.lowest_other_unread.number, 5)
        self.assertFalse(ep.should_scroll_down)

    def test_episode_list_prioritizes_lowest_skip_over_exclamation_badge(self) -> None:
        # Bottom screen: 第4/3話 have SKIP, 第2/1話 have pink `!` -> MUST pick 第3話 (SKIP), NOT 第1話 (!)!
        img = np.full((540, 960, 3), 240, dtype=np.uint8)
        # Paint pink `!` circle on 第2話 (cy≈0.723 -> y in [0.66, 0.69]) and 第1話 (cy≈0.885 -> y in [0.82, 0.85])
        img[int(0.66 * 540):int(0.69 * 540), 873:902] = (235, 98, 137)
        img[int(0.82 * 540):int(0.85 * 540), 873:902] = (235, 98, 137)
        boxes = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("SKIP", 1.0, 0.885, 0.348, 0.045, 0.032),
            OCRBox("第4話", 0.9, 0.544, 0.383, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.390, 0.025, 0.040),
            OCRBox("SKIP", 1.0, 0.885, 0.511, 0.045, 0.030),
            OCRBox("第3話", 0.9, 0.544, 0.546, 0.048, 0.032),
            OCRBox("i", 0.9, 0.950, 0.555, 0.025, 0.040),
            OCRBox("第2話", 0.9, 0.544, 0.707, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.715, 0.025, 0.040),
            OCRBox("第1話", 0.9, 0.544, 0.868, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.875, 0.025, 0.040),
        ]
        ep = detect_story_episode_list(boxes, rgb=img)
        self.assertTrue(ep.is_visible)
        by_num = {e.number: e for e in ep.episodes}
        self.assertEqual(by_num[4].badge, "SKIP")
        self.assertEqual(by_num[3].badge, "SKIP")
        self.assertEqual(by_num[2].badge, "!")
        self.assertEqual(by_num[1].badge, "!")
        self.assertIsNotNone(ep.lowest_skip)
        self.assertEqual(ep.lowest_skip.number, 3)
        self.assertIsNotNone(ep.lowest_other_unread)
        self.assertEqual(ep.lowest_other_unread.number, 1)
        self.assertIsNotNone(ep.lowest_unread)
        self.assertEqual(ep.lowest_unread.number, 3)
        self.assertEqual(ep.lowest_unread.badge, "SKIP")
        self.assertFalse(ep.should_scroll_down)

        # When NO SKIP exists on the bottom screen, fallback to bottom-most `!` (第3話 when 第2/1話 are read)
        img_no_skip = np.full((540, 960, 3), 240, dtype=np.uint8)
        img_no_skip[int(0.33 * 540):int(0.36 * 540), 873:902] = (235, 98, 137)
        img_no_skip[int(0.50 * 540):int(0.53 * 540), 873:902] = (235, 98, 137)
        boxes_no_skip = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("第4話", 0.9, 0.544, 0.383, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.390, 0.025, 0.040),
            OCRBox("第3話", 0.9, 0.544, 0.546, 0.048, 0.032),
            OCRBox("i", 0.9, 0.950, 0.555, 0.025, 0.040),
            OCRBox("第2話", 0.9, 0.544, 0.707, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.715, 0.025, 0.040),
            OCRBox("第1話", 0.9, 0.544, 0.868, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.875, 0.025, 0.040),
        ]
        ep2 = detect_story_episode_list(boxes_no_skip, rgb=img_no_skip)
        self.assertIsNone(ep2.lowest_skip)
        self.assertIsNotNone(ep2.lowest_unread)
        self.assertEqual(ep2.lowest_unread.number, 3)
        self.assertEqual(ep2.lowest_unread.badge, "!")
        self.assertFalse(ep2.should_scroll_down)

    def test_episode_list_detects_pink_exclamation_unread_badge(self) -> None:
        # Simulate full-screen 16:9 where 第9話 has pink `!` circle, 第8話 has SKIP, 第7話 is already read
        img = np.full((540, 960, 3), 240, dtype=np.uint8)
        # Paint pink `!` circle on 第9話's top-right corner (x≈0.91..0.94, y≈cy-0.055..cy-0.025)
        # 第9話 cy=0.28 -> y in [0.225, 0.255] -> rows 121..138, cols 873..902
        img[121:138, 873:902] = (235, 98, 137)
        boxes = [
            OCRBox("スキップ・早送りなしで全話読む", 1.0, 0.55, 0.04, 0.28, 0.03),
            OCRBox("第9話", 0.9, 0.547, 0.265, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.280, 0.025, 0.040),
            OCRBox("SKIP", 1.0, 0.885, 0.402, 0.047, 0.030),
            OCRBox("第8話", 0.9, 0.547, 0.436, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.445, 0.025, 0.040),
            # 第7話 has neither `!` nor `SKIP` -> already read
            OCRBox("第7話", 0.9, 0.547, 0.600, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.610, 0.025, 0.040),
        ]
        ep = detect_story_episode_list(boxes, rgb=img)
        self.assertTrue(ep.is_visible)
        by_num = {e.number: e for e in ep.episodes}
        self.assertEqual(by_num[9].badge, "!")
        self.assertTrue(by_num[9].needs_read)
        self.assertEqual(by_num[8].badge, "SKIP")
        self.assertTrue(by_num[8].needs_read)
        self.assertEqual(by_num[7].badge, "")
        self.assertFalse(by_num[7].needs_read)
        # Lowest unread is 第8話 (with read 第7話 below it -> no need to scroll!)
        self.assertIsNotNone(ep.lowest_unread)
        self.assertEqual(ep.lowest_unread.number, 8)
        self.assertFalse(ep.should_scroll_down)

    def test_voice_dialog_checked_vs_unchecked(self) -> None:
        boxes = [
            OCRBox("ボイスデータをダウンロードして、ストーリーを読みますか？", 0.8, 0.233, 0.208, 0.538, 0.044),
            OCRBox("ボイスなし｜およそ5.4MB", 0.5, 0.358, 0.322, 0.246, 0.038),
            OCRBox("次のストーリーを連続で読む。", 1.0, 0.404, 0.667, 0.260, 0.041),
            OCRBox("キャンセル", 1.0, 0.283, 0.762, 0.096, 0.044),
            OCRBox("ボイスなし", 1.0, 0.455, 0.770, 0.095, 0.034),
            OCRBox("ボイスあり", 1.0, 0.625, 0.762, 0.100, 0.044),
        ]

        # Unchecked (all white checkbox)
        img_unchecked = np.full((576, 1000, 3), 245, dtype=np.uint8)
        d0 = detect_story_voice_dialog(img_unchecked, boxes)
        self.assertIsNotNone(d0)
        self.assertFalse(d0.continuous_checked)
        self.assertAlmostEqual(d0.no_voice_pos[0], 0.5025, places=2)
        self.assertAlmostEqual(d0.no_voice_pos[1], 0.787, places=2)

        # Checked (paint pink checkmark inside checkbox area)
        img_checked = img_unchecked.copy()
        cx, cy = int(d0.checkbox_pos[0] * 1000), int(d0.checkbox_pos[1] * 576)
        img_checked[cy - 8 : cy + 8, cx - 8 : cx + 8] = (250, 134, 179)
        d1 = detect_story_voice_dialog(img_checked, boxes)
        self.assertIsNotNone(d1)
        self.assertTrue(d1.continuous_checked)

    def test_story_popup_never_clicks_skip_and_guards_crystal(self) -> None:
        skip_only = [OCRBox("SKIP", 1.0, 0.88, 0.05, 0.06, 0.04)]
        self.assertIsNone(find_story_safe_popup_button(skip_only))

        crystal_boxes = [
            OCRBox("クリスタルを消費して購入しますか？", 0.95, 0.25, 0.35, 0.50, 0.05),
            OCRBox("キャンセル", 0.99, 0.28, 0.75, 0.12, 0.05),
            OCRBox("OK", 0.99, 0.60, 0.75, 0.10, 0.05),
        ]
        res = find_story_safe_popup_button(crystal_boxes)
        self.assertIsNotNone(res)
        self.assertIn("キャンセル", res[2])

        reward_boxes = [
            OCRBox("読了報酬を獲得しました", 0.95, 0.30, 0.30, 0.40, 0.05),
            OCRBox("閉じる", 0.99, 0.44, 0.78, 0.12, 0.05),
        ]
        res2 = find_story_safe_popup_button(reward_boxes)
        self.assertIsNotNone(res2)
        self.assertIn("閉じる", res2[2])
        self.assertTrue(res2[2].startswith("reward:"))

    def test_reward_popup_detection_allows_crystal_reward_but_blocks_spending(self) -> None:
        # Reward popup showing Crystal reward overlaid on dimmed Episode List
        crystal_reward_over_list = [
            OCRBox("イベントストーリー", 0.9, 0.573, 0.132, 0.138, 0.027),
            OCRBox("ストーリー読了報酬", 0.98, 0.35, 0.22, 0.30, 0.045),
            OCRBox("クリスタル×50 を獲得しました", 0.95, 0.30, 0.48, 0.40, 0.04),
            OCRBox("閉じる", 0.99, 0.44, 0.78, 0.12, 0.05),
        ]
        rp = detect_story_reward_popup(crystal_reward_over_list)
        self.assertIsNotNone(rp)
        self.assertEqual(rp.label, "reward:閉じる")
        # Dimmed Episode List behind reward popup must NOT be treated as active Episode List
        ep = detect_story_episode_list(crystal_reward_over_list)
        self.assertFalse(ep.is_visible)

        # Crystal reward with OK button is also allowed as a reward popup
        crystal_reward_ok = [
            OCRBox("全話読了報酬", 0.98, 0.36, 0.24, 0.28, 0.045),
            OCRBox("クリスタル×50", 0.95, 0.40, 0.48, 0.20, 0.04),
            OCRBox("OK", 0.99, 0.45, 0.78, 0.10, 0.05),
        ]
        rp2 = detect_story_reward_popup(crystal_reward_ok)
        self.assertIsNotNone(rp2)
        self.assertEqual(rp2.label, "reward:OK")
        safe = find_story_safe_popup_button(crystal_reward_ok)
        self.assertIsNotNone(safe)
        self.assertEqual(safe[2], "reward:OK")

        # Spending crystals must NEVER be detected as a reward popup
        spend_boxes = [
            OCRBox("クリスタルを消費して購入しますか？", 0.95, 0.25, 0.35, 0.50, 0.05),
            OCRBox("キャンセル", 0.99, 0.28, 0.75, 0.12, 0.05),
            OCRBox("OK", 0.99, 0.60, 0.75, 0.10, 0.05),
        ]
        self.assertIsNone(detect_story_reward_popup(spend_boxes))
        safe_spend = find_story_safe_popup_button(spend_boxes)
        self.assertIsNotNone(safe_spend)
        self.assertEqual(safe_spend[2], "safe_cancel:キャンセル")

    def test_state_machine_verifies_every_stage_and_never_taps_during_loading(self) -> None:
        """Full end-to-end state-machine test: loading transitions, swipe fallback, checkbox verify, no_voice retry."""
        blank_rgb = np.full((576, 1000, 3), 245, dtype=np.uint8)
        checked_rgb = blank_rgb.copy()
        # Paint pink checkmark at checkbox position left of 次のストーリーを連続で読む (x≈0.376, y≈0.688)
        checked_rgb[384:408, 364:388] = (250, 134, 179)

        chap_boxes = [
            OCRBox("ストーリー完読率", 1.0, 0.427, 0.021, 0.092, 0.023),
            OCRBox("開催順", 0.8, 0.836, 0.041, 0.045, 0.029),
            OCRBox("決定", 0.9, 0.869, 0.917, 0.035, 0.032),
        ]
        empty_chap_boxes = [
            OCRBox("ストーリー完読率", 1.0, 0.427, 0.021, 0.092, 0.023),
            OCRBox("条件に一致するストーリーがありません", 0.95, 0.30, 0.45, 0.40, 0.04),
        ]
        ep_top_boxes = [
            OCRBox("イベントストーリー", 1.0, 0.573, 0.132, 0.138, 0.027),
            OCRBox("第8話", 0.8, 0.547, 0.272, 0.047, 0.035),
            OCRBox("第4話", 0.8, 0.547, 0.923, 0.047, 0.032),
        ]
        ep_bot_boxes = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("第2話", 0.8, 0.544, 0.707, 0.047, 0.032),
            OCRBox("第1話", 0.8, 0.544, 0.868, 0.047, 0.034),
        ]
        voice_boxes = [
            OCRBox("ボイスデータをダウンロードして、ストーリーを読みますか？", 0.9, 0.233, 0.208, 0.538, 0.044),
            OCRBox("次のストーリーを連続で読む。", 1.0, 0.404, 0.667, 0.260, 0.041),
            OCRBox("キャンセル", 1.0, 0.283, 0.762, 0.096, 0.044),
            OCRBox("ボイスなし", 1.0, 0.455, 0.770, 0.095, 0.034),
            OCRBox("ボイスあり", 1.0, 0.625, 0.762, 0.100, 0.044),
        ]
        loading_boxes: list[OCRBox] = []
        story_dialogue_boxes = [OCRBox("一歌", 0.9, 0.18, 0.72, 0.06, 0.03)]

        # Sequence of frames returned by _capture_and_ocr:
        # 1. Detect Chapter Select -> 2. Chapter Select (tap 決定) -> 3-4. Loading (MUST NOT story_tap!)
        # -> 5. Episode List top (swipe 1 via bridge) -> 6. Episode List top unchanged (triggers mouse swipe fallback!)
        # -> 7. Episode List bottom with 第1話 (tap 第1話) -> 8. Loading (MUST NOT story_tap!)
        # -> 9. Voice Dialog (enter voice phase) -> 10. Voice Dialog unchecked (tap checkbox)
        # -> 11. Voice Dialog checked (tap ボイスなし) -> 12. Story dialogue (dialog closed -> enter reading)
        # -> 13. Story dialogue (burst tap) -> 14-15. Chapter Select (2-frame confirm -> chapter 1 done!)
        # -> 16-17. Empty Chapter Select (2-frame confirm -> stop!)
        frames = [
            (object(), blank_rgb, chap_boxes),
            (object(), blank_rgb, chap_boxes),
            (object(), blank_rgb, loading_boxes),
            (object(), blank_rgb, loading_boxes),
            (object(), blank_rgb, ep_top_boxes),
            (object(), blank_rgb, ep_top_boxes),
            (object(), blank_rgb, ep_top_boxes),
            (object(), blank_rgb, ep_bot_boxes),
            (object(), blank_rgb, loading_boxes),
            (object(), blank_rgb, voice_boxes),
            (object(), blank_rgb, voice_boxes),
            (object(), checked_rgb, voice_boxes),
            (object(), blank_rgb, story_dialogue_boxes),
            (object(), blank_rgb, story_dialogue_boxes),
            (object(), blank_rgb, chap_boxes),
            (object(), blank_rgb, chap_boxes),
            (object(), blank_rgb, empty_chap_boxes),
            (object(), blank_rgb, empty_chap_boxes),
        ]
        frame_iter = iter(frames)
        taps: list[str] = []
        swipes: list[bool] = []

        app_cfg = AppConfig(auto_focus_game=False, use_native_bridge=False)
        story_cfg = AutoStoryConfig(tap_burst_count=2, tap_interval_s=0.0, poll_interval_s=0.0)
        runner = AutoStoryRunner(app_cfg=app_cfg, story_cfg=story_cfg)
        runner._bridge_ok = True  # simulate bridge connected so swipe fallback gets exercised

        def fake_capture():
            try:
                return next(frame_iter)
            except StopIteration:
                runner.request_stop()
                return (None, None, [])

        def fake_tap(nx, ny, label="", hold_s=0.06, force_mouse=False):
            taps.append(label)
            return True

        def fake_swipe(x1, y1, x2, y2, steps=16, duration_s=0.34, force_mouse=False):
            swipes.append(force_mouse)
            return True

        with patch.object(runner.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_story._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_story.find_pjsekai_window", return_value=object()), \
             patch.object(runner, "_ensure_bridge", return_value=True), \
             patch("src.auto_story.VisionOCR") as mock_ocr_cls, \
             patch.object(runner, "_capture_and_ocr", side_effect=fake_capture), \
             patch.object(runner, "_tap_norm", side_effect=fake_tap), \
             patch.object(runner, "_swipe_norm", side_effect=fake_swipe), \
             patch.object(runner, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            summary = runner.run()

        self.assertEqual(summary.chapters_read, 1)
        self.assertIn("全部阅读完毕", summary.finished_reason)
        # First swipe used bridge (force_mouse=False), second auto-switched to mouse (force_mouse=True)
        self.assertEqual(swipes, [False, True])
        # Verify exact sequence of UI taps: decide -> ep_1 -> checkbox -> no_voice -> story_tap x2 (never during loading!)
        self.assertEqual(taps, ["story_decide", "ep_1", "story_cont_cb", "story_no_voice", "story_tap", "story_tap"])

    def test_state_machine_scrolls_back_to_lowest_skip_over_exclamation(self) -> None:
        """If SKIP is on upper page and lower page only has `!`, scan down to verify then scroll back up to SKIP."""
        blank_rgb = np.full((540, 960, 3), 245, dtype=np.uint8)
        # Top page: 第8/7話 have SKIP, 第6/5/4話 have pink `!`
        top_rgb = blank_rgb.copy()
        for cy in (0.615, 0.776, 0.920):
            top_rgb[int((cy - 0.06) * 540):int((cy - 0.03) * 540), 873:902] = (235, 98, 137)
        ep_top_boxes = [
            OCRBox("イベントストーリー", 1.0, 0.573, 0.132, 0.138, 0.027),
            OCRBox("SKIP", 1.0, 0.885, 0.240, 0.048, 0.030),
            OCRBox("第8話", 0.9, 0.547, 0.272, 0.047, 0.035),
            OCRBox("i", 0.9, 0.950, 0.280, 0.025, 0.040),
            OCRBox("SKIP", 1.0, 0.885, 0.402, 0.048, 0.030),
            OCRBox("第7話", 0.9, 0.547, 0.436, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.445, 0.025, 0.040),
            OCRBox("第6話", 0.9, 0.547, 0.598, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.605, 0.025, 0.040),
            OCRBox("第5話", 0.9, 0.547, 0.759, 0.047, 0.035),
            OCRBox("i", 0.9, 0.950, 0.768, 0.025, 0.040),
            OCRBox("第4話", 0.9, 0.547, 0.903, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.910, 0.025, 0.040),
        ]
        # Bottom page: 第3/2/1話 only have pink `!` (no SKIP)
        bot_rgb = blank_rgb.copy()
        for cy in (0.562, 0.723, 0.885):
            bot_rgb[int((cy - 0.06) * 540):int((cy - 0.03) * 540), 873:902] = (235, 98, 137)
        ep_bot_boxes = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("第3話", 0.9, 0.544, 0.546, 0.048, 0.032),
            OCRBox("i", 0.9, 0.950, 0.555, 0.025, 0.040),
            OCRBox("第2話", 0.9, 0.544, 0.707, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.715, 0.025, 0.040),
            OCRBox("第1話", 0.9, 0.544, 0.868, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.875, 0.025, 0.040),
        ]
        voice_boxes = [
            OCRBox("ボイスデータをダウンロードして、ストーリーを読みますか？", 0.9, 0.233, 0.208, 0.538, 0.044),
            OCRBox("次のストーリーを連続で読む。", 1.0, 0.404, 0.667, 0.260, 0.041),
            OCRBox("キャンセル", 1.0, 0.283, 0.762, 0.096, 0.044),
            OCRBox("ボイスなし", 1.0, 0.455, 0.770, 0.095, 0.034),
            OCRBox("ボイスあり", 1.0, 0.625, 0.762, 0.100, 0.044),
        ]

        # Sequence:
        # 1. Detect Episode List -> 2. Top page (swipes down to check for lower SKIP)
        # -> 3. Bottom page (only `!`, sees best_skip_seen_num=7 -> swipes UP!)
        # -> 4. Top page again (finds ep 7 -> taps ep_7!) -> 5. Voice dialog -> stop
        frames = [
            (object(), top_rgb, ep_top_boxes),
            (object(), top_rgb, ep_top_boxes),
            (object(), bot_rgb, ep_bot_boxes),
            (object(), top_rgb, ep_top_boxes),
            (object(), blank_rgb, voice_boxes),
        ]
        frame_iter = iter(frames)
        taps: list[str] = []
        swipe_dirs: list[str] = []

        app_cfg = AppConfig(auto_focus_game=False, use_native_bridge=False)
        story_cfg = AutoStoryConfig(tap_burst_count=1, tap_interval_s=0.0, poll_interval_s=0.0)
        runner = AutoStoryRunner(app_cfg=app_cfg, story_cfg=story_cfg)

        def fake_capture():
            try:
                return next(frame_iter)
            except StopIteration:
                runner.request_stop()
                return (None, None, [])

        def fake_tap(nx, ny, label="", hold_s=0.06, force_mouse=False):
            taps.append(label)
            return True

        def fake_swipe(x1, y1, x2, y2, steps=16, duration_s=0.34, force_mouse=False):
            swipe_dirs.append("down" if y1 > y2 else "up")
            return True

        with patch.object(runner.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_story._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_story.find_pjsekai_window", return_value=object()), \
             patch.object(runner, "_ensure_bridge", return_value=False), \
             patch("src.auto_story.VisionOCR") as mock_ocr_cls, \
             patch.object(runner, "_capture_and_ocr", side_effect=fake_capture), \
             patch.object(runner, "_tap_norm", side_effect=fake_tap), \
             patch.object(runner, "_swipe_norm", side_effect=fake_swipe), \
             patch.object(runner, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            runner.run()

        self.assertEqual(swipe_dirs, ["down", "up"])
        self.assertEqual(taps, ["ep_7"])

    def test_state_machine_scans_past_exclamation_to_find_lower_skip(self) -> None:
        """If upper page only has `!` and read episodes, still scroll down to discover lower SKIP episodes."""
        blank_rgb = np.full((540, 960, 3), 245, dtype=np.uint8)
        top_rgb = blank_rgb.copy()
        # 第8/7/6話 have `!`, 第5/4話 are read (no badge)
        for cy in (0.289, 0.452, 0.615):
            top_rgb[int((cy - 0.06) * 540):int((cy - 0.03) * 540), 873:902] = (235, 98, 137)
        ep_top_boxes = [
            OCRBox("イベントストーリー", 1.0, 0.573, 0.132, 0.138, 0.027),
            OCRBox("第8話", 0.9, 0.547, 0.272, 0.047, 0.035),
            OCRBox("i", 0.9, 0.950, 0.280, 0.025, 0.040),
            OCRBox("第7話", 0.9, 0.547, 0.436, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.445, 0.025, 0.040),
            OCRBox("第6話", 0.9, 0.547, 0.598, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.605, 0.025, 0.040),
            OCRBox("第5話", 0.9, 0.547, 0.759, 0.047, 0.035),
            OCRBox("i", 0.9, 0.950, 0.768, 0.025, 0.040),
            OCRBox("第4話", 0.9, 0.547, 0.903, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.910, 0.025, 0.040),
        ]
        # Bottom page: 第3/2/1話 have SKIP!
        ep_bot_boxes = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("SKIP", 1.0, 0.885, 0.511, 0.045, 0.030),
            OCRBox("第3話", 0.9, 0.544, 0.546, 0.048, 0.032),
            OCRBox("SKIP", 1.0, 0.885, 0.675, 0.044, 0.030),
            OCRBox("第2話", 0.9, 0.544, 0.707, 0.047, 0.032),
            OCRBox("SKIP", 1.0, 0.885, 0.836, 0.045, 0.030),
            OCRBox("第1話", 0.9, 0.544, 0.868, 0.047, 0.034),
        ]
        voice_boxes = [
            OCRBox("ボイスデータをダウンロードして、ストーリーを読みますか？", 0.9, 0.233, 0.208, 0.538, 0.044),
            OCRBox("次のストーリーを連続で読む。", 1.0, 0.404, 0.667, 0.260, 0.041),
            OCRBox("キャンセル", 1.0, 0.283, 0.762, 0.096, 0.044),
            OCRBox("ボイスなし", 1.0, 0.455, 0.770, 0.095, 0.034),
            OCRBox("ボイスあり", 1.0, 0.625, 0.762, 0.100, 0.044),
        ]
        frames = [
            (object(), top_rgb, ep_top_boxes),
            (object(), top_rgb, ep_top_boxes),
            (object(), blank_rgb, ep_bot_boxes),
            (object(), blank_rgb, voice_boxes),
        ]
        frame_iter = iter(frames)
        taps: list[str] = []
        swipe_dirs: list[str] = []

        app_cfg = AppConfig(auto_focus_game=False, use_native_bridge=False)
        story_cfg = AutoStoryConfig(tap_burst_count=1, tap_interval_s=0.0, poll_interval_s=0.0)
        runner = AutoStoryRunner(app_cfg=app_cfg, story_cfg=story_cfg)

        def fake_capture():
            try:
                return next(frame_iter)
            except StopIteration:
                runner.request_stop()
                return (None, None, [])

        def fake_tap(nx, ny, label="", hold_s=0.06, force_mouse=False):
            taps.append(label)
            return True

        def fake_swipe(x1, y1, x2, y2, steps=16, duration_s=0.34, force_mouse=False):
            swipe_dirs.append("down" if y1 > y2 else "up")
            return True

        with patch.object(runner.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_story._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_story.find_pjsekai_window", return_value=object()), \
             patch.object(runner, "_ensure_bridge", return_value=False), \
             patch("src.auto_story.VisionOCR") as mock_ocr_cls, \
             patch.object(runner, "_capture_and_ocr", side_effect=fake_capture), \
             patch.object(runner, "_tap_norm", side_effect=fake_tap), \
             patch.object(runner, "_swipe_norm", side_effect=fake_swipe), \
             patch.object(runner, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            runner.run()

        self.assertEqual(swipe_dirs, ["down"])
        self.assertEqual(taps, ["ep_1"])

    def test_state_machine_reward_popup_verifies_clean_episode_list_then_returns(self) -> None:
        """Reward popup signals chapter end -> verify full Episode List has no unread/SKIP -> click Back to Chapter Select."""
        blank_rgb = np.full((540, 960, 3), 245, dtype=np.uint8)
        dialogue_boxes = [OCRBox("一歌", 0.9, 0.18, 0.72, 0.06, 0.03)]
        reward_boxes = [
            OCRBox("イベントストーリー", 0.9, 0.573, 0.132, 0.138, 0.027),
            OCRBox("ストーリー読了報酬", 0.98, 0.35, 0.22, 0.30, 0.045),
            OCRBox("クリスタル×50 を獲得しました", 0.95, 0.30, 0.48, 0.40, 0.04),
            OCRBox("閉じる", 0.99, 0.44, 0.78, 0.12, 0.05),
        ]
        ep_top_clean = [
            OCRBox("イベントストーリー", 1.0, 0.573, 0.132, 0.138, 0.027),
            OCRBox("第8話", 0.9, 0.547, 0.272, 0.047, 0.035),
            OCRBox("第4話", 0.9, 0.547, 0.903, 0.047, 0.032),
        ]
        ep_bot_clean = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("第4話", 0.9, 0.544, 0.383, 0.047, 0.034),
            OCRBox("第1話", 0.9, 0.544, 0.868, 0.047, 0.034),
        ]
        empty_chap_boxes = [
            OCRBox("ストーリー完読率", 1.0, 0.427, 0.021, 0.092, 0.023),
            OCRBox("条件に一致するストーリーがありません", 0.95, 0.30, 0.45, 0.40, 0.04),
        ]

        # Sequence:
        # 1-2. Detect reading -> 3. Reading tap -> 4. Reward popup (clicks reward:閉じる, sets reward_popup_seen)
        # -> 5-6. Episode List top clean (2-frame confirm -> PHASE_VERIFYING_CHAPTER_COMPLETE, no 4s wait needed!)
        # -> 7. Verify top clean (swipes down to check 第1話)
        # -> 8. Verify bottom clean with 第1話 (confirmed clean -> PHASE_RETURNING_TO_CHAPTER_SELECT)
        # -> 9. Returning phase taps story_ep_back -> 10. Chapter Select (chapters_read=1)
        # -> 11-12. Empty Chapter Select (2-frame confirm -> stop!)
        frames = [
            (object(), blank_rgb, dialogue_boxes),
            (object(), blank_rgb, dialogue_boxes),
            (object(), blank_rgb, dialogue_boxes),
            (object(), blank_rgb, reward_boxes),
            (object(), blank_rgb, ep_top_clean),
            (object(), blank_rgb, ep_top_clean),
            (object(), blank_rgb, ep_top_clean),
            (object(), blank_rgb, ep_bot_clean),
            (object(), blank_rgb, ep_bot_clean),
            (object(), blank_rgb, empty_chap_boxes),
            (object(), blank_rgb, empty_chap_boxes),
            (object(), blank_rgb, empty_chap_boxes),
        ]
        frame_iter = iter(frames)
        taps: list[str] = []
        swipe_dirs: list[str] = []

        app_cfg = AppConfig(auto_focus_game=False, use_native_bridge=False)
        story_cfg = AutoStoryConfig(tap_burst_count=1, tap_interval_s=0.0, poll_interval_s=0.0)
        runner = AutoStoryRunner(app_cfg=app_cfg, story_cfg=story_cfg)

        def fake_capture():
            try:
                return next(frame_iter)
            except StopIteration:
                runner.request_stop()
                return (None, None, [])

        def fake_tap(nx, ny, label="", hold_s=0.06, force_mouse=False):
            taps.append(label)
            return True

        def fake_swipe(x1, y1, x2, y2, steps=16, duration_s=0.34, force_mouse=False):
            swipe_dirs.append("down" if y1 > y2 else "up")
            return True

        with patch.object(runner.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_story._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_story.find_pjsekai_window", return_value=object()), \
             patch.object(runner, "_ensure_bridge", return_value=False), \
             patch("src.auto_story.VisionOCR") as mock_ocr_cls, \
             patch.object(runner, "_capture_and_ocr", side_effect=fake_capture), \
             patch.object(runner, "_tap_norm", side_effect=fake_tap), \
             patch.object(runner, "_swipe_norm", side_effect=fake_swipe), \
             patch.object(runner, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            summary = runner.run()

        self.assertEqual(summary.chapters_read, 1)
        self.assertIn("全部阅读完毕", summary.finished_reason)
        self.assertEqual(swipe_dirs, ["down"])
        self.assertEqual(taps, ["story_tap", "reward:閉じる", "story_ep_back"])

    def test_state_machine_reward_popup_rechecks_and_reads_remaining_unread_before_returning(self) -> None:
        """If reward popup closes into Episode List that still has unread `!` episodes below, read them first before backing out."""
        blank_rgb = np.full((540, 960, 3), 245, dtype=np.uint8)
        checked_rgb = blank_rgb.copy()
        checked_rgb[int(0.667 * 540) - 8:int(0.667 * 540) + 16, int(0.376 * 960) - 10:int(0.376 * 960) + 10] = (250, 134, 179)

        bot_unread_rgb = blank_rgb.copy()
        # Paint pink `!` on 第1話 (cy≈0.885 -> y in [0.82, 0.85])
        bot_unread_rgb[int(0.82 * 540):int(0.85 * 540), 873:902] = (235, 98, 137)

        dialogue_boxes = [OCRBox("一歌", 0.9, 0.18, 0.72, 0.06, 0.03)]
        reward_boxes = [
            OCRBox("ストーリー読了報酬", 0.98, 0.35, 0.22, 0.30, 0.045),
            OCRBox("閉じる", 0.99, 0.44, 0.78, 0.12, 0.05),
        ]
        ep_top_clean = [
            OCRBox("イベントストーリー", 1.0, 0.573, 0.132, 0.138, 0.027),
            OCRBox("第8話", 0.9, 0.547, 0.272, 0.047, 0.035),
            OCRBox("i", 0.9, 0.950, 0.280, 0.025, 0.040),
            OCRBox("第5話", 0.9, 0.547, 0.759, 0.047, 0.035),
            OCRBox("i", 0.9, 0.950, 0.768, 0.025, 0.040),
        ]
        ep_bot_has_unread = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("第2話", 0.9, 0.544, 0.707, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.715, 0.025, 0.040),
            OCRBox("第1話", 0.9, 0.544, 0.868, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.875, 0.025, 0.040),
        ]
        ep_bot_clean = [
            OCRBox("イベントストーリー", 1.0, 0.570, 0.134, 0.140, 0.027),
            OCRBox("第2話", 0.9, 0.544, 0.707, 0.047, 0.032),
            OCRBox("i", 0.9, 0.950, 0.715, 0.025, 0.040),
            OCRBox("第1話", 0.9, 0.544, 0.868, 0.047, 0.034),
            OCRBox("i", 0.9, 0.950, 0.875, 0.025, 0.040),
        ]
        voice_boxes = [
            OCRBox("ボイスデータをダウンロードして、ストーリーを読みますか？", 0.9, 0.233, 0.208, 0.538, 0.044),
            OCRBox("次のストーリーを連続で読む。", 1.0, 0.404, 0.667, 0.260, 0.041),
            OCRBox("キャンセル", 1.0, 0.283, 0.762, 0.096, 0.044),
            OCRBox("ボイスなし", 1.0, 0.455, 0.770, 0.095, 0.034),
            OCRBox("ボイスあり", 1.0, 0.625, 0.762, 0.100, 0.044),
        ]
        empty_chap_boxes = [
            OCRBox("ストーリー完読率", 1.0, 0.427, 0.021, 0.092, 0.023),
            OCRBox("条件に一致するストーリーがありません", 0.95, 0.30, 0.45, 0.40, 0.04),
        ]

        # Sequence:
        # 1-2. Detect reading -> 3. Reward popup #1 -> 4-5. Ep list top clean -> 6. Verify top clean (swipe down)
        # -> 7. Verify bottom sees 第1話(!) -> jumps to PHASE_FINDING_EPISODE (NOT returning!)
        # -> 8. PHASE_FINDING_EPISODE taps ep_1 -> 9. Voice dialog detected -> 10. Voice dialog checked (tap ボイスなし)
        # -> 11. Dialogue (enter reading) -> 12. Reward popup #2 -> 13-14. Ep list bottom clean (2-frame confirm)
        # -> 15. Verify bottom clean (第1話 visible & no unread/SKIP -> PHASE_RETURNING_TO_CHAPTER_SELECT)
        # -> 16. Tap story_ep_back -> 17. Chapter Select (chapters_read=1) -> 18-19. Empty -> stop!
        frames = [
            (object(), blank_rgb, dialogue_boxes),
            (object(), blank_rgb, dialogue_boxes),
            (object(), blank_rgb, reward_boxes),
            (object(), blank_rgb, ep_top_clean),
            (object(), blank_rgb, ep_top_clean),
            (object(), blank_rgb, ep_top_clean),
            (object(), bot_unread_rgb, ep_bot_has_unread),
            (object(), bot_unread_rgb, ep_bot_has_unread),
            (object(), checked_rgb, voice_boxes),
            (object(), checked_rgb, voice_boxes),
            (object(), blank_rgb, dialogue_boxes),
            (object(), blank_rgb, reward_boxes),
            (object(), blank_rgb, ep_bot_clean),
            (object(), blank_rgb, ep_bot_clean),
            (object(), blank_rgb, ep_bot_clean),
            (object(), blank_rgb, ep_bot_clean),
            (object(), blank_rgb, empty_chap_boxes),
            (object(), blank_rgb, empty_chap_boxes),
            (object(), blank_rgb, empty_chap_boxes),
        ]
        frame_iter = iter(frames)
        taps: list[str] = []

        app_cfg = AppConfig(auto_focus_game=False, use_native_bridge=False)
        story_cfg = AutoStoryConfig(tap_burst_count=1, tap_interval_s=0.0, poll_interval_s=0.0)
        runner = AutoStoryRunner(app_cfg=app_cfg, story_cfg=story_cfg)

        def fake_capture():
            try:
                return next(frame_iter)
            except StopIteration:
                runner.request_stop()
                return (None, None, [])

        def fake_tap(nx, ny, label="", hold_s=0.06, force_mouse=False):
            taps.append(label)
            return True

        with patch.object(runner.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_story._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_story.find_pjsekai_window", return_value=object()), \
             patch.object(runner, "_ensure_bridge", return_value=False), \
             patch("src.auto_story.VisionOCR") as mock_ocr_cls, \
             patch.object(runner, "_capture_and_ocr", side_effect=fake_capture), \
             patch.object(runner, "_tap_norm", side_effect=fake_tap), \
             patch.object(runner, "_swipe_norm", return_value=True), \
             patch.object(runner, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            summary = runner.run()

        self.assertEqual(summary.chapters_read, 1)
        self.assertEqual(
            taps,
            ["reward:閉じる", "ep_1", "story_no_voice", "reward:閉じる", "story_ep_back"],
        )


class TestAutoAPMaxLevel(unittest.TestCase):
    def test_max_level_stops_when_lowest_song_exceeds_limit(self) -> None:
        catalog = MusicCatalog()
        catalog.load()
        # Pick any song with master level >= 30
        high_music = next(
            m for m in catalog.musics.values()
            if "master" in m.difficulties and m.difficulties["master"].play_level >= 31
        )
        high_lv = high_music.difficulties["master"].play_level

        app_cfg = AppConfig(auto_focus_game=False, use_native_bridge=False)
        loop_cfg = AutoAPConfig(difficulty="master", max_level=high_lv - 1)
        runner = AutoAPRunner(app_cfg=app_cfg, loop_cfg=loop_cfg, catalog=catalog)

        fake_rec = SongRecognitionResult(
            on_song_select=True,
            is_empty_list=False,
            music=high_music,
            difficulty="master",
            confidence=0.98,
            decide_pos=(0.80, 0.82),
        )
        dummy_rgb = np.zeros((100, 100, 3), dtype=np.uint8)

        with patch.object(runner.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_ap._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_ap.find_pjsekai_window", return_value=object()), \
             patch("src.auto_ap.VisionOCR") as mock_ocr_cls, \
             patch.object(runner, "_capture_and_ocr", return_value=(object(), dummy_rgb, [])), \
             patch("src.auto_ap.recognize_song_select", return_value=fake_rec), \
             patch.object(runner, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            summary = runner.run()

        self.assertEqual(summary.songs_played, 0)
        self.assertIn(f"Lv.{high_lv}", summary.finished_reason)
        self.assertIn(f"Lv.{high_lv - 1}", summary.finished_reason)

    def test_max_level_plus_boundary(self) -> None:
        catalog = MusicCatalog()
        catalog.load()
        plus_30 = next(
            m for m in catalog.musics.values()
            if "master" in m.difficulties
            and m.difficulties["master"].play_level == 30
            and m.difficulties["master"].is_plus
        )
        plain_31 = next(
            m for m in catalog.musics.values()
            if "master" in m.difficulties
            and m.difficulties["master"].play_level == 31
            and not m.difficulties["master"].is_plus
        )
        dummy_rgb = np.zeros((100, 100, 3), dtype=np.uint8)

        # 1. Limit = 30 -> Lv.30+ exceeds limit and stops
        runner_30 = AutoAPRunner(
            app_cfg=AppConfig(auto_focus_game=False, use_native_bridge=False),
            loop_cfg=AutoAPConfig(difficulty="master", max_level=30),
            catalog=catalog,
        )
        rec_30p = SongRecognitionResult(
            on_song_select=True,
            is_empty_list=False,
            music=plus_30,
            difficulty="master",
            confidence=0.98,
            decide_pos=(0.80, 0.82),
        )
        with patch.object(runner_30.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_ap._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_ap.find_pjsekai_window", return_value=object()), \
             patch("src.auto_ap.VisionOCR") as mock_ocr_cls, \
             patch.object(runner_30, "_capture_and_ocr", return_value=(object(), dummy_rgb, [])), \
             patch("src.auto_ap.recognize_song_select", return_value=rec_30p), \
             patch.object(runner_30, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            summary_30 = runner_30.run()
        self.assertEqual(summary_30.songs_played, 0)
        self.assertIn("Lv.30+", summary_30.finished_reason)
        self.assertIn("Lv.30", summary_30.finished_reason)

        # 2. Limit = "30+" -> Lv.31 exceeds limit and stops with Lv.30+ label
        runner_30p = AutoAPRunner(
            app_cfg=AppConfig(auto_focus_game=False, use_native_bridge=False),
            loop_cfg=AutoAPConfig(difficulty="master", max_level="30+"),
            catalog=catalog,
        )
        rec_31 = SongRecognitionResult(
            on_song_select=True,
            is_empty_list=False,
            music=plain_31,
            difficulty="master",
            confidence=0.98,
            decide_pos=(0.80, 0.82),
        )
        with patch.object(runner_30p.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_ap._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_ap.find_pjsekai_window", return_value=object()), \
             patch("src.auto_ap.VisionOCR") as mock_ocr_cls, \
             patch.object(runner_30p, "_capture_and_ocr", return_value=(object(), dummy_rgb, [])), \
             patch("src.auto_ap.recognize_song_select", return_value=rec_31), \
             patch.object(runner_30p, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            summary_30p = runner_30p.run()
        self.assertEqual(summary_30p.songs_played, 0)
        self.assertIn("Lv.31", summary_30p.finished_reason)
        self.assertIn("Lv.30+", summary_30p.finished_reason)

        # 3. Limit = "30+" -> Lv.30+ is ALLOWED (passes level check and reaches chart preparation)
        runner_allow = AutoAPRunner(
            app_cfg=AppConfig(auto_focus_game=False, use_native_bridge=False),
            loop_cfg=AutoAPConfig(difficulty="master", max_level="30+"),
            catalog=catalog,
        )
        reached_prep = {"called": False}

        def stop_at_prep(*_args, **_kwargs):
            reached_prep["called"] = True
            runner_allow.request_stop()
            return (object(), None, None)

        with patch.object(runner_allow.driver, "is_accessibility_trusted", return_value=True), \
             patch("src.auto_ap._ScreenSampler.has_permission", return_value=True), \
             patch("src.auto_ap.find_pjsekai_window", return_value=object()), \
             patch("src.auto_ap.VisionOCR") as mock_ocr_cls, \
             patch.object(runner_allow, "_capture_and_ocr", return_value=(object(), dummy_rgb, [])), \
             patch("src.auto_ap.recognize_song_select", return_value=rec_30p), \
             patch.object(runner_allow, "_prepare_chart", side_effect=stop_at_prep), \
             patch.object(runner_allow, "_enter_live_from_confirm", return_value=False), \
             patch.object(runner_allow, "_sleep", return_value=True):
            mock_ocr_cls.return_value.close.return_value = None
            summary_allow = runner_allow.run()
        self.assertTrue(reached_prep["called"])
        self.assertNotIn("高于设定上限", summary_allow.finished_reason)


if __name__ == "__main__":
    unittest.main()
