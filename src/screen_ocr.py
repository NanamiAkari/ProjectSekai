"""macOS window capture, Apple Vision OCR daemon, and PJSK UI/song recognition."""
from __future__ import annotations

import ctypes
import difflib
import json
import os
import re
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

from .catalog import (
    DIFFICULTY_ORDER,
    MusicCatalog,
    MusicEntry,
    format_level,
    parse_level_value,
)
from .config import CACHE_DIR
from .sync_detector import WindowRect, _CGPoint, _CGRect, _CGSize, _ScreenSampler, find_pjsekai_window

VISION_SWIFT_SRC = Path(__file__).resolve().parent / "vision_ocr.swift"
VISION_OCR_BIN = CACHE_DIR / "pjsk_vision_ocr"

_kCGWindowListOptionIncludingWindow = 1 << 3
_kCGWindowImageBoundsIgnoreFraming = 1 << 0

DIFF_LABELS = ("EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND")
EMPTY_LIST_KEYWORDS = (
    "条件に一致する楽曲",
    "楽曲がありません",
    "該当する楽曲",
    "一致する楽曲がありません",
    "表示できる楽曲がありません",
    "曲が見つかりません",
)
SONG_SELECT_MARKERS = (
    "曲名・クリエイター名",
    "クリエイター名から探す",
    "楽曲Lv",
    "楽曲レベル",
    "リスト",
    "ジャケット",
    "決定",
    "すべて",
)
DANGEROUS_DIALOG_KEYWORDS = (
    "クリスタル",
    "ライブボーナス回復",
    "ボーナスを回復",
    "ボーナス回復",
    "購入",
    "ショップ",
    "有償",
    "ガチャ",
    "ストーリーを読む",
    "ストーリー解放",
)


@dataclass
class OCRBox:
    text: str
    confidence: float
    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        return self.x + self.w * 0.5

    @property
    def cy(self) -> float:
        return self.y + self.h * 0.5


@dataclass
class SongRecognitionResult:
    on_song_select: bool
    is_empty_list: bool
    music: Optional[MusicEntry] = None
    difficulty: Optional[str] = None
    confidence: float = 0.0
    ocr_title: str = ""
    ocr_composer: str = ""
    ocr_levels: Dict[str, str] = field(default_factory=dict)
    decide_pos: Optional[Tuple[float, float]] = None
    reason: str = ""


@dataclass
class ResultJudgmentInfo:
    is_result_screen: bool
    is_all_perfect: Optional[bool] = None
    perfect: Optional[int] = None
    great: Optional[int] = None
    good: Optional[int] = None
    bad: Optional[int] = None
    miss: Optional[int] = None
    fast: Optional[int] = None
    late: Optional[int] = None
    flick: Optional[int] = None
    raw_summary: str = ""


