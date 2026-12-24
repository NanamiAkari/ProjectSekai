#!/usr/bin/env python3
"""Unified CLI & GUI launcher for Project Sekai (JP) macOS PlayCover Auto Planner."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from src.catalog import MusicCatalog
from src.config import PROJECT_ROOT, detect_playcover_resolution, load_config, save_config
from src.contact_plan import build_contact_plan, simulate_plan
from src.input_driver import PlaybackRunner, focus_pjsekai_window, get_driver
from src.native_touch import NativeTouchBridge, build_native_touch_plan
from src.playmap_gen import export_playmap, install_to_playcover
from src.sus_parser import parse_sus_file
from src.sync_detector import compute_adjusted_watch_y, find_pjsekai_window, wait_for_visual_first_note


def cmd_search(query: str) -> int:
    cat = MusicCatalog()
    cat.load()
    hits = cat.search(query, limit=25)
    for m in hits:
        diffs = ", ".join(f"{d.difficulty}:{d.level_label}" for d in m.sorted_difficulties())
        print(f"[{m.id:03d}] {m.title} ({m.composer}) | {diffs}")
    return 0


def cmd_install_keymap() -> int:
    cfg = load_config()
    res = detect_playcover_resolution()
    installed, backup = install_to_playcover(cfg)
    exported = export_playmap(cfg, PROJECT_ROOT / "data" / "pjsk_12lane.playmap")
    print(f"Detected PlayCover resolution: {res}")
    print(f"Installed keymap to: {installed}")
    if str(backup):
        print(f"Backed up previous keymap to: {backup}")
    print(f"Exported standalone playmap to: {exported}")
    return 0


def cmd_verify(music_id: int, difficulty: str) -> int:
    cfg = load_config()
    cat = MusicCatalog()
    cat.load()
    m = cat.musics.get(music_id)
    title = m.title if m else f"Music {music_id}"
    sus_path = cat.fetch_sus(music_id, difficulty)
    chart = parse_sus_file(sus_path)
    plan = build_contact_plan(chart, cfg)
    report = simulate_plan(chart, plan, cfg)

    print(f"=== [{music_id}] {title} ({difficulty.upper()}) ===")
    print(f"Chart summary: {chart.summary()}")
    print(f"Scheduled atomic key events: {len(plan.events)}")
    print(report.format_summary())
    return 0 if report.is_clean else 2


def cmd_play(music_id: int, difficulty: str, mode: str, lead_ms: float | None, dry_run: bool) -> int:
    cfg = load_config()
    if lead_ms is not None:
        cfg.lead_ms = lead_ms
    cfg.sync_mode = mode
    save_config(cfg)

    if not dry_run and not get_driver().is_accessibility_trusted():
        print("错误：未授予 macOS 辅助功能（Accessibility）权限，无法发送键盘事件。")
        return 1

    cat = MusicCatalog()
    cat.load()
    m = cat.musics.get(music_id)
    title = m.title if m else f"Music {music_id}"
    sus_path = cat.fetch_sus(music_id, difficulty)
    chart = parse_sus_file(sus_path)
    plan = build_contact_plan(chart, cfg)
    report = simulate_plan(chart, plan, cfg)
    print(f"装载曲目: [{music_id}] {title} ({difficulty.upper()})")
    print(report.format_summary())

    runner = PlaybackRunner(log_fn=print)
    if mode == "manual_first_note":
        print(f"待命中：请在首个音符到达判定线瞬间按 F8 启动（按 F9/Esc 取消）...")
        if not runner.wait_for_hotkey():
            print("已取消。")
            return 0
        anchor_ns = time.perf_counter_ns()
        chart_t = chart.first_note_time
    else:
        first_t, first_l, first_r, first_kind = chart.first_note_visual_info()
        first_ts = chart.first_note_approach_time_scale()
        _, extra_lead_ms = compute_adjusted_watch_y(cfg.visual_watch_y, cfg.judge_y, first_ts)
        res = wait_for_visual_first_note(
            runner,
            cfg,
            first_l,
            first_r,
            log_fn=print,
            first_note_kind=first_kind,
            first_note_time_scale=first_ts,
        )
        if res is None:
            print("已取消。")
            return 0
        anchor_ns, reason = res
        eff_lead_ms = cfg.visual_trigger_lead_ms + extra_lead_ms
        chart_t = first_t if reason == "manual_override" else first_t - eff_lead_ms / 1000.0

    bridge = None
    bridge_info = None
    if not dry_run and cfg.use_native_bridge:
        bridge = NativeTouchBridge()
        bridge_info = bridge.ping(timeout=0.2)
        if bridge_info is None:
            bridge.close()
            bridge = None

    if bridge is not None and bridge_info is not None:
        native_plan = build_native_touch_plan(chart, cfg)
        print(
            f"使用 PlayTools 原生多指触控桥 ({bridge_info['win_w']:.0f}x{bridge_info['win_h']:.0f})，"
            f"批次 {len(native_plan.batches)}，峰值 {native_plan.max_simultaneous_fingers} 指。"
        )
        try:
            dispatched, jitter = runner.execute_native_plan(
                plan=native_plan,
                anchor_perf_ns=anchor_ns,
                chart_time_at_anchor=chart_t,
                lead_ms=cfg.lead_ms,
                dry_run=dry_run,
                bridge=bridge,
            )
        finally:
            bridge.close()
        print(f"完成：派发 {dispatched}/{len(native_plan.batches)} 批，峰值抖动 {jitter:.2f}ms。")
        return 0

    win_now = None if dry_run else find_pjsekai_window()
    win_rect = win_now.content_rect() if win_now is not None else None
    if not dry_run and cfg.use_mouse_slide and win_rect is None:
        print("提示：未检测到游戏窗口坐标，自动回退为纯 12 轨键盘滑条模式。")
        cfg.use_mouse_slide = False
        plan = build_contact_plan(chart, cfg)

    dispatched, jitter = runner.execute_plan(
        plan=plan,
        anchor_perf_ns=anchor_ns,
        chart_time_at_anchor=chart_t,
        lead_ms=cfg.lead_ms,
        dry_run=dry_run,
        window_rect=win_rect,
    )
    print(f"完成：派发 {dispatched}/{len(plan.events)} 条事件，峰值抖动 {jitter:.2f}ms。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Project Sekai (JP) macOS PlayCover Auto Planner")
    parser.add_argument("--search", type=str, help="搜索日服曲目（支持歌名/假名/ID）")
    parser.add_argument("--install-keymap", action="store_true", help="生成并写入 PlayCover 12 轨键位配置")
    parser.add_argument("--verify", nargs=2, metavar=("MUSIC_ID", "DIFF"), help="拉取谱面并执行 120Hz 离线回放校验")
    parser.add_argument("--play", nargs=2, metavar=("MUSIC_ID", "DIFF"), help="命令行模式执行演奏")
    parser.add_argument(
        "--mode",
        choices=["manual_first_note", "visual_first_note"],
        default="visual_first_note",
        help="同步触发模式",
    )
    parser.add_argument("--lead", type=float, default=None, help="全局管线提前量 (ms)")
    parser.add_argument("--dry-run", action="store_true", help="仅测试时钟调度，不实际发送按键")
    parser.add_argument("--auto-ap", action="store_true", help="启动选歌页未 AP 列表全自动连打脚本")
    parser.add_argument("--diagnose-screen", action="store_true", help="只读诊断当前选歌页曲目与难度识别")

    args = parser.parse_args()
    if args.auto_ap or args.diagnose_screen:
        import auto_ap as auto_ap_cli

        cli_args = []
        if args.diagnose_screen:
            cli_args.append("--diagnose")
        if args.lead is not None:
            cli_args.extend(["--lead", str(args.lead)])
        return auto_ap_cli.main(cli_args)
    if args.search is not None:
        return cmd_search(args.search)
    if args.install_keymap:
        return cmd_install_keymap()
    if args.verify:
        return cmd_verify(int(args.verify[0]), args.verify[1])
    if args.play:
        return cmd_play(int(args.play[0]), args.play[1], args.mode, args.lead, args.dry_run)

    from src.gui import launch_gui

    launch_gui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
