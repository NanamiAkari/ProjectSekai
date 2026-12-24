"""Local HTTP/JSON backend for the native macOS PJSK Auto.app WKWebView shell."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from urllib.parse import parse_qs, urlparse

from .auto_ap import AutoAPConfig, AutoAPRunner
from .auto_story import AutoStoryConfig, AutoStoryRunner
from .catalog import (
    DIFFICULTY_ORDER,
    UNIT_META,
    MusicCatalog,
    MusicEntry,
    normalize_config_level,
    parse_level_value,
)
from .chart_sim import build_chart_sim_payload
from .config import (
    AppConfig,
    PROJECT_ROOT,
    detect_playcover_resolution,
    load_config,
    recommended_lane_geometry,
    save_config,
)
from .contact_plan import ContactPlan, SimulationReport, build_contact_plan, simulate_plan
from .input_driver import PlaybackRunner, focus_pjsekai_window, get_driver
from .native_touch import NativeTouchBridge, build_native_touch_plan
from .playmap_gen import export_playmap, install_to_playcover
from .sus_parser import ParsedChart, parse_sus, parse_sus_file
from .sync_detector import compute_adjusted_watch_y, find_pjsekai_window, wait_for_visual_first_note

UI_DIR = Path(__file__).resolve().parent / "ui"


def _has_screen_recording() -> bool:
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGPreflightScreenCaptureAccess.argtypes = []
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(cg.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def _build_density_bins(chart: ParsedChart, num_bins: int = 80) -> List[int]:
    """Compute a note-density sparkline across the song duration for the UI canvas."""
    t_end = max(1.0, chart.last_note_time)
    bins = [0] * num_bins
    for n in chart.taps:
        idx = min(num_bins - 1, max(0, int((n.time / t_end) * num_bins)))
        bins[idx] += 1
    for s in chart.slides:
        for p in s.points:
            if p.kind in ("start", "end", "tick"):
                idx = min(num_bins - 1, max(0, int((p.time / t_end) * num_bins)))
                bins[idx] += 1
    return bins


class EngineController:
    """Thread-safe controller managing catalog, verification, playback, and logs."""

    def __init__(self) -> None:
        self.cfg: AppConfig = load_config()
        self.catalog = MusicCatalog()
        self.lock = threading.RLock()

        self.status: str = "loading"  # loading | idle | waiting | playing | error
        self.status_label: str = "加载曲库中..."
        self.catalog_version: int = 0
        self.logs: List[Dict[str, Any]] = []
        self._log_seq = 0

        self.active_music_id: int = self.cfg.last_music_id
        self.active_difficulty: str = self.cfg.last_difficulty
        self.last_verify: Optional[Dict[str, Any]] = None
        self.progress: Dict[str, Any] = {
            "current_s": 0.0,
            "total_s": 0.0,
            "dispatched": 0,
            "total_events": 0,
        }

        self.runner: Optional[PlaybackRunner] = None
        self.auto_ap_runner: Optional[AutoAPRunner] = None
        self.auto_story_runner: Optional[AutoStoryRunner] = None
        self.worker: Optional[threading.Thread] = None
        self.playback_clock: Optional[Dict[str, Any]] = None
        self._chart_cache: Dict[tuple[int, str, bool], Dict[str, Any]] = {}
        self._dl_stop = threading.Event()
        self._dl_thread: Optional[threading.Thread] = None
        self.chart_download: Dict[str, Any] = {
            "running": False,
            "scope": "",
            "total": 0,
            "done": 0,
            "downloaded": 0,
            "skipped": 0,
            "failed": 0,
            "current": "",
            "last_message": "",
        }

        self.add_log("PJSK AUTO 本地引擎已启动", "info")
        threading.Thread(target=self._init_catalog, daemon=True).start()

    def add_log(self, message: str, level: str = "info") -> None:
        now = time.time()
        ts = time.strftime("%H:%M:%S", time.localtime(now))
        date_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        ms = int((now % 1) * 1000)
        with self.lock:
            self._log_seq += 1
            self.logs.append(
                {
                    "id": self._log_seq,
                    "ts": f"{ts}.{ms:03d}",
                    "level": level,
                    "msg": message,
                }
            )
            if len(self.logs) > 300:
                self.logs = self.logs[-300:]
            self._append_log_file(f"{date_ts}.{ms:03d} [{level.upper()}] {message}\n")

    def _append_log_file(self, line: str) -> None:
        try:
            log_path = PROJECT_ROOT / "data" / "pjsk_auto.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
                backup = log_path.with_suffix(".log.1")
                if backup.exists():
                    backup.unlink()
                log_path.rename(backup)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

    def _init_catalog(self, force: bool = False) -> None:
        try:
            with self.lock:
                self.status = "loading"
                self.status_label = "同步日服曲库..."

            def _on_composer_sync(fetched: Dict[str, List[str]]) -> None:
                found = {k: v for k, v in fetched.items() if v}
                if found:
                    preview = ", ".join(
                        f"{k}({v[0]})" for k, v in list(found.items())[:5]
                    )
                    suffix = "..." if len(found) > 5 else ""
                    self.add_log(
                        f"已自动联网补充 {len(found)} 位新P主译名/别称: {preview}{suffix}",
                        "ok",
                    )

            musics = self.catalog.load(
                force_refresh=force,
                sync_new_composers=True,
                background_composer_sync=True,
                on_composer_sync=_on_composer_sync,
            )
            plus_count = sum(
                1
                for m in musics.values()
                for d in m.difficulties.values()
                if d.is_plus
            )
            plus_suffix = f"（含 {plus_count} 张「+」难度谱面）" if plus_count > 0 else ""
            self.add_log(f"日服曲库加载完成，共 {len(musics)} 首曲目{plus_suffix}", "ok")
            with self.lock:
                self._chart_cache.clear()
                self.catalog_version += 1
                self.status = "idle"
                self.status_label = "待命中"
        except Exception as exc:
            self.add_log(f"曲库加载失败: {exc}", "error")
            with self.lock:
                self.status = "error"
                self.status_label = "曲库异常"

    def refresh_catalog(self) -> None:
        with self.lock:
            self.status = "loading"
            self.status_label = "同步日服曲库..."
        threading.Thread(target=self._init_catalog, kwargs={"force": True}, daemon=True).start()

    def _serialize_music(self, m: MusicEntry) -> Dict[str, Any]:
        return {
            "id": m.id,
            "title": m.title,
            "title_zh": m.title_zh,
            "pronunciation": m.pronunciation,
            "composer": m.composer,
            "composer_aliases": m.composer_aliases,
            "aliases": m.aliases,
            "filler_sec": m.filler_sec,
            "published_at": m.published_at,
            "units": list(m.units),
            "difficulties": [
                {
                    "name": d.difficulty,
                    "level": d.play_level,
                    "is_plus": d.is_plus,
                    "level_label": d.level_label,
                    "sort_level": d.sort_level,
                    "notes": d.total_note_count,
                }
                for d in m.sorted_difficulties()
            ],
        }

    def search_songs(
        self,
        query: str = "",
        limit: int = 80,
        unit: str = "",
        difficulty: str = "",
        sort_by: str = "release",
        sort_dir: str = "desc",
    ) -> List[Dict[str, Any]]:
        if not self.catalog.musics:
            return []
        hits = self.catalog.search(
            query,
            limit=limit,
            unit=unit,
            difficulty=difficulty,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
        return [self._serialize_music(m) for m in hits]

    def query_songs(
        self,
        query: str = "",
        limit: int = 0,
        unit: str = "",
        difficulty: str = "",
        sort_by: str = "release",
        sort_dir: str = "desc",
    ) -> Dict[str, Any]:
        if not self.catalog.musics:
            return {
                "songs": [],
                "total": 0,
                "catalog_total": 0,
                "units": UNIT_META,
                "difficulties": DIFFICULTY_ORDER,
            }
        all_hits = self.catalog.search(
            query,
            limit=0,
            unit=unit,
            difficulty=difficulty,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
        sliced = all_hits if limit <= 0 else all_hits[:limit]
        return {
            "songs": [self._serialize_music(m) for m in sliced],
            "total": len(all_hits),
            "catalog_total": len(self.catalog.musics),
            "units": UNIT_META,
            "difficulties": DIFFICULTY_ORDER,
        }

    def get_playback_clock(self) -> Dict[str, Any]:
        """Return high-precision live playback clock for real-time chart synchronization."""
        now_ns = time.perf_counter_ns()
        with self.lock:
            st = self.status
            clk = self.playback_clock
            active_mid = self.active_music_id
            active_diff = self.active_difficulty
            if clk and clk.get("active"):
                chart_s = float(clk["chart_time_at_anchor"]) + (
                    (now_ns - int(clk["anchor_perf_ns"])) / 1_000_000_000.0
                )
                total_s = float(clk.get("total_s", 0.0))
                return {
                    "active": True,
                    "status": st,
                    "music_id": int(clk["music_id"]),
                    "difficulty": str(clk["difficulty"]),
                    "chart_s": round(max(0.0, chart_s), 5),
                    "total_s": round(total_s, 4),
                    "server_mono_ms": round(now_ns / 1_000_000.0, 3),
                }
            return {
                "active": False,
                "status": st,
                "music_id": active_mid,
                "difficulty": active_diff,
                "chart_s": round(float(self.progress.get("current_s", 0.0)), 4),
                "total_s": round(float(self.progress.get("total_s", 0.0)), 4),
                "server_mono_ms": round(now_ns / 1_000_000.0, 3),
            }

    def get_chart_sim(
        self,
        music_id: int,
        difficulty: str,
        include_touches: bool = False,
    ) -> Dict[str, Any]:
        """Fetch/parse the requested SUS chart and return simulator JSON payload."""
        diff = difficulty.lower().strip() or "master"
        cache_key = (music_id, diff, bool(include_touches))
        with self.lock:
            cached = self._chart_cache.get(cache_key)
            if cached is not None:
                return cached
            cfg_copy = AppConfig(**self.cfg.__dict__)
            m = self.catalog.musics.get(music_id)

        sus_path = self.catalog.fetch_sus(music_id, diff)
        level = 0
        is_plus = False
        level_label = ""
        if m is not None:
            for d in m.sorted_difficulties():
                if d.difficulty == diff:
                    level = d.play_level
                    is_plus = d.is_plus
                    level_label = d.level_label
                    break

        payload = build_chart_sim_payload(
            sus_path=sus_path,
            music_id=music_id,
            difficulty=diff,
            title=m.title if m else f"Music {music_id}",
            title_zh=m.title_zh if m else "",
            composer=m.composer if m else "",
            level=level,
            is_plus=is_plus,
            level_label=level_label,
            cfg=cfg_copy,
            include_touches=include_touches,
        )
        with self.lock:
            if len(self._chart_cache) >= 6:
                oldest = next(iter(self._chart_cache))
                self._chart_cache.pop(oldest, None)
            self._chart_cache[cache_key] = payload
        return payload

    def _invalidate_chart_sim_cache(self, music_id: int, difficulty: str) -> None:
        diff = difficulty.lower().strip()
        with self.lock:
            self._chart_cache = {
                k: v for k, v in self._chart_cache.items() if not (k[0] == music_id and k[1] == diff)
            }

    def get_chart_cache_status(self, music_id: Optional[int] = None) -> Dict[str, Any]:
        """Return overall local SUS cache stats and per-difficulty status for a song."""
        charts_dir = self.catalog.charts_dir
        charts_dir.mkdir(parents=True, exist_ok=True)
        cached_count = 0
        total_bytes = 0
        for p in charts_dir.glob("*.sus"):
            try:
                sz = p.stat().st_size
                if sz > 100:
                    cached_count += 1
                    total_bytes += sz
            except OSError:
                pass

        with self.lock:
            target_mid = int(music_id) if music_id is not None else self.active_music_id
            m = self.catalog.musics.get(target_mid)
            total_catalog_charts = sum(len(item.difficulties) for item in self.catalog.musics.values())
            dl_state = dict(self.chart_download)

        song_diffs: List[Dict[str, Any]] = []
        if m is not None:
            for d in m.sorted_difficulties():
                p = self.catalog.get_chart_path(m.id, d.difficulty)
                exists = False
                sz = 0
                mtime = 0.0
                if p.exists():
                    try:
                        st = p.stat()
                        sz = st.st_size
                        exists = sz > 100
                        mtime = st.st_mtime
                    except OSError:
                        pass
                song_diffs.append(
                    {
                        "name": d.difficulty,
                        "level": d.play_level,
                        "is_plus": d.is_plus,
                        "level_label": d.level_label,
                        "notes": d.total_note_count,
                        "cached": exists,
                        "size_bytes": sz,
                        "filename": p.name,
                        "mtime": mtime,
                    }
                )

        return {
            "ok": True,
            "charts_dir": str(charts_dir),
            "cached_count": cached_count,
            "total_catalog_charts": total_catalog_charts,
            "total_size_mb": round(total_bytes / (1024.0 * 1024.0), 2),
            "music_id": target_mid,
            "title": m.title if m else f"Music {target_mid}",
            "difficulties": song_diffs,
            "download": dl_state,
        }

    def download_chart(
        self,
        music_id: int,
        difficulty: str = "",
        force: bool = False,
        all_diffs: bool = False,
        export_to_downloads: bool = False,
    ) -> Dict[str, Any]:
        """Download official SUS chart file(s) from JP mirrors into data/charts/ (and optionally ~/Downloads)."""
        with self.lock:
            m = self.catalog.musics.get(music_id)
        title = m.title if m else f"Music {music_id}"

        target_diffs: List[str] = []
        if all_diffs and m is not None:
            target_diffs = [d.difficulty for d in m.sorted_difficulties()]
        else:
            d = (difficulty or self.active_difficulty or "master").lower().strip()
            target_diffs = [d]

        results: List[Dict[str, Any]] = []
        downloaded = 0
        skipped = 0
        failed = 0
        exported_paths: List[str] = []

        for diff in target_diffs:
            local_path = self.catalog.get_chart_path(music_id, diff)
            was_cached = local_path.exists() and local_path.stat().st_size > 100
            try:
                sus_path = self.catalog.fetch_sus(music_id, diff, force_refresh=force)
                chart = parse_sus_file(sus_path)
                sz = sus_path.stat().st_size
                if force or not was_cached:
                    downloaded += 1
                    self._invalidate_chart_sim_cache(music_id, diff)
                else:
                    skipped += 1

                exported_file: Optional[str] = None
                if export_to_downloads:
                    dl_dir = Path.home() / "Downloads"
                    dl_dir.mkdir(parents=True, exist_ok=True)
                    safe_title = re.sub(r'[\\/:*?"<>|]+', "_", title).strip()[:60] or f"music_{music_id:04d}"
                    dest = dl_dir / f"{music_id:04d}_{safe_title}_{diff}.sus"
                    shutil.copy2(sus_path, dest)
                    exported_file = str(dest)
                    exported_paths.append(exported_file)

                results.append(
                    {
                        "difficulty": diff,
                        "ok": True,
                        "cached_before": was_cached,
                        "reloaded": force or not was_cached,
                        "path": str(sus_path),
                        "filename": sus_path.name,
                        "size_bytes": sz,
                        "taps": len(chart.taps),
                        "slides": len(chart.slides),
                        "exported_path": exported_file,
                    }
                )
            except Exception as exc:
                failed += 1
                results.append(
                    {
                        "difficulty": diff,
                        "ok": False,
                        "error": str(exc),
                    }
                )

        if failed == 0:
            if len(target_diffs) == 1:
                r0 = results[0]
                verb = "已下载官方谱面" if r0.get("reloaded") else "官方谱面已在本地缓存"
                extra = f"，并已导出至 ~/Downloads/{Path(r0['exported_path']).name}" if r0.get("exported_path") else ""
                self.add_log(
                    f"{verb}: [{music_id:03d}] {title} ({target_diffs[0].upper()}) · "
                    f"{r0['size_bytes'] / 1024:.1f} KB · Tap {r0['taps']} / Slide {r0['slides']}{extra}",
                    "ok",
                )
            else:
                self.add_log(
                    f"曲目全难度官方谱面拉取完成 [{music_id:03d}] {title}: "
                    f"新下载 {downloaded} / 已缓存 {skipped}",
                    "ok",
                )
        else:
            err_msg = "; ".join(f"{r['difficulty']}: {r.get('error', '')}" for r in results if not r["ok"])
            self.add_log(f"下载官方谱面失败 [{music_id:03d}] {title}: {err_msg}", "error")

        return {
            "ok": failed < len(target_diffs),
            "music_id": music_id,
            "title": title,
            "downloaded": downloaded,
            "skipped": skipped,
            "failed": failed,
            "results": results,
            "exported_paths": exported_paths,
            "error": (results[0].get("error") if failed == len(target_diffs) and results else None),
        }

    def import_local_sus(
        self,
        music_id: int,
        difficulty: str,
        sus_text: str,
        filename: str = "",
    ) -> Dict[str, Any]:
        """Validate and import a user-supplied .sus file into data/charts/{id:04d}_{diff}.sus."""
        diff = (difficulty or self.active_difficulty or "master").lower().strip()
        if diff not in DIFFICULTY_ORDER:
            return {"ok": False, "error": f"不支持的难度名称: {diff}"}
        if not sus_text or len(sus_text.strip()) < 20:
            return {"ok": False, "error": "谱面文件内容为空或过短。"}
        if len(sus_text.encode("utf-8", errors="ignore")) > 10 * 1024 * 1024:
            return {"ok": False, "error": "谱面文件超过 10MB 上限。"}

        try:
            chart = parse_sus(sus_text)
        except Exception as exc:
            return {"ok": False, "error": f"SUS 谱面解析失败: {exc}"}

        if len(chart.taps) == 0 and len(chart.slides) == 0:
            return {"ok": False, "error": "未在文件中解析到任何音符，请确认是有效的 Project Sekai .sus 谱面文件。"}

        dest = self.catalog.get_chart_path(music_id, diff)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(sus_text, encoding="utf-8")
        self._invalidate_chart_sim_cache(music_id, diff)

        with self.lock:
            m = self.catalog.musics.get(music_id)
        title = m.title if m else f"Music {music_id}"
        src_hint = f" ({filename})" if filename else ""
        self.add_log(
            f"已导入本地谱面{src_hint} -> [{music_id:03d}] {title} ({diff.upper()}): "
            f"Tap {len(chart.taps)} / Slide {len(chart.slides)} / 时长 {chart.last_note_time:.1f}s",
            "ok",
        )
        return {
            "ok": True,
            "music_id": music_id,
            "difficulty": diff,
            "path": str(dest),
            "filename": dest.name,
            "size_bytes": dest.stat().st_size,
            "summary": chart.summary(),
        }

    def start_batch_chart_download(
        self,
        scope: str = "master_append",
        music_ids: Optional[List[int]] = None,
        difficulties: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Start an asynchronous background job to download official SUS charts in bulk."""
        with self.lock:
            if self._dl_thread and self._dl_thread.is_alive():
                return {"ok": False, "error": "已有批量下载任务正在进行中，请等待或先停止。"}
            musics_snapshot = list(self.catalog.musics.values())

        if not musics_snapshot:
            return {"ok": False, "error": "曲库尚未加载完成，请稍后再试。"}

        scope_clean = (scope or "master_append").lower().strip()
        allowed_diffs: Optional[set[str]] = None
        if scope_clean == "master":
            allowed_diffs = {"master"}
        elif scope_clean == "append":
            allowed_diffs = {"append"}
        elif scope_clean == "master_append":
            allowed_diffs = {"master", "append"}
        elif scope_clean == "high":
            allowed_diffs = {"expert", "master", "append"}
        elif scope_clean == "all":
            allowed_diffs = None
        elif scope_clean == "filtered":
            if difficulties:
                allowed_diffs = {d.lower().strip() for d in difficulties if d and d.lower() != "all"} or None

        id_filter = set(int(x) for x in music_ids) if (scope_clean == "filtered" and music_ids) else None

        tasks: List[tuple[int, str, str]] = []
        for m in sorted(musics_snapshot, key=lambda x: x.id, reverse=True):
            if id_filter is not None and m.id not in id_filter:
                continue
            for d in m.sorted_difficulties():
                if allowed_diffs is not None and d.difficulty not in allowed_diffs:
                    continue
                tasks.append((m.id, m.title, d.difficulty))

        if not tasks:
            return {"ok": False, "error": "当前范围内没有可下载的谱面。"}

        self._dl_stop.clear()
        with self.lock:
            self.chart_download = {
                "running": True,
                "scope": scope_clean,
                "total": len(tasks),
                "done": 0,
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
                "current": "准备下载队列...",
                "last_message": "",
            }

        self.add_log(
            f"开始批量拉取官方谱面（范围: {scope_clean}，共 {len(tasks)} 张，{'强制重下' if force else '自动跳过已缓存'}）...",
            "info",
        )

        def _worker() -> None:
            downloaded = 0
            skipped = 0
            failed = 0
            done = 0
            try:
                for mid, title, diff in tasks:
                    if self._dl_stop.is_set():
                        break
                    local_path = self.catalog.get_chart_path(mid, diff)
                    if not force and local_path.exists() and local_path.stat().st_size > 100:
                        skipped += 1
                        done += 1
                        if done % 25 == 0 or done == len(tasks):
                            with self.lock:
                                self.chart_download.update(
                                    {
                                        "done": done,
                                        "downloaded": downloaded,
                                        "skipped": skipped,
                                        "failed": failed,
                                        "current": f"跳过已缓存 [{mid:03d}] {title} ({diff.upper()})",
                                    }
                                )
                        continue

                    with self.lock:
                        self.chart_download.update(
                            {
                                "done": done,
                                "downloaded": downloaded,
                                "skipped": skipped,
                                "failed": failed,
                                "current": f"下载中 [{mid:03d}] {title} ({diff.upper()})",
                            }
                        )
                    try:
                        self.catalog.fetch_sus(mid, diff, force_refresh=force)
                        downloaded += 1
                        if force:
                            self._invalidate_chart_sim_cache(mid, diff)
                    except Exception:
                        failed += 1
                    done += 1
                    with self.lock:
                        self.chart_download.update(
                            {
                                "done": done,
                                "downloaded": downloaded,
                                "skipped": skipped,
                                "failed": failed,
                            }
                        )

                cancelled = self._dl_stop.is_set()
                summary_msg = (
                    f"{'已中止批量下载' if cancelled else '官方谱面批量下载完成'}："
                    f"新下载 {downloaded} · 跳过已缓存 {skipped} · 失败 {failed}（进度 {done}/{len(tasks)}）"
                )
                with self.lock:
                    self.chart_download.update(
                        {
                            "running": False,
                            "done": done,
                            "downloaded": downloaded,
                            "skipped": skipped,
                            "failed": failed,
                            "current": "",
                            "last_message": summary_msg,
                        }
                    )
                self.add_log(summary_msg, "warn" if (cancelled or failed > 0) else "ok")
            except Exception as exc:
                with self.lock:
                    self.chart_download["running"] = False
                    self.chart_download["last_message"] = f"批量下载异常: {exc}"
                self.add_log(f"批量下载异常: {exc}", "error")

        self._dl_thread = threading.Thread(target=_worker, daemon=True)
        self._dl_thread.start()
        return {"ok": True, "total": len(tasks), "scope": scope_clean}

    def stop_batch_chart_download(self) -> Dict[str, Any]:
        self._dl_stop.set()
        self.add_log("已请求停止官方谱面批量下载。", "warn")
        return {"ok": True}

    def reveal_charts_dir(self, music_id: Optional[int] = None, difficulty: str = "") -> Dict[str, Any]:
        """Reveal data/charts/ (or a specific cached .sus file) in macOS Finder."""
        charts_dir = self.catalog.charts_dir
        charts_dir.mkdir(parents=True, exist_ok=True)
        target = charts_dir
        args = ["open", str(charts_dir)]
        if music_id is not None and difficulty:
            cand = self.catalog.get_chart_path(int(music_id), difficulty)
            if cand.exists():
                target = cand
                args = ["open", "-R", str(cand)]
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "path": str(target)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_state(self, since_log_id: int = 0) -> Dict[str, Any]:
        res = detect_playcover_resolution()
        win = find_pjsekai_window()
        bridge_installed = (
            Path.home() / "Library" / "Frameworks" / "PlayTools.framework" / "Versions" / "A" / "PlayTools_orig"
        ).exists()
        bridge_info = None
        if self.cfg.use_native_bridge and win is not None:
            b = NativeTouchBridge()
            try:
                bridge_info = b.ping(timeout=0.06)
            finally:
                b.close()
        with self.lock:
            new_logs = [item for item in self.logs if item["id"] > since_log_id]
            selected = self.catalog.musics.get(self.active_music_id)
            level_options = self.catalog.available_level_labels(min_level=10) if self.catalog.musics else []
            return {
                "status": self.status,
                "status_label": self.status_label,
                "catalog_count": len(self.catalog.musics),
                "catalog_version": self.catalog_version,
                "level_options": level_options,
                "selected_music": self._serialize_music(selected) if selected else None,
                "active_difficulty": self.active_difficulty,
                "config": self.cfg.__dict__,
                "progress": self.progress,
                "sim_clock": self.get_playback_clock(),
                "chart_download": dict(self.chart_download),
                "last_verify": self.last_verify,
                "env": {
                    "accessibility": get_driver().is_accessibility_trusted(),
                    "screen_recording": _has_screen_recording(),
                    "playcover_resolution": list(res) if res else None,
                    "game_running": win is not None,
                    "game_window": [win.x, win.y, win.width, win.height] if win else None,
                    "bridge_installed": bridge_installed,
                    "bridge_connected": bridge_info is not None,
                },
                "logs": new_logs,
            }

    def update_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            for k, v in patch.items():
                if hasattr(self.cfg, k):
                    if k == "auto_ap_max_level":
                        setattr(self.cfg, k, normalize_config_level(v))
                        continue
                    cur = getattr(self.cfg, k)
                    if isinstance(cur, bool):
                        setattr(self.cfg, k, bool(v))
                    elif isinstance(cur, int):
                        setattr(self.cfg, k, int(v))
                    elif isinstance(cur, float):
                        setattr(self.cfg, k, float(v))
                    else:
                        setattr(self.cfg, k, str(v))
            if self.cfg.sync_mode not in ("visual_first_note", "manual_first_note"):
                self.cfg.sync_mode = "visual_first_note"
            if "last_music_id" in patch:
                self.active_music_id = int(patch["last_music_id"])
            if "last_difficulty" in patch:
                self.active_difficulty = str(patch["last_difficulty"]).lower()
            if any(k in patch for k in ("lane_left", "lane_right", "judge_y")):
                self._chart_cache = {k: v for k, v in self._chart_cache.items() if not k[2]}
            save_config(self.cfg)
            return dict(self.cfg.__dict__)

    def apply_preset(self, width: int, height: int) -> Dict[str, Any]:
        l, r, y = recommended_lane_geometry(width, height)
        cfg = self.update_config({"lane_left": l, "lane_right": r, "judge_y": y})
        self.add_log(f"已套用 {width}x{height} 判定线预设: left={l}, right={r}, y={y}", "info")
        return cfg

    def install_keymap(self) -> Dict[str, Any]:
        with self.lock:
            cfg = self.cfg
        installed, backup = install_to_playcover(cfg)
        exported = export_playmap(cfg, PROJECT_ROOT / "data" / "pjsk_12lane.playmap")
        msg = f"已写入 PlayCover 12 轨键位: {installed}"
        if str(backup):
            msg += f"（原配置已备份为 {backup.name}）"
        self.add_log(msg, "ok")
        self.add_log("若游戏当前正在运行，请重启一次游戏并在曲中按 ⌘K 核对轨道对齐。", "warn")
        return {
            "installed": str(installed),
            "backup": str(backup) if str(backup) else None,
            "exported": str(exported),
        }

    def install_bridge(self) -> Dict[str, Any]:
        script = PROJECT_ROOT / "playtools_bridge" / "install_bridge.sh"
        if not script.exists():
            msg = f"未找到触控桥安装脚本: {script}"
            self.add_log(msg, "error")
            return {"ok": False, "error": msg}
        self.add_log("正在运行 install_bridge.sh 编译并覆盖 PlayTools 10 指触控桥...", "info")
        proc = subprocess.run(
            ["/bin/bash", str(script)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=90,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = err or out or f"exit code {proc.returncode}"
            self.add_log(f"覆盖 PlayTools 触控桥失败: {detail}", "error")
            return {"ok": False, "error": detail, "stdout": out, "stderr": err}
        self.add_log("已成功覆盖安装 PlayTools 10 指触控桥！", "ok")
        self.add_log("若游戏正在运行，请直接重启游戏本体（勿经 PlayCover 界面启动，以免被还原）。", "warn")
        return {"ok": True, "stdout": out}

    def open_external_url(self, url: str) -> Dict[str, Any]:
        target = str(url or "").strip()
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return {"ok": False, "error": "仅支持打开 http/https 网址"}
        try:
            if sys.platform == "darwin" and Path("/usr/bin/open").exists():
                subprocess.Popen(
                    ["/usr/bin/open", target],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                webbrowser.open(target, new=2)
        except Exception as exc:
            self.add_log(f"打开外部网址失败 ({target}): {exc}", "error")
            return {"ok": False, "error": str(exc)}
        self.add_log(f"已在默认浏览器打开: {target}", "info")
        return {"ok": True, "url": target}

    def verify_chart(self, music_id: int, difficulty: str) -> Dict[str, Any]:
        diff = difficulty.lower()
        with self.lock:
            self.active_music_id = music_id
            self.active_difficulty = diff
            self.cfg.last_music_id = music_id
            self.cfg.last_difficulty = diff
            save_config(self.cfg)
            cfg = self.cfg

        m = self.catalog.musics.get(music_id)
        title = m.title if m else f"Music {music_id}"
        self.add_log(f"拉取并校验谱面: [{music_id}] {title} ({diff.upper()}) ...", "info")

        sus_path = self.catalog.fetch_sus(music_id, diff)
        chart = parse_sus_file(sus_path)
        plan = build_contact_plan(chart, cfg)
        report = simulate_plan(chart, plan, cfg)

        payload = {
            "music_id": music_id,
            "title": title,
            "difficulty": diff,
            "summary": chart.summary(),
            "event_count": len(plan.events),
            "density_bins": _build_density_bins(chart, 80),
            "report": {
                "is_clean": report.is_clean,
                "taps_hit": report.taps_hit,
                "taps_total": report.taps_total,
                "flicks_hit": report.flicks_hit,
                "flicks_total": report.flicks_total,
                "slide_starts_hit": report.slide_starts_hit,
                "slide_starts_total": report.slide_starts_total,
                "slide_end_flicks_hit": report.slide_end_flicks_hit,
                "slide_end_flicks_total": report.slide_end_flicks_total,
                "slide_ticks_hit": report.slide_ticks_hit,
                "slide_ticks_total": report.slide_ticks_total,
                "slide_frames_ok": report.slide_frames_ok,
                "slide_frames_total": report.slide_frames_total,
                "max_simultaneous_keys": report.max_simultaneous_keys,
                "warnings": report.warnings[:10],
            },
        }
        with self.lock:
            self.last_verify = payload
            self.progress = {
                "current_s": 0.0,
                "total_s": chart.last_note_time,
                "dispatched": 0,
                "total_events": len(plan.events),
            }

        level = "ok" if report.is_clean else "warn"
        self.add_log(
            f"校验完成 [{title} {diff.upper()}]: Tap {report.taps_hit}/{report.taps_total}, "
            f"Flick {report.flicks_hit + report.slide_end_flicks_hit}/{report.flicks_total + report.slide_end_flicks_total}, "
            f"1/8拍Tick {report.slide_ticks_hit}/{report.slide_ticks_total}, "
            f"120Hz帧 {100.0 * report.slide_frames_ok / max(1, report.slide_frames_total):.2f}%",
            level,
        )
        return payload

    def start_playback(self, music_id: int, difficulty: str) -> Dict[str, Any]:
        with self.lock:
            if self.worker and self.worker.is_alive():
                return {"ok": False, "error": "当前已有运行中的任务，请先停止。"}

        if not get_driver().is_accessibility_trusted():
            self.add_log("未获得 macOS 辅助功能权限！请在设置中为 PJSK Auto 开启辅助功能权限。", "error")
            return {"ok": False, "error": "未获得 macOS 辅助功能（Accessibility）权限。"}

        diff = difficulty.lower()

        def _run() -> None:
            bridge: Optional[NativeTouchBridge] = None
            try:
                self.verify_chart(music_id, diff)
                with self.lock:
                    cfg = self.cfg
                sus_path = self.catalog.fetch_sus(music_id, diff)
                chart = parse_sus_file(sus_path)
                runner = PlaybackRunner(log_fn=lambda msg: self.add_log(msg, "info"))
                with self.lock:
                    self.runner = runner
                    self.status = "waiting"

                # Pre-connect native bridge & pre-compile the entire touch plan BEFORE waiting
                # for visual/manual first-note sync so there is <0.1ms latency after anchor_ns
                # (prevents dropping the opening 100-200ms of notes on visual first-note sync!).
                bridge_info = None
                native_plan = None
                plan = None
                if cfg.use_native_bridge:
                    cand_bridge = NativeTouchBridge()
                    bridge_info = cand_bridge.ping(timeout=0.25)
                    if bridge_info is not None:
                        bridge = cand_bridge
                        bridge.clear_all()
                        native_plan = build_native_touch_plan(chart, cfg)
                        self.add_log(
                            f"已预连接 PlayTools 原生多指触控桥 ({bridge_info['win_w']:.0f}x{bridge_info['win_h']:.0f})，"
                            f"预编译 {len(native_plan.batches)} 批 / 峰值 {native_plan.max_simultaneous_fingers} 指（扫键优化已启用）。",
                            "ok",
                        )
                    else:
                        cand_bridge.close()
                        self.add_log(
                            "⚠️ 未连接到 PlayTools 10指原生触控桥！当前已回退为【键盘+单鼠标】模式（交叉/锁手长条极易掉判）。"
                            "原因：通过 PlayCover 界面启动时可能还原了 PlayTools，或安装触控桥后尚未重启游戏。"
                            "请直接从访达/聚焦搜索打开游戏（勿经 PlayCover 界面启动），或在重装触控桥后重启游戏。",
                            "error",
                        )

                if native_plan is None:
                    plan = build_contact_plan(chart, cfg)

                mode = cfg.sync_mode
                if mode == "visual_first_note":
                    with self.lock:
                        self.status_label = "视觉监测首音中"
                    first_t, first_l, first_r, first_kind = chart.first_note_visual_info()
                    first_ts = chart.first_note_approach_time_scale()
                    _, extra_lead_ms = compute_adjusted_watch_y(cfg.visual_watch_y, cfg.judge_y, first_ts)
                    res = wait_for_visual_first_note(
                        runner,
                        cfg,
                        first_l,
                        first_r,
                        log_fn=lambda m: self.add_log(m, "info"),
                        first_note_kind=first_kind,
                        first_note_time_scale=first_ts,
                    )
                    if res is None:
                        self.add_log("视觉待命已停止。", "info")
                        with self.lock:
                            self.status = "idle"
                            self.status_label = "已停止"
                        return
                    anchor_ns, reason = res
                    # Window is already focused before Stage 1; do NOT call focus_pjsekai_window()
                    # after anchor_ns or it will stall 60-150ms and drop the opening notes!
                    eff_lead_ms = cfg.visual_trigger_lead_ms + extra_lead_ms
                    chart_t = first_t if reason == "manual_override" else first_t - (eff_lead_ms / 1000.0)
                    self.add_log("首音锁定，零延迟开始演奏！", "ok")

                else:
                    with self.lock:
                        self.status_label = "等待 F8/` 首音触发"
                    if cfg.auto_focus_game:
                        focus_pjsekai_window()
                    self.add_log(
                        f"已进入待命：在【第一键到达判定线瞬间】按 F8 或 `（反引号，无需 Fn）（首音 {chart.first_note_time:.3f}s），按 F9/Esc 取消。",
                        "warn",
                    )
                    if not runner.wait_for_hotkey():
                        self.add_log("已取消待命。", "info")
                        with self.lock:
                            self.status = "idle"
                            self.status_label = "已停止"
                        return
                    anchor_ns = time.perf_counter_ns()
                    chart_t = chart.first_note_time
                    self.add_log("热键已触发，接管演奏！", "ok")

                with self.lock:
                    self.status = "playing"
                    self.status_label = "演奏中 · F9 急停"
                    self.playback_clock = {
                        "active": True,
                        "music_id": music_id,
                        "difficulty": diff,
                        "anchor_perf_ns": anchor_ns,
                        "chart_time_at_anchor": chart_t,
                        "total_s": chart.last_note_time,
                    }

                def _on_prog(cur_s: float, disp: int, tot: int) -> None:
                    with self.lock:
                        self.progress = {
                            "current_s": round(cur_s, 2),
                            "total_s": round(chart.last_note_time, 2),
                            "dispatched": disp,
                            "total_events": tot,
                        }

                if bridge is not None and native_plan is not None:
                    dispatched, jitter = runner.execute_native_plan(
                        plan=native_plan,
                        anchor_perf_ns=anchor_ns,
                        chart_time_at_anchor=chart_t,
                        lead_ms=cfg.lead_ms,
                        progress_fn=_on_prog,
                        bridge=bridge,
                        skip_initial_clear=True,
                    )
                    self.add_log(
                        f"原生多指演奏结束：派发 {dispatched}/{len(native_plan.batches)} 批，峰值时钟抖动 {jitter:.2f}ms。",
                        "ok",
                    )
                else:
                    assert plan is not None
                    win_now = find_pjsekai_window()
                    win_rect = win_now.content_rect() if win_now is not None else None
                    if cfg.use_mouse_slide and win_rect is None:
                        self.add_log("未检测到游戏窗口坐标，本局自动回退为纯 12 轨键盘滑条模式。", "warn")
                        fallback_cfg = AppConfig(**cfg.__dict__)
                        fallback_cfg.use_mouse_slide = False
                        plan = build_contact_plan(chart, fallback_cfg)

                    dispatched, jitter = runner.execute_plan(
                        plan=plan,
                        anchor_perf_ns=anchor_ns,
                        chart_time_at_anchor=chart_t,
                        lead_ms=cfg.lead_ms,
                        progress_fn=_on_prog,
                        window_rect=win_rect,
                    )
                    self.add_log(
                        f"演奏结束：派发 {dispatched}/{len(plan.events)} 条事件，峰值时钟抖动 {jitter:.2f}ms。",
                        "ok",
                    )
            except Exception as exc:
                self.add_log(f"演奏异常: {exc}", "error")
            finally:
                if bridge is not None:
                    bridge.close()
                with self.lock:
                    if self.runner is not None:
                        self.runner.release_all()
                    self.playback_clock = None
                    self.status = "idle"
                    self.status_label = "待命中"

        self.worker = threading.Thread(target=_run, daemon=True)
        self.worker.start()
        return {"ok": True}

    def stop_playback(self) -> Dict[str, Any]:
        with self.lock:
            if self.auto_ap_runner is not None:
                self.auto_ap_runner.request_stop()
            if self.auto_story_runner is not None:
                self.auto_story_runner.request_stop()
            if self.runner is not None:
                self.runner.request_stop()
                self.runner.release_all()
            self.playback_clock = None
            self.status = "idle"
            self.status_label = "已停止"
        self.add_log("已触发停止指令并释放全部按键。", "warn")
        return {"ok": True}

    def recognize_current_song(self) -> Dict[str, Any]:
        with self.lock:
            cfg = AppConfig(**self.cfg.__dict__)
        ar = AutoAPRunner(app_cfg=cfg, catalog=self.catalog, log_fn=self.add_log)
        rec = ar.diagnose_current_screen()
        if rec.music is not None and rec.difficulty is not None:
            with self.lock:
                self.active_music_id = rec.music.id
                self.active_difficulty = rec.difficulty
                self.cfg.last_music_id = rec.music.id
                self.cfg.last_difficulty = rec.difficulty
                save_config(self.cfg)
            self.add_log(
                f"选歌页识别成功: [{rec.music.id:03d}] {rec.music.title} ({rec.difficulty.upper()}) "
                f"置信度 {rec.confidence * 100:.0f}%",
                "ok",
            )
        elif rec.is_empty_list:
            self.add_log(f"选歌页识别结果: 当前筛选列表为空 ({rec.reason})", "ok")
        else:
            self.add_log(f"选歌页识别未命中: {rec.reason}", "warn")
        return {
            "ok": True,
            "on_song_select": rec.on_song_select,
            "is_empty_list": rec.is_empty_list,
            "music": self._serialize_music(rec.music) if rec.music else None,
            "difficulty": rec.difficulty,
            "confidence": round(rec.confidence, 3),
            "ocr_title": rec.ocr_title,
            "ocr_composer": rec.ocr_composer,
            "ocr_levels": rec.ocr_levels,
            "reason": rec.reason,
        }

    def start_auto_ap(
        self,
        difficulty: Optional[str] = None,
        max_retries: int = 3,
        max_songs: int = 0,
        max_level: Union[int, float, str] = 0,
    ) -> Dict[str, Any]:
        with self.lock:
            if self.worker and self.worker.is_alive():
                return {"ok": False, "error": "当前已有运行中的任务，请先停止。"}

        if not get_driver().is_accessibility_trusted():
            self.add_log("未获得 macOS 辅助功能权限！请在设置中为 PJSK Auto 开启辅助功能权限。", "error")
            return {"ok": False, "error": "未获得 macOS 辅助功能（Accessibility）权限。"}

        if not _has_screen_recording():
            self.add_log("未获得 macOS 录屏权限！请在设置中为 PJSK Auto 开启录屏权限。", "error")
            return {"ok": False, "error": "未获得 macOS 录屏（Screen Recording）权限。"}

        diff_opt = difficulty.lower().strip() if difficulty else None
        if diff_opt == "auto" or diff_opt == "":
            diff_opt = None

        lv_limit = normalize_config_level(max_level)
        lv_limit_val = parse_level_value(lv_limit)
        with self.lock:
            self.cfg.auto_ap_max_level = lv_limit
            save_config(self.cfg)

        def _run_loop() -> None:
            try:
                with self.lock:
                    cfg = AppConfig(**self.cfg.__dict__)
                cfg.sync_mode = "visual_first_note"
                loop_cfg = AutoAPConfig(
                    difficulty=diff_opt,
                    max_level=lv_limit if lv_limit_val > 0 else None,
                    max_songs=max(0, int(max_songs)),
                    max_retries_per_song=max(0, int(max_retries)),
                )

                def _on_status(st: str, lbl: str, mid: Optional[int], diff: Optional[str]) -> None:
                    with self.lock:
                        self.status = st
                        self.status_label = lbl
                        if mid is not None:
                            self.active_music_id = mid
                            self.cfg.last_music_id = mid
                        if diff is not None:
                            self.active_difficulty = diff
                            self.cfg.last_difficulty = diff

                def _on_prog(cur_s: float, tot_s: float, disp: int, tot: int) -> None:
                    with self.lock:
                        self.progress = {
                            "current_s": round(cur_s, 2),
                            "total_s": round(tot_s, 2),
                            "dispatched": disp,
                            "total_events": tot,
                        }

                def _on_clock(clk: Optional[Dict[str, Any]]) -> None:
                    with self.lock:
                        self.playback_clock = clk

                ar = AutoAPRunner(
                    app_cfg=cfg,
                    loop_cfg=loop_cfg,
                    catalog=self.catalog,
                    log_fn=self.add_log,
                    status_fn=_on_status,
                    progress_fn=_on_prog,
                    clock_fn=_on_clock,
                )
                with self.lock:
                    self.auto_ap_runner = ar
                    self.runner = ar.runner
                    self.status = "waiting"
                    self.status_label = "连续自动 AP 启动中"

                summary = ar.run()
                with self.lock:
                    self.cfg.visual_trigger_lead_ms = ar.app_cfg.visual_trigger_lead_ms
                self.add_log(
                    f"连续自动 AP 结束: {summary.finished_reason} | "
                    f"共打 {summary.songs_played} 局 (AP {summary.ap_count} / 非AP {summary.non_ap_count}) | "
                    f"耗时 {summary.total_elapsed_s:.1f}s",
                    "ok" if summary.non_ap_count == 0 else "warn",
                )
            except Exception as exc:
                self.add_log(f"连续自动 AP 异常: {exc}", "error")
            finally:
                with self.lock:
                    self.auto_ap_runner = None
                    self.playback_clock = None
                    self.status = "idle"
                    self.status_label = "待命中"

        self.worker = threading.Thread(target=_run_loop, daemon=True)
        self.worker.start()
        return {"ok": True}

    def start_auto_story(self, max_chapters: int = 0) -> Dict[str, Any]:
        with self.lock:
            if self.worker and self.worker.is_alive():
                return {"ok": False, "error": "当前已有运行中的任务，请先停止。"}

        if not get_driver().is_accessibility_trusted():
            self.add_log("未获得 macOS 辅助功能权限！请在设置中为 PJSK Auto 开启辅助功能权限。", "error")
            return {"ok": False, "error": "未获得 macOS 辅助功能（Accessibility）权限。"}

        if not _has_screen_recording():
            self.add_log("未获得 macOS 录屏权限！请在设置中为 PJSK Auto 开启录屏权限。", "error")
            return {"ok": False, "error": "未获得 macOS 录屏（Screen Recording）权限。"}

        def _run_story() -> None:
            try:
                with self.lock:
                    cfg = AppConfig(**self.cfg.__dict__)
                story_cfg = AutoStoryConfig(max_chapters=max(0, int(max_chapters)))

                def _on_status(st: str, lbl: str) -> None:
                    with self.lock:
                        self.status = st
                        self.status_label = lbl

                sr = AutoStoryRunner(
                    app_cfg=cfg,
                    story_cfg=story_cfg,
                    log_fn=self.add_log,
                    status_fn=_on_status,
                )
                with self.lock:
                    self.auto_story_runner = sr
                    self.runner = sr.runner
                    self.status = "playing"
                    self.status_label = "自动阅读剧情启动中"

                summary = sr.run()
                self.add_log(
                    f"自动阅读剧情结束: {summary.finished_reason} | "
                    f"共读完 {summary.chapters_read} 章 · 连点 {summary.total_taps} 次 | "
                    f"耗时 {summary.total_elapsed_s:.1f}s",
                    "ok",
                )
            except Exception as exc:
                self.add_log(f"自动阅读剧情异常: {exc}", "error")
            finally:
                with self.lock:
                    self.auto_story_runner = None
                    self.status = "idle"
                    self.status_label = "待命中"

        self.worker = threading.Thread(target=_run_story, daemon=True)
        self.worker.start()
        return {"ok": True}


def make_handler(ctrl: EngineController):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            body = self.rfile.read(length).decode("utf-8")
            return json.loads(body) if body.strip() else {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                html = (UI_DIR / "index.html").read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/sim.js":
                js = (UI_DIR / "sim.js").read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(js)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(js)
                return

            if path == "/api/health":
                self._send_json({"ok": True})
                return

            if path == "/api/state":
                since = int(qs.get("since", ["0"])[0])
                self._send_json(ctrl.get_state(since_log_id=since))
                return

            if path == "/api/sim_clock":
                self._send_json(ctrl.get_playback_clock())
                return

            if path == "/api/chart":
                try:
                    mid = int(qs.get("music_id", [str(ctrl.active_music_id)])[0])
                    diff = qs.get("difficulty", [ctrl.active_difficulty])[0].lower().strip() or "master"
                    touches = qs.get("touches", ["0"])[0].lower() in ("1", "true", "yes")
                    self._send_json(ctrl.get_chart_sim(mid, diff, include_touches=touches))
                except Exception as exc:
                    ctrl.add_log(f"谱面模拟加载失败: {exc}", "error")
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/api/charts/status":
                mid_raw = qs.get("music_id", [""])[0]
                mid = int(mid_raw) if mid_raw.isdigit() else None
                self._send_json(ctrl.get_chart_cache_status(music_id=mid))
                return

            if path == "/api/charts/file":
                try:
                    mid = int(qs.get("music_id", [str(ctrl.active_music_id)])[0])
                    diff = qs.get("difficulty", [ctrl.active_difficulty])[0].lower().strip() or "master"
                    force = qs.get("force", ["0"])[0].lower() in ("1", "true", "yes")
                    sus_path = ctrl.catalog.fetch_sus(mid, diff, force_refresh=force)
                    raw = sus_path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="{sus_path.name}"')
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/api/songs":
                q = qs.get("q", [""])[0]
                unit = qs.get("unit", [""])[0]
                difficulty = qs.get("difficulty", [""])[0]
                sort_by = qs.get("sort_by", ["release"])[0]
                sort_dir = qs.get("sort_dir", ["desc"])[0]
                try:
                    limit = int(qs.get("limit", ["0"])[0])
                except ValueError:
                    limit = 0
                self._send_json(
                    ctrl.query_songs(
                        query=q,
                        limit=limit,
                        unit=unit,
                        difficulty=difficulty,
                        sort_by=sort_by,
                        sort_dir=sort_dir,
                    )
                )
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                if path == "/api/config":
                    self._send_json({"ok": True, "config": ctrl.update_config(body)})
                elif path == "/api/preset":
                    w = int(body.get("width", 1920))
                    h = int(body.get("height", 1080))
                    self._send_json({"ok": True, "config": ctrl.apply_preset(w, h)})
                elif path == "/api/install_keymap":
                    self._send_json({"ok": True, **ctrl.install_keymap()})
                elif path == "/api/install_bridge":
                    self._send_json(ctrl.install_bridge())
                elif path == "/api/open_url":
                    res = ctrl.open_external_url(str(body.get("url", "")))
                    status = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                    self._send_json(res, status=status)
                elif path == "/api/refresh_catalog":
                    ctrl.refresh_catalog()
                    self._send_json({"ok": True})
                elif path == "/api/verify":
                    mid = int(body["music_id"])
                    diff = str(body["difficulty"])
                    self._send_json({"ok": True, "verify": ctrl.verify_chart(mid, diff)})
                elif path == "/api/start":
                    mid = int(body["music_id"])
                    diff = str(body["difficulty"])
                    self._send_json(ctrl.start_playback(mid, diff))
                elif path == "/api/auto_ap/start":
                    diff = body.get("difficulty")
                    max_retries = int(body.get("max_retries", 2))
                    max_songs = int(body.get("max_songs", 0))
                    max_level = body.get("max_level", 0)
                    if max_level is None or max_level == "":
                        max_level = 0
                    self._send_json(
                        ctrl.start_auto_ap(
                            difficulty=diff,
                            max_retries=max_retries,
                            max_songs=max_songs,
                            max_level=max_level,
                        )
                    )
                elif path == "/api/auto_ap/recognize":
                    self._send_json(ctrl.recognize_current_song())
                elif path == "/api/auto_story/start":
                    max_chapters = int(body.get("max_chapters", 0) or 0)
                    self._send_json(ctrl.start_auto_story(max_chapters=max_chapters))
                elif path == "/api/charts/download":
                    mid = int(body.get("music_id", ctrl.active_music_id))
                    diff = str(body.get("difficulty", ctrl.active_difficulty))
                    force = bool(body.get("force", False))
                    all_diffs = bool(body.get("all_diffs", False))
                    export_dl = bool(body.get("export_to_downloads", False))
                    self._send_json(
                        ctrl.download_chart(
                            music_id=mid,
                            difficulty=diff,
                            force=force,
                            all_diffs=all_diffs,
                            export_to_downloads=export_dl,
                        )
                    )
                elif path == "/api/charts/import":
                    mid = int(body.get("music_id", ctrl.active_music_id))
                    diff = str(body.get("difficulty", ctrl.active_difficulty))
                    sus_text = str(body.get("sus_text", ""))
                    fname = str(body.get("filename", ""))
                    self._send_json(ctrl.import_local_sus(mid, diff, sus_text, filename=fname))
                elif path == "/api/charts/batch_start":
                    scope = str(body.get("scope", "master_append"))
                    mids = body.get("music_ids")
                    diffs = body.get("difficulties")
                    force = bool(body.get("force", False))
                    self._send_json(
                        ctrl.start_batch_chart_download(
                            scope=scope,
                            music_ids=mids if isinstance(mids, list) else None,
                            difficulties=diffs if isinstance(diffs, list) else None,
                            force=force,
                        )
                    )
                elif path == "/api/charts/batch_stop":
                    self._send_json(ctrl.stop_batch_chart_download())
                elif path == "/api/charts/reveal":
                    mid_val = body.get("music_id")
                    diff_val = str(body.get("difficulty", ""))
                    self._send_json(
                        ctrl.reveal_charts_dir(
                            music_id=int(mid_val) if mid_val is not None else None,
                            difficulty=diff_val,
                        )
                    )
                elif path == "/api/stop":
                    self._send_json(ctrl.stop_playback())
                else:
                    self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                ctrl.add_log(f"API 错误 ({path}): {exc}", "error")
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def _start_parent_watchdog(parent_pid: int, server: ThreadingHTTPServer) -> None:
    def _watch() -> None:
        while True:
            time.sleep(1.0)
            try:
                os.kill(parent_pid, 0)
            except OSError:
                server.shutdown()
                os._exit(0)

    threading.Thread(target=_watch, daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="PJSK AUTO local API server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=17839)
    parser.add_argument("--parent-pid", type=int, default=0)
    args = parser.parse_args()

    ctrl = EngineController()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(ctrl))

    def _handle_sig(_signum: int, _frame: object) -> None:
        ctrl.stop_playback()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    if args.parent_pid > 0:
        _start_parent_watchdog(args.parent_pid, server)

    print(f"READY http://{args.host}:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
