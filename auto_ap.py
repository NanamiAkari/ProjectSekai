#!/usr/bin/env python3
"""Project Sekai (JP) 选歌列表自动连续 AP 脚本。

用法示例：
  # 只读诊断：识别当前选歌页面选中的曲目、难度、決定按钮位置及是否为空列表（不点击、不打歌）
  python3 auto_ap.py --diagnose

  # 全自动连续 AP 当前筛选的未 AP 列表直到列表为空（自动识别当前高亮难度，按 F9/Esc 随时急停）
  python3 auto_ap.py

  # 手动锁定难度为 MASTER，每首歌失败最多重试 2 次，最多连续打 10 首
  python3 auto_ap.py --difficulty master --max-retries 2 --max-songs 10
"""
from __future__ import annotations

import argparse
import sys

from src.auto_ap import AutoAPConfig, AutoAPRunner
from src.catalog import DIFFICULTY_ORDER, normalize_config_level, parse_level_value
from src.config import load_config


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Project Sekai (JP) 选歌未 AP 列表全自动连打脚本（按 F9 / Esc 随时急停）"
    )
    p.add_argument(
        "--diagnose",
        action="store_true",
        help="只读诊断：仅识别当前选歌画面中的曲目、难度与空列表状态，不执行点击或打歌",
    )
    p.add_argument(
        "--difficulty",
        choices=DIFFICULTY_ORDER,
        default=None,
        help="强制指定难度（默认自动识别右侧高亮难度圆圈）",
    )
    p.add_argument(
        "--max-level",
        type=str,
        default="0",
        help="仅打该难度等级及以下的歌（支持如 30、30+、31+，0 表示不限；需在选歌页按楽曲Lv.升序排列）",
    )
    p.add_argument(
        "--max-songs",
        type=int,
        default=0,
        help="最多连续演奏曲目数（0 表示不限，直到当前筛选列表为空）",
    )
    p.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="单曲未达成 AP 时的最大重试次数（默认 3，含失败自适应微调，防止死循环）",
    )
    p.add_argument(
        "--no-retry-again",
        action="store_true",
        help="未 AP 时不点「もう一度」，而是统一返回选歌页重新识别",
    )
    p.add_argument(
        "--no-auto-tune",
        action="store_true",
        help="禁用未 AP 时的 visual_trigger_lead_ms 失败自适应微调",
    )
    p.add_argument(
        "--many-late-threshold",
        type=int,
        default=15,
        help="判定为大量 LATE/FAST（疑似首音触发偶发异常、仅原地重试不调参）的数量阈值（默认 15）",
    )
    p.add_argument(
        "--click-mode",
        choices=["auto", "bridge", "mouse"],
        default="auto",
        help="菜单点击通道（auto=优先 PlayTools 触控桥，失败自动回退鼠标点击）",
    )
    p.add_argument(
        "--lead",
        type=float,
        default=None,
        help="临时覆盖全局管线提前量 (ms)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    app_cfg = load_config()
    if args.lead is not None:
        app_cfg.lead_ms = float(args.lead)
    # Continuous auto-AP relies on visual first-note sync
    app_cfg.sync_mode = "visual_first_note"

    max_lv = normalize_config_level(args.max_level)
    loop_cfg = AutoAPConfig(
        difficulty=args.difficulty,
        max_level=max_lv if parse_level_value(max_lv) > 0 else None,
        max_songs=max(0, args.max_songs),
        max_retries_per_song=max(0, args.max_retries),
        retry_via_again=not args.no_retry_again,
        auto_tune_visual_lead=not args.no_auto_tune,
        many_late_threshold=max(5, args.many_late_threshold),
        click_mode=args.click_mode,
    )

    runner = AutoAPRunner(app_cfg=app_cfg, loop_cfg=loop_cfg)

    if args.diagnose:
        rec = runner.diagnose_current_screen()
        print("=== PJSK 选歌页面只读识别诊断 ===")
        print(f"是否在选歌页: {rec.on_song_select}")
        print(f"列表是否为空: {rec.is_empty_list}")
        print(f"OCR 曲名:     {rec.ocr_title!r}")
        print(f"OCR 作曲:     {rec.ocr_composer!r}")
        print(f"OCR 难度等级: {rec.ocr_levels}")
        print(f"高亮难度:     {rec.difficulty}")
        if rec.music is not None:
            lv = (
                rec.music.difficulties[rec.difficulty].level_label
                if rec.difficulty and rec.difficulty in rec.music.difficulties
                else "?"
            )
            print(f"匹配曲目:     [{rec.music.id:03d}] {rec.music.title} ({rec.music.composer}) · {str(rec.difficulty).upper()} Lv.{lv}")
            print(f"匹配置信度:   {rec.confidence * 100:.1f}%")
        else:
            print("匹配曲目:     未匹配")
        print(f"決定按钮坐标: {rec.decide_pos}")
        print(f"说明:         {rec.reason}")
        return 0 if (rec.is_empty_list or rec.music is not None) else 2

    summary = runner.run()
    print("\n================ 连续自动 AP 总结 ================")
    print(f"结束原因: {summary.finished_reason}")
    print(f"总演奏局数: {summary.songs_played} | 识别 AP: {summary.ap_count} | 非 AP: {summary.non_ap_count}")
    print(f"总耗时: {summary.total_elapsed_s:.1f}s")
    for r in summary.records:
        print(
            f"  - [{r.music_id:03d}] {r.title} ({r.difficulty.upper()}) "
            f"第{r.attempt}次 -> {r.result} ({r.detail or '-'}) [{r.elapsed_s:.1f}s]"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
