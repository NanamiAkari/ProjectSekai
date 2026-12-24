"""Dark-themed macOS Tkinter control panel for Project Sekai PlayCover Auto Planner."""
from __future__ import annotations

import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import List, Optional

from .catalog import DIFFICULTY_ORDER, MusicCatalog, MusicEntry
from .config import (
    AppConfig,
    PROJECT_ROOT,
    detect_playcover_resolution,
    load_config,
    recommended_lane_geometry,
    save_config,
)
from .contact_plan import ContactPlan, build_contact_plan, simulate_plan
from .input_driver import PlaybackRunner, focus_pjsekai_window, get_driver
from .playmap_gen import export_playmap, install_to_playcover
from .sus_parser import ParsedChart, parse_sus_file
from .sync_detector import compute_adjusted_watch_y, wait_for_visual_first_note

BG = "#1b1d26"
CARD = "#242736"
INPUT_BG = "#14161e"
FG = "#e8eaf6"
MUTED = "#9aa0b8"
ACCENT = "#66d9ef"
GOOD = "#50fa7b"
WARN = "#ffb86c"
DANGER = "#ff5555"


class PjskAutoApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("PJSK AUTO · macOS PlayCover 谱面调度台")
        self.root.geometry("920x720")
        self.root.configure(bg=BG)

        self.cfg: AppConfig = load_config()
        self.catalog = MusicCatalog()
        self.filtered_musics: List[MusicEntry] = []
        self.selected_music: Optional[MusicEntry] = None
        self.current_chart: Optional[ParsedChart] = None
        self.current_plan: Optional[ContactPlan] = None

        self.runner: Optional[PlaybackRunner] = None
        self.worker_thread: Optional[threading.Thread] = None

        self._setup_style()
        self._build_ui()
        self._load_catalog_async(force=False)

    def _setup_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground=FG, font=("PingFang SC", 12))
        style.configure("Card.TLabel", background=CARD, foreground=FG, font=("PingFang SC", 12))
        style.configure("Muted.TLabel", background=CARD, foreground=MUTED, font=("PingFang SC", 11))
        style.configure("Title.TLabel", background=BG, foreground=ACCENT, font=("PingFang SC", 16, "bold"))
        style.configure("TCombobox", fieldbackground=INPUT_BG, background=CARD, foreground=FG)

    def _build_ui(self) -> None:
        # Header
        top = tk.Frame(self.root, bg=BG, padx=16, pady=12)
        top.pack(fill=tk.X)
        tk.Label(
            top, text="PJSK AUTO", bg=BG, fg=ACCENT, font=("SF Pro Display", 18, "bold")
        ).pack(side=tk.LEFT)
        tk.Label(
            top,
            text="  PlayCover 外部原生键位 · 120Hz 多轨触点调度与离线回放",
            bg=BG,
            fg=MUTED,
            font=("PingFang SC", 12),
        ).pack(side=tk.LEFT)

        self.status_var = tk.StringVar(value="待命中")
        self.status_badge = tk.Label(
            top,
            textvariable=self.status_var,
            bg="#2b3147",
            fg=GOOD,
            padx=12,
            pady=4,
            font=("PingFang SC", 12, "bold"),
        )
        self.status_badge.pack(side=tk.RIGHT)

        # Main split container
        body = tk.Frame(self.root, bg=BG, padx=16)
        body.pack(fill=tk.BOTH, expand=True)

        # Left column: Song search & selection
        left = tk.Frame(body, bg=CARD, padx=12, pady=12)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 10))

        search_row = tk.Frame(left, bg=CARD)
        search_row.pack(fill=tk.X, pady=(0, 8))
        tk.Label(search_row, text="曲目搜索:", bg=CARD, fg=FG, font=("PingFang SC", 12)).pack(side=tk.LEFT)
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh_song_list())
        search_entry = tk.Entry(
            search_row,
            textvariable=self.search_var,
            bg=INPUT_BG,
            fg=FG,
            insertbackground=FG,
            relief=tk.FLAT,
            font=("PingFang SC", 12),
        )
        search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8, ipady=4)

        tk.Button(
            search_row,
            text="刷新曲库",
            command=lambda: self._load_catalog_async(force=True),
            bg="#32374d",
            fg=FG,
            relief=tk.FLAT,
            padx=8,
            pady=4,
        ).pack(side=tk.RIGHT)

        list_wrap = tk.Frame(left, bg=INPUT_BG)
        list_wrap.pack(fill=tk.BOTH, expand=True)
        self.song_listbox = tk.Listbox(
            list_wrap,
            bg=INPUT_BG,
            fg=FG,
            selectbackground="#3d4b78",
            selectforeground="#ffffff",
            relief=tk.FLAT,
            font=("PingFang SC", 12),
            activestyle="none",
        )
        sb = tk.Scrollbar(list_wrap, command=self.song_listbox.yview)
        self.song_listbox.configure(yscrollcommand=sb.set)
        self.song_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.song_listbox.bind("<<ListboxSelect>>", self._on_song_select)

        diff_row = tk.Frame(left, bg=CARD, pady=8)
        diff_row.pack(fill=tk.X)
        tk.Label(diff_row, text="难度:", bg=CARD, fg=FG, font=("PingFang SC", 12)).pack(side=tk.LEFT)
        self.diff_var = tk.StringVar(value=self.cfg.last_difficulty)
        self.diff_combo = ttk.Combobox(
            diff_row, textvariable=self.diff_var, state="readonly", width=22
        )
        self.diff_combo.pack(side=tk.LEFT, padx=8)

        tk.Button(
            diff_row,
            text="拉取并120Hz校验",
            command=self._verify_selected_async,
            bg="#37476e",
            fg=FG,
            relief=tk.FLAT,
            padx=10,
            pady=4,
        ).pack(side=tk.RIGHT)

        # Right column: Controls & calibration
        right = tk.Frame(body, bg=CARD, padx=14, pady=12, width=380)
        right.pack(side=tk.RIGHT, fill=tk.Y)
        right.pack_propagate(False)

        tk.Label(
            right, text="同步与时序参数", bg=CARD, fg=ACCENT, font=("PingFang SC", 13, "bold")
        ).pack(anchor="w", pady=(0, 6))

        # Sync mode
        self.sync_mode_var = tk.StringVar(value=self.cfg.sync_mode)
        modes = [
            ("visual_first_note", "视觉首音自动捕获（推荐：监测首键轨）"),
            ("manual_first_note", "手动首音同步（首键到线按 F8）"),
        ]
        for val, label in modes:
            tk.Radiobutton(
                right,
                text=label,
                variable=self.sync_mode_var,
                value=val,
                bg=CARD,
                fg=FG,
                selectcolor=INPUT_BG,
                activebackground=CARD,
                activeforeground=ACCENT,
                font=("PingFang SC", 11),
            ).pack(anchor="w")

        params_grid = tk.Frame(right, bg=CARD, pady=8)
        params_grid.pack(fill=tk.X)

        self.lead_var = tk.StringVar(value=str(self.cfg.lead_ms))
        self.flick_lead_var = tk.StringVar(value=str(self.cfg.flick_lead_ms))
        self.vis_lead_var = tk.StringVar(value=str(self.cfg.visual_trigger_lead_ms))

        self._add_param(params_grid, 0, "全局管线提前量 (ms):", self.lead_var)
        self._add_param(params_grid, 1, "Flick 提前量 (ms):", self.flick_lead_var)
        self._add_param(params_grid, 2, "视觉触发提前量 (ms):", self.vis_lead_var)

        # PlayCover keymap section
        tk.Frame(right, bg="#33384d", height=1).pack(fill=tk.X, pady=8)
        tk.Label(
            right, text="PlayCover 12 轨键位配置", bg=CARD, fg=ACCENT, font=("PingFang SC", 13, "bold")
        ).pack(anchor="w", pady=(0, 6))

        geom_grid = tk.Frame(right, bg=CARD)
        geom_grid.pack(fill=tk.X)
        self.left_x_var = tk.StringVar(value=str(self.cfg.lane_left))
        self.right_x_var = tk.StringVar(value=str(self.cfg.lane_right))
        self.judge_y_var = tk.StringVar(value=str(self.cfg.judge_y))

        self._add_param(geom_grid, 0, "判定线左边界 (0..1):", self.left_x_var)
        self._add_param(geom_grid, 1, "判定线右边界 (0..1):", self.right_x_var)
        self._add_param(geom_grid, 2, "判定线高度 Y (0..1):", self.judge_y_var)

        preset_row = tk.Frame(right, bg=CARD, pady=6)
        preset_row.pack(fill=tk.X)
        tk.Button(
            preset_row,
            text="16:9 预设",
            command=lambda: self._apply_preset(1920, 1080),
            bg="#32374d",
            fg=FG,
            relief=tk.FLAT,
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            preset_row,
            text="4:3 预设",
            command=lambda: self._apply_preset(1440, 1080),
            bg="#32374d",
            fg=FG,
            relief=tk.FLAT,
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            preset_row,
            text="写入 PlayCover 键位",
            command=self._install_keymap,
            bg="#2d6a4f",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT)

        # Action buttons
        tk.Frame(right, bg="#33384d", height=1).pack(fill=tk.X, pady=10)
        btn_row = tk.Frame(right, bg=CARD)
        btn_row.pack(fill=tk.X, pady=4)
        self.start_btn = tk.Button(
            btn_row,
            text="▶ 待命 / 开始演奏",
            command=self._start_playback,
            bg="#3b82f6",
            fg="#ffffff",
            font=("PingFang SC", 13, "bold"),
            relief=tk.FLAT,
            pady=8,
        )
        self.start_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        self.stop_btn = tk.Button(
            btn_row,
            text="■ 停止 (F9)",
            command=self._stop_playback,
            bg="#991b1b",
            fg="#ffffff",
            font=("PingFang SC", 13, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=8,
        )
        self.stop_btn.pack(side=tk.RIGHT)

        tk.Label(
            right,
            text="热键：F8 手动对齐首音开打 · F9 或 Esc 立即急停并抬起全部按键",
            bg=CARD,
            fg=MUTED,
            wraplength=340,
            justify="left",
            font=("PingFang SC", 11),
        ).pack(anchor="w", pady=(8, 0))

        # Bottom log panel
        log_frame = tk.Frame(self.root, bg=CARD, padx=12, pady=10)
        log_frame.pack(fill=tk.BOTH, expand=False, padx=16, pady=(10, 14))
        tk.Label(
            log_frame, text="运行记录与 120Hz 校验日志", bg=CARD, fg=MUTED, font=("PingFang SC", 11)
        ).pack(anchor="w")
        self.log_text = tk.Text(
            log_frame,
            height=9,
            bg=INPUT_BG,
            fg="#d4d8ec",
            relief=tk.FLAT,
            font=("Menlo", 11),
            state=tk.DISABLED,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

        res = detect_playcover_resolution()
        ax_ok = get_driver().is_accessibility_trusted()
        self._log(
            f"启动完成 | PlayCover 窗口设置: {res[0]}x{res[1] if res else '未检测'} | "
            f"macOS 辅助功能权限: {'已授权' if ax_ok else '未授权(需在隐私与安全性开启)'}"
        )

    def _add_param(self, parent: tk.Frame, row: int, label: str, var: tk.StringVar) -> None:
        tk.Label(parent, text=label, bg=CARD, fg=FG, font=("PingFang SC", 11)).grid(
            row=row, column=0, sticky="w", pady=3
        )
        tk.Entry(
            parent,
            textvariable=var,
            width=10,
            bg=INPUT_BG,
            fg=ACCENT,
            insertbackground=FG,
            relief=tk.FLAT,
            justify="right",
            font=("Menlo", 11),
        ).grid(row=row, column=1, sticky="e", pady=3, padx=(8, 0), ipady=2)
        parent.grid_columnconfigure(0, weight=1)

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        ms = int((time.time() % 1) * 1000)
        line = f"[{ts}.{ms:03d}] {msg}\n"

        def _append() -> None:
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, line)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        self.root.after(0, _append)

    def _set_status(self, text: str, color: str = GOOD) -> None:
        self.root.after(0, lambda: (self.status_var.set(text), self.status_badge.configure(fg=color)))

    def _sync_cfg_from_ui(self) -> AppConfig:
        try:
            self.cfg.sync_mode = self.sync_mode_var.get()
            self.cfg.lead_ms = float(self.lead_var.get())
            self.cfg.flick_lead_ms = float(self.flick_lead_var.get())
            self.cfg.visual_trigger_lead_ms = float(self.vis_lead_var.get())
            self.cfg.lane_left = float(self.left_x_var.get())
            self.cfg.lane_right = float(self.right_x_var.get())
            self.cfg.judge_y = float(self.judge_y_var.get())
            if self.selected_music is not None:
                self.cfg.last_music_id = self.selected_music.id
            raw_diff = self.diff_var.get().split()[0].lower() if self.diff_var.get() else "master"
            if raw_diff in DIFFICULTY_ORDER:
                self.cfg.last_difficulty = raw_diff
            save_config(self.cfg)
        except ValueError as exc:
            raise ValueError(f"参数格式有误: {exc}")
        return self.cfg

    def _apply_preset(self, w: int, h: int) -> None:
        l, r, y = recommended_lane_geometry(w, h)
        self.left_x_var.set(str(l))
        self.right_x_var.set(str(r))
        self.judge_y_var.set(str(y))
        self._log(f"已应用 {w}x{h} 判定线预设: left={l}, right={r}, judge_y={y}")

    def _install_keymap(self) -> None:
        try:
            cfg = self._sync_cfg_from_ui()
            installed, backup = install_to_playcover(cfg)
            local_copy = export_playmap(cfg, PROJECT_ROOT / "data" / "pjsk_12lane.playmap")
            msg = f"已写入 PlayCover 键位: {installed}"
            if str(backup):
                msg += f"（原配置已备份至 {backup.name}）"
            self._log(msg)
            self._log(f"同时导出独立副本: {local_copy}。重启游戏后按 ⌘K 即可检查 12 条轨道是否对齐判定线。")
            messagebox.showinfo(
                "键位写入成功",
                "已将 12 轨按键 + 12 轨 Flick 摇杆配置写入 PlayCover。\n\n"
                "如果游戏当前已打开，请重启一次游戏使其加载新键位，然后按 ⌘K 可直观核对 12 个轨道点是否与判定线对齐。",
            )
        except Exception as exc:
            self._log(f"写入键位失败: {exc}")
            messagebox.showerror("写入失败", str(exc))

    def _load_catalog_async(self, force: bool = False) -> None:
        self._set_status("拉取曲库中...", WARN)

        def _work() -> None:
            try:
                musics = self.catalog.load(force_refresh=force)
                self._log(f"日服曲库就绪：共加载 {len(musics)} 首曲目。")
                self.root.after(0, self._refresh_song_list)
                self._set_status("待命中", GOOD)
            except Exception as exc:
                self._log(f"曲库加载失败: {exc}")
                self._set_status("曲库异常", DANGER)

        threading.Thread(target=_work, daemon=True).start()

    def _refresh_song_list(self) -> None:
        if not self.catalog.musics:
            return
        self.filtered_musics = self.catalog.search(self.search_var.get(), limit=120)
        self.song_listbox.delete(0, tk.END)
        select_idx = 0
        for idx, m in enumerate(self.filtered_musics):
            diffs = "/".join(
                f"{d.difficulty[:3].upper()}{d.level_label}"
                for d in m.sorted_difficulties()
                if d.difficulty in ("master", "append")
            )
            self.song_listbox.insert(tk.END, f"[{m.id:03d}] {m.title}  ({diffs})")
            if m.id == self.cfg.last_music_id:
                select_idx = idx
        if self.filtered_musics:
            self.song_listbox.selection_set(select_idx)
            self.song_listbox.see(select_idx)
            self._on_song_select(None)

    def _on_song_select(self, _event: object) -> None:
        sel = self.song_listbox.curselection()
        if not sel:
            return
        m = self.filtered_musics[sel[0]]
        self.selected_music = m
        opts = [
            f"{d.difficulty.upper()}  LV.{d.level_label} ({d.total_note_count} notes)"
            for d in m.sorted_difficulties()
        ]
        self.diff_combo["values"] = opts
        # Prefer last_difficulty if available, else master/append
        chosen = opts[-1] if opts else ""
        for opt in opts:
            if opt.lower().startswith(self.cfg.last_difficulty):
                chosen = opt
                break
        if chosen:
            self.diff_var.set(chosen)

    def _selected_difficulty(self) -> str:
        raw = self.diff_var.get().strip()
        return raw.split()[0].lower() if raw else "master"

    def _prepare_chart_and_plan(self) -> tuple[MusicEntry, str, ParsedChart, ContactPlan]:
        if self.selected_music is None:
            raise RuntimeError("请先在左侧选择一首曲目。")
        cfg = self._sync_cfg_from_ui()
        m = self.selected_music
        diff = self._selected_difficulty()
        self._log(f"拉取谱面: [{m.id}] {m.title} ({diff.upper()}) ...")
        sus_path = self.catalog.fetch_sus(m.id, diff)
        chart = parse_sus_file(sus_path)
        plan = build_contact_plan(chart, cfg)
        self.current_chart = chart
        self.current_plan = plan
        return m, diff, chart, plan

    def _verify_selected_async(self) -> None:
        def _work() -> None:
            try:
                self._set_status("校验谱面...", WARN)
                m, diff, chart, plan = self._prepare_chart_and_plan()
                report = simulate_plan(chart, plan, self.cfg)
                self._log(
                    f"谱面解析完成: [{m.id}] {m.title} {diff.upper()} | "
                    f"原子按键事件 {len(plan.events)} 条 | 首音 {chart.first_note_time:.3f}s"
                )
                for line in report.format_summary().splitlines():
                    self._log("  " + line)
                self._set_status("校验通过" if report.is_clean else "校验有告警", GOOD if report.is_clean else WARN)
            except Exception as exc:
                self._log(f"谱面拉取/校验失败: {exc}")
                self._set_status("校验失败", DANGER)

        threading.Thread(target=_work, daemon=True).start()

    def _start_playback(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            self._log("当前已有运行中的演奏任务，请先按停止。")
            return
        if not get_driver().is_accessibility_trusted():
            messagebox.showwarning(
                "需要辅助功能权限",
                "请在 macOS「系统设置 -> 隐私与安全性 -> 辅助功能」中允许当前终端/Python 控制电脑后再启动。",
            )
            return

        def _work() -> None:
            try:
                self._set_status("准备谱面...", WARN)
                m, diff, chart, plan = self._prepare_chart_and_plan()
                report = simulate_plan(chart, plan, self.cfg)
                self._log(
                    f"已装载 [{m.id}] {m.title} {diff.upper()} | "
                    f"提前量={self.cfg.lead_ms}ms, Flick提前量={self.cfg.flick_lead_ms}ms | "
                    f"离线校验={'PASS' if report.is_clean else 'WARN'}"
                )

                self.runner = PlaybackRunner(log_fn=self._log)
                mode = self.cfg.sync_mode

                if mode == "manual_first_note":
                    self._set_status("等待 F8 首音触发", ACCENT)
                    self._log(
                        f"进入游戏并开始歌曲，在【第一个音符落到判定线瞬间】按下 F8（首音谱面时刻 {chart.first_note_time:.3f}s），按 F9/Esc 取消。"
                    )
                    ok = self.runner.wait_for_hotkey()
                    if not ok:
                        self._log("已取消待命。")
                        self._set_status("已停止", MUTED)
                        return
                    anchor_ns = time.perf_counter_ns()
                    chart_t = chart.first_note_time
                    self._log("F8 已触发，演奏开始！")

                else:
                    self._set_status("视觉监测首音中", ACCENT)
                    first_t, first_l, first_r, first_kind = chart.first_note_visual_info()
                    first_ts = chart.first_note_approach_time_scale()
                    _, extra_lead_ms = compute_adjusted_watch_y(
                        self.cfg.visual_watch_y, self.cfg.judge_y, first_ts
                    )
                    res = wait_for_visual_first_note(
                        self.runner,
                        self.cfg,
                        first_l,
                        first_r,
                        log_fn=self._log,
                        first_note_kind=first_kind,
                        first_note_time_scale=first_ts,
                    )
                    if res is None:
                        self._log("视觉待命已停止。")
                        self._set_status("已停止", MUTED)
                        return
                    anchor_ns, reason = res
                    if reason == "manual_override":
                        chart_t = first_t
                        self._log("检测到 F8 手动覆盖，直接从首音开始演奏！")
                    else:
                        eff_lead_ms = self.cfg.visual_trigger_lead_ms + extra_lead_ms
                        chart_t = first_t - (eff_lead_ms / 1000.0)

                self._set_status("演奏中 (F9急停)", GOOD)
                dispatched, max_jitter = self.runner.execute_plan(
                    plan=plan,
                    anchor_perf_ns=anchor_ns,
                    chart_time_at_anchor=chart_t,
                    lead_ms=self.cfg.lead_ms,
                )
                self._log(f"演奏结束：共派发 {dispatched}/{len(plan.events)} 条按键事件，峰值时钟抖动 {max_jitter:.2f}ms。")
                self._set_status("待命中", GOOD)
            except Exception as exc:
                self._log(f"运行异常: {exc}")
                self._set_status("运行出错", DANGER)
            finally:
                if self.runner is not None:
                    self.runner.release_all()

        self.worker_thread = threading.Thread(target=_work, daemon=True)
        self.worker_thread.start()

    def _stop_playback(self) -> None:
        if self.runner is not None:
            self.runner.request_stop()
            self.runner.release_all()
        self._log("已发送停止指令并释放全部按键。")
        self._set_status("已停止", MUTED)


def launch_gui() -> None:
    root = tk.Tk()
    PjskAutoApp(root)
    root.mainloop()