class _WindowCapture:
    """Captures a specific macOS window via CGWindowListCreateImage (immune to overlays)."""

    def __init__(self) -> None:
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        self.cg.CGWindowListCreateImage.argtypes = [
            _CGRect,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
        ]
        self.cg.CGWindowListCreateImage.restype = ctypes.c_void_p

        self.cg.CGImageGetWidth.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetWidth.restype = ctypes.c_size_t
        self.cg.CGImageGetHeight.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetHeight.restype = ctypes.c_size_t
        self.cg.CGImageGetBytesPerRow.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetBytesPerRow.restype = ctypes.c_size_t
        self.cg.CGImageGetBitsPerPixel.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetBitsPerPixel.restype = ctypes.c_size_t
        self.cg.CGImageGetBitsPerComponent.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetBitsPerComponent.restype = ctypes.c_size_t
        self.cg.CGImageGetDataProvider.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetDataProvider.restype = ctypes.c_void_p
        self.cg.CGImageRelease.argtypes = [ctypes.c_void_p]
        self.cg.CGImageRelease.restype = None

        self.cg.CGDataProviderCopyData.argtypes = [ctypes.c_void_p]
        self.cg.CGDataProviderCopyData.restype = ctypes.c_void_p

        self.cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetLength.restype = ctypes.c_long
        self.cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_uint8)
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFRelease.restype = None

        self._fallback_sampler = _ScreenSampler()

    def capture_window_content_rgb(self, win: WindowRect) -> Optional[np.ndarray]:
        """Return uint8 RGB array (H, W, 3) of the game content area (titlebar stripped)."""
        rgb = self._grab_by_window_id(win.window_id)
        if rgb is not None:
            return strip_macos_titlebar(rgb, win)

        # Fallback to screen display rect capture
        cx, cy, cw, ch = win.content_rect()
        arr = self._fallback_sampler.grab_rgb(cx, cy, cw, ch)
        if arr is None:
            return None
        return np.clip(arr, 0, 255).astype(np.uint8)

    def _grab_by_window_id(self, window_id: int) -> Optional[np.ndarray]:
        if window_id <= 0:
            return None
        null_rect = _CGRect(_CGPoint(float("inf"), float("inf")), _CGSize(0.0, 0.0))
        img = self.cg.CGWindowListCreateImage(
            null_rect,
            _kCGWindowListOptionIncludingWindow,
            int(window_id),
            _kCGWindowImageBoundsIgnoreFraming,
        )
        if not img:
            return None
        try:
            iw = int(self.cg.CGImageGetWidth(img))
            ih = int(self.cg.CGImageGetHeight(img))
            bpr = int(self.cg.CGImageGetBytesPerRow(img))
            bpp = int(self.cg.CGImageGetBitsPerPixel(img))
            bpc = int(self.cg.CGImageGetBitsPerComponent(img))
            prov = self.cg.CGImageGetDataProvider(img)
            if not prov or iw <= 0 or ih <= 0 or bpr <= 0:
                return None
            cf_data = self.cg.CGDataProviderCopyData(prov)
            if not cf_data:
                return None
            try:
                length = int(self.cf.CFDataGetLength(cf_data))
                ptr = self.cf.CFDataGetBytePtr(cf_data)
                expected = ih * bpr
                if not ptr or length < expected:
                    return None
                buf = ctypes.string_at(ptr, expected)
                raw = np.frombuffer(buf, dtype=np.uint8).reshape((ih, bpr))
                bytes_per_px = max(1, bpp // 8)
                row_bytes = iw * bytes_per_px
                if row_bytes > bpr:
                    return None
                if bpp == 32 and bpc == 8:
                    bgra = raw[:, :row_bytes].reshape((ih, iw, 4))
                    return np.ascontiguousarray(bgra[:, :, [2, 1, 0]])
                if bpp == 64 and bpc == 16:
                    rgba16 = np.frombuffer(
                        np.ascontiguousarray(raw[:, :row_bytes]), dtype=np.uint16
                    ).reshape((ih, iw, 4))
                    return np.ascontiguousarray((rgba16[:, :, :3] >> 8).astype(np.uint8))
                return None
            finally:
                self.cf.CFRelease(cf_data)
        finally:
            self.cg.CGImageRelease(img)


def strip_macos_titlebar(rgb: np.ndarray, win: Optional[WindowRect] = None) -> np.ndarray:
    """Strip the standard 28pt macOS PlayCover titlebar if present in a window capture."""
    ih, iw = rgb.shape[:2]
    if ih < 200 or iw < 200:
        return rgb

    # Fullscreen / borderless 16:9 or 4:3 already matches cleanly -> no strip needed
    raw_aspect = iw / float(ih)
    if win is not None and win.height > 400:
        scale = ih / float(win.height)
        tb_px = int(round(28.0 * scale))
        if 0 < tb_px < ih // 4:
            # Verify the top strip actually looks like a dark/uniform macOS titlebar or yields 16:9 / 4:3
            cropped_aspect = iw / float(ih - tb_px)
            target_aspects = (16.0 / 9.0, 4.0 / 3.0)
            raw_err = min(abs(raw_aspect - t) for t in target_aspects)
            crop_err = min(abs(cropped_aspect - t) for t in target_aspects)
            top_std = float(rgb[: max(4, tb_px // 2), :, :].std())
            if crop_err + 0.005 < raw_err or top_std < 28.0:
                return np.ascontiguousarray(rgb[tb_px:, :, :])
    else:
        # Heuristic when WindowRect is unavailable (e.g. offline test screenshot)
        tb_px = int(round(ih * (28.0 / 847.0)))
        if 0 < tb_px < ih // 4:
            cropped_aspect = iw / float(ih - tb_px)
            if abs(cropped_aspect - 16.0 / 9.0) + 0.005 < abs(raw_aspect - 16.0 / 9.0):
                return np.ascontiguousarray(rgb[tb_px:, :, :])
    return rgb


_WIN_CAPTURE: Optional[_WindowCapture] = None


def capture_pjsekai_content(include_offscreen: bool = False) -> Tuple[Optional[WindowRect], Optional[np.ndarray]]:
    """Locate the Project Sekai window and capture its content RGB array (uint8, HxWx3)."""
    global _WIN_CAPTURE
    if _WIN_CAPTURE is None:
        _WIN_CAPTURE = _WindowCapture()
    win = find_pjsekai_window(include_offscreen=include_offscreen)
    if win is None:
        return None, None
    rgb = _WIN_CAPTURE.capture_window_content_rgb(win)
    return win, rgb


def ensure_vision_ocr_binary() -> Path:
    """Compile src/vision_ocr.swift on demand into data/cache/pjsk_vision_ocr."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    needs_build = not VISION_OCR_BIN.exists()
    if not needs_build:
        try:
            if VISION_SWIFT_SRC.stat().st_mtime > VISION_OCR_BIN.stat().st_mtime:
                needs_build = True
        except OSError:
            needs_build = True
    if needs_build:
        cmd = ["swiftc", "-O", str(VISION_SWIFT_SRC), "-o", str(VISION_OCR_BIN)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            raise RuntimeError(f"编译 Apple Vision OCR 工具失败: {res.stderr.strip()}")
    return VISION_OCR_BIN


class VisionOCR:
    """Persistent macOS Apple Vision OCR client (ja-JP + en-US)."""

    def __init__(self) -> None:
        self._bin = ensure_vision_ocr_binary()
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="pjsk_ocr_"))
        self._tmp_img = self._tmp_dir / "frame.jpg"

    def _ensure_proc(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                [str(self._bin), "--daemon"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        return self._proc

    def recognize_image_path(
        self,
        image_path: Path | str,
        crop: Optional[Tuple[float, float, float, float]] = None,
        fast: bool = False,
    ) -> List[OCRBox]:
        payload: Dict[str, object] = {
            "path": str(image_path),
            "languages": ["ja-JP", "en-US"],
            "fast": bool(fast),
        }
        if crop is not None:
            payload["crop"] = [float(crop[0]), float(crop[1]), float(crop[2]), float(crop[3])]

        with self._lock:
            proc = self._ensure_proc()
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                # Restart once if daemon exited unexpectedly
                self._proc = None
                proc = self._ensure_proc()
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()

        if not line:
            return []
        data = json.loads(line)
        if not data.get("ok"):
            return []
        return [
            OCRBox(
                text=str(b["text"]),
                confidence=float(b["confidence"]),
                x=float(b["x"]),
                y=float(b["y"]),
                w=float(b["w"]),
                h=float(b["h"]),
            )
            for b in data.get("boxes", [])
        ]

    def recognize_rgb(
        self,
        rgb: np.ndarray,
        crop: Optional[Tuple[float, float, float, float]] = None,
        fast: bool = False,
        max_width: int = 1600,
    ) -> List[OCRBox]:
        """Run OCR on an in-memory uint8 RGB array, optionally cropped to normalized (x, y, w, h)."""
        arr = rgb
        off_x, off_y, scale_w, scale_h = 0.0, 0.0, 1.0, 1.0
        ih, iw = rgb.shape[:2]
        if crop is not None:
            cx, cy, cw, ch = crop
            x0 = max(0, min(iw - 1, int(round(cx * iw))))
            y0 = max(0, min(ih - 1, int(round(cy * ih))))
            x1 = max(x0 + 4, min(iw, int(round((cx + cw) * iw))))
            y1 = max(y0 + 4, min(ih, int(round((cy + ch) * ih))))
            arr = rgb[y0:y1, x0:x1]
            off_x = x0 / float(iw)
            off_y = y0 / float(ih)
            scale_w = (x1 - x0) / float(iw)
            scale_h = (y1 - y0) / float(ih)

        im = Image.fromarray(arr)
        if im.width > max_width:
            ratio = max_width / float(im.width)
            im = im.resize((max_width, max(1, int(round(im.height * ratio)))), Image.Resampling.BILINEAR)
        # Quality 92 JPEG is tiny (~40-90KB) and keeps Japanese dakuten/kanji crisp
        im.save(self._tmp_img, "JPEG", quality=92)

        boxes = self.recognize_image_path(self._tmp_img, crop=None, fast=fast)
        if crop is None:
            return boxes
        return [
            OCRBox(
                text=b.text,
                confidence=b.confidence,
                x=off_x + b.x * scale_w,
                y=off_y + b.y * scale_h,
                w=b.w * scale_w,
                h=b.h * scale_h,
            )
            for b in boxes
        ]

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.write("QUIT\n")
                        self._proc.stdin.flush()
                        self._proc.stdin.close()
                    if self._proc.stdout:
                        self._proc.stdout.close()
                    self._proc.wait(timeout=1.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None
        try:
            if self._tmp_img.exists():
                self._tmp_img.unlink()
            if self._tmp_dir.exists():
                self._tmp_dir.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Text normalization & Song / Difficulty matching
# ---------------------------------------------------------------------------

_PUNCT_RE = re.compile(r"[\s\u3000\-‐‑‒–—―~〜～・･·.,:;!?！？'\"`´’‘“”()（）\[\]【】「」『』<>＜＞/／\\|+*☆★♪♫♡♥†‡×÷@#%&^_=]+")


def normalize_text(text: str, strip_dakuten: bool = False, strip_punct: bool = False) -> str:
    s = unicodedata.normalize("NFKC", text or "").lower().strip()
    if strip_dakuten:
        # Remove Japanese voiced/semi-voiced marks (゛ U+3099, ゜ U+309A) so OCR dakuten slips still match
        nfd = unicodedata.normalize("NFD", s)
        s = "".join(ch for ch in nfd if ch not in ("\u3099", "\u309a"))
        s = unicodedata.normalize("NFC", s)
    if strip_punct:
        s = _PUNCT_RE.sub("", s)
    else:
        s = re.sub(r"[\s\u3000]+", "", s)
    return s


def _kata_to_hira(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if 0x30A1 <= o <= 0x30F6:
            out.append(chr(o - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    a1 = normalize_text(a, strip_dakuten=False, strip_punct=False)
    b1 = normalize_text(b, strip_dakuten=False, strip_punct=False)
    if not a1 or not b1:
        return 0.0
    if a1 == b1:
        return 1.0

    r_exact = difflib.SequenceMatcher(None, a1, b1).ratio()

    a2 = _kata_to_hira(normalize_text(a, strip_dakuten=True, strip_punct=True))
    b2 = _kata_to_hira(normalize_text(b, strip_dakuten=True, strip_punct=True))
    if not a2 or not b2:
        return r_exact
    if a2 == b2:
        return 0.97

    r_loose = difflib.SequenceMatcher(None, a2, b2).ratio() * 0.95

    # Substring containment boost (handles horizontally scrolling long song titles!)
    r_sub = 0.0
    shorter, longer = (a2, b2) if len(a2) <= len(b2) else (b2, a2)
    if len(shorter) >= 4 and shorter in longer:
        coverage = len(shorter) / float(len(longer))
        r_sub = 0.72 + 0.24 * coverage

    return max(r_exact, r_loose, r_sub)


def _extract_difficulty_anchors(boxes: Sequence[OCRBox]) -> List[Tuple[str, float, float]]:
    """Extract (difficulty_lower, center_x, label_y) from right-card OCR boxes."""
    found: Dict[str, Tuple[float, float]] = {}
    for b in boxes:
        if b.x < 0.56 or not (0.68 <= b.cy <= 0.81):
            continue
        upper = unicodedata.normalize("NFKC", b.text).upper()
        # Handle merged labels such as "EXPERT MASTER" or "HARD EXPERT"
        hits = [lbl for lbl in DIFF_LABELS if lbl in upper]
        if not hits:
            # Fuzzy single-token tolerance (e.g. "MASTFR", "EXPEKT", "APPENO")
            toks = re.split(r"[\s/]+", upper.strip())
            for tok in toks:
                if len(tok) < 4:
                    continue
                best_lbl = max(DIFF_LABELS, key=lambda l: difflib.SequenceMatcher(None, tok, l).ratio())
                if difflib.SequenceMatcher(None, tok, best_lbl).ratio() >= 0.72:
                    hits.append(best_lbl)
        if not hits:
            continue
        if len(hits) == 1:
            found[hits[0].lower()] = (b.cx, b.cy)
        else:
            # Distribute X positions proportionally across merged label box
            hits_sorted = sorted(hits, key=lambda l: upper.find(l))
            n = len(hits_sorted)
            for i, lbl in enumerate(hits_sorted):
                cx = b.x + b.w * ((i + 0.5) / n)
                found[lbl.lower()] = (cx, b.cy)

    return [(d, found[d][0], found[d][1]) for d in DIFFICULTY_ORDER if d in found]


def _extract_difficulty_levels(
    boxes: Sequence[OCRBox],
    anchors: Sequence[Tuple[str, float, float]],
) -> Tuple[Dict[str, str], Dict[str, Tuple[float, float]]]:
    """Match level labels (e.g. 7, 13, 19, 27, 30+) above difficulty labels."""
    num_boxes: List[Tuple[int, bool, float, float]] = []
    plus_boxes: List[Tuple[float, float]] = []
    for b in boxes:
        if b.x < 0.58 or not (0.61 <= b.cy <= 0.74):
            continue
        cleaned = unicodedata.normalize("NFKC", b.text).strip()
        compact = re.sub(r"\s+", "", cleaned)
        if compact == "+":
            plus_boxes.append((b.cx, b.cy))
            continue
        m = re.fullmatch(r"(\d{1,2})(\+)?", compact)
        if not m:
            # Occasionally OCR attaches a dot/comma or trailing punctuation
            m2 = re.match(r"^(\d{1,2})(\+)?[.,]?$", compact)
            if not m2:
                continue
            val = int(m2.group(1))
            is_plus = bool(m2.group(2))
        else:
            val = int(m.group(1))
            is_plus = bool(m.group(2))
        if 1 <= val <= 45:
            num_boxes.append((val, is_plus, b.cx, b.cy))

    # Merge standalone superscript "+" OCR boxes immediately to the right of a level number
    if plus_boxes and num_boxes:
        matched_idx = set()
        for px, py in plus_boxes:
            best_i = None
            best_dist = 1e9
            for i, (_val, _is_plus, nx, ny) in enumerate(num_boxes):
                dx = px - nx
                dy = abs(py - ny)
                if -0.005 <= dx <= 0.042 and dy <= 0.035:
                    dist = dx * dx + dy * dy
                    if dist < best_dist:
                        best_dist = dist
                        best_i = i
            if best_i is not None:
                matched_idx.add(best_i)
        if matched_idx:
            num_boxes = [
                (val, True if i in matched_idx else is_plus, nx, ny)
                for i, (val, is_plus, nx, ny) in enumerate(num_boxes)
            ]

    levels: Dict[str, str] = {}
    circle_centers: Dict[str, Tuple[float, float]] = {}

    for diff, ax, ay in anchors:
        # Look for closest number horizontally within 0.055 above label_y
        best = None
        best_dx = 0.055
        for val, is_plus, nx, ny in num_boxes:
            dx = abs(nx - ax)
            dy = ay - ny
            if dx < best_dx and 0.015 <= dy <= 0.11:
                best_dx = dx
                best = (val, is_plus, nx, ny)
        if best is not None:
            levels[diff] = format_level(best[0], best[1])
            circle_centers[diff] = (best[2], best[3])
        else:
            # Estimate circle center directly above label
            circle_centers[diff] = (ax, max(0.60, ay - 0.062))

    # Fallback: if labels weren't parsed but 5 or 6 ordered numbers exist in the circle row
    if not levels and len(num_boxes) in (5, 6):
        num_boxes.sort(key=lambda t: t[2])
        diffs = DIFFICULTY_ORDER[: len(num_boxes)]
        for diff, (val, is_plus, nx, ny) in zip(diffs, num_boxes):
            levels[diff] = format_level(val, is_plus)
            circle_centers[diff] = (nx, ny)

    return levels, circle_centers


def detect_selected_difficulty(
    rgb: np.ndarray,
    circle_centers: Dict[str, Tuple[float, float]],
) -> Optional[str]:
    """Identify which difficulty circle is filled/glowing on the right smartphone card."""
    if not circle_centers:
        return None
    ih, iw = rgb.shape[:2]
    r = max(6, int(round(0.022 * iw)))

    scores: Dict[str, float] = {}
    for diff, (cx, cy) in circle_centers.items():
        px = int(round(cx * iw))
        py = int(round(cy * ih))
        x0, x1 = max(0, px - r), min(iw, px + r)
        y0, y1 = max(0, py - r), min(ih, py + r)
        if x1 <= x0 + 2 or y1 <= y0 + 2:
            continue
        patch = rgb[y0:y1, x0:x1].astype(np.float32)
        luma = patch.mean(axis=2)
        chroma = patch.max(axis=2) - patch.min(axis=2)
        # Selected circle has a bright, saturated colored interior (vs dark muted unselected circles).
        # For APPEND (iridescent pastel gradient), luma is also noticeably higher (~160-230) than dark bg (~110).
        colored_ratio = float(((chroma > 52.0) & (luma > 80.0)).mean())
        bright_ratio = float((luma > 155.0).mean())
        mean_chroma = float(chroma.mean()) / 150.0
        if diff == "append":
            scores[diff] = colored_ratio * 0.8 + bright_ratio * 0.65 + mean_chroma * 0.4
        else:
            scores[diff] = colored_ratio * 1.0 + mean_chroma * 0.35

    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    best_diff, best_score = ranked[0]
    second_score = ranked[1][1] if len(ranked) > 1 else 0.0
    if best_score >= 0.35 and (best_score - second_score) >= 0.12:
        return best_diff
    # Still return top candidate if clearly above background
    if best_score >= 0.45:
        return best_diff
    return None


def find_button_box(
    boxes: Sequence[OCRBox],
    keywords: Sequence[str],
    region: Optional[Tuple[float, float, float, float]] = None,
    exact_first: bool = True,
) -> Optional[OCRBox]:
    """Find an OCR box matching any keyword (optionally restricted to normalized (x0, y0, x1, y1))."""
    cands: List[Tuple[int, float, OCRBox]] = []
    norm_kws = [normalize_text(k) for k in keywords]
    for b in boxes:
        if region is not None:
            rx0, ry0, rx1, ry1 = region
            if not (rx0 <= b.cx <= rx1 and ry0 <= b.cy <= ry1):
                continue
        nt = normalize_text(b.text)
        if not nt:
            continue
        for idx, kw in enumerate(norm_kws):
            if nt == kw:
                cands.append((0 if exact_first else idx, -b.confidence, b))
                break
            if kw in nt and len(nt) <= len(kw) + 4:
                cands.append((10 + idx, -b.confidence, b))
                break
    if not cands:
        return None
    cands.sort(key=lambda t: (t[0], t[1]))
    return cands[0][2]


def recognize_song_select(
    rgb: np.ndarray,
    boxes: Sequence[OCRBox],
    catalog: MusicCatalog,
    override_difficulty: Optional[str] = None,
) -> SongRecognitionResult:
    """Analyze a Song Select frame: detect empty list, active song, active difficulty, and 決定 button."""
    all_text = " ".join(b.text for b in boxes)

    # 1. Check empty list message explicitly
    for kw in EMPTY_LIST_KEYWORDS:
        if kw in all_text:
            return SongRecognitionResult(
                on_song_select=True,
                is_empty_list=True,
                reason=f"检测到空列表提示: {kw}",
            )

    # 2. Check if we are on the Song Select screen
    marker_hits = sum(1 for m in SONG_SELECT_MARKERS if m in all_text)
    decide_box = find_button_box(boxes, ("決定", "决定"), region=(0.64, 0.74, 0.92, 0.90))
    anchors = _extract_difficulty_anchors(boxes)
    levels, circle_centers = _extract_difficulty_levels(boxes, anchors)

    on_song_select = (decide_box is not None) or (marker_hits >= 2) or (len(anchors) >= 3)
    if not on_song_select:
        return SongRecognitionResult(
            on_song_select=False,
            is_empty_list=False,
            reason="当前画面不是选歌页面",
        )

    # If clearly on Song Select (top search/sort/list bar present) but NO 決定 button and NO difficulty circles -> empty list!
    if decide_box is None and len(anchors) == 0 and len(levels) == 0 and marker_hits >= 2:
        return SongRecognitionResult(
            on_song_select=True,
            is_empty_list=True,
            reason="选歌页无可选曲目与決定按钮（列表为空）",
        )

    # 3. Determine active difficulty
    detected_diff = detect_selected_difficulty(rgb, circle_centers)
    difficulty = override_difficulty.lower() if override_difficulty else detected_diff

    # 4. Extract Title and Composer from the right smartphone card (below jacket, above difficulty circles)
    card_lines: List[OCRBox] = []
    for b in boxes:
        if not (0.59 <= b.x <= 0.89 and 0.46 <= b.cy <= 0.62):
            continue
        txt = b.text.strip()
        if not txt:
            continue
        # Skip single-letter Rank badge ("S", "A", "B", "C") on the right edge of the card
        if b.x >= 0.87 and len(txt) <= 2:
            continue
        # Skip vocalist line ("Vo. ..." / "Vocal ...")
        if re.match(r"^(vo\.?|vocal)\b", txt, flags=re.IGNORECASE):
            continue
        card_lines.append(b)

    card_lines.sort(key=lambda b: (b.y, b.x))
    ocr_title = ""
    ocr_composer = ""
    if card_lines:
        # Group boxes on nearly the same vertical line (within 0.020)
        grouped: List[List[OCRBox]] = []
        for b in card_lines:
            if grouped and abs(b.cy - grouped[-1][0].cy) < 0.020:
                grouped[-1].append(b)
            else:
                grouped.append([b])
        line_texts = [
            " ".join(item.text.strip() for item in sorted(row, key=lambda x: x.x))
            for row in grouped
        ]
        ocr_title = line_texts[0]
        if len(line_texts) >= 2:
            # Handle 2-line wrapped titles vs 1-line title + composer
            if len(line_texts) >= 3:
                ocr_title = line_texts[0] + " " + line_texts[1]
                ocr_composer = line_texts[2]
            else:
                ocr_composer = line_texts[1]

    # 5. Match against MusicCatalog using multi-signal scoring (title + composer + difficulty levels)
    if not catalog.musics:
        catalog.load()

    best_entry: Optional[MusicEntry] = None
    best_score = -1.0
    second_score = -1.0

    for entry in catalog.musics.values():
        t_sim = text_similarity(ocr_title, entry.title) if ocr_title else 0.0
        # Also test first-line-only if title+second line got concatenated
        if card_lines and len(card_lines) >= 2 and ocr_title != card_lines[0].text.strip():
            t_sim = max(t_sim, text_similarity(card_lines[0].text.strip(), entry.title))

        c_sim = text_similarity(ocr_composer, entry.composer) if (ocr_composer and entry.composer) else 0.0

        l_sim = 0.0
        if levels:
            matches = 0.0
            total = 0
            for d_name, lv_raw in levels.items():
                if d_name in entry.difficulties:
                    total += 1
                    d_info = entry.difficulties[d_name]
                    ocr_val = parse_level_value(lv_raw)
                    ocr_int = int(ocr_val)
                    ocr_plus = (ocr_val - ocr_int) >= 0.25
                    if d_info.play_level == ocr_int:
                        if d_info.is_plus == ocr_plus:
                            matches += 1.0
                        elif not ocr_plus and d_info.is_plus:
                            # Vision OCR may miss a small superscript "+"; keep high credit
                            matches += 0.85
                        else:
                            matches += 0.65
            if total > 0:
                l_sim = matches / float(max(total, len(levels)))

        # Weight signals dynamically depending on which OCR fields are present
        if ocr_title and ocr_composer and levels:
            score = 0.56 * t_sim + 0.22 * c_sim + 0.22 * l_sim
        elif ocr_title and levels:
            score = 0.70 * t_sim + 0.30 * l_sim
        elif ocr_title and ocr_composer:
            score = 0.72 * t_sim + 0.28 * c_sim
        elif ocr_title:
            score = t_sim
        elif ocr_composer and levels:
            score = 0.45 * c_sim + 0.55 * l_sim
        else:
            score = 0.0

        # Strong disambiguation: entry must possess the selected difficulty (resolves duplicate 初音ミクの激唱!)
        if difficulty:
            if difficulty in entry.difficulties:
                score += 0.06
                if difficulty in levels:
                    d_info = entry.difficulties[difficulty]
                    ocr_val = parse_level_value(levels[difficulty])
                    ocr_int = int(ocr_val)
                    ocr_plus = (ocr_val - ocr_int) >= 0.25
                    if d_info.play_level == ocr_int:
                        score += 0.04 if d_info.is_plus == ocr_plus else 0.025
            else:
                score -= 0.25

        if score > best_score:
            second_score = best_score
            best_score = score
            best_entry = entry
        elif score > second_score:
            second_score = score

    # Clamp displayed confidence to [0, 1]
    conf = max(0.0, min(1.0, best_score / 1.10 if difficulty else best_score))
    decide_pos = (decide_box.cx, decide_box.cy) if decide_box is not None else (0.786, 0.826)

    if best_entry is None or best_score < 0.58:
        return SongRecognitionResult(
            on_song_select=True,
            is_empty_list=False,
            music=None,
            difficulty=difficulty,
            confidence=conf,
            ocr_title=ocr_title,
            ocr_composer=ocr_composer,
            ocr_levels=levels,
            decide_pos=decide_pos,
            reason=f"未能高置信度匹配曲目 (title={ocr_title!r}, composer={ocr_composer!r}, score={best_score:.2f})",
        )

    # If difficulty wasn't auto-detected, default to highest available (master if present)
    if not difficulty:
        if "master" in best_entry.difficulties:
            difficulty = "master"
        else:
            sorted_d = best_entry.sorted_difficulties()
            difficulty = sorted_d[-1].difficulty if sorted_d else "master"

    return SongRecognitionResult(
        on_song_select=True,
        is_empty_list=False,
        music=best_entry,
        difficulty=difficulty,
        confidence=conf,
        ocr_title=ocr_title,
        ocr_composer=ocr_composer,
        ocr_levels=levels,
        decide_pos=decide_pos,
        reason=f"匹配成功 (score={best_score:.2f}, margin={best_score - max(0.0, second_score):.2f})",
    )


def _parse_ocr_int(text: str) -> Optional[int]:
    nt = unicodedata.normalize("NFKC", text).strip().replace(",", "")
    # Fix common OCR confusions in pure-digit counters
    nt_fixed = nt.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1")
    if re.fullmatch(r"\d{1,4}", nt_fixed):
        return int(nt_fixed)
    return None


def parse_result_judgments(boxes: Sequence[OCRBox]) -> ResultJudgmentInfo:
    """Parse Result Page 1 to determine AP status and judgment / FAST / LATE / FLICK counts."""
    all_upper = " ".join(unicodedata.normalize("NFKC", b.text).upper() for b in boxes)

    if "ALL PERFECT" in all_upper or "ALLPERFECT" in all_upper.replace(" ", ""):
        return ResultJudgmentInfo(
            is_result_screen=True,
            is_all_perfect=True,
            raw_summary="ALL PERFECT",
        )

    labels = ("PERFECT", "GREAT", "GOOD", "BAD", "MISS")
    sub_labels = ("FAST", "LATE", "FLICK")
    label_boxes: Dict[str, OCRBox] = {}
    sub_boxes: Dict[str, OCRBox] = {}
    for b in boxes:
        u = unicodedata.normalize("NFKC", b.text).upper().strip()
        for lbl in labels:
            if u == lbl or (lbl in u and len(u) <= len(lbl) + 6):
                label_boxes.setdefault(lbl, b)
        for slbl in sub_labels:
            if u == slbl or (slbl in u and len(u) <= len(slbl) + 6):
                sub_boxes.setdefault(slbl, b)

    if len(label_boxes) < 3:
        return ResultJudgmentInfo(is_result_screen=False)

    # Extract integer counts aligned to the same horizontal row as each primary judgment label
    counts: Dict[str, int] = {}
    used_num_boxes: set[int] = set()
    for lbl, lb in label_boxes.items():
        u_txt = unicodedata.normalize("NFKC", lb.text).upper()
        m_inline = re.search(rf"{lbl}\s*[:：]?\s*([0-9OoIl]{{1,4}})", u_txt)
        if m_inline:
            v = _parse_ocr_int(m_inline.group(1))
            if v is not None:
                counts[lbl] = v
                continue
        best_val = None
        best_idx = -1
        best_dx = 0.25
        for idx, nb in enumerate(boxes):
            if nb is lb or idx in used_num_boxes:
                continue
            if abs(nb.cy - lb.cy) > 0.025:
                continue
            dx = nb.x - (lb.x + lb.w)
            if -0.01 <= dx <= best_dx:
                v = _parse_ocr_int(nb.text)
                if v is not None:
                    best_dx = dx
                    best_val = v
                    best_idx = idx
        if best_val is not None:
            counts[lbl] = best_val
            if best_idx >= 0:
                used_num_boxes.add(best_idx)

    # Extract FAST / LATE / FLICK counts (supporting inline, right-adjacent, and below-adjacent layouts)
    sub_counts: Dict[str, int] = {}
    for slbl, sb in sub_boxes.items():
        u_txt = unicodedata.normalize("NFKC", sb.text).upper()
        m_inline = re.search(rf"{slbl}\s*[:：]?\s*([0-9OoIl]{{1,4}})", u_txt)
        if m_inline:
            v = _parse_ocr_int(m_inline.group(1))
            if v is not None:
                sub_counts[slbl] = v
                continue

        # Prefer right-adjacent on same row; fallback to directly below in same column
        best_val = None
        best_idx = -1
        best_dist = 999.0
        for idx, nb in enumerate(boxes):
            if nb is sb or idx in used_num_boxes:
                continue
            v = _parse_ocr_int(nb.text)
            if v is None:
                continue
            # Case A: to the right on the same horizontal row
            if abs(nb.cy - sb.cy) <= 0.028:
                dx = nb.x - (sb.x + sb.w)
                if -0.01 <= dx <= 0.14:
                    dist = dx + abs(nb.cy - sb.cy)
                    if dist < best_dist:
                        best_dist = dist
                        best_val = v
                        best_idx = idx
            # Case B: directly below in the same vertical column
            dy = nb.y - (sb.y + sb.h)
            if -0.005 <= dy <= 0.055 and abs(nb.cx - sb.cx) <= 0.045:
                dist = 0.08 + dy + abs(nb.cx - sb.cx)
                if dist < best_dist:
                    best_dist = dist
                    best_val = v
                    best_idx = idx
        if best_val is not None:
            sub_counts[slbl] = best_val
            if best_idx >= 0:
                used_num_boxes.add(best_idx)

    p = counts.get("PERFECT")
    gr = counts.get("GREAT")
    go = counts.get("GOOD")
    ba = counts.get("BAD")
    mi = counts.get("MISS")
    fa = sub_counts.get("FAST")
    la = sub_counts.get("LATE")
    fl = sub_counts.get("FLICK")

    is_ap: Optional[bool] = None
    if gr is not None and go is not None and ba is not None and mi is not None:
        if gr == 0 and go == 0 and ba == 0 and mi == 0 and (p is None or p > 0):
            is_ap = True
        else:
            is_ap = False
    elif any(v is not None and v > 0 for v in (gr, go, ba, mi)):
        is_ap = False

    parts = [f"{k}={counts[k]}" for k in labels if k in counts]
    sub_parts = [f"{k}={sub_counts[k]}" for k in sub_labels if k in sub_counts]
    summary = ", ".join(parts + sub_parts)
    return ResultJudgmentInfo(
        is_result_screen=True,
        is_all_perfect=is_ap,
        perfect=p,
        great=gr,
        good=go,
        bad=ba,
        miss=mi,
        fast=fa,
        late=la,
        flick=fl,
        raw_summary=summary or "Result screen detected",
    )


def has_dangerous_dialog(boxes: Sequence[OCRBox]) -> bool:
    """Return True if a modal dialog mentions spending crystals / refilling bonus / shop / story."""
    all_text = "".join(normalize_text(b.text) for b in boxes)
    return any(normalize_text(kw) in all_text for kw in DANGEROUS_DIALOG_KEYWORDS)


UNIT_CONFIRM_MARKERS = ("おすすめ編成", "総合力", "キズナランク", "並び替え", "ユニット")


def find_unit_confirm_play_button(boxes: Sequence[OCRBox]) -> Optional[Tuple[float, float, str]]:
    """Detect the Pre-Live Unit Confirmation screen and return (norm_x, norm_y, label) for the Play button.

    In PJSK 3.0+, the Live Start control is a large circular Play (▶) icon inside the right phone card
    directly below the selected difficulty badge (EASY/NORMAL/HARD/EXPERT/MASTER/APPEND), while the
    left side displays おすすめ編成 / 総合力 / キズナランク / ユニット.
    """
    # Legacy / special-mode explicit text button first
    txt_btn = find_button_box(
        boxes,
        ("ライブ開始", "ライフ開始", "ライブスタート"),
        region=(0.62, 0.70, 0.98, 0.98),
    )
    if txt_btn is not None:
        return txt_btn.cx, txt_btn.cy, txt_btn.text

    all_text = " ".join(b.text for b in boxes)
    # If a center modal dialog (e.g. ノーツの速さ confirmation) is covering the screen, don't click behind it
    if "ノーツの速さ" in all_text or "次回から表示しない" in all_text:
        return None
    marker_hits = sum(1 for m in UNIT_CONFIRM_MARKERS if m in all_text)
    if marker_hits < 2:
        return None

    # Locate the single difficulty pill above the circular ▶ button (around x=0.72..0.86, y=0.60..0.68)
    pill_cx = 0.790
    pill_cy = 0.641
    for b in boxes:
        if 0.68 <= b.cx <= 0.89 and 0.59 <= b.cy <= 0.70:
            u = unicodedata.normalize("NFKC", b.text).upper().strip()
            if any(lbl in u for lbl in DIFF_LABELS):
                pill_cx = b.cx
                pill_cy = b.cy
                break

    # Circular ▶ button sits centered directly below the difficulty pill (+0.140 in Y)
    play_x = max(0.72, min(0.86, pill_cx))
    play_y = max(0.73, min(0.84, pill_cy + 0.140))
    return play_x, play_y, "▶(ライブ開始)"

