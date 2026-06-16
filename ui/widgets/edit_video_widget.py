"""
Edit video workflows: concat/shuffle and scene rearrangement.
"""
from __future__ import annotations

import hashlib
import os
import random
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QKeySequence, QLinearGradient, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QProgressDialog,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedLayout,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QLineEdit,
)

from core.cache_manager import app_temp_dirs
from core.ffmpeg_worker import FFmpegTask, FFmpegWorker
from core.settings_manager import SettingsManager
from core.video_utils import VIDEO_EXTS, parse_cut_txt, probe, unique_output_path
from ui.widgets.common import (
    Card,
    DirPicker,
    ExportControls,
    FilePicker,
    LogBox,
    MediaInputPanel,
    ProgressSection,
    form_row,
    h_separator,
    make_btn,
    make_scroll_page,
)

ENABLE_SCENE_BG_TOOLS = False
SCENE_PROXY_MAX_EDGE = 1280
SCENE_PROXY_CRF = "28"
SCENE_OVERVIEW_THUMB_BOX = "640:640"
SCENE_SCRUB_PREVIEW_BOX = "1280:1280"
SCENE_SCRUB_MAX_FRAMES = 120
SCENE_SCRUB_MAX_FPS = 6.0
SCENE_SCRUB_MIN_FPS = 0.35
TIMELINE_TXT_MISMATCH_TOLERANCE = 0.35
CONCAT_PREVIEW_VISIBLE_LIMIT = 320
SETTINGS_SAVE_DEBOUNCE_MS = 250
SCENE_PROXY_PREBUILD_DEBOUNCE_MS = 350
SCENE_SOURCE_PROXY_CRF = "28"
PREVIEW_SCALE_CACHE_LIMIT = 48
CACHE_MAX_FILES = 800
CACHE_MAX_BYTES = 3 * 1024 * 1024 * 1024
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma"}
SCENE_VOICE_FILTER = "Audio Files (*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.opus *.wma)"
SCENE_MIN_SPEED = 0.9
SCENE_MAX_SPEED = 1.2


def _ff_flags() -> int:
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _fmt_time(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def _parse_timecode(value: str) -> float:
    try:
        hours_str, minutes_str, seconds_str = value.strip().split(":")
        return int(hours_str) * 3600 + int(minutes_str) * 60 + float(seconds_str)
    except Exception:
        return 0.0


def _scene_atempo_filter(speed: float) -> str:
    target = max(0.5, min(2.0, speed))
    if abs(target - 1.0) < 0.001:
        return "anull"
    return f"atempo={target:.6f}"


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return cleaned.strip("._-") or "segment"


def _even_size(value: float, fallback: int) -> int:
    size = max(2, int(round(value)) or fallback)
    if size % 2:
        size += 1
    return size


@dataclass
class GroupFile:
    path: str
    original_index: int


@dataclass
class SceneSegment:
    start: float
    end: float
    original_index: int
    source_path: str = ""

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class SourceTimelineClip:
    path: str
    label: str
    duration: float
    start_offset: float
    thumbs: list[QPixmap]


class SceneDetectWorker(QThread):
    progress = Signal(int)
    result_ready = Signal(list, str)

    _SCENE_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
    _TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")

    def __init__(self, ffmpeg: str, source_path: str, duration: float, threshold: float) -> None:
        super().__init__()
        self._ffmpeg = ffmpeg
        self._source_path = source_path
        self._duration = max(0.0, duration)
        self._threshold = min(max(threshold, 0.01), 0.95)
        self._stop = False
        self._proc: subprocess.Popen | None = None

    def request_stop(self) -> None:
        self._stop = True
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()

    def run(self) -> None:
        cmd = [
            self._ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            self._source_path,
            "-filter:v",
            f"select='gt(scene,{self._threshold:.3f})',showinfo",
            "-an",
            "-f",
            "null",
            "-",
        ]
        times: list[float] = []
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_ff_flags(),
            )
            for raw_line in self._proc.stdout or []:
                if self._stop:
                    self._proc.terminate()
                    self.result_ready.emit([], "cancelled")
                    return
                line = raw_line.strip()
                scene_match = self._SCENE_TIME_RE.search(line)
                if scene_match:
                    seconds = float(scene_match.group(1))
                    if 0.0 < seconds < self._duration:
                        if not times or abs(times[-1] - seconds) >= 0.05:
                            times.append(seconds)
                if self._duration > 0:
                    time_match = self._TIME_RE.search(line)
                    if time_match:
                        hours = int(time_match.group(1))
                        minutes = int(time_match.group(2))
                        secs = float(time_match.group(3))
                        elapsed = hours * 3600 + minutes * 60 + secs
                        self.progress.emit(min(int(elapsed / self._duration * 100), 99))
            rc = self._proc.wait()
            self._proc = None
            if self._stop:
                self.result_ready.emit([], "cancelled")
                return
            if rc != 0:
                self.result_ready.emit([], "FFmpeg phân tích phân cảnh thất bại.")
                return
            self.progress.emit(100)
            self.result_ready.emit(times, "")
        except FileNotFoundError:
            self.result_ready.emit([], "Không tìm thấy ffmpeg. Kiểm tra lại phần Cài đặt.")
        except Exception as exc:
            self.result_ready.emit([], f"Lỗi phân tích phân cảnh: {exc}")


class ProbeBatchWorker(QThread):
    batch_ready = Signal(int, dict)
    finished_batch = Signal(int)

    def __init__(self, paths: list[str], ffprobe_path: str, generation: int, batch_size: int = 24) -> None:
        super().__init__()
        self._paths = list(paths)
        self._ffprobe_path = ffprobe_path
        self._generation = generation
        self._batch_size = max(1, batch_size)
        self._stop = False

    def request_stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        pending: dict[str, dict] = {}
        for index, path in enumerate(self._paths, 1):
            if self._stop:
                return
            pending[path] = probe(path, self._ffprobe_path)
            if len(pending) >= self._batch_size:
                self.batch_ready.emit(self._generation, dict(pending))
                pending.clear()
            if self._stop:
                return
        if pending and not self._stop:
            self.batch_ready.emit(self._generation, dict(pending))
        self.finished_batch.emit(self._generation)


class VideoValidationWorker(QThread):
    batch_ready = Signal(int, list, dict, int, int)
    finished_batch = Signal(int)

    def __init__(self, paths: list[str], ffprobe_path: str, generation: int, batch_size: int = 12) -> None:
        super().__init__()
        self._paths = list(paths)
        self._ffprobe_path = ffprobe_path
        self._generation = generation
        self._batch_size = max(1, batch_size)
        self._stop = False

    def request_stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        total = len(self._paths)
        processed = 0
        valid_paths: list[str] = []
        payload: dict[str, dict] = {}
        for path in self._paths:
            if self._stop:
                return
            info = probe(path, self._ffprobe_path)
            payload[path] = info
            duration = float(info.get("duration", 0.0) or 0.0)
            width = int(info.get("width", 0) or 0)
            height = int(info.get("height", 0) or 0)
            if duration > 0 and width > 0 and height > 0:
                valid_paths.append(path)
            processed += 1
            if len(payload) >= self._batch_size:
                self.batch_ready.emit(self._generation, list(valid_paths), dict(payload), processed, total)
                valid_paths.clear()
                payload.clear()
            if self._stop:
                return
        if payload or valid_paths:
            self.batch_ready.emit(self._generation, list(valid_paths), dict(payload), processed, total)
        self.finished_batch.emit(self._generation)


class SceneAssetsWorker(QThread):
    result_ready = Signal(int, str, list, list, list)

    def __init__(
        self,
        generation: int,
        ffmpeg_path: str,
        path: str,
        duration: float,
        wave_dir: str,
        frame_dir: str,
    ) -> None:
        super().__init__()
        self._generation = generation
        self._ffmpeg_path = ffmpeg_path
        self._path = path
        self._duration = duration
        self._wave_dir = Path(wave_dir)
        self._frame_dir = Path(frame_dir)
        self._stop = False
        self._proc: subprocess.Popen | None = None

    def request_stop(self) -> None:
        self._stop = True
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()

    def run(self) -> None:
        overview_frames = self._ensure_overview_frames()
        if self._stop:
            return
        scrub_frames = self._ensure_scrub_frames()
        if self._stop:
            return
        scrub_times: list[float] = []
        if len(scrub_frames) <= 1:
            scrub_times = [0.0] * len(scrub_frames)
        else:
            scrub_times = [
                min(self._duration, self._duration * index / max(len(scrub_frames) - 1, 1))
                for index, _frame in enumerate(scrub_frames)
            ]
        self.result_ready.emit(self._generation, self._path, overview_frames, scrub_frames, scrub_times)

    def _run_ffmpeg(self, cmd: list[str], timeout: int) -> None:
        flags = _ff_flags()
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        try:
            self._proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            self._proc.communicate()
        finally:
            self._proc = None

    def _ensure_overview_frames(self) -> list[str]:
        self._wave_dir.mkdir(parents=True, exist_ok=True)
        sample_count = max(12, min(36, int(max(self._duration, 1.0) * 1.1)))
        cache_key = hashlib.md5(
            f"{self._path}|{os.path.getmtime(self._path)}|overview_thumbs_v5|{sample_count}|{SCENE_OVERVIEW_THUMB_BOX}".encode("utf-8")
        ).hexdigest()
        thumbs_dir = self._wave_dir / f"{cache_key}_overview_frames"
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        thumb_pattern = thumbs_dir / "thumb_%03d.jpg"
        existing = sorted(str(path) for path in thumbs_dir.glob("thumb_*.jpg"))
        if len(existing) < sample_count and not self._stop:
            fps = max(sample_count / max(self._duration, 1.0), 0.12)
            cmd = [
                self._ffmpeg_path,
                "-y",
                "-i",
                self._path,
                "-vf",
                f"fps={fps:.4f},scale={SCENE_OVERVIEW_THUMB_BOX}:force_original_aspect_ratio=decrease",
                "-frames:v",
                str(sample_count),
                "-q:v",
                "4",
                str(thumb_pattern),
            ]
            try:
                self._run_ffmpeg(cmd, timeout=60)
            except Exception:
                return existing[:sample_count]
            existing = sorted(str(path) for path in thumbs_dir.glob("thumb_*.jpg"))
        return existing[:sample_count]

    def _ensure_scrub_frames(self) -> list[str]:
        self._frame_dir.mkdir(parents=True, exist_ok=True)
        if not os.path.isfile(self._path) or self._duration <= 0:
            return []
        fps = min(SCENE_SCRUB_MAX_FPS, max(SCENE_SCRUB_MIN_FPS, SCENE_SCRUB_MAX_FRAMES / max(self._duration, 1.0)))
        cache_key = hashlib.md5(
            f"{self._path}|{os.path.getmtime(self._path)}|scene_frame_cache_v5|{fps:.3f}|{SCENE_SCRUB_PREVIEW_BOX}|{SCENE_SCRUB_MAX_FRAMES}".encode("utf-8")
        ).hexdigest()
        frames_dir = self._frame_dir / cache_key
        frames_dir.mkdir(parents=True, exist_ok=True)
        frame_pattern = frames_dir / "frame_%05d.jpg"
        existing = sorted(str(path) for path in frames_dir.glob("frame_*.jpg"))[:SCENE_SCRUB_MAX_FRAMES]
        if not existing and not self._stop:
            cmd = [
                self._ffmpeg_path,
                "-y",
                "-fflags",
                "+discardcorrupt",
                "-err_detect",
                "ignore_err",
                "-i",
                self._path,
                "-an",
                "-vf",
                f"fps={fps:.3f},scale={SCENE_SCRUB_PREVIEW_BOX}:force_original_aspect_ratio=decrease",
                "-frames:v",
                str(SCENE_SCRUB_MAX_FRAMES),
                "-q:v",
                "4",
                str(frame_pattern),
            ]
            try:
                self._run_ffmpeg(cmd, timeout=180)
            except Exception:
                return []
            existing = sorted(str(path) for path in frames_dir.glob("frame_*.jpg"))[:SCENE_SCRUB_MAX_FRAMES]
        return existing


class PreviewProxyWorker(QThread):
    result_ready = Signal(int, str, str)

    def __init__(self, generation: int, ffmpeg_cmd: list[str], output_path: str, signature: str) -> None:
        super().__init__()
        self._generation = generation
        self._ffmpeg_cmd = list(ffmpeg_cmd)
        self._output_path = output_path
        self._signature = signature
        self._stop = False
        self._proc: subprocess.Popen | None = None

    def request_stop(self) -> None:
        self._stop = True
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()

    def run(self) -> None:
        ok = False
        output_path = Path(self._output_path)
        tmp_output = str(output_path.with_name(f"{output_path.stem}.part{output_path.suffix}"))
        try:
            try:
                os.remove(tmp_output)
            except OSError:
                pass
            ffmpeg_cmd = list(self._ffmpeg_cmd)
            if ffmpeg_cmd:
                ffmpeg_cmd[-1] = tmp_output
            self._proc = subprocess.Popen(
                ffmpeg_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=_ff_flags(),
            )
            self._proc.communicate(timeout=240)
            ok = (
                not self._stop
                and self._proc.returncode == 0
                and os.path.isfile(tmp_output)
                and os.path.getsize(tmp_output) > 0
            )
            if ok:
                try:
                    os.replace(tmp_output, self._output_path)
                except OSError:
                    ok = False
        except subprocess.TimeoutExpired:
            if self._proc:
                self._proc.terminate()
                self._proc.communicate()
        except Exception:
            ok = False
        finally:
            self._proc = None
            if not ok:
                for cleanup_path in (tmp_output, self._output_path):
                    try:
                        os.remove(cleanup_path)
                    except OSError:
                        pass
        self.result_ready.emit(self._generation, self._signature, self._output_path if ok else "")


class TimelinePreviewWidget(QWidget):
    preview_requested = Signal(float)
    seek_requested = Signal(float)
    split_requested = Signal(float)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pixmap = QPixmap()
        self._thumbnail_strip = QPixmap()
        self._duration = 0.0
        self._position = 0.0
        self._segments: list[SceneSegment] = []
        self._pending_start: Optional[float] = None
        self._pending_end: Optional[float] = None
        self._split_mode = False
        self._press_seconds = 0.0
        self._dragging = False
        self._resizing = False
        self._view_ratio = 1.0
        self.setMinimumHeight(100)

    def set_waveform(self, pixmap: QPixmap) -> None:
        self._pixmap = pixmap
        self.update()

    def set_thumbnail_strip(self, pixmap: QPixmap) -> None:
        self._thumbnail_strip = pixmap
        self.update()

    def clear_waveform(self) -> None:
        self._pixmap = QPixmap()
        self._thumbnail_strip = QPixmap()
        self.update()

    def set_duration(self, seconds: float) -> None:
        self._duration = max(0.0, seconds)
        self.update()

    def set_position(self, seconds: float) -> None:
        self._position = max(0.0, seconds)
        self.update()

    def set_segments(self, segments: list[SceneSegment]) -> None:
        self._segments = list(segments)
        self.update()

    def set_pending_range(self, start: Optional[float], end: Optional[float]) -> None:
        self._pending_start = start
        self._pending_end = end
        self.update()

    def set_split_mode(self, enabled: bool) -> None:
        self._split_mode = enabled
        self.update()

    def set_view_ratio(self, ratio: float) -> None:
        self._view_ratio = min(max(ratio, 0.35), 1.0)
        self.update()

    def _body_rect(self) -> QRectF:
        outer = self.rect().adjusted(8, 8, -8, -8)
        full = outer.adjusted(4, 28, -4, -10)
        active_width = max(220.0, full.width() * self._view_ratio)
        return QRectF(full.left(), full.top(), active_width, full.height())

    def _seconds_from_x(self, x: float) -> float:
        if self._duration <= 0:
            return 0.0
        body = self._body_rect()
        ratio = min(max((x - body.left()) / max(body.width(), 1.0), 0.0), 1.0)
        return ratio * self._duration

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if self._duration <= 0:
            return
        body = self._body_rect()
        if abs(event.position().x() - body.right()) <= 10:
            self._resizing = True
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            return
        if event.position().x() > body.right():
            return
        self._dragging = False
        self._press_seconds = self._seconds_from_x(event.position().x())
        self.preview_requested.emit(self._press_seconds)

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        body = self._body_rect()
        if self._resizing:
            outer = self.rect().adjusted(8, 8, -8, -8)
            full = outer.adjusted(4, 28, -4, -10)
            if full.width() > 1:
                self.set_view_ratio((event.position().x() - full.left()) / full.width())
            return
        if abs(event.position().x() - body.right()) <= 10:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        if event.buttons() & Qt.MouseButton.LeftButton and self._duration > 0:
            self._dragging = True
            self.preview_requested.emit(self._seconds_from_x(event.position().x()))

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        if self._duration <= 0:
            return
        if self._resizing:
            self._resizing = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            return
        body = self._body_rect()
        if event.position().x() > body.right():
            return
        seconds = self._seconds_from_x(event.position().x())
        self.preview_requested.emit(seconds)
        self.seek_requested.emit(seconds)
        if self._split_mode and not self._dragging:
            self.split_requested.emit(seconds)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        outer = self.rect().adjusted(8, 8, -8, -8)
        painter.fillRect(self.rect(), QColor("#0F172A"))
        painter.setPen(QPen(QColor("#334155"), 1))
        painter.setBrush(QColor("#111827"))
        painter.drawRoundedRect(outer, 10, 10)

        full_body = outer.adjusted(4, 28, -4, -10)
        body = self._body_rect()
        thumb_rect = QRectF(body.left(), body.top(), body.width(), body.height() * 0.62)
        wave_rect = QRectF(body.left(), thumb_rect.bottom() + 2, body.width(), body.height() - thumb_rect.height() - 2)

        painter.fillRect(full_body, QColor("#111827"))
        painter.fillRect(body, QColor("#172033"))
        if body.right() < full_body.right():
            empty_rect = QRectF(body.right() + 1, full_body.top(), full_body.right() - body.right() - 1, full_body.height())
            painter.fillRect(empty_rect, QColor("#0B1220"))
        if not self._thumbnail_strip.isNull():
            scaled = self._thumbnail_strip.scaled(
                int(thumb_rect.width()),
                int(thumb_rect.height()),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            painter.drawPixmap(thumb_rect.topLeft().toPoint(), scaled)
        else:
            painter.fillRect(thumb_rect, QColor("#111827"))

        if not self._pixmap.isNull():
            scaled = self._pixmap.scaled(
                int(wave_rect.width()),
                int(wave_rect.height()),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            painter.drawPixmap(wave_rect.topLeft().toPoint(), scaled)
        else:
            painter.fillRect(wave_rect, QColor("#1E293B"))

        painter.setPen(QColor("#94A3B8"))
        label_text = "Waveform / Timeline"
        if self._split_mode:
            label_text += "  •  Chế độ tách đang bật"
        painter.drawText(outer.adjusted(10, 4, -10, 0), label_text)
        painter.setPen(QPen(QColor("#64748B"), 2))
        painter.drawLine(QPoint(int(body.right()), int(full_body.top())), QPoint(int(body.right()), int(full_body.bottom())))
        painter.setPen(QPen(QColor("#CBD5E1"), 2))
        painter.drawLine(QPoint(int(body.right() - 3), int(full_body.center().y() - 10)), QPoint(int(body.right() - 3), int(full_body.center().y() + 10)))
        painter.drawLine(QPoint(int(body.right() + 3), int(full_body.center().y() - 10)), QPoint(int(body.right() + 3), int(full_body.center().y() + 10)))

        if self._duration > 0:
            for seg in self._segments:
                start_x = body.left() + body.width() * (seg.start / self._duration)
                end_x = body.left() + body.width() * (seg.end / self._duration)
                seg_rect = QRectF(start_x, body.top(), max(6.0, end_x - start_x), body.height())
                painter.fillRect(seg_rect, QColor(20, 184, 166, 60))
                painter.setPen(QPen(QColor("#14B8A6"), 1))
                painter.drawRect(seg_rect)

            if self._pending_start is not None:
                x = body.left() + body.width() * (self._pending_start / self._duration)
                painter.setPen(QPen(QColor("#F59E0B"), 2))
                painter.drawLine(QPoint(int(x), int(body.top())), QPoint(int(x), int(body.bottom())))
            if self._pending_end is not None:
                x = body.left() + body.width() * (self._pending_end / self._duration)
                painter.setPen(QPen(QColor("#EF4444"), 2))
                painter.drawLine(QPoint(int(x), int(body.top())), QPoint(int(x), int(body.bottom())))

            play_x = body.left() + body.width() * (self._position / self._duration)
            painter.setPen(QPen(QColor("#000000"), 3))
            painter.drawLine(QPoint(int(play_x), int(body.top())), QPoint(int(play_x), int(body.bottom())))


class MultiClipTimelineWidget(QWidget):
    clip_selected = Signal(str)
    selection_changed = Signal(list)
    preview_requested = Signal(str, float)
    seek_requested = Signal(str, float)
    split_requested = Signal(str, float)
    clips_reordered = Signal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._clips: list[SourceTimelineClip] = []
        self._selected_paths: set[str] = set()
        self._active_path = ""
        self._playhead_seconds = 0.0
        self._zoom = 28
        self._total_duration = 0.0
        self._viewport_width = 0
        self._split_mode = False
        self._active_segments: list[SceneSegment] = []
        self._scrubbing = False
        self._moved = False
        self._dragging_playhead = False
        self._reorder_candidate_path = ""
        self._reorder_dragging = False
        self._drag_start_x = 0.0
        self._thumb_cache: dict[tuple[int, int, int], QPixmap] = {}
        self._last_preview_emit_path = ""
        self._last_preview_emit_local = -1.0
        self.setMinimumHeight(96)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def set_clips(self, clips: list[SourceTimelineClip]) -> None:
        self._clips = list(clips)
        self._normalize_clip_offsets()
        self._total_duration = sum(max(0.0, clip.duration) for clip in self._clips)
        self._thumb_cache.clear()
        self._sync_width()
        self.update()

    def set_selected_paths(self, paths: set[str]) -> None:
        new_paths = set(paths)
        if new_paths == self._selected_paths:
            return
        self._selected_paths = new_paths
        self.update()

    def set_active_path(self, path: str) -> None:
        if path == self._active_path:
            return
        self._active_path = path
        self.update()

    def set_playhead_seconds(self, seconds: float) -> None:
        seconds = max(0.0, seconds)
        if abs(seconds - self._playhead_seconds) < 0.01:
            return
        self._playhead_seconds = seconds
        self.update()

    def set_zoom(self, zoom: int) -> None:
        zoom = max(12, min(zoom, 240))
        if zoom == self._zoom:
            return
        self._zoom = zoom
        self._thumb_cache.clear()
        self._sync_width()
        self.update()

    def set_viewport_width(self, width: int) -> None:
        width = max(0, width)
        if width == self._viewport_width:
            return
        self._viewport_width = width
        self._sync_width()

    def set_split_mode(self, enabled: bool) -> None:
        if enabled == self._split_mode:
            return
        self._split_mode = enabled
        self.update()

    def set_active_segments(self, segments: list[SceneSegment]) -> None:
        if len(segments) == len(self._active_segments) and all(
            a.start == b.start and a.end == b.end and a.source_path == b.source_path
            for a, b in zip(segments, self._active_segments)
        ):
            return
        self._active_segments = list(segments)
        self.update()

    def _emit_preview_if_changed(self, path: str, local: float) -> None:
        if path == self._last_preview_emit_path and abs(local - self._last_preview_emit_local) < 0.04:
            return
        self._last_preview_emit_path = path
        self._last_preview_emit_local = local
        self.preview_requested.emit(path, local)

    def _cached_thumb(self, pixmap: QPixmap, width: int, height: int) -> QPixmap:
        key = (pixmap.cacheKey(), width, height)
        cached = self._thumb_cache.get(key)
        if cached is not None:
            return cached
        scaled = pixmap.scaled(
            width,
            height,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.FastTransformation,
        )
        crop_x = max(0, (scaled.width() - width) // 2)
        crop_y = max(0, (scaled.height() - height) // 2)
        cached = scaled.copy(crop_x, crop_y, width, height)
        self._thumb_cache[key] = cached
        if len(self._thumb_cache) > 512:
            oldest_key = next(iter(self._thumb_cache))
            self._thumb_cache.pop(oldest_key, None)
        return cached

    def _sync_width(self) -> None:
        content_width = 32
        for clip in self._clips:
            content_width += max(120.0, clip.duration * self._zoom)
        content_width = int(content_width)
        width = max(360, self._viewport_width, content_width)
        self.setFixedWidth(width)

    def _normalize_clip_offsets(self) -> None:
        start_offset = 0.0
        for clip in self._clips:
            clip.start_offset = start_offset
            start_offset += max(0.0, clip.duration)
        self._total_duration = start_offset

    def _clip_rects(self) -> list[tuple[SourceTimelineClip, QRectF]]:
        rects: list[tuple[SourceTimelineClip, QRectF]] = []
        x = 16.0
        y = 24.0
        h = max(42.0, self.height() - 34.0)
        for clip in self._clips:
            w = max(120.0, clip.duration * self._zoom)
            rects.append((clip, QRectF(x, y, w, h)))
            x += w
        return rects

    def _playhead_x(self) -> float:
        if not self._clips:
            return 16.0
        for clip, rect in self._clip_rects():
            clip_start = clip.start_offset
            clip_end = clip.start_offset + clip.duration
            if clip.duration <= 0:
                continue
            if clip_start <= self._playhead_seconds <= clip_end:
                ratio = (self._playhead_seconds - clip_start) / clip.duration
                return rect.left() + rect.width() * ratio
        last_clip, last_rect = self._clip_rects()[-1]
        if self._playhead_seconds <= 0:
            return self._clip_rects()[0][1].left()
        return last_rect.right() if last_clip.duration > 0 else last_rect.left()

    def _clip_for_global_seconds(self, seconds: float) -> tuple[Optional[SourceTimelineClip], float]:
        if not self._clips:
            return None, 0.0
        seconds = min(max(seconds, 0.0), self._total_duration)
        for clip in self._clips:
            clip_start = clip.start_offset
            clip_end = clip.start_offset + clip.duration
            if clip_start <= seconds <= clip_end:
                return clip, max(0.0, seconds - clip_start)
        last_clip = self._clips[-1]
        return last_clip, last_clip.duration

    def _global_seconds_from_x(self, x: float) -> float:
        rects = self._clip_rects()
        if not rects:
            return 0.0
        for clip, rect in rects:
            if rect.left() <= x <= rect.right():
                if clip.duration <= 0:
                    return clip.start_offset
                ratio = min(max((x - rect.left()) / max(rect.width(), 1.0), 0.0), 1.0)
                return clip.start_offset + clip.duration * ratio
        if x < rects[0][1].left():
            return 0.0
        return self._total_duration

    def _clip_at_x(self, x: float) -> tuple[Optional[SourceTimelineClip], float]:
        return self._clip_for_global_seconds(self._global_seconds_from_x(x))

    def _clip_index(self, path: str) -> int:
        for index, clip in enumerate(self._clips):
            if clip.path == path:
                return index
        return -1

    def _reorder_target_index(self, x: float) -> int:
        rects = self._clip_rects()
        if not rects:
            return -1
        for index, (_clip, rect) in enumerate(rects):
            if x < rect.center().x():
                return index
        return len(rects) - 1

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        clip, local = self._clip_at_x(event.position().x())
        if clip is None:
            return
        self.setFocus()
        if abs(event.position().x() - self._playhead_x()) <= 8:
            self._dragging_playhead = True
            self._scrubbing = True
        else:
            self._reorder_candidate_path = clip.path
            self._drag_start_x = event.position().x()
        self._moved = False
        self._selected_paths = {clip.path}
        self._active_path = clip.path
        self.selection_changed.emit(sorted(self._selected_paths))
        self.update()
        self.clip_selected.emit(clip.path)
        self._emit_preview_if_changed(clip.path, local)

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        if self._scrubbing:
            clip, local = self._clip_at_x(event.position().x())
            if clip is None:
                return
            self._moved = True
            if clip.path != self._active_path:
                self._selected_paths = {clip.path}
                self._active_path = clip.path
                self.selection_changed.emit(sorted(self._selected_paths))
                self.update()
                self.clip_selected.emit(clip.path)
            self._emit_preview_if_changed(clip.path, local)
            return
        if not self._reorder_candidate_path:
            return
        if not self._reorder_dragging and abs(event.position().x() - self._drag_start_x) > 8:
            self._reorder_dragging = True
            self._moved = True
        if not self._reorder_dragging:
            return
        current_index = self._clip_index(self._reorder_candidate_path)
        target_index = self._reorder_target_index(event.position().x())
        if current_index < 0 or target_index < 0 or current_index == target_index:
            return
        clip = self._clips.pop(current_index)
        self._clips.insert(target_index, clip)
        self._normalize_clip_offsets()
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        clip, local = self._clip_at_x(event.position().x())
        if clip is None and not self._reorder_dragging:
            self._scrubbing = False
            self._dragging_playhead = False
            self._reorder_candidate_path = ""
            return
        if self._scrubbing:
            self._scrubbing = False
            self._dragging_playhead = False
            if clip is None:
                return
            self.seek_requested.emit(clip.path, local)
            if self._split_mode and not self._moved:
                self.split_requested.emit(clip.path, local)
            return
        if self._reorder_dragging:
            self._reorder_dragging = False
            self._reorder_candidate_path = ""
            self.clips_reordered.emit([clip.path for clip in self._clips])
            return
        self._reorder_candidate_path = ""
        if clip is None:
            return
        self.seek_requested.emit(clip.path, local)
        if self._split_mode and not self._moved:
            self.split_requested.emit(clip.path, local)

    def keyPressEvent(self, event) -> None:  # type: ignore[override]
        if event.key() == Qt.Key.Key_A and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._selected_paths = {clip.path for clip in self._clips}
            self.selection_changed.emit(sorted(self._selected_paths))
            self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.fillRect(self.rect(), QColor("#111827"))

        # Time ruler
        if self._total_duration > 0:
            left = 16.0
            right = max(left, self.width() - 16.0)
            ruler_y = 12
            base_step = 10
            pixels_per_step = base_step * self._zoom
            if pixels_per_step < 70:
                base_step = 20
            if pixels_per_step < 40:
                base_step = 30
            if pixels_per_step < 24:
                base_step = 60
            if pixels_per_step < 16:
                base_step = 120

            painter.setPen(QPen(QColor("#475569"), 1))
            painter.drawLine(QPoint(int(left), ruler_y + 8), QPoint(int(right), ruler_y + 8))

            tick = 0.0
            while tick <= self._total_duration + 0.001:
                x = left + tick * self._zoom
                if x > right + 1:
                    break
                painter.setPen(QPen(QColor("#64748B"), 1))
                painter.drawLine(QPoint(int(x), ruler_y + 2), QPoint(int(x), ruler_y + 14))
                painter.setPen(QColor("#CBD5E1"))
                total_sec = int(round(tick))
                mm, ss = divmod(total_sec, 60)
                label = f"{mm:02d}:{ss:02d}"
                painter.drawText(QRectF(x + 4, 2, 56, 14), label)
                tick += base_step

        for clip, rect in self._clip_rects():
            selected = clip.path in self._selected_paths
            active = clip.path == self._active_path
            border = QColor("#FFFFFF") if active else QColor("#E2E8F0") if selected else QColor("#14B8A6")
            fill = QColor("#0F766E") if selected else QColor("#134E4A")
            painter.setBrush(fill)
            painter.setPen(QPen(border, 3 if active else 2 if selected else 1))
            painter.drawRoundedRect(rect, 6, 6)

            thumb_rect = rect.adjusted(1, 14, -1, -1)
            if clip.thumbs:
                slot_width = 84.0
                slot_count = max(1, int(thumb_rect.width() // slot_width))
                draw_count = max(1, min(slot_count, len(clip.thumbs)))
                actual_slot_width = thumb_rect.width() / draw_count
                for slot_index in range(draw_count):
                    thumb_index = int(round(slot_index * (len(clip.thumbs) - 1) / max(draw_count - 1, 1)))
                    pixmap = clip.thumbs[thumb_index]
                    if pixmap.isNull():
                        continue
                    slot_rect = QRectF(
                        thumb_rect.left() + slot_index * actual_slot_width,
                        thumb_rect.top(),
                        actual_slot_width,
                        thumb_rect.height(),
                    )
                    target_w = max(1, int(slot_rect.width()))
                    target_h = max(1, int(slot_rect.height()))
                    painter.drawPixmap(slot_rect.topLeft().toPoint(), self._cached_thumb(pixmap, target_w, target_h))
            else:
                painter.fillRect(thumb_rect, QColor("#1E293B"))

            painter.setPen(QColor("#F8FAFC"))
            text = f"{clip.label}  {_fmt_time(clip.duration)}"
            painter.drawText(rect.adjusted(6, 1, -6, -2), text)

            if active and clip.duration > 0 and self._active_segments:
                painter.setPen(QPen(QColor("#FFFFFF"), 2))
                for seg in self._active_segments[1:]:
                    ratio = min(max(seg.start / clip.duration, 0.0), 1.0)
                    x = rect.left() + rect.width() * ratio
                    painter.drawLine(QPoint(int(x), int(rect.top() + 2)), QPoint(int(x), int(rect.bottom() - 2)))

            painter.setPen(QPen(QColor("#FFFFFF"), 1))
            painter.drawLine(QPoint(int(rect.right()), int(rect.top() + 1)), QPoint(int(rect.right()), int(rect.bottom() - 1)))

        playhead_x = self._playhead_x()
        painter.setPen(QPen(QColor("#FFFFFF"), 2))
        clip_rects = self._clip_rects()
        if clip_rects:
            lane_top = min(rect.top() for _clip, rect in clip_rects)
            lane_bottom = max(rect.bottom() for _clip, rect in clip_rects)
            painter.drawLine(QPoint(int(playhead_x), int(lane_top)), QPoint(int(playhead_x), int(lane_bottom)))


class SliderSpinField(QWidget):
    def __init__(self, minimum: int, maximum: int, value: int, suffix: str = "", parent=None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(minimum, maximum)
        self.slider.setValue(value)
        layout.addWidget(self.slider, 1)

        self.spin = QSpinBox()
        self.spin.setRange(minimum, maximum)
        self.spin.setValue(value)
        if suffix:
            self.spin.setSuffix(suffix)
        self.spin.setFixedWidth(92)
        layout.addWidget(self.spin)

        self.slider.valueChanged.connect(self.spin.setValue)
        self.spin.valueChanged.connect(self.slider.setValue)

    def value(self) -> int:
        return self.spin.value()

    def setValue(self, value: int) -> None:
        self.spin.setValue(value)


class SceneBgTrackWidget(QWidget):
    range_changed = Signal(float, float)
    clicked = Signal()
    order_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._duration = 0.0
        self._start = 0.0
        self._end = 0.0
        self._playhead_seconds = 0.0
        self._drag_mode = ""
        self._drag_anchor = 0.0
        self._drag_start = 0.0
        self._drag_end = 0.0
        self._press_y = 0.0
        self._order_emitted = False
        self._above = True
        self.setMinimumHeight(42)
        self.hide()

    def set_above(self, above: bool) -> None:
        self._above = above
        self.update()

    def set_duration(self, seconds: float) -> None:
        self._duration = max(0.0, seconds)
        if self._duration > 0:
            self._end = min(max(self._end, self._start), self._duration)
        self.update()

    def set_range(self, start: float, end: float) -> None:
        self._start = max(0.0, start)
        self._end = max(self._start, end)
        if self._duration > 0:
            self._start = min(self._start, self._duration)
            self._end = min(self._end, self._duration)
        self.update()

    def set_playhead_seconds(self, seconds: float) -> None:
        self._playhead_seconds = max(0.0, seconds)
        self.update()

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if self._duration <= 0:
            return
        self.clicked.emit()
        self._press_y = event.position().y()
        self._order_emitted = False
        start_x, end_x = self._range_x()
        x = event.position().x()
        if abs(x - start_x) <= 10:
            self._drag_mode = "start"
        elif abs(x - end_x) <= 10:
            self._drag_mode = "end"
        elif start_x <= x <= end_x:
            self._drag_mode = "move"
            self._drag_anchor = x
            self._drag_start = self._start
            self._drag_end = self._end
        else:
            self._drag_mode = ""

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if not self._drag_mode or self._duration <= 0:
            return
        if not self._order_emitted and abs(event.position().y() - self._press_y) >= 14:
            self.order_changed.emit(event.position().y() < self._press_y)
            self._order_emitted = True
            return
        seconds = self._seconds_from_x(event.position().x())
        if self._drag_mode == "start":
            self._start = min(max(0.0, seconds), max(0.0, self._end - 0.1))
        elif self._drag_mode == "end":
            self._end = max(min(self._duration, seconds), self._start + 0.1)
        else:
            delta = self._seconds_from_x(event.position().x()) - self._seconds_from_x(self._drag_anchor)
            length = self._drag_end - self._drag_start
            new_start = min(max(0.0, self._drag_start + delta), max(0.0, self._duration - length))
            self._start = new_start
            self._end = new_start + length
        self.range_changed.emit(round(self._start, 3), round(self._end, 3))
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        self._drag_mode = ""
        self._order_emitted = False

    def paintEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#111827"))
        body = self.rect().adjusted(12, 12, -12, -10)
        painter.fillRect(body, QColor("#0F172A"))
        painter.setPen(QColor("#64748B"))
        painter.drawText(body.adjusted(8, -8, -8, 0), f"Track Ảnh nền ({'Trên' if self._above else 'Dưới'})")
        painter.fillRect(body.adjusted(0, 12, 0, -4), QColor("#1E293B"))
        if self._duration <= 0:
            return
        start_x, end_x = self._range_x()
        active = QRectF(start_x, body.top() + 12, max(8.0, end_x - start_x), max(12.0, body.height() - 16))
        painter.fillRect(active, QColor("#84CC16"))
        painter.setPen(QPen(QColor("#E2E8F0"), 2))
        painter.drawLine(QPoint(int(start_x), int(active.top())), QPoint(int(start_x), int(active.bottom())))
        painter.drawLine(QPoint(int(end_x), int(active.top())), QPoint(int(end_x), int(active.bottom())))
        playhead_x = self._playhead_x()
        painter.setPen(QPen(QColor("#FFFFFF"), 2))
        painter.drawLine(QPoint(int(playhead_x), int(body.top())), QPoint(int(playhead_x), int(body.bottom())))

    def _range_x(self) -> tuple[float, float]:
        body = self.rect().adjusted(16, 12, -24, -10)
        usable_left = body.left()
        usable_width = max(1.0, body.width())
        start_x = usable_left + usable_width * (self._start / max(self._duration, 0.001))
        end_x = usable_left + usable_width * (self._end / max(self._duration, 0.001))
        return start_x, end_x

    def _seconds_from_x(self, x: float) -> float:
        body = self.rect().adjusted(16, 12, -24, -10)
        ratio = min(max((x - body.left()) / max(body.width(), 1.0), 0.0), 1.0)
        return ratio * self._duration

    def _playhead_x(self) -> float:
        start_x, end_x = self._range_x()
        if self._duration <= 0:
            return start_x
        body = self.rect().adjusted(16, 12, -24, -10)
        ratio = min(max(self._playhead_seconds / self._duration, 0.0), 1.0)
        return body.left() + body.width() * ratio


class SceneMaskOverlayWidget(QWidget):
    position_changed = Signal(int)
    rect_changed = Signal(int, int, int, int)
    feather_changed = Signal(int)
    rotate_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._enabled = False
        self._bg = QPixmap()
        self._position_pct = 70
        self._feather_pct = 0
        self._rotation = 0
        self._mask_mode = "none"
        self._x_pct = 25
        self._y_pct = 25
        self._w_pct = 50
        self._h_pct = 50
        self._content_rect = QRectF()
        self._dragging = False
        self._drag_mode = ""
        self._drag_anchor = QPointF()
        self._drag_rect = QRectF()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.hide()

    def configure(
        self,
        enabled: bool,
        bg_path: str,
        position_pct: int,
        feather_pct: int,
        rotation: int,
        mask_mode: str,
        rect_values: tuple[int, int, int, int],
        content_rect: QRectF,
    ) -> None:
        self._enabled = enabled
        self._position_pct = position_pct
        self._feather_pct = feather_pct
        self._rotation = rotation
        self._mask_mode = mask_mode
        self._x_pct, self._y_pct, self._w_pct, self._h_pct = rect_values
        self._content_rect = QRectF(content_rect)
        if bg_path and os.path.isfile(bg_path):
            pix = QPixmap(bg_path)
            self._bg = pix if not pix.isNull() else QPixmap()
        else:
            self._bg = QPixmap()
        self.setVisible(enabled)
        self.update()

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if not self._enabled:
            return
        target = self._image_rect()
        if self._rotate_button_rect(target).contains(event.position()):
            self.rotate_requested.emit()
            return
        if self._mask_mode == "horizontal" and abs(event.position().y() - self._line_y()) <= 14:
            self._dragging = True
            self._drag_mode = "line"
            return
        rect = target
        if self._mask_mode == "horizontal" and self._feather_handle_rect(rect).contains(event.position()):
            self._dragging = True
            self._drag_mode = "feather"
            return
        if self._drag_badge_rect(rect).contains(event.position()):
            self._dragging = True
            self._drag_mode = "move"
            self._drag_anchor = event.position()
            self._drag_rect = rect
            return
        handle = self._hit_handle(event.position(), rect)
        if handle:
            self._dragging = True
            self._drag_mode = handle
            self._drag_anchor = event.position()
            self._drag_rect = rect
            return
        if rect.contains(event.position()):
            self._dragging = True
            self._drag_mode = "move"
            self._drag_anchor = event.position()
            self._drag_rect = rect

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if not self._dragging:
            return
        if self._drag_mode == "line":
            bounds = self._content_bounds()
            pct = int(round(min(max((event.position().y() - bounds.top()) / max(bounds.height(), 1.0), 0.0), 1.0) * 100))
            self.position_changed.emit(pct)
            return
        if self._drag_mode == "feather":
            rect = self._image_rect()
            distance = abs(event.position().y() - self._line_y())
            feather = int(round(min(max(distance / max(rect.height() * 0.175, 1.0), 0.0), 1.0) * 100))
            self.feather_changed.emit(feather)
            return
        rect = QRectF(self._drag_rect)
        delta = event.position() - self._drag_anchor
        min_size = 36.0
        if self._drag_mode == "move":
            rect.translate(delta)
        elif self._drag_mode == "tl":
            rect.setTopLeft(rect.topLeft() + delta)
        elif self._drag_mode == "tr":
            rect.setTopRight(rect.topRight() + delta)
        elif self._drag_mode == "bl":
            rect.setBottomLeft(rect.bottomLeft() + delta)
        elif self._drag_mode == "br":
            rect.setBottomRight(rect.bottomRight() + delta)
        if rect.width() < min_size:
            rect.setWidth(min_size)
        if rect.height() < min_size:
            rect.setHeight(min_size)
        bounds = self._content_bounds()
        if rect.left() < bounds.left():
            rect.moveLeft(bounds.left())
        if rect.top() < bounds.top():
            rect.moveTop(bounds.top())
        if rect.right() > bounds.right():
            rect.moveRight(bounds.right())
        if rect.bottom() > bounds.bottom():
            rect.moveBottom(bounds.bottom())
        self.rect_changed.emit(
            int(round((rect.x() - bounds.left()) / max(bounds.width(), 1.0) * 100)),
            int(round((rect.y() - bounds.top()) / max(bounds.height(), 1.0) * 100)),
            int(round(rect.width() / max(bounds.width(), 1.0) * 100)),
            int(round(rect.height() / max(bounds.height(), 1.0) * 100)),
        )

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        self._dragging = False
        self._drag_mode = ""

    def paintEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        if not self._enabled:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        target = self._image_rect()
        painter.setPen(QPen(QColor("#FDE68A"), 1.5))
        painter.drawRoundedRect(target, 2.0, 2.0)
        painter.fillRect(target, QColor(255, 255, 255, 8))
        for handle in self._handle_rects(target):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#FFFFFF"))
            painter.drawRoundedRect(handle, 2.5, 2.5)
        if self._mask_mode == "horizontal":
            reveal = self._reveal_rect(target)
            if reveal.height() > 0:
                reveal_grad = QLinearGradient(QPointF(0, reveal.top()), QPointF(0, reveal.bottom()))
                reveal_grad.setColorAt(0.0, QColor(255, 120, 120, 26))
                reveal_grad.setColorAt(0.45, QColor(255, 84, 84, 58))
                reveal_grad.setColorAt(1.0, QColor(255, 40, 40, 108))
                painter.fillRect(reveal, reveal_grad)
            band = self._feather_band_rect(target)
            if band.height() > 0:
                grad = QLinearGradient(QPointF(0, band.top()), QPointF(0, band.bottom()))
                grad.setColorAt(0.0, QColor(255, 255, 255, 0))
                grad.setColorAt(0.22, QColor(255, 214, 214, 16))
                grad.setColorAt(0.5, QColor(255, 176, 176, 54))
                grad.setColorAt(0.78, QColor(255, 214, 214, 16))
                grad.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.fillRect(band, grad)
            painter.setPen(QPen(QColor("#FFF1F2"), 1.4))
            painter.drawLine(QPointF(target.left(), self._line_y()), QPointF(target.right(), self._line_y()))
            self._paint_feather_handle(painter, target)
        self._paint_drag_badge(painter, target)
        self._paint_rotate_button(painter, target)

    def _paint_drag_badge(self, painter: QPainter, rect: QRectF) -> None:
        badge = self._drag_badge_rect(rect)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(15, 23, 42, 210))
        painter.drawRoundedRect(badge, 7.0, 7.0)
        painter.setBrush(QColor("#FFFFFF"))
        dot = 2.1
        gap = 5.4
        start_x = badge.center().x() - gap
        start_y = badge.center().y() - gap / 2
        for row in range(2):
            for col in range(3):
                painter.drawEllipse(QPointF(start_x + col * gap, start_y + row * gap), dot, dot)

    def _paint_rotate_button(self, painter: QPainter, rect: QRectF) -> None:
        button = self._rotate_button_rect(rect)
        painter.setPen(QPen(QColor("#FFFFFF"), 1))
        painter.setBrush(QColor(15, 23, 42, 218))
        painter.drawRoundedRect(button, 7.0, 7.0)
        painter.drawText(button, Qt.AlignmentFlag.AlignCenter, "180°")

    def _paint_feather_handle(self, painter: QPainter, rect: QRectF) -> None:
        handle = self._feather_handle_rect(rect)
        painter.setPen(QPen(QColor("#FFFFFF"), 1))
        painter.setBrush(QColor(15, 23, 42, 218))
        painter.drawRoundedRect(handle, 8.0, 8.0)
        cx = handle.center().x()
        painter.drawLine(QPointF(cx, handle.top() + 6.0), QPointF(cx, handle.bottom() - 8.0))
        painter.drawLine(QPointF(cx - 5.0, handle.bottom() - 13.0), QPointF(cx, handle.bottom() - 8.0))
        painter.drawLine(QPointF(cx + 5.0, handle.bottom() - 13.0), QPointF(cx, handle.bottom() - 8.0))

    def _line_y(self) -> float:
        rect = self._image_rect()
        return rect.top() + rect.height() * (self._position_pct / 100.0)

    def _image_rect(self) -> QRectF:
        bounds = self._content_bounds()
        x = bounds.left() + bounds.width() * (self._x_pct / 100.0)
        y = bounds.top() + bounds.height() * (self._y_pct / 100.0)
        w = max(24.0, bounds.width() * (self._w_pct / 100.0))
        h = max(24.0, bounds.height() * (self._h_pct / 100.0))
        return QRectF(x, y, min(w, bounds.right() - x), min(h, bounds.bottom() - y))

    def _content_bounds(self) -> QRectF:
        if self._content_rect.width() > 1 and self._content_rect.height() > 1:
            return QRectF(self._content_rect)
        return QRectF(self.rect().adjusted(6, 6, -6, -6))

    def _handle_rects(self, rect: QRectF) -> list[QRectF]:
        size = 12.0
        return [
            QRectF(rect.left() - size / 2, rect.top() - size / 2, size, size),
            QRectF(rect.right() - size / 2, rect.top() - size / 2, size, size),
            QRectF(rect.left() - size / 2, rect.bottom() - size / 2, size, size),
            QRectF(rect.right() - size / 2, rect.bottom() - size / 2, size, size),
        ]

    def _hit_handle(self, pos: QPointF, rect: QRectF) -> str:
        labels = ["tl", "tr", "bl", "br"]
        for label, handle in zip(labels, self._handle_rects(rect)):
            if handle.contains(pos):
                return label
        return ""

    def _rotate_button_rect(self, rect: QRectF) -> QRectF:
        return QRectF(rect.right() - 68.0, rect.top() + 8.0, 60.0, 26.0)

    def _drag_badge_rect(self, rect: QRectF) -> QRectF:
        width = min(72.0, max(40.0, rect.width() * 0.34))
        return QRectF(rect.center().x() - width / 2.0, rect.top() + 8.0, width, 24.0)

    def _feather_band_rect(self, rect: QRectF) -> QRectF:
        center_y = rect.top() + rect.height() * (self._position_pct / 100.0)
        feather_ratio = min(max(self._feather_pct / 100.0, 0.0), 1.0)
        if feather_ratio <= 0.0:
            return QRectF(rect.left(), center_y, rect.width(), 0.0)
        feather_px = rect.height() * feather_ratio * 0.35
        top = max(rect.top(), center_y - feather_px / 2.0)
        bottom = min(rect.bottom(), center_y + feather_px / 2.0)
        return QRectF(rect.left(), top, rect.width(), max(0.0, bottom - top))

    def _reveal_rect(self, rect: QRectF) -> QRectF:
        line_y = self._line_y()
        if self._rotation == 180:
            return QRectF(rect.left(), rect.top(), rect.width(), max(0.0, line_y - rect.top()))
        return QRectF(rect.left(), line_y, rect.width(), max(0.0, rect.bottom() - line_y))

    def _feather_handle_rect(self, rect: QRectF) -> QRectF:
        line_y = self._line_y()
        offset = max(18.0, self._feather_band_rect(rect).height() / 2.0 + 12.0)
        if self._rotation == 180:
            y = max(rect.top() + 8.0, line_y + offset - 18.0)
        else:
            y = min(rect.bottom() - 36.0, line_y + offset)
        return QRectF(rect.center().x() - 14.0, y, 28.0, 28.0)


class EditVideoWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._settings = SettingsManager()
        self._suspend_settings_save = False
        self._imported_files: list[str] = []
        self._worker: Optional[FFmpegWorker] = None
        self._output_dir = ""
        self._active_ui: Optional[Dict[str, object]] = None
        self._temp_paths: list[str] = []
        self._concat_groups: list[list[GroupFile]] = []
        self._scene_segments: list[SceneSegment] = []
        self._scene_segments_by_source: dict[str, list[SceneSegment]] = {}
        self._suspend_scene_segment_snapshot = False
        self._scene_voice_map: dict[str, str] = {}
        self._scene_keep_original_audio_with_voice = False
        self._scene_source = ""
        self._scene_duration = 0.0
        self._scene_source_width = 0
        self._scene_source_height = 0
        self._scene_has_audio = False
        self._scene_preview_has_audio = False
        self._scene_total_duration = 0.0
        self._scene_split_mode = False
        self._scene_thumb_tiles: list[QPixmap] = []
        self._scene_thumb_times: list[float] = []
        self._scene_source_clips: list[SourceTimelineClip] = []
        self._scene_timeline_clips: list[SourceTimelineClip] = []
        self._scene_segment_clip_map: dict[str, SceneSegment] = {}
        self._scene_global_playhead = 0.0
        self._scene_autoplay_sequence = False
        self._scene_scrubbing = False
        self._scene_muted = False
        self._scene_pending_seek_seconds: Optional[float] = None
        self._scene_playing_segment_id = ""
        self._scene_transition_guard_until_source = 0.0
        self._scene_expected_source_seconds: Optional[float] = None
        self._scene_resume_after_seek = False
        self._scene_preview_proxy_path = ""
        self._scene_preview_signature = ""
        self._scene_player_source_path = ""
        self._scene_player_uses_timeline_proxy = False
        self._scene_bg_enabled = False
        self._scene_bg_path = ""
        self._scene_bg_above = True
        self._scene_bg_start = 0.0
        self._scene_bg_end = 0.0
        self._scene_bg_rotation = 0
        self._scene_bg_mask_mode = "none"
        self._scene_bg_position_pct = 70
        self._scene_bg_feather_pct = 0
        self._scene_bg_x_pct = 25
        self._scene_bg_y_pct = 25
        self._scene_bg_w_pct = 50
        self._scene_bg_h_pct = 50
        self._scene_bg_cached_path = ""
        self._scene_bg_cached_pixmap = QPixmap()
        self._scene_bg_preview_seconds: Optional[float] = None
        self._scene_bg_preview_timer = QTimer(self)
        self._scene_bg_preview_timer.setSingleShot(True)
        self._scene_bg_preview_timer.setInterval(33)
        self._scene_detect_worker: Optional[SceneDetectWorker] = None
        self._scene_detect_progress: Optional[QProgressDialog] = None
        self._scene_batch_auto_split_enabled = False
        self._scene_batch_auto_split_active = False
        self._scene_batch_auto_split_queue: list[str] = []
        self._scene_batch_auto_split_total = 0
        self._scene_batch_auto_split_done = 0
        self._scene_batch_auto_split_errors: list[str] = []
        self._scene_batch_auto_split_skipped: list[str] = []
        self._scene_batch_auto_split_restore_source = ""
        self._pending_scene_source_path = ""
        self._pending_scene_source_autoplay = False
        self._scene_scrub_timer = QTimer(self)
        self._scene_scrub_timer.setSingleShot(True)
        self._scene_scrub_timer.setInterval(16)
        self._scene_resume_timer = QTimer(self)
        self._scene_resume_timer.setSingleShot(True)
        self._scene_resume_timer.setInterval(250)
        self._scene_proxy_prebuild_timer = QTimer(self)
        self._scene_proxy_prebuild_timer.setSingleShot(True)
        self._scene_proxy_prebuild_timer.setInterval(SCENE_PROXY_PREBUILD_DEBOUNCE_MS)
        self._settings_save_timer = QTimer(self)
        self._settings_save_timer.setSingleShot(True)
        self._settings_save_timer.setInterval(SETTINGS_SAVE_DEBOUNCE_MS)
        self._probe_cache: dict[str, dict] = {}
        self._probe_worker: Optional[ProbeBatchWorker] = None
        self._probe_generation = 0
        self._validation_worker: Optional[VideoValidationWorker] = None
        self._validation_generation = 0
        self._validation_total = 0
        self._validation_processed = 0
        self._validation_in_progress = False
        self._scene_assets_worker: Optional[SceneAssetsWorker] = None
        self._scene_assets_generation = 0
        self._scene_thumb_preload_queue: list[str] = []
        self._scene_thumb_preload_active = False
        self._scene_thumb_preload_worker: Optional[SceneAssetsWorker] = None
        self._scene_thumb_preload_generation = 0
        self._scene_proxy_worker: Optional[PreviewProxyWorker] = None
        self._scene_proxy_generation = 0
        self._scene_proxy_pending_autoplay = False
        self._scene_proxy_pending_start = 0.0
        self._scene_proxy_signature_pending = ""
        self._source_proxy_worker: Optional[PreviewProxyWorker] = None
        self._source_proxy_generation = 0
        self._source_proxy_pending_path = ""
        self._source_proxy_signature_pending = ""
        self._source_proxy_prebuild_queue: list[str] = []
        self._scene_assets_loading = False
        self._preview_scaled_cache: dict[tuple[int, int, int, int, int], QPixmap] = {}
        self._scene_overview_thumbs_cache: dict[str, list[QPixmap]] = {}
        temp_dirs = app_temp_dirs()
        self._waveform_cache_dir = temp_dirs[0]
        self._preview_proxy_dir = temp_dirs[1]
        self._preview_frame_dir = temp_dirs[2]
        self._waveform_cache_dir.mkdir(exist_ok=True)
        self._preview_proxy_dir.mkdir(exist_ok=True)
        self._preview_frame_dir.mkdir(exist_ok=True)
        self._trim_cache_dirs()
        self._scene_player = QMediaPlayer(self)
        self._scene_audio = QAudioOutput(self)
        self._scene_player.setAudioOutput(self._scene_audio)
        self._build_ui()
        self._connect_scene_preview()
        self._scene_bg_preview_timer.timeout.connect(self._flush_scene_bg_preview)
        self._scene_resume_timer.timeout.connect(self._resume_scene_after_seek_fallback)
        self._scene_proxy_prebuild_timer.timeout.connect(self._prebuild_scene_preview_proxy)
        self._settings_save_timer.timeout.connect(self._flush_edit_settings)
        self._load_settings()

    def _ensure_cache_dirs(self) -> None:
        self._waveform_cache_dir.mkdir(parents=True, exist_ok=True)
        self._preview_proxy_dir.mkdir(parents=True, exist_ok=True)
        self._preview_frame_dir.mkdir(parents=True, exist_ok=True)
        self._trim_cache_dirs()

    def _stop_thread_worker(self, worker: Optional[QThread], timeout_ms: int = 1500) -> None:
        if worker is None:
            return
        if hasattr(worker, "request_stop"):
            try:
                worker.request_stop()  # type: ignore[attr-defined]
            except Exception:
                pass
        if worker.isRunning():
            worker.wait(timeout_ms)
        if worker.isRunning():
            worker.terminate()
            worker.wait(500)
        worker.deleteLater()

    def _shutdown_background_workers(self) -> None:
        self._stop_thread_worker(self._scene_proxy_worker)
        self._scene_proxy_worker = None
        self._stop_thread_worker(self._source_proxy_worker)
        self._source_proxy_worker = None
        self._stop_thread_worker(self._scene_assets_worker)
        self._scene_assets_worker = None
        self._stop_thread_worker(self._scene_thumb_preload_worker)
        self._scene_thumb_preload_worker = None
        self._scene_thumb_preload_active = False
        self._stop_thread_worker(self._scene_detect_worker)
        self._scene_detect_worker = None
        self._stop_thread_worker(self._probe_worker)
        self._probe_worker = None
        self._stop_thread_worker(self._validation_worker)
        self._validation_worker = None

    def handle_external_cache_cleanup(self) -> None:
        self._ensure_cache_dirs()
        self._probe_cache.clear()
        self._scene_overview_thumbs_cache.clear()
        self._preview_scaled_cache.clear()
        self._invalidate_scene_preview_proxy()
        self._scene_player.stop()
        self._scene_player.setSource(QUrl())
        self._scene_player_source_path = ""
        self._scene_player_uses_timeline_proxy = False
        self._scene_thumb_tiles = []
        self._scene_thumb_times = []
        self._start_probe_batch(self._imported_files)
        current_source = self._scene_source if self._scene_source and os.path.isfile(self._scene_source) else ""
        current_playhead = self._scene_global_playhead
        if current_source:
            self._load_scene_source(
                current_source,
                start_seconds=current_playhead,
                autoplay=False,
                cancel_batch=False,
                load_assets=False,
            )
        else:
            self._clear_scene_source()

    def _trim_cache_dirs(self) -> None:
        entries: list[tuple[float, int, Path]] = []
        total_size = 0
        for root in (self._waveform_cache_dir, self._preview_proxy_dir, self._preview_frame_dir):
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                entries.append((stat.st_mtime, stat.st_size, path))
                total_size += stat.st_size
        if len(entries) <= CACHE_MAX_FILES and total_size <= CACHE_MAX_BYTES:
            return
        entries.sort(key=lambda item: item[0])
        while entries and (len(entries) > CACHE_MAX_FILES or total_size > CACHE_MAX_BYTES):
            _mtime, size, path = entries.pop(0)
            try:
                path.unlink(missing_ok=True)
                total_size -= size
            except OSError:
                pass
        for root in (self._waveform_cache_dir, self._preview_proxy_dir, self._preview_frame_dir):
            for folder in sorted(root.glob("*"), reverse=True):
                if folder.is_dir():
                    try:
                        folder.rmdir()
                    except OSError:
                        pass

    def _schedule_save_settings(self) -> None:
        if self._suspend_settings_save:
            return
        self._settings_save_timer.start()

    def _save_edit_settings(self) -> None:
        self._schedule_save_settings()

    def _flush_edit_settings(self) -> None:
        if self._suspend_settings_save:
            return
        self._write_edit_settings()

    def set_files(self, files: List[str]) -> None:
        previous_files = list(self._imported_files)
        candidates: list[str] = []
        seen: set[str] = set()
        for file_path in files:
            if Path(file_path).suffix.lower() in VIDEO_EXTS and file_path not in seen:
                candidates.append(file_path)
                seen.add(file_path)
        new_paths = [path for path in candidates if path not in previous_files]
        if new_paths:
            self._pending_scene_source_path = new_paths[-1]
            self._pending_scene_source_autoplay = True
        elif self._scene_source and self._scene_source in candidates:
            self._pending_scene_source_path = self._scene_source
            self._pending_scene_source_autoplay = False
        elif candidates:
            self._pending_scene_source_path = candidates[-1]
            self._pending_scene_source_autoplay = False
        else:
            self._pending_scene_source_path = ""
            self._pending_scene_source_autoplay = False
        self._start_validation_batch(candidates)
        return
        self._imported_files = [
            f for f in files
            if Path(f).suffix.lower() in VIDEO_EXTS and self._is_valid_video_file(f)
        ]
        self._scene_voice_map = {
            video_path: voice_path
            for video_path, voice_path in self._scene_voice_map.items()
            if video_path in self._imported_files
        }
        count_text = f"{len(self._imported_files)} video sẵn sàng"
        count_text = f"{len(self._imported_files)} videos ready"
        if self._validation_in_progress and self._validation_total > 0:
            remaining = max(0, self._validation_total - self._validation_processed)
            count_text = f"{count_text} | validating {remaining} files"
        self._concat_ui["files_label"].setText(count_text)
        self._scene_ui["files_label"].setText(count_text)
        self._refresh_source_combo()
        self._refresh_scene_voice_ui()
        self._rebuild_concat_groups()
        self._start_probe_batch(self._imported_files)
        self._schedule_save_settings()

    def _apply_imported_files(self, files: list[str]) -> None:
        self._imported_files = list(files)
        imported = set(self._imported_files)
        self._scene_overview_thumbs_cache = {
            path: thumbs
            for path, thumbs in self._scene_overview_thumbs_cache.items()
            if path in imported
        }
        self._scene_segments_by_source = {
            video_path: segments
            for video_path, segments in self._scene_segments_by_source.items()
            if video_path in imported
        }
        self._scene_voice_map = {
            video_path: voice_path
            for video_path, voice_path in self._scene_voice_map.items()
            if video_path in imported
        }
        self._source_proxy_prebuild_queue = [path for path in self._source_proxy_prebuild_queue if path in imported]
        if self._source_proxy_pending_path and self._source_proxy_pending_path not in imported:
            if self._source_proxy_worker and self._source_proxy_worker.isRunning():
                old_worker = self._source_proxy_worker
                old_worker.request_stop()
                old_worker.finished.connect(old_worker.deleteLater)
            self._source_proxy_worker = None
            self._source_proxy_pending_path = ""
            self._source_proxy_signature_pending = ""
        count_text = f"{len(self._imported_files)} video sáºµn sĂ ng"
        if self._validation_in_progress and self._validation_total > 0:
            remaining = max(0, self._validation_total - self._validation_processed)
            count_text = f"{count_text} â€¢ Ä‘ang kiá»ƒm tra {remaining} file"
        self._concat_ui["files_label"].setText(count_text)
        self._scene_ui["files_label"].setText(count_text)
        self._refresh_source_combo()
        self._refresh_scene_voice_ui()
        self._rebuild_concat_groups()
        self._start_probe_batch(self._imported_files)
        self._schedule_source_proxy_prebuild(self._imported_files)

    def _start_validation_batch(self, files: list[str]) -> None:
        if self._validation_worker and self._validation_worker.isRunning():
            self._stop_thread_worker(self._validation_worker)
            self._validation_worker = None
        self._validation_generation += 1
        self._validation_total = len(files)
        self._validation_processed = 0
        self._validation_in_progress = bool(files)
        retained = [path for path in files if path in self._imported_files]
        self._apply_imported_files(retained)
        if not files:
            self._schedule_save_settings()
            return
        worker = VideoValidationWorker(files, self._settings.get("ffprobe_path", "ffprobe"), self._validation_generation)
        worker.batch_ready.connect(self._on_validation_batch_ready)
        worker.finished_batch.connect(self._on_validation_batch_finished)
        self._validation_worker = worker
        worker.start()

    def _on_validation_batch_ready(
        self,
        generation: int,
        valid_paths: list[str],
        payload: dict[str, dict],
        processed: int,
        total: int,
    ) -> None:
        if generation != self._validation_generation:
            return
        self._probe_cache.update(payload)
        existing = set(self._imported_files)
        merged = list(self._imported_files)
        for path in valid_paths:
            if path not in existing:
                merged.append(path)
                existing.add(path)
        self._validation_processed = processed
        self._validation_total = total
        self._apply_imported_files(merged)
        self._schedule_save_settings()

    def _on_validation_batch_finished(self, generation: int) -> None:
        if generation != self._validation_generation:
            return
        self._validation_in_progress = False
        self._validation_processed = self._validation_total
        if self._validation_worker is not None:
            self._validation_worker.deleteLater()
            self._validation_worker = None
        self._apply_imported_files(self._imported_files)
        self._schedule_save_settings()

    def _on_timeline_clips_reordered(self, ordered_paths: list[str]) -> None:
        if self._scene_action_busy():
            return
        if not ordered_paths:
            return
        if self._scene_segment_clip_map and any(path in self._scene_segment_clip_map for path in ordered_paths):
            reordered = [self._scene_segment_clip_map[path] for path in ordered_paths if path in self._scene_segment_clip_map]
            if len(reordered) == len(self._scene_segments):
                self._scene_segments = reordered
                self._refresh_scene_segments(select_row=0 if self._scene_segments else -1)
            return
        remaining = [path for path in self._imported_files if path not in ordered_paths]
        new_order = ordered_paths + remaining
        if new_order == self._imported_files:
            return
        self._media_panel.load_files_direct(new_order, emit_signal=False)
        self._apply_imported_files(new_order)
        self._schedule_save_settings()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)
        self._media_panel = MediaInputPanel(
            "Nguồn Video",
            "Chọn nhiều video để nối hoặc chọn video dài để cắt / xáo trộn cảnh.",
            "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)",
            VIDEO_EXTS,
        )
        self._media_panel.files_changed.connect(self.set_files)
        root.addWidget(self._media_panel)

        tabs = QTabWidget()
        self._tabs = tabs
        self._concat_ui = self._build_concat_batch_tab()
        self._scene_ui = self._build_scene_tab()
        tabs.addTab(make_scroll_page(self._scene_ui["page"]), "🎬  Cắt Cảnh + Shuffle")
        tabs.addTab(make_scroll_page(self._concat_ui["page"]), "🔗  Nối + Xáo Trộn")
        tabs.currentChanged.connect(lambda _i: self._save_edit_settings())
        root.addWidget(tabs, 1)

    def _build_concat_tab(self) -> Dict[str, object]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        config_card = Card("Nối Hàng Loạt Theo Nhóm")
        group_size = QSpinBox()
        group_size.setRange(1, 100)
        group_size.setValue(4)
        config_card.inner.addLayout(form_row("Số video mỗi nhóm:", group_size))

        btn_row = QHBoxLayout()
        shuffle_btn = make_btn("🔀  Xáo trộn", "primary")
        rebuild_btn = make_btn("🧩  Tạo lại nhóm")
        btn_row.addWidget(shuffle_btn)
        btn_row.addWidget(rebuild_btn)
        btn_row.addStretch()
        config_card.inner.addLayout(btn_row)

        preview = QListWidget()
        preview.setMinimumHeight(220)
        config_card.inner.addWidget(preview)

        info = QLabel(
            "Mỗi nhóm sẽ xuất ra 1 video mới. Xáo trộn sẽ cố tránh để 2 đoạn vốn đứng cạnh nhau "
            "tiếp tục nằm gần nhau sau khi đổi thứ tự."
        )
        info.setWordWrap(True)
        info.setProperty("role", "subtitle")
        config_card.inner.addWidget(info)
        lay.addWidget(config_card)

        export = self._create_reencode_export_section("_edit_join", self._start_concat)
        lay.addWidget(export["card"])
        lay.addWidget(export["progress"])
        lay.addWidget(export["controls"])
        lay.addWidget(export["log"], 1)
        export["export_all_checkbox"] = None

        ui = {
            "page": page,
            "group_size": group_size,
            "shuffle_btn": shuffle_btn,
            "rebuild_btn": rebuild_btn,
            "preview": preview,
            **export,
        }
        group_size.valueChanged.connect(lambda _v: self._rebuild_concat_groups())
        shuffle_btn.clicked.connect(self._shuffle_concat_groups)
        rebuild_btn.clicked.connect(self._rebuild_concat_groups)
        group_size.valueChanged.connect(lambda _v: self._save_edit_settings())
        return ui

    def _build_concat_batch_tab(self) -> Dict[str, object]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        config_card = Card("Ghép Timeline + Xuất Mốc TXT")
        preview = QListWidget()
        preview.setMinimumHeight(220)
        config_card.inner.addWidget(preview)

        info = QLabel(
            "Toàn bộ video bạn thêm vào sẽ được nối tuần tự theo đúng thứ tự hiện tại. "
            "Khi xuất, app tạo 1 video dài và 1 file .txt ghi mốc start/end chính xác tới mili-giây cho từng đoạn."
        )
        info.setWordWrap(True)
        info.setProperty("role", "subtitle")
        config_card.inner.addWidget(info)
        lay.addWidget(config_card)

        export = self._create_reencode_export_section("_timeline_join", self._start_concat, txt_checkbox_label="Xuất file .txt timeline")
        lay.addWidget(export["card"])
        lay.addWidget(export["progress"])
        lay.addWidget(export["controls"])
        lay.addWidget(export["log"])

        recut = self._build_timeline_recut_section()
        self._recut_ui = recut
        lay.addWidget(recut["recut_card"])
        lay.addWidget(recut["card"])
        lay.addWidget(recut["progress"])
        lay.addWidget(recut["controls"])
        lay.addWidget(recut["log"], 1)

        return {
            "page": page,
            "preview": preview,
            **export,
        }

    def _build_scene_tab(self) -> Dict[str, object]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        source_card = Card("Video Dài Để Cắt Cảnh")
        source_combo = QComboBox()
        source_card.inner.addLayout(form_row("Video nguồn:", source_combo))

        info = QLabel("Kéo timeline để xem cảnh. Bật chế độ tách rồi bấm vào timeline để chèn nhát cắt liên tục như CapCut.")
        info.setWordWrap(True)
        info.setProperty("role", "subtitle")
        source_card.inner.addWidget(info)
        lay.addWidget(source_card)

        preview_card = Card("Preview Cảnh")
        preview_row = QHBoxLayout()
        preview_row.setSpacing(14)

        preview_stack_host = QWidget()
        preview_stack = QStackedLayout(preview_stack_host)
        preview_stack.setContentsMargins(0, 0, 0, 0)
        preview_stack.setStackingMode(QStackedLayout.StackingMode.StackAll)

        video_widget = QVideoWidget()
        video_widget.setMinimumSize(420, 236)
        video_widget.setMaximumHeight(236)
        video_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        preview_stack.addWidget(video_widget)

        preview_thumb = QLabel("Chưa có thumbnail")
        preview_thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview_thumb.setMinimumSize(420, 236)
        preview_thumb.setMaximumHeight(236)
        preview_thumb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        preview_thumb.setStyleSheet("background:#020617; border:1px solid #334155; border-radius:10px; color:#94A3B8;")
        preview_thumb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        preview_stack.addWidget(preview_thumb)
        bg_overlay = SceneMaskOverlayWidget(preview_stack_host)
        preview_stack.addWidget(bg_overlay)
        preview_stack_host.setMaximumHeight(236)
        preview_row.addWidget(preview_stack_host, 1)

        control_box = QWidget()
        control_box.setFixedWidth(220)
        control_lay = QVBoxLayout(control_box)
        control_lay.setContentsMargins(0, 0, 0, 0)
        control_lay.setSpacing(10)

        play_btn = make_btn("▶  Play", "primary")
        play_btn.setCheckable(True)
        stop_btn = make_btn("⏹  Stop", "danger")
        mute_btn = make_btn("🔇  Tắt tiếng")
        mute_btn.setCheckable(True)
        time_label = QLabel("00:00:00.000 / 00:00:00.000")
        time_label.setProperty("role", "subtitle")
        split_toggle_btn = make_btn("Bật Tách", "primary")
        split_toggle_btn.setCheckable(True)

        control_lay.addWidget(time_label)
        control_lay.addWidget(play_btn)
        control_lay.addWidget(stop_btn)
        control_lay.addWidget(mute_btn)
        control_lay.addWidget(split_toggle_btn)
        control_lay.addStretch()
        preview_row.addWidget(control_box)
        preview_card.inner.addLayout(preview_row)

        zoom_row = QHBoxLayout()
        zoom_row.addWidget(QLabel("−"))
        zoom_slider = QSlider(Qt.Orientation.Horizontal)
        zoom_slider.setRange(12, 240)
        zoom_slider.setValue(28)
        zoom_row.addWidget(zoom_slider, 1)
        zoom_row.addWidget(QLabel("+"))
        preview_card.inner.addLayout(zoom_row)

        overview_scroll = QScrollArea()
        overview_scroll.setWidgetResizable(False)
        overview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        overview_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        overview_scroll.setMinimumHeight(122)
        overview_scroll.setMaximumHeight(138)
        overview_timeline = MultiClipTimelineWidget()
        overview_scroll.setWidget(overview_timeline)
        preview_card.inner.addWidget(overview_scroll)
        bg_track = SceneBgTrackWidget()
        preview_card.inner.addWidget(bg_track)
        lay.addWidget(preview_card)

        split_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Space), page)
        split_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)

        segment_card = Card("Danh Sách Cảnh")
        split_hint = QLabel("Khi bật tách: bấm vào timeline để cắt tại đúng playhead. Khi hủy tách: timeline chỉ dùng để kéo xem cảnh.")
        split_hint.setWordWrap(True)
        split_hint.setProperty("role", "subtitle")
        segment_card.inner.addWidget(split_hint)

        auto_split_row = QHBoxLayout()
        auto_split_btn = make_btn("✂  Tách phân cảnh tự động", "primary")
        auto_split_all_checkbox = QCheckBox("Tách toàn bộ video trên timeline")
        detect_threshold = QSpinBox()
        detect_threshold.setRange(5, 90)
        detect_threshold.setSuffix("%")
        detect_threshold.setValue(35)
        min_scene_ms = QSpinBox()
        min_scene_ms.setRange(100, 10000)
        min_scene_ms.setSingleStep(100)
        min_scene_ms.setSuffix(" ms")
        min_scene_ms.setValue(500)
        auto_split_row.addWidget(auto_split_btn)
        auto_split_row.addWidget(auto_split_all_checkbox)
        auto_split_row.addWidget(QLabel("Độ nhạy:"))
        auto_split_row.addWidget(detect_threshold)
        auto_split_row.addWidget(QLabel("Cảnh tối thiểu:"))
        auto_split_row.addWidget(min_scene_ms)
        auto_split_row.addStretch()
        segment_card.inner.addLayout(auto_split_row)

        segment_list = QListWidget()
        segment_list.setMinimumHeight(180)
        segment_card.inner.addWidget(segment_list)

        action_row = QHBoxLayout()
        move_up_btn = make_btn("↑  Lên")
        move_down_btn = make_btn("↓  Xuống")
        shuffle_segments_btn = make_btn("🔀  Xáo trộn cảnh", "primary")
        remove_segment_btn = make_btn("🗑  Xóa đoạn", "danger")
        reset_segments_btn = make_btn("Khôi phục cảnh gốc")
        action_row.addWidget(move_up_btn)
        action_row.addWidget(move_down_btn)
        action_row.addWidget(shuffle_segments_btn)
        action_row.addWidget(remove_segment_btn)
        action_row.addWidget(reset_segments_btn)
        action_row.addStretch()
        segment_card.inner.addLayout(action_row)

        hint = QLabel("Thanh dọc màu đen trên timeline là playhead hiện tại. Thumbnail đổi theo lúc bạn kéo timeline.")
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        segment_card.inner.addWidget(hint)
        lay.addWidget(segment_card)

        voice_card = Card("Voice Lồng Tiếng")
        voice_picker = FilePicker("Voice hiện tại:", SCENE_VOICE_FILTER)
        voice_card.inner.addWidget(voice_picker)

        keep_original_audio_checkbox = QCheckBox("Giữ thêm âm gốc")
        keep_original_audio_checkbox.setChecked(False)
        voice_card.inner.addWidget(keep_original_audio_checkbox)

        voice_btn_row = QHBoxLayout()
        assign_voice_files_btn = make_btn("Chọn nhiều voice theo thứ tự", "primary")
        assign_voice_folder_btn = make_btn("Chọn thư mục voice", "primary")
        clear_voice_btn = make_btn("Xóa voice video này", "danger")
        voice_btn_row.addWidget(assign_voice_files_btn)
        voice_btn_row.addWidget(assign_voice_folder_btn)
        voice_btn_row.addWidget(clear_voice_btn)
        voice_btn_row.addStretch()
        voice_card.inner.addLayout(voice_btn_row)

        voice_status = QLabel("Chưa gán voice.")
        voice_status.setProperty("role", "subtitle")
        voice_status.setWordWrap(True)
        voice_card.inner.addWidget(voice_status)

        voice_hint = QLabel(
            "Mặc định app tắt âm gốc khi có voice để tránh chồng tiếng. Bật 'Giữ thêm âm gốc' nếu muốn trộn lại tiếng nền gốc."
        )
        voice_hint.setProperty("role", "subtitle")
        voice_hint.setWordWrap(True)
        voice_card.inner.addWidget(voice_hint)
        lay.addWidget(voice_card)

        bg_card = Card("Ảnh nền")
        bg_toggle_row = QHBoxLayout()
        bg_toggle_btn = make_btn("▾  Ảnh nền", "primary")
        bg_toggle_btn.setCheckable(True)
        bg_toggle_row.addWidget(bg_toggle_btn)
        bg_toggle_row.addStretch()
        bg_card.inner.addLayout(bg_toggle_row)

        bg_panel = QWidget()
        bg_panel_lay = QVBoxLayout(bg_panel)
        bg_panel_lay.setContentsMargins(0, 0, 0, 0)
        bg_panel_lay.setSpacing(10)
        bg_picker = FilePicker("Ảnh nền:", "Image Files (*.png *.jpg *.jpeg *.webp)")
        bg_panel_lay.addWidget(bg_picker)
        bg_mask_mode = QComboBox()
        bg_mask_mode.addItem("Không có", "none")
        bg_mask_mode.addItem("Ngang", "horizontal")
        bg_panel_lay.addLayout(form_row("Mặt nạ:", bg_mask_mode))
        bg_rotation = QComboBox()
        bg_rotation.addItem("0°", 0)
        bg_rotation.addItem("180°", 180)
        bg_panel_lay.addLayout(form_row("Xoay mask:", bg_rotation))
        bg_position = SliderSpinField(0, 100, 70, "%")
        bg_panel_lay.addLayout(form_row("Vị trí mask:", bg_position))
        bg_feather = SliderSpinField(0, 100, 0, "%")
        bg_panel_lay.addLayout(form_row("Lông vũ:", bg_feather))
        bg_help = QLabel("Ảnh nền nằm cùng timeline. Kéo track nền để đổi thời gian, kéo đường trắng trên preview để đổi vị trí mask.")
        bg_help.setProperty("role", "subtitle")
        bg_help.setWordWrap(True)
        bg_panel_lay.addWidget(bg_help)
        bg_panel.hide()
        bg_card.inner.addWidget(bg_panel)
        lay.addWidget(bg_card)

        export = self._create_reencode_export_section("_scene_shuffle", self._start_scene_export, txt_checkbox_label="Xuất file .txt timeline")
        lay.addWidget(export["card"])
        lay.addWidget(export["progress"])
        lay.addWidget(export["controls"])
        lay.addWidget(export["log"], 1)
        export_all_checkbox = QCheckBox("Xuất từng video đã edit")
        export_all_checkbox.setChecked(True)
        export["card"].inner.insertWidget(5, export_all_checkbox)
        export_all_checkbox.toggled.connect(lambda _v: self._save_edit_settings())
        export["export_all_checkbox"] = export_all_checkbox

        ui = {
            "page": page,
            "source_combo": source_combo,
            "play_btn": play_btn,
            "stop_btn": stop_btn,
            "mute_btn": mute_btn,
            "time_label": time_label,
            "video_widget": video_widget,
            "preview_thumb": preview_thumb,
            "preview_host": preview_stack_host,
            "bg_overlay": bg_overlay,
            "zoom_slider": zoom_slider,
            "overview_scroll": overview_scroll,
            "overview_timeline": overview_timeline,
            "bg_track": bg_track,
            "split_shortcut": split_shortcut,
            "split_toggle_btn": split_toggle_btn,
            "auto_split_btn": auto_split_btn,
            "auto_split_all_checkbox": auto_split_all_checkbox,
            "detect_threshold": detect_threshold,
            "min_scene_ms": min_scene_ms,
            "segment_list": segment_list,
            "move_up_btn": move_up_btn,
            "move_down_btn": move_down_btn,
            "shuffle_segments_btn": shuffle_segments_btn,
            "remove_segment_btn": remove_segment_btn,
            "reset_segments_btn": reset_segments_btn,
            "voice_picker": voice_picker,
            "keep_original_audio_checkbox": keep_original_audio_checkbox,
            "assign_voice_files_btn": assign_voice_files_btn,
            "assign_voice_folder_btn": assign_voice_folder_btn,
            "clear_voice_btn": clear_voice_btn,
            "voice_status": voice_status,
            "bg_toggle_btn": bg_toggle_btn,
            "bg_panel": bg_panel,
            "bg_picker": bg_picker,
            "bg_mask_mode": bg_mask_mode,
            "bg_rotation": bg_rotation,
            "bg_position": bg_position,
            "bg_feather": bg_feather,
            **export,
        }

        play_btn.clicked.connect(self._toggle_scene_playback)
        stop_btn.clicked.connect(self._stop_scene_preview)
        mute_btn.toggled.connect(self._toggle_scene_mute)
        source_combo.currentIndexChanged.connect(self._load_scene_source_from_combo)
        zoom_slider.valueChanged.connect(self._set_scene_timeline_zoom)
        overview_timeline.preview_requested.connect(self._preview_scene_global)
        overview_timeline.seek_requested.connect(self._seek_scene_global)
        overview_timeline.split_requested.connect(self._split_scene_global)
        overview_timeline.clips_reordered.connect(self._on_timeline_clips_reordered)
        split_shortcut.activated.connect(self._split_scene_at_playhead)
        split_toggle_btn.toggled.connect(self._toggle_scene_split_mode)
        auto_split_btn.clicked.connect(self._auto_split_scene)
        auto_split_all_checkbox.toggled.connect(self._set_scene_batch_auto_split_enabled)
        move_up_btn.clicked.connect(lambda: self._move_scene_segment(-1))
        move_down_btn.clicked.connect(lambda: self._move_scene_segment(1))
        shuffle_segments_btn.clicked.connect(self._shuffle_scene_segments)
        remove_segment_btn.clicked.connect(self._remove_scene_segment)
        reset_segments_btn.clicked.connect(self._reset_scene_segments)
        segment_list.currentRowChanged.connect(self._seek_selected_scene_segment)
        source_combo.currentIndexChanged.connect(lambda _v: self._save_edit_settings())
        voice_picker.path_changed.connect(self._set_scene_voice_for_current)
        keep_original_audio_checkbox.toggled.connect(self._set_scene_keep_original_audio_with_voice)
        assign_voice_files_btn.clicked.connect(self._assign_scene_voice_files_by_order)
        assign_voice_folder_btn.clicked.connect(self._assign_scene_voice_folder_by_order)
        clear_voice_btn.clicked.connect(self._clear_scene_voice_for_current)
        mute_btn.toggled.connect(lambda _v: self._save_edit_settings())
        detect_threshold.valueChanged.connect(lambda _v: self._save_edit_settings())
        min_scene_ms.valueChanged.connect(lambda _v: self._save_edit_settings())
        bg_toggle_btn.toggled.connect(self._toggle_scene_bg_panel)
        bg_picker.path_changed.connect(lambda _v: self._on_scene_bg_changed())
        bg_mask_mode.currentIndexChanged.connect(lambda _v: self._on_scene_bg_changed())
        bg_rotation.currentIndexChanged.connect(lambda _v: self._on_scene_bg_changed())
        bg_position.slider.valueChanged.connect(lambda _v: self._on_scene_bg_changed())
        bg_feather.slider.valueChanged.connect(lambda _v: self._on_scene_bg_changed())
        bg_overlay.position_changed.connect(self._set_scene_bg_position_pct)
        bg_overlay.rect_changed.connect(self._set_scene_bg_rect_pct)
        bg_overlay.feather_changed.connect(self._set_scene_bg_feather_pct)
        bg_overlay.rotate_requested.connect(self._toggle_scene_bg_rotation)
        bg_track.range_changed.connect(self._set_scene_bg_range)
        bg_track.order_changed.connect(self._set_scene_bg_layer_order)
        if not ENABLE_SCENE_BG_TOOLS:
            bg_card.hide()
            bg_track.hide()
            bg_overlay.hide()
        return ui

    def _create_reencode_export_section(self, default_suffix: str, start_handler, txt_checkbox_label: str | None = None) -> Dict[str, object]:
        card = Card("Xuất Video")
        dir_picker = DirPicker("Thư mục xuất:")
        card.inner.addWidget(dir_picker)

        suffix = QLineEdit(default_suffix)
        card.inner.addLayout(form_row("Hậu tố:", suffix))

        crf = QSpinBox()
        crf.setRange(0, 51)
        crf.setValue(23)
        card.inner.addLayout(form_row("CRF:", crf))

        preset = QComboBox()
        preset.addItems(["ultrafast", "veryfast", "fast", "medium", "slow"])
        preset.setCurrentText("fast")
        card.inner.addLayout(form_row("Preset:", preset))

        files_label = QLabel("0 video sẵn sàng")
        files_label.setProperty("role", "subtitle")
        card.inner.addWidget(files_label)
        txt_checkbox = None
        if txt_checkbox_label:
            txt_checkbox = QCheckBox(txt_checkbox_label)
            txt_checkbox.setChecked(True)
            card.inner.addWidget(txt_checkbox)

        progress = ProgressSection()
        controls = ExportControls()
        log = LogBox()
        controls.start_clicked.connect(start_handler)
        controls.stop_clicked.connect(self._stop)
        controls.open_folder_clicked.connect(lambda: self._open_folder(dir_picker.path()))

        ui = {
            "card": card,
            "dir_picker": dir_picker,
            "suffix": suffix,
            "crf": crf,
            "preset": preset,
            "files_label": files_label,
            "txt_checkbox": txt_checkbox,
            "progress": progress,
            "controls": controls,
            "log": log,
        }
        dir_picker.path_changed.connect(lambda _v: self._save_edit_settings())
        suffix.textChanged.connect(lambda _v: self._save_edit_settings())
        crf.valueChanged.connect(lambda _v: self._save_edit_settings())
        preset.currentTextChanged.connect(lambda _v: self._save_edit_settings())
        if txt_checkbox is not None:
            txt_checkbox.toggled.connect(lambda _v: self._save_edit_settings())
        return ui

    def _build_timeline_recut_section(self) -> Dict[str, object]:
        card = Card("Cắt Lại Video Dài Theo File TXT")
        processed_video = FilePicker("Video dài:", "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)")
        txt_picker = FilePicker("File TXT:", "Text Files (*.txt)")
        card.inner.addWidget(processed_video)
        card.inner.addWidget(txt_picker)

        info = QLabel(
            "Nhập video dài đã xử lý bên CapCut và file .txt mốc thời gian trước đó. "
            "App sẽ tính sai lệch tổng thời lượng, tự co/giãn timeline khi cần, rồi cắt lại thành từng video riêng."
        )
        info.setWordWrap(True)
        info.setProperty("role", "subtitle")
        card.inner.addWidget(info)

        export = self._create_reencode_export_section("_recut_split", self._start_recut_from_txt)
        export["files_label"].setText("Chọn 1 video dài và 1 file .txt để bắt đầu.")
        processed_video.path_changed.connect(lambda _v: self._refresh_recut_summary())
        txt_picker.path_changed.connect(lambda _v: self._refresh_recut_summary())
        processed_video.path_changed.connect(lambda _v: self._save_edit_settings())
        txt_picker.path_changed.connect(lambda _v: self._save_edit_settings())
        return {
            "recut_card": card,
            "video_picker": processed_video,
            "txt_picker": txt_picker,
            **export,
        }

    def _connect_scene_preview(self) -> None:
        self._scene_player.setVideoOutput(self._scene_ui["video_widget"])
        self._scene_scrub_timer.timeout.connect(self._flush_scene_scrub_seek)
        self._scene_player.positionChanged.connect(self._on_scene_position_changed)
        self._scene_player.durationChanged.connect(self._on_scene_duration_changed)
        self._scene_player.playbackStateChanged.connect(self._on_scene_playback_state_changed)
        self._scene_player.mediaStatusChanged.connect(self._on_scene_media_status_changed)
        if hasattr(self._scene_player, "errorOccurred"):
            self._scene_player.errorOccurred.connect(self._on_scene_error)
        viewport = self._scene_ui["overview_scroll"].viewport()
        viewport.installEventFilter(self)
        self._sync_scene_timeline_viewport_width()

    def _sync_scene_timeline_viewport_width(self) -> None:
        if "overview_scroll" not in self._scene_ui:
            return
        viewport = self._scene_ui["overview_scroll"].viewport()
        self._scene_ui["overview_timeline"].set_viewport_width(viewport.width())

    def eventFilter(self, watched, event):  # type: ignore[override]
        if (
            "overview_scroll" in self._scene_ui
            and watched is self._scene_ui["overview_scroll"].viewport()
            and event.type() == QEvent.Type.Resize
        ):
            self._sync_scene_timeline_viewport_width()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._sync_scene_timeline_viewport_width()
        if "bg_overlay" in self._scene_ui:
            self._sync_scene_bg_ui()

    def _refresh_source_combo(self) -> None:
        combo = self._scene_ui["source_combo"]
        current = combo.currentData()
        preferred = self._pending_scene_source_path
        autoplay = self._pending_scene_source_autoplay
        combo.blockSignals(True)
        combo.clear()
        for path in self._imported_files:
            combo.addItem(Path(path).name, path)
        combo.blockSignals(False)
        if self._imported_files:
            selected_path = ""
            if preferred and preferred in self._imported_files:
                idx = combo.findData(preferred)
                combo.setCurrentIndex(max(0, idx))
                selected_path = preferred
                self._pending_scene_source_path = ""
                self._pending_scene_source_autoplay = False
            elif current:
                idx = combo.findData(current)
                combo.setCurrentIndex(max(0, idx))
                selected_path = combo.currentData() or ""
            elif self._scene_source:
                idx = combo.findData(self._scene_source)
                combo.setCurrentIndex(max(0, idx))
                selected_path = combo.currentData() or ""
            else:
                combo.setCurrentIndex(0)
                selected_path = combo.currentData() or ""
            self._rebuild_scene_source_clips()
            if selected_path:
                self._load_scene_source(selected_path, autoplay=autoplay)
            else:
                self._load_scene_source_from_combo()
        else:
            self._pending_scene_source_path = ""
            self._pending_scene_source_autoplay = False
            self._clear_scene_source()

    def _rebuild_scene_source_clips(self) -> None:
        self._scene_source_clips = []
        self._refresh_scene_timeline()

    def _collect_audio_files(self, folder: str) -> list[str]:
        paths: list[str] = []
        for root, _, names in os.walk(folder):
            for name in names:
                path = os.path.join(root, name)
                if Path(path).suffix.lower() in AUDIO_EXTS:
                    paths.append(path)
        return sorted(paths, key=lambda path: Path(path).name.lower())

    def _refresh_scene_voice_ui(self) -> None:
        if not hasattr(self, "_scene_ui"):
            return
        picker: FilePicker = self._scene_ui["voice_picker"]
        keep_original_checkbox: QCheckBox = self._scene_ui["keep_original_audio_checkbox"]
        voice_path = self._scene_voice_map.get(self._scene_source, "") if self._scene_source else ""
        picker.blockSignals(True)
        picker.set_path(voice_path)
        picker.blockSignals(False)
        keep_original_checkbox.blockSignals(True)
        keep_original_checkbox.setChecked(self._scene_keep_original_audio_with_voice)
        keep_original_checkbox.setEnabled(bool(voice_path))
        keep_original_checkbox.blockSignals(False)

        assigned_count = sum(1 for path in self._imported_files if self._scene_voice_map.get(path))
        if not self._scene_source:
            text = f"Đã gán {assigned_count}/{len(self._imported_files)} voice. Chọn video nguồn để chỉnh đúng voice tương ứng."
        elif voice_path and os.path.isfile(voice_path):
            voice_duration = float(self._probe_media(voice_path).get("duration", 0.0) or 0.0)
            text = (
                f"Video nguồn này đang dùng voice: {Path(voice_path).name}"
                f" • thời lượng {_fmt_time(voice_duration)}"
                f" • tổng đã gán {assigned_count}/{len(self._imported_files)}"
            )
        elif voice_path:
            text = (
                f"Voice đã lưu cho video nguồn này không còn tồn tại: {Path(voice_path).name}"
                f" • tổng đã gán {assigned_count}/{len(self._imported_files)}"
            )
        else:
            text = f"Video nguồn này chưa có voice. Tổng đã gán {assigned_count}/{len(self._imported_files)}."
        self._scene_ui["voice_status"].setText(text)

    def _set_scene_voice_for_current(self, path: str) -> None:
        if not self._scene_source:
            self._refresh_scene_voice_ui()
            return
        clean_path = path.strip()
        if clean_path:
            self._scene_voice_map[self._scene_source] = clean_path
        else:
            self._scene_voice_map.pop(self._scene_source, None)
        self._refresh_scene_voice_ui()
        self._schedule_save_settings()

    def _set_scene_keep_original_audio_with_voice(self, checked: bool) -> None:
        self._scene_keep_original_audio_with_voice = bool(checked)
        self._refresh_scene_voice_ui()
        self._schedule_save_settings()

    def _assign_scene_voice_paths_by_order(self, voice_paths: list[str]) -> None:
        if not self._imported_files:
            QMessageBox.warning(self, "Thiếu video", "Chưa import video nào để gán voice.")
            return
        if not voice_paths:
            return
        ordered_voices = sorted(voice_paths, key=lambda path: Path(path).name.lower())
        assign_count = min(len(self._imported_files), len(ordered_voices))
        for index in range(assign_count):
            self._scene_voice_map[self._imported_files[index]] = ordered_voices[index]
        self._refresh_scene_voice_ui()
        self._schedule_save_settings()
        if len(ordered_voices) != len(self._imported_files):
            QMessageBox.information(
                self,
                "Đã gán voice",
                f"Đã gán {assign_count} voice cho {len(self._imported_files)} video. Số voice tìm thấy: {len(ordered_voices)}.",
            )

    def _assign_scene_voice_files_by_order(self) -> None:
        voice_paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Chọn nhiều file voice để gán theo thứ tự video",
            "",
            SCENE_VOICE_FILTER,
        )
        self._assign_scene_voice_paths_by_order(voice_paths)

    def _assign_scene_voice_folder_by_order(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục chứa voice", "")
        if not folder:
            return
        voice_paths = self._collect_audio_files(folder)
        if not voice_paths:
            QMessageBox.warning(self, "Không có voice", "Không tìm thấy file voice hợp lệ trong thư mục đã chọn.")
            return
        self._assign_scene_voice_paths_by_order(voice_paths)

    def _clear_scene_voice_for_current(self) -> None:
        if not self._scene_source:
            return
        self._scene_voice_map.pop(self._scene_source, None)
        self._refresh_scene_voice_ui()
        self._schedule_save_settings()

    def _probe_media(self, path: str) -> dict:
        info = self._probe_cache.get(path)
        if info is None:
            info = probe(path, self._settings.get("ffprobe_path", "ffprobe"))
            self._probe_cache[path] = info
        return info

    def _is_valid_video_file(self, path: str) -> bool:
        if not path or not os.path.isfile(path):
            return False
        info = self._probe_media(path)
        duration = float(info.get("duration", 0.0) or 0.0)
        width = int(info.get("width", 0) or 0)
        height = int(info.get("height", 0) or 0)
        return duration > 0 and width > 0 and height > 0

    def _cached_video_duration(self, path: str) -> float:
        if path == self._scene_source and self._scene_duration > 0:
            return self._scene_duration
        info = self._probe_cache.get(path)
        return float(info.get("duration", 0.0) or 0.0) if info else 0.0

    def _start_probe_batch(self, paths: list[str]) -> None:
        pending = [path for path in paths if path not in self._probe_cache]
        if self._probe_worker and self._probe_worker.isRunning():
            self._stop_thread_worker(self._probe_worker)
            self._probe_worker = None
        self._probe_generation += 1
        if not pending:
            self._refresh_concat_preview_batch()
            return
        worker = ProbeBatchWorker(pending, self._settings.get("ffprobe_path", "ffprobe"), self._probe_generation)
        worker.batch_ready.connect(self._on_probe_batch_ready)
        worker.finished_batch.connect(self._on_probe_batch_finished)
        self._probe_worker = worker
        worker.start()

    def _on_probe_batch_ready(self, generation: int, payload: dict) -> None:
        if generation != self._probe_generation:
            return
        self._probe_cache.update(payload)
        self._refresh_concat_preview_batch()
        self._refresh_scene_timeline()

    def _on_probe_batch_finished(self, generation: int) -> None:
        if generation != self._probe_generation:
            return
        if self._probe_worker is not None:
            self._probe_worker.deleteLater()
            self._probe_worker = None
        self._refresh_concat_preview_batch()
        self._refresh_scene_timeline()

    def _scene_segment_clip_id(self, index: int, seg: SceneSegment) -> str:
        source_path = self._scene_segment_source(seg)
        return f"{source_path}::seg::{index}::{seg.start:.3f}::{seg.end:.3f}"

    def _scene_segments_signature(self) -> str:
        segments = self._scene_proxy_segments()
        payload = "|".join(
            f"{self._scene_segment_source(seg)}:{seg.start:.3f}:{seg.end:.3f}"
            for seg in segments
        )
        source_payload = "|".join(
            f"{path}:{int(os.path.getmtime(path)) if os.path.isfile(path) else 0}"
            for path in sorted({self._scene_segment_source(seg) for seg in segments})
        )
        return hashlib.md5(
            f"{self._scene_source}|{payload}|{source_payload}|preview_timeline_v8".encode("utf-8")
        ).hexdigest()

    def _scene_segment_source(self, seg: SceneSegment) -> str:
        return seg.source_path or self._scene_source

    def _scene_preview_canvas_size(self, source_paths: Optional[list[str]] = None) -> tuple[int, int]:
        candidates = source_paths or ([self._scene_source] if self._scene_source else [])
        best_width = 0
        best_height = 0
        best_area = 0
        for path in candidates:
            info = self._probe_media(path)
            width = int(info.get("width", 0) or 0)
            height = int(info.get("height", 0) or 0)
            if width <= 0 or height <= 0:
                continue
            scale = min(1.0, SCENE_PROXY_MAX_EDGE / max(width, height))
            scaled_width = _even_size(width * scale, width)
            scaled_height = _even_size(height * scale, height)
            area = scaled_width * scaled_height
            if area > best_area:
                best_width = scaled_width
                best_height = scaled_height
                best_area = area
        if best_area <= 0:
            fallback_width = max(2, self._scene_source_width or 960)
            fallback_height = max(2, self._scene_source_height or 540)
            scale = min(1.0, SCENE_PROXY_MAX_EDGE / max(fallback_width, fallback_height))
            best_width = _even_size(fallback_width * scale, fallback_width)
            best_height = _even_size(fallback_height * scale, fallback_height)
        return best_width, best_height

    def _scene_proxy_scale_pad_filter(self, source_paths: Optional[list[str]] = None) -> str:
        width, height = self._scene_preview_canvas_size(source_paths)
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )

    def _scene_uses_global_timeline_proxy(self) -> bool:
        return self._scene_showing_imported_sources_timeline() or self._scene_showing_split_sources_timeline()

    def _scene_proxy_segments(self) -> list[SceneSegment]:
        if self._scene_showing_imported_sources_timeline():
            segments: list[SceneSegment] = []
            for path in self._imported_files:
                duration = self._cached_video_duration(path)
                if duration <= 0:
                    continue
                segments.append(SceneSegment(0.0, duration, 0, path))
            return segments
        if self._scene_showing_split_sources_timeline():
            segments = []
            for clip in self._scene_timeline_clips:
                seg = self._scene_segment_clip_map.get(clip.path)
                if seg is None:
                    continue
                segments.append(
                    SceneSegment(seg.start, seg.end, seg.original_index, self._scene_segment_source(seg))
                )
            return segments
        return [
            SceneSegment(seg.start, seg.end, seg.original_index, self._scene_segment_source(seg))
            for seg in self._scene_segments
        ]

    def _invalidate_scene_preview_proxy(self) -> None:
        self._scene_proxy_prebuild_timer.stop()
        if self._scene_proxy_worker and self._scene_proxy_worker.isRunning():
            self._stop_thread_worker(self._scene_proxy_worker)
            self._scene_proxy_worker = None
            self._scene_proxy_generation += 1
            self._scene_proxy_signature_pending = ""
        self._scene_preview_proxy_path = ""
        self._scene_preview_signature = ""
        self._scene_resume_timer.stop()
        self._preview_scaled_cache.clear()

    def _schedule_scene_proxy_prebuild(self) -> None:
        if (
            not self._scene_source
            or self._scene_duration <= 0
            or self._scene_action_busy()
            or self._scene_assets_loading
        ):
            return
        self._scene_proxy_prebuild_timer.start()

    def _prebuild_scene_preview_proxy(self) -> None:
        if (
            not self._scene_source
            or self._scene_duration <= 0
            or self._scene_action_busy()
            or self._scene_assets_loading
        ):
            return
        self._ensure_scene_preview_proxy()

    def _source_proxy_signature(self, path: str) -> str:
        mtime = int(os.path.getmtime(path)) if os.path.isfile(path) else 0
        width, height = self._scene_preview_canvas_size([path])
        return hashlib.md5(
            f"{path}|{mtime}|scene_source_proxy_v2|{width}x{height}|{SCENE_SOURCE_PROXY_CRF}".encode("utf-8")
        ).hexdigest()

    def _source_proxy_output_path(self, path: str) -> Path:
        return self._preview_proxy_dir / f"source_{self._source_proxy_signature(path)}.mp4"

    def _source_proxy_ready_path(self, path: str) -> str:
        proxy_path = self._source_proxy_output_path(path)
        if proxy_path.exists() and proxy_path.stat().st_size > 0:
            return str(proxy_path)
        return ""

    def _schedule_source_proxy_prebuild(self, paths: list[str]) -> None:
        if not paths:
            return
        queued = set(self._source_proxy_prebuild_queue)
        if self._source_proxy_pending_path:
            queued.add(self._source_proxy_pending_path)
        ordered_paths: list[str] = []
        if self._scene_source and self._scene_source in paths:
            ordered_paths.append(self._scene_source)
        ordered_paths.extend(path for path in paths if path != self._scene_source)
        for path in ordered_paths:
            if not os.path.isfile(path) or self._source_proxy_ready_path(path) or path in queued:
                continue
            self._source_proxy_prebuild_queue.append(path)
            queued.add(path)
        self._start_next_source_proxy_prebuild()

    def _source_preview_proxy_cmd(self, ffmpeg: str, source: str, out_path: str, has_audio: bool) -> list[str]:
        scale_filter = self._scene_proxy_scale_pad_filter([source])
        cmd = [
            ffmpeg,
            "-y",
            "-fflags",
            "+discardcorrupt",
            "-err_detect",
            "ignore_err",
            "-i",
            source,
            "-vf",
            f"{scale_filter},fps=30,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "fastdecode",
            "-crf",
            SCENE_SOURCE_PROXY_CRF,
            "-r",
            "30",
            "-g",
            "1",
            "-keyint_min",
            "1",
            "-bf",
            "0",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
        ]
        if has_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "128k"])
        else:
            cmd.append("-an")
        cmd.extend(["-movflags", "+faststart", out_path])
        return cmd

    def _start_next_source_proxy_prebuild(self) -> None:
        if self._source_proxy_worker or self._scene_proxy_worker:
            return
        while self._source_proxy_prebuild_queue:
            path = self._source_proxy_prebuild_queue.pop(0)
            if not os.path.isfile(path):
                continue
            if self._source_proxy_ready_path(path):
                continue
            signature = self._source_proxy_signature(path)
            output_path = str(self._source_proxy_output_path(path))
            has_audio = bool(self._probe_media(path).get("has_audio", False))
            self._source_proxy_generation += 1
            self._source_proxy_pending_path = path
            self._source_proxy_signature_pending = signature
            ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
            cmd = self._source_preview_proxy_cmd(ffmpeg, path, output_path, has_audio)
            worker = PreviewProxyWorker(self._source_proxy_generation, cmd, output_path, signature)
            worker.result_ready.connect(self._on_source_proxy_ready)
            self._source_proxy_worker = worker
            worker.start()
            return

    def _on_source_proxy_ready(self, generation: int, signature: str, proxy_path: str) -> None:
        if generation != self._source_proxy_generation or signature != self._source_proxy_signature_pending:
            return
        if self._source_proxy_worker is not None:
            self._source_proxy_worker.deleteLater()
            self._source_proxy_worker = None
        self._source_proxy_pending_path = ""
        self._source_proxy_signature_pending = ""
        if proxy_path:
            self._trim_cache_dirs()
        self._start_next_source_proxy_prebuild()

    def _preview_input_path(self, path: str) -> str:
        return self._source_proxy_ready_path(path) or path

    def _is_preview_proxy_cache_path(self, path: str) -> bool:
        if not path:
            return False
        try:
            return Path(path).resolve().parent == self._preview_proxy_dir.resolve()
        except OSError:
            return False

    def _scene_can_play_source_directly(self) -> bool:
        if not self._scene_source or self._scene_duration <= 0 or not self._scene_segments:
            return False
        cursor = 0.0
        for seg in self._scene_segments:
            if self._scene_segment_source(seg) != self._scene_source:
                return False
            if abs(seg.start - cursor) > 0.08:
                return False
            cursor = seg.end
        return abs(cursor - self._scene_duration) <= 0.08

    def _scene_has_single_full_segment(self) -> bool:
        if len(self._scene_segments) != 1 or not self._scene_source or self._scene_duration <= 0:
            return False
        seg = self._scene_segments[0]
        return (
            self._scene_segment_source(seg) == self._scene_source
            and abs(seg.start) <= 0.08
            and abs(seg.end - self._scene_duration) <= 0.08
        )

    def _segments_are_single_full_source(self, path: str, segments: list[SceneSegment]) -> bool:
        if len(segments) != 1:
            return False
        duration = self._cached_video_duration(path)
        if duration <= 0:
            return False
        seg = segments[0]
        return (
            self._scene_segment_source(seg) == path
            and abs(seg.start) <= 0.08
            and abs(seg.end - duration) <= 0.08
        )

    def _scene_showing_split_sources_timeline(self) -> bool:
        if self._scene_batch_auto_split_active or len(self._imported_files) <= 1:
            return False
        for path in self._imported_files:
            segments = self._scene_segments_by_source.get(path, [])
            if segments and not self._segments_are_single_full_source(path, segments):
                return True
        return False

    def _scene_showing_imported_sources_timeline(self) -> bool:
        return (
            not self._scene_batch_auto_split_active
            and not self._scene_showing_split_sources_timeline()
            and len(self._imported_files) > 1
            and self._scene_has_single_full_segment()
        )

    def _source_timeline_offset(self, path: str) -> float:
        clip = self._clip_for_path(path)
        return clip.start_offset if clip is not None else 0.0

    def _scene_source_seconds_from_timeline(self, seconds: float) -> float:
        if not (self._scene_showing_imported_sources_timeline() or self._scene_showing_split_sources_timeline()):
            return min(max(seconds, 0.0), self._scene_duration)
        clip, local = self._clip_for_global_scene_seconds(seconds)
        if clip is None:
            return min(max(seconds, 0.0), self._scene_duration)
        seg = self._scene_segment_clip_map.get(clip.path)
        if seg is not None:
            return max(0.0, seg.start + local)
        return max(0.0, local)

    def _scene_timeline_seconds_for_source(self, path: str, source_seconds: float) -> float:
        source_seconds = max(0.0, source_seconds)
        if not (self._scene_showing_imported_sources_timeline() or self._scene_showing_split_sources_timeline()):
            return min(source_seconds, self._scene_end_seconds())
        if self._scene_playing_segment_id:
            current_clip = self._scene_timeline_clip_for_id(self._scene_playing_segment_id)
            current_seg = self._scene_segment_clip_map.get(self._scene_playing_segment_id) if current_clip is not None else None
            if current_clip is not None and current_seg is not None and self._scene_segment_source(current_seg) == path:
                if current_seg.start <= source_seconds <= current_seg.end:
                    return current_clip.start_offset + max(0.0, source_seconds - current_seg.start)
        for clip in self._scene_timeline_clips:
            seg = self._scene_segment_clip_map.get(clip.path)
            source_path = self._scene_segment_source(seg) if seg is not None else clip.path
            if source_path != path:
                continue
            if seg is None:
                return clip.start_offset + min(source_seconds, clip.duration)
            if seg.start <= source_seconds <= seg.end:
                return clip.start_offset + max(0.0, source_seconds - seg.start)
        return self._source_timeline_offset(path) + source_seconds

    def _scene_clip_source_path(self, clip_id: str) -> str:
        seg = self._scene_segment_clip_map.get(clip_id)
        return self._scene_segment_source(seg) if seg is not None else clip_id

    def _segment_thumbs(self, base_thumbs: list[QPixmap], seg: SceneSegment) -> list[QPixmap]:
        duration = self._scene_duration
        return self._segment_thumbs_for_duration(base_thumbs, seg, duration)

    def _segment_thumbs_for_duration(self, base_thumbs: list[QPixmap], seg: SceneSegment, duration: float) -> list[QPixmap]:
        if not base_thumbs or duration <= 0:
            return []
        start_ratio = min(max(seg.start / duration, 0.0), 1.0)
        end_ratio = min(max(seg.end / duration, 0.0), 1.0)
        start_index = int(start_ratio * max(len(base_thumbs) - 1, 0))
        end_index = int(end_ratio * max(len(base_thumbs) - 1, 0))
        if end_index <= start_index:
            end_index = min(len(base_thumbs) - 1, start_index + 1)
        pool = base_thumbs[start_index : end_index + 1] or [base_thumbs[min(start_index, len(base_thumbs) - 1)]]
        draw_count = max(1, min(6, len(pool)))
        if len(pool) <= draw_count:
            return pool
        return [
            pool[int(round(i * (len(pool) - 1) / max(draw_count - 1, 1)))]
            for i in range(draw_count)
        ]

    def _pixmaps_from_paths(self, paths: list[str], limit: int) -> list[QPixmap]:
        pixmaps: list[QPixmap] = []
        for frame_path in paths[:limit]:
            pixmap = QPixmap(frame_path)
            if not pixmap.isNull():
                pixmaps.append(pixmap)
        return pixmaps

    def _timeline_thumbs_for_path(self, path: str, duration: float) -> list[QPixmap]:
        if path == self._scene_source and self._scene_source_clips:
            return self._scene_source_clips[0].thumbs
        cached = self._scene_overview_thumbs_cache.get(path)
        if cached is not None:
            return cached
        return []

    def _queue_scene_thumb_preload(self, paths: list[str]) -> None:
        for path in paths:
            if path not in self._scene_overview_thumbs_cache and path not in self._scene_thumb_preload_queue:
                self._scene_thumb_preload_queue.append(path)
        self._start_next_scene_thumb_preload()

    def _start_next_scene_thumb_preload(self) -> None:
        if self._scene_thumb_preload_active:
            return
        while self._scene_thumb_preload_queue:
            path = self._scene_thumb_preload_queue.pop(0)
            duration = self._cached_video_duration(path)
            if duration <= 0 or not os.path.isfile(path):
                continue
            self._scene_thumb_preload_generation += 1
            self._scene_thumb_preload_active = True
            worker = SceneAssetsWorker(
                self._scene_thumb_preload_generation,
                self._settings.get("ffmpeg_path", "ffmpeg"),
                path,
                duration,
                str(self._waveform_cache_dir),
                str(self._preview_frame_dir),
            )
            worker.result_ready.connect(self._on_scene_thumb_preload_ready)
            worker.finished.connect(worker.deleteLater)
            self._scene_thumb_preload_worker = worker
            worker.start()
            return

    def _on_scene_thumb_preload_ready(
        self,
        generation: int,
        path: str,
        overview_frames: list[str],
        scrub_frames: list[str],
        scrub_times: list[float],
    ) -> None:
        _ = scrub_frames, scrub_times
        if generation == self._scene_thumb_preload_generation:
            self._scene_overview_thumbs_cache[path] = self._pixmaps_from_paths(overview_frames, 48)
            self._scene_thumb_preload_active = False
            self._refresh_scene_timeline()
        if self._scene_thumb_preload_worker is not None and not self._scene_thumb_preload_worker.isRunning():
            self._scene_thumb_preload_worker = None
        self._start_next_scene_thumb_preload()

    def _refresh_scene_timeline(self) -> None:
        if not self._scene_source or self._scene_duration <= 0:
            self._scene_timeline_clips = []
            self._scene_segment_clip_map = {}
            self._scene_total_duration = 0.0
            self._scene_ui["overview_timeline"].set_clips([])
            self._scene_ui["overview_timeline"].set_selected_paths(set())
            self._scene_ui["overview_timeline"].set_active_path("")
            self._scene_ui["overview_timeline"].set_playhead_seconds(0.0)
            self._sync_scene_bg_ui()
            self._sync_scene_timeline_viewport_width()
            return
        if self._scene_showing_imported_sources_timeline():
            clips: list[SourceTimelineClip] = []
            segment_map: dict[str, SceneSegment] = {}
            start_offset = 0.0
            for path in self._imported_files:
                duration = self._cached_video_duration(path)
                if duration <= 0:
                    continue
                segment_map[path] = SceneSegment(0.0, duration, 0, path)
                clips.append(
                    SourceTimelineClip(
                        path=path,
                        label=Path(path).name,
                        duration=duration,
                        start_offset=start_offset,
                        thumbs=self._timeline_thumbs_for_path(path, duration),
                    )
                )
                start_offset += duration
            self._scene_segment_clip_map = segment_map
            self._scene_timeline_clips = clips
            self._scene_total_duration = start_offset
            self._set_scene_global_playhead(self._scene_global_playhead)
            self._scene_ui["overview_timeline"].set_clips(clips)
            active_clip, _seg, _local = self._scene_segment_at_timeline_seconds(self._scene_global_playhead)
            active_path = active_clip.path if active_clip else (clips[0].path if clips else "")
            selected = {active_path} if active_path else set()
            self._scene_ui["overview_timeline"].set_selected_paths(selected)
            self._scene_ui["overview_timeline"].set_active_path(active_path)
            self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
            self._sync_scene_bg_ui()
            self._sync_scene_timeline_viewport_width()
            return
        if self._scene_showing_split_sources_timeline():
            clips: list[SourceTimelineClip] = []
            segment_map: dict[str, SceneSegment] = {}
            start_offset = 0.0
            scene_index = 0
            for path in self._imported_files:
                duration = self._cached_video_duration(path)
                if duration <= 0:
                    continue
                source_segments = self._scene_segments_by_source.get(path)
                if not source_segments:
                    source_segments = [SceneSegment(0.0, duration, 0, path)]
                base_thumbs = self._timeline_thumbs_for_path(path, duration)
                for seg in source_segments:
                    scene_index += 1
                    normalized = SceneSegment(seg.start, seg.end, seg.original_index, seg.source_path or path)
                    clip_id = self._scene_segment_clip_id(scene_index, normalized)
                    segment_map[clip_id] = normalized
                    clips.append(
                        SourceTimelineClip(
                            path=clip_id,
                            label=f"{Path(path).name} · Cảnh {normalized.original_index + 1:02d}",
                            duration=normalized.duration,
                            start_offset=start_offset,
                            thumbs=self._segment_thumbs_for_duration(base_thumbs, normalized, duration),
                        )
                    )
                    start_offset += normalized.duration
            self._scene_segment_clip_map = segment_map
            self._scene_timeline_clips = clips
            self._scene_total_duration = start_offset
            self._set_scene_global_playhead(self._scene_global_playhead)
            self._scene_ui["overview_timeline"].set_clips(clips)
            active_clip, _seg, _local = self._scene_segment_at_timeline_seconds(self._scene_global_playhead)
            active_path = active_clip.path if active_clip else (clips[0].path if clips else "")
            selected = {active_path} if active_path else set()
            self._scene_ui["overview_timeline"].set_selected_paths(selected)
            self._scene_ui["overview_timeline"].set_active_path(active_path)
            self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
            self._sync_scene_bg_ui()
            self._sync_scene_timeline_viewport_width()
            return
        base_thumbs = self._scene_source_clips[0].thumbs if self._scene_source_clips else []
        clips: list[SourceTimelineClip] = []
        segment_map: dict[str, SceneSegment] = {}
        start_offset = 0.0
        for index, seg in enumerate(self._scene_segments):
            clip_id = self._scene_segment_clip_id(index, seg)
            segment_map[clip_id] = seg
            clips.append(
                SourceTimelineClip(
                    path=clip_id,
                    label=f"Cảnh {index + 1:02d}",
                    duration=seg.duration,
                    start_offset=start_offset,
                    thumbs=self._segment_thumbs(base_thumbs, seg),
                )
            )
            start_offset += seg.duration
        self._scene_segment_clip_map = segment_map
        self._scene_timeline_clips = clips
        self._scene_total_duration = start_offset
        self._set_scene_global_playhead(self._scene_global_playhead)
        self._scene_ui["overview_timeline"].set_clips(clips)
        active_clip, _seg, _local = self._scene_segment_at_timeline_seconds(self._scene_global_playhead)
        active_path = active_clip.path if active_clip else (clips[0].path if clips else "")
        selected = {active_path} if active_path else set()
        self._scene_ui["overview_timeline"].set_selected_paths(selected)
        self._scene_ui["overview_timeline"].set_active_path(active_path)
        self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
        self._sync_scene_bg_ui()
        self._sync_scene_timeline_viewport_width()

    def _start_scene_assets_loading(self, path: str, duration: float) -> None:
        if self._scene_assets_worker and self._scene_assets_worker.isRunning():
            old_worker = self._scene_assets_worker
            old_worker.request_stop()
            old_worker.finished.connect(old_worker.deleteLater)
            self._scene_assets_worker = None
        self._scene_assets_generation += 1
        self._scene_assets_loading = True
        self._scene_source_clips = []
        self._scene_thumb_tiles = []
        self._scene_thumb_times = []
        self._refresh_scene_timeline()
        self._scene_ui["preview_thumb"].setText("Đang tạo preview nhanh...")
        self._scene_ui["preview_thumb"].setPixmap(QPixmap())
        self._scene_ui["preview_thumb"].show()
        worker = SceneAssetsWorker(
            self._scene_assets_generation,
            self._settings.get("ffmpeg_path", "ffmpeg"),
            path,
            duration,
            str(self._waveform_cache_dir),
            str(self._preview_frame_dir),
        )
        worker.result_ready.connect(self._on_scene_assets_ready)
        self._scene_assets_worker = worker
        worker.start()

    def _on_scene_assets_ready(
        self,
        generation: int,
        path: str,
        overview_frames: list[str],
        scrub_frames: list[str],
        scrub_times: list[float],
    ) -> None:
        if generation != self._scene_assets_generation or path != self._scene_source:
            return
        overview_pixmaps = self._pixmaps_from_paths(overview_frames, 48)
        scrub_pixmaps = self._pixmaps_from_paths(scrub_frames, SCENE_SCRUB_MAX_FRAMES)
        self._scene_source_clips = [
            SourceTimelineClip(
                path=path,
                label=Path(path).name,
                duration=self._scene_duration,
                start_offset=0.0,
                thumbs=overview_pixmaps,
            )
        ] if overview_pixmaps else []
        self._scene_thumb_tiles = scrub_pixmaps
        self._scene_thumb_times = list(scrub_times[: len(scrub_pixmaps)])
        self._scene_assets_loading = False
        self._refresh_scene_timeline()
        clip, _seg, local_seconds = self._scene_segment_at_timeline_seconds(self._scene_global_playhead)
        self._update_scene_preview_thumbnail(self._scene_absolute_seconds(clip.path, local_seconds) if clip else 0.0, True)
        self._trim_cache_dirs()
        if self._scene_assets_worker is not None:
            self._scene_assets_worker.deleteLater()
            self._scene_assets_worker = None

    def _scene_segment_at_timeline_seconds(
        self, seconds: float
    ) -> tuple[Optional[SourceTimelineClip], Optional[SceneSegment], float]:
        if not self._scene_timeline_clips:
            return None, None, 0.0
        seconds = min(max(seconds, 0.0), self._scene_total_duration)
        for index, clip in enumerate(self._scene_timeline_clips):
            clip_end = clip.start_offset + clip.duration
            is_last = index == len(self._scene_timeline_clips) - 1
            if clip.start_offset <= seconds and (seconds < clip_end or is_last):
                seg = self._scene_segment_clip_map.get(clip.path)
                return clip, seg, max(0.0, seconds - clip.start_offset)
        last_clip = self._scene_timeline_clips[-1]
        return last_clip, self._scene_segment_clip_map.get(last_clip.path), last_clip.duration

    def _scene_timeline_clip_for_id(self, clip_id: str) -> Optional[SourceTimelineClip]:
        for clip in self._scene_timeline_clips:
            if clip.path == clip_id:
                return clip
        return None

    def _scene_absolute_seconds(self, clip_id: str, local_seconds: float) -> float:
        seg = self._scene_segment_clip_map.get(clip_id)
        if seg is None:
            return min(max(local_seconds, 0.0), self._scene_duration)
        return max(0.0, min(seg.start + local_seconds, seg.end))

    def _arm_scene_transition_guard(self, seg: Optional[SceneSegment]) -> None:
        if seg is None:
            self._scene_transition_guard_until_source = 0.0
            return
        self._scene_transition_guard_until_source = seg.start + min(0.12, max(0.03, seg.duration * 0.35))

    def _mark_scene_expected_source(self, source_seconds: float) -> None:
        self._scene_expected_source_seconds = max(0.0, source_seconds)

    def _resume_scene_after_seek_fallback(self) -> None:
        if not self._scene_resume_after_seek:
            return
        self._scene_resume_after_seek = False
        self._scene_expected_source_seconds = None
        if self._scene_player.source().isEmpty():
            return
        if self._scene_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self._scene_player.play()

    def _seek_scene_player_to_source(self, source_seconds: float, resume_playback: bool = False) -> None:
        target_seconds = (
            min(max(source_seconds, 0.0), self._scene_end_seconds())
            if self._scene_player_uses_timeline_proxy
            else self._scene_source_seconds_from_timeline(source_seconds)
        )
        target_ms = int(target_seconds * 1000)
        current_ms = self._scene_player.position()
        if abs(current_ms - target_ms) <= 40:
            self._scene_expected_source_seconds = None
            self._scene_resume_after_seek = False
            self._scene_resume_timer.stop()
            if resume_playback and self._scene_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                self._scene_player.play()
            return
        self._mark_scene_expected_source(target_seconds)
        self._scene_resume_after_seek = resume_playback
        if resume_playback:
            self._scene_resume_timer.start()
        else:
            self._scene_resume_timer.stop()
        if resume_playback and self._scene_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._scene_player.pause()
        self._scene_player.setPosition(target_ms)

    def _load_clip_overview_thumbs(self, path: str, duration: float) -> list[QPixmap]:
        self._ensure_cache_dirs()
        sample_count = max(12, min(48, int(max(duration, 1.0) * 1.6)))
        cache_key = hashlib.md5(
            f"{path}|{os.path.getmtime(path)}|overview_thumbs_v5|{sample_count}|{SCENE_OVERVIEW_THUMB_BOX}".encode("utf-8")
        ).hexdigest()
        thumbs_dir = self._waveform_cache_dir / f"{cache_key}_overview_frames"
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        thumb_pattern = thumbs_dir / "thumb_%03d.jpg"
        existing = sorted(thumbs_dir.glob("thumb_*.jpg"))
        if len(existing) < sample_count:
            ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
            fps = max(sample_count / max(duration, 1.0), 0.15)
            cmd = [
                ffmpeg,
                "-y",
                "-i",
                path,
                "-vf",
                f"fps={fps:.4f},scale={SCENE_OVERVIEW_THUMB_BOX}:force_original_aspect_ratio=decrease",
                "-frames:v",
                str(sample_count),
                "-q:v",
                "3",
                str(thumb_pattern),
            ]
            try:
                subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=60,
                    creationflags=_ff_flags(),
                )
            except Exception:
                pass
        pixmaps: list[QPixmap] = []
        for frame_path in sorted(thumbs_dir.glob("thumb_*.jpg"))[:sample_count]:
            pixmap = QPixmap(str(frame_path))
            if not pixmap.isNull():
                pixmaps.append(pixmap)
        return pixmaps

    def _load_scene_scrub_frames(self, path: str, duration: float) -> tuple[list[QPixmap], list[float]]:
        self._ensure_cache_dirs()
        if not os.path.isfile(path) or duration <= 0:
            return [], []
        fps = min(SCENE_SCRUB_MAX_FPS, max(SCENE_SCRUB_MIN_FPS, SCENE_SCRUB_MAX_FRAMES / max(duration, 1.0)))
        preview_size = SCENE_SCRUB_PREVIEW_BOX
        cache_key = hashlib.md5(
            f"{path}|{os.path.getmtime(path)}|scene_frame_cache_v5|{fps:.3f}|{preview_size}|{SCENE_SCRUB_MAX_FRAMES}".encode("utf-8")
        ).hexdigest()
        frames_dir = self._preview_frame_dir / cache_key
        frames_dir.mkdir(parents=True, exist_ok=True)
        frame_pattern = frames_dir / "frame_%05d.jpg"
        existing = sorted(frames_dir.glob("frame_*.jpg"))[:SCENE_SCRUB_MAX_FRAMES]
        if not existing:
            ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
            cmd = [
                ffmpeg,
                "-y",
                "-fflags",
                "+discardcorrupt",
                "-err_detect",
                "ignore_err",
                "-i",
                path,
                "-an",
                "-vf",
                f"fps={fps:.3f},scale={preview_size}:force_original_aspect_ratio=decrease",
                "-frames:v",
                str(SCENE_SCRUB_MAX_FRAMES),
                "-q:v",
                "2",
                str(frame_pattern),
            ]
            try:
                subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=180,
                    creationflags=_ff_flags(),
                )
            except Exception:
                return [], []
            existing = sorted(frames_dir.glob("frame_*.jpg"))[:SCENE_SCRUB_MAX_FRAMES]
        pixmaps: list[QPixmap] = []
        times: list[float] = []
        for index, frame_path in enumerate(existing):
            pixmap = QPixmap(str(frame_path))
            if pixmap.isNull():
                continue
            pixmaps.append(pixmap)
            if len(existing) <= 1:
                times.append(0.0)
            else:
                times.append(min(duration, duration * index / max(len(existing) - 1, 1)))
        return pixmaps, times

    def _scene_preview_proxy_cmd(self, ffmpeg: str, source: str, segments: list[SceneSegment], out_path: str) -> list[str]:
        source_paths = []
        for seg in segments:
            source_path = self._scene_segment_source(seg)
            if source_path not in source_paths:
                source_paths.append(source_path)
        scale_filter = self._scene_proxy_scale_pad_filter(source_paths)
        if len(source_paths) > 1:
            return self._scene_multi_source_preview_proxy_cmd(ffmpeg, segments, out_path, source_paths)
        input_source = self._preview_input_path(source)
        parts: list[str] = []
        for idx, seg in enumerate(segments):
            parts.append(
                f"[0:v]trim=start={seg.start:.3f}:end={seg.end:.3f},setpts=PTS-STARTPTS,"
                f"{scale_filter}[v"
                f"{idx}]"
            )
        concat_inputs = "".join(f"[v{idx}]" for idx in range(len(segments)))
        parts.append(f"{concat_inputs}concat=n={len(segments)}:v=1:a=0[vcat]")
        parts.append("[vcat]fps=30,settb=AVTB,setpts=N/(30*TB),format=yuv420p[vout]")
        if self._scene_has_audio:
            for idx, seg in enumerate(segments):
                parts.append(f"[0:a]atrim=start={seg.start:.3f}:end={seg.end:.3f},asetpts=PTS-STARTPTS[a{idx}]")
            audio_inputs = "".join(f"[a{idx}]" for idx in range(len(segments)))
            parts.append(f"{audio_inputs}concat=n={len(segments)}:v=0:a=1[aout]")
        return [
            ffmpeg,
            "-y",
            "-fflags",
            "+discardcorrupt",
            "-err_detect",
            "ignore_err",
            "-i",
            input_source,
            "-filter_complex",
            ";".join(parts),
            "-map",
            "[vout]",
            *(
                ["-map", "[aout]", "-c:a", "aac", "-b:a", "128k"]
                if self._scene_has_audio
                else ["-an"]
            ),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "fastdecode",
            "-crf",
            SCENE_PROXY_CRF,
            "-r",
            "30",
            "-g",
            "1",
            "-keyint_min",
            "1",
            "-bf",
            "0",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            out_path,
        ]

    def _scene_multi_source_preview_proxy_cmd(
        self,
        ffmpeg: str,
        segments: list[SceneSegment],
        out_path: str,
        source_paths: list[str],
    ) -> list[str]:
        scale_filter = self._scene_proxy_scale_pad_filter(source_paths)
        inputs = [ffmpeg, "-y", "-fflags", "+discardcorrupt", "-err_detect", "ignore_err"]
        input_paths = [self._preview_input_path(path) for path in source_paths]
        source_indexes = {path: index for index, path in enumerate(source_paths)}
        source_has_audio = {
            path: bool(self._probe_media(path).get("has_audio", False))
            for path in source_paths
        }
        for path in input_paths:
            inputs.extend(["-i", path])
        include_audio = any(source_has_audio.values())
        parts: list[str] = []
        for idx, seg in enumerate(segments):
            source_path = self._scene_segment_source(seg)
            input_index = source_indexes[source_path]
            parts.append(
                f"[{input_index}:v]trim=start={seg.start:.3f}:end={seg.end:.3f},setpts=PTS-STARTPTS,"
                f"{scale_filter}[v{idx}]"
            )
            if include_audio:
                if source_has_audio[source_path]:
                    parts.append(
                        f"[{input_index}:a]atrim=start={seg.start:.3f}:end={seg.end:.3f},asetpts=PTS-STARTPTS,"
                        f"aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a{idx}]"
                    )
                else:
                    parts.append(
                        f"anullsrc=r=48000:cl=stereo:d={seg.duration:.3f},"
                        f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a{idx}]"
                    )
        if include_audio:
            concat_inputs = "".join(f"[v{idx}][a{idx}]" for idx in range(len(segments)))
            parts.append(f"{concat_inputs}concat=n={len(segments)}:v=1:a=1[vcat][aout]")
        else:
            concat_inputs = "".join(f"[v{idx}]" for idx in range(len(segments)))
            parts.append(f"{concat_inputs}concat=n={len(segments)}:v=1:a=0[vcat]")
        parts.append("[vcat]fps=30,settb=AVTB,setpts=N/(30*TB),format=yuv420p[vout]")
        cmd = [*inputs, "-filter_complex", ";".join(parts), "-map", "[vout]"]
        if include_audio:
            cmd.extend(["-map", "[aout]", "-c:a", "aac", "-b:a", "128k"])
        else:
            cmd.append("-an")
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-tune",
                "fastdecode",
                "-crf",
                SCENE_PROXY_CRF,
                "-r",
                "30",
                "-g",
                "1",
                "-keyint_min",
                "1",
                "-bf",
                "0",
                "-sc_threshold",
                "0",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                out_path,
            ]
        )
        return cmd

    def _ensure_scene_preview_proxy(self, autoplay: bool = False, start_seconds: float = 0.0) -> str:
        self._ensure_cache_dirs()
        segments = self._scene_proxy_segments()
        if not self._scene_source or not segments:
            return ""
        if len({self._scene_segment_source(seg) for seg in segments}) <= 1 and self._scene_can_play_source_directly():
            if self._scene_proxy_worker and self._scene_proxy_worker.isRunning():
                self._stop_thread_worker(self._scene_proxy_worker)
                self._scene_proxy_worker = None
                self._scene_proxy_generation += 1
                self._scene_proxy_signature_pending = ""
            self._scene_preview_signature = self._scene_segments_signature()
            self._scene_preview_proxy_path = self._scene_source
            self._start_next_source_proxy_prebuild()
            return self._scene_source
        signature = self._scene_segments_signature()
        proxy_path = self._preview_proxy_dir / f"{signature}.mp4"
        if self._scene_preview_signature == signature and self._scene_preview_proxy_path and os.path.isfile(self._scene_preview_proxy_path):
            return self._scene_preview_proxy_path
        if proxy_path.exists() and proxy_path.stat().st_size > 0:
            self._scene_preview_signature = signature
            self._scene_preview_proxy_path = str(proxy_path)
            return self._scene_preview_proxy_path
        self._start_scene_proxy_generation(signature, str(proxy_path), autoplay, start_seconds)
        return ""

    def _start_scene_proxy_generation(self, signature: str, proxy_path: str, autoplay: bool, start_seconds: float) -> None:
        if (
            self._scene_proxy_worker
            and self._scene_proxy_worker.isRunning()
            and self._scene_proxy_signature_pending == signature
        ):
            if autoplay:
                self._scene_proxy_pending_autoplay = True
                self._scene_proxy_pending_start = start_seconds
            return
        if self._source_proxy_worker and self._source_proxy_worker.isRunning():
            pending_path = self._source_proxy_pending_path
            if pending_path and pending_path not in self._source_proxy_prebuild_queue:
                self._source_proxy_prebuild_queue.insert(0, pending_path)
            self._stop_thread_worker(self._source_proxy_worker)
            self._source_proxy_worker = None
            self._source_proxy_pending_path = ""
            self._source_proxy_signature_pending = ""
        self._scene_proxy_generation += 1
        self._scene_proxy_pending_autoplay = autoplay
        self._scene_proxy_pending_start = start_seconds
        self._scene_proxy_signature_pending = signature
        if self._scene_proxy_worker and self._scene_proxy_worker.isRunning():
            self._stop_thread_worker(self._scene_proxy_worker)
            self._scene_proxy_worker = None
        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        cmd = self._scene_preview_proxy_cmd(ffmpeg, self._scene_source, self._scene_proxy_segments(), proxy_path)
        self._scene_ui["time_label"].setText("Đang tạo preview nhanh...")
        worker = PreviewProxyWorker(self._scene_proxy_generation, cmd, proxy_path, signature)
        worker.result_ready.connect(self._on_scene_proxy_ready)
        self._scene_proxy_worker = worker
        worker.start()

    def _on_scene_proxy_ready(self, generation: int, signature: str, proxy_path: str) -> None:
        if generation != self._scene_proxy_generation or signature != self._scene_proxy_signature_pending:
            return
        if self._scene_proxy_worker is not None:
            self._scene_proxy_worker.deleteLater()
            self._scene_proxy_worker = None
        if not proxy_path:
            self._scene_ui["play_btn"].setChecked(False)
            self._scene_ui["time_label"].setText("Không tạo được preview nhanh. App sẽ thử lại khi bấm Play.")
            self._start_next_source_proxy_prebuild()
            return
        self._scene_preview_signature = signature
        self._scene_preview_proxy_path = proxy_path
        self._scene_player_source_path = ""
        self._trim_cache_dirs()
        self._ensure_scene_player_source()
        self._start_next_source_proxy_prebuild()
        if self._scene_proxy_pending_autoplay:
            self._scene_proxy_pending_autoplay = False
            self._seek_scene_player_to_source(self._scene_proxy_pending_start, resume_playback=True)
        self._update_scene_time_label(self._scene_global_playhead)

    def _scene_action_busy(self) -> bool:
        return bool(
            self._scene_batch_auto_split_active
            or (self._scene_detect_worker is not None and self._scene_detect_worker.isRunning())
        )

    def _sync_scene_action_controls(self) -> None:
        if not hasattr(self, "_scene_ui"):
            return
        busy = self._scene_action_busy()
        for key in (
            "auto_split_btn",
            "shuffle_segments_btn",
            "move_up_btn",
            "move_down_btn",
            "remove_segment_btn",
            "reset_segments_btn",
            "source_combo",
            "zoom_slider",
            "overview_scroll",
            "overview_timeline",
            "segment_list",
            "play_btn",
            "split_toggle_btn",
        ):
            widget = self._scene_ui.get(key)
            if widget is not None:
                widget.setEnabled(not busy)

    def _ensure_scene_player_source(self, autoplay: bool = False, start_seconds: float = 0.0) -> bool:
        stale_preview_proxy = self._scene_preview_proxy_path and not os.path.isfile(self._scene_preview_proxy_path)
        stale_player_source = self._scene_player_source_path and not os.path.isfile(self._scene_player_source_path)
        if stale_preview_proxy:
            self._scene_preview_proxy_path = ""
            self._scene_preview_signature = ""
        if stale_player_source:
            self._scene_player.stop()
            self._scene_player.setSource(QUrl())
            self._scene_player_source_path = ""
            self._scene_player_uses_timeline_proxy = False
        proxy_path = self._ensure_scene_preview_proxy(autoplay=autoplay, start_seconds=start_seconds)
        if not proxy_path:
            return False
        if self._scene_player_source_path != proxy_path:
            self._scene_player_source_path = proxy_path
            self._scene_player_uses_timeline_proxy = proxy_path != self._scene_source
            if self._scene_player_uses_timeline_proxy:
                self._scene_preview_has_audio = any(
                    bool(self._probe_media(self._scene_segment_source(seg)).get("has_audio", False))
                    for seg in self._scene_proxy_segments()
                )
            else:
                self._scene_preview_has_audio = self._scene_has_audio
            self._scene_player.setSource(QUrl.fromLocalFile(os.path.abspath(proxy_path)))
        return True

    def _global_scene_seconds(self, local_seconds: float) -> float:
        return min(max(local_seconds, 0.0), self._scene_end_seconds())

    def _clip_for_path(self, path: str) -> Optional[SourceTimelineClip]:
        for clip in self._scene_timeline_clips:
            if clip.path == path:
                return clip
        return None

    def _clip_for_global_scene_seconds(self, seconds: float) -> tuple[Optional[SourceTimelineClip], float]:
        clip, _seg, local = self._scene_segment_at_timeline_seconds(seconds)
        return clip, local

    def _set_scene_global_playhead(self, seconds: float) -> None:
        max_seconds = self._scene_total_duration if self._scene_total_duration > 0 else self._scene_duration
        if max_seconds > 0:
            self._scene_global_playhead = min(max(seconds, 0.0), max_seconds)
        else:
            self._scene_global_playhead = max(0.0, seconds)
        if "bg_track" in self._scene_ui:
            self._scene_ui["bg_track"].set_playhead_seconds(self._scene_global_playhead)

    def _scene_end_seconds(self) -> float:
        return self._scene_total_duration if self._scene_total_duration > 0 else self._scene_duration

    def _scene_is_at_end(self) -> bool:
        end_seconds = self._scene_end_seconds()
        return end_seconds > 0 and self._scene_global_playhead >= max(0.0, end_seconds - 0.05)

    def _apply_scene_audio_state(self) -> None:
        audio_enabled = self._scene_preview_has_audio and not self._scene_muted and not self._scene_scrubbing
        self._scene_audio.setMuted(not audio_enabled)
        self._scene_audio.setVolume(1.0 if audio_enabled else 0.0)
        if hasattr(self._scene_player, "setActiveAudioTrack") and not self._scene_player.source().isEmpty():
            try:
                self._scene_player.setActiveAudioTrack(0 if audio_enabled else -1)
            except Exception:
                pass
        if "mute_btn" in self._scene_ui:
            btn: QPushButton = self._scene_ui["mute_btn"]
            btn.blockSignals(True)
            btn.setChecked(self._scene_muted)
            btn.setText("🔈  Bật tiếng" if self._scene_muted else "🔇  Tắt tiếng")
            btn.blockSignals(False)

    def _toggle_scene_mute(self, muted: bool) -> None:
        self._scene_muted = muted
        self._apply_scene_audio_state()

    def _schedule_scene_scrub(self, seconds: float) -> None:
        self._scene_pending_seek_seconds = seconds
        if not self._scene_scrub_timer.isActive():
            self._scene_scrub_timer.start()

    def _flush_scene_scrub_seek(self) -> None:
        if self._scene_pending_seek_seconds is None or self._scene_duration <= 0:
            return
        seconds = min(max(self._scene_pending_seek_seconds, 0.0), self._scene_end_seconds())
        self._scene_pending_seek_seconds = None
        if self._scene_uses_global_timeline_proxy() and not self._ensure_scene_player_source(start_seconds=seconds):
            return
        target_seconds = seconds if self._scene_player_uses_timeline_proxy else self._scene_source_seconds_from_timeline(seconds)
        target_ms = int(target_seconds * 1000)
        if self._scene_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._scene_player.pause()
        if abs(self._scene_player.position() - target_ms) <= 33:
            return
        self._scene_player.setPosition(target_ms)

    def _play_scene_from_global(self, global_seconds: float) -> None:
        if self._scene_action_busy():
            self._scene_ui["play_btn"].setChecked(False)
            return
        self._scene_scrub_timer.stop()
        self._scene_bg_preview_timer.stop()
        self._scene_bg_preview_seconds = None
        self._scene_pending_seek_seconds = None
        clip, seg, local_seconds = self._scene_segment_at_timeline_seconds(global_seconds)
        if clip is None or seg is None:
            self._scene_ui["play_btn"].setChecked(False)
            return
        if not self._ensure_scene_player_source(autoplay=True, start_seconds=global_seconds):
            self._scene_ui["play_btn"].setChecked(False)
            return
        self._scene_autoplay_sequence = True
        self._scene_scrubbing = False
        self._set_scene_global_playhead(global_seconds)
        self._scene_playing_segment_id = clip.path
        self._arm_scene_transition_guard(seg)
        self._apply_scene_audio_state()
        if self._bg_preview_active():
            self._refresh_current_scene_bg_preview()
        else:
            self._scene_ui["preview_thumb"].hide()
        if self._scene_player_source_path:
            self._seek_scene_player_to_source(global_seconds, resume_playback=True)

    def _set_scene_timeline_zoom(self, value: int) -> None:
        if self._scene_action_busy():
            return
        self._scene_ui["overview_timeline"].set_zoom(value)

    def _select_scene_source_clip(self, path: str) -> None:
        if path in self._scene_segment_clip_map or path in self._imported_files:
            self._scene_ui["overview_timeline"].set_selected_paths({path})
            self._scene_ui["overview_timeline"].set_active_path(path)

    def _preview_scene_global(self, path: str, seconds: float) -> None:
        if self._scene_action_busy():
            return
        self._select_scene_source_clip(path)
        self._scene_scrubbing = True
        self._apply_scene_audio_state()
        clip = self._scene_timeline_clip_for_id(path)
        if clip is None:
            return
        self._preview_scene_at(clip.start_offset + seconds)

    def _seek_scene_global(self, path: str, seconds: float) -> None:
        if self._scene_action_busy():
            return
        self._select_scene_source_clip(path)
        self._scene_scrubbing = False
        self._apply_scene_audio_state()
        clip = self._scene_timeline_clip_for_id(path)
        if clip is None:
            return
        self._seek_scene_preview(clip.start_offset + seconds)

    def _split_scene_global(self, path: str, seconds: float) -> None:
        if self._scene_action_busy():
            return
        self._select_scene_source_clip(path)
        self._split_scene_at(self._scene_absolute_seconds(path, seconds))

    def _split_scene_at_playhead(self) -> None:
        if self._scene_action_busy():
            return
        if not self._scene_split_mode:
            return
        split_timeline_seconds = self._scene_global_playhead
        clip, _seg, local_seconds = self._scene_segment_at_timeline_seconds(split_timeline_seconds)
        if clip is None:
            return
        self._select_scene_source_clip(clip.path)
        split_source_seconds = self._scene_absolute_seconds(clip.path, local_seconds)
        self._split_scene_at(split_source_seconds)
        self._set_scene_global_playhead(split_timeline_seconds)
        self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)

    def _rebuild_concat_groups(self) -> None:
        return self._rebuild_concat_groups_batch()
        files = [GroupFile(path=f, original_index=i) for i, f in enumerate(self._imported_files)]
        self._concat_groups = [files[i : i + size] for i in range(0, len(files), size)]
        self._refresh_concat_preview()

    def _refresh_concat_preview(self) -> None:
        return self._refresh_concat_preview_batch()
        preview: QListWidget = self._concat_ui["preview"]
        preview.clear()
        for gi, group in enumerate(self._concat_groups, 1):
            header = QListWidgetItem(f"Nhóm {gi}  •  {len(group)} video")
            header.setFlags(Qt.ItemFlag.ItemIsEnabled)
            preview.addItem(header)
            for index, item in enumerate(group, 1):
                preview.addItem(f"  {index:02d}. {Path(item.path).name}")

    def _shuffle_concat_groups(self) -> None:
        return self._refresh_concat_preview_batch()
        shuffled: list[list[GroupFile]] = []
        for group in self._concat_groups:
            shuffled.append(self._smart_shuffle(group, lambda item: item.original_index))
        self._concat_groups = shuffled
        self._refresh_concat_preview()

    def _start_concat(self) -> None:
        return self._start_concat_batch()
        ui = self._concat_ui
        out_dir = ui["dir_picker"].path()
        if not self._validate_start(out_dir):
            return
        if not self._concat_groups:
            QMessageBox.warning(self, "Thiếu video", "Chưa có nhóm video nào để nối.")
            return

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        tasks: list[FFmpegTask] = []
        suffix = ui["suffix"].text().strip() or "_edit_join"

        for gi, group in enumerate(self._concat_groups, 1):
            if not group:
                continue
            list_path = self._create_concat_list(group)
            out_path = unique_output_path(out_dir, f"group_{gi:03d}", suffix, ".mp4")
            cmd = [
                ffmpeg,
                "-y",
                "-fflags",
                "+discardcorrupt",
                "-err_detect",
                "ignore_err",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                list_path,
                "-c:v",
                "libx264",
                "-crf",
                str(ui["crf"].value()),
                "-preset",
                ui["preset"].currentText(),
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                out_path,
            ]
            total_duration = 0.0
            for item in group:
                info = probe(item.path, self._settings.get("ffprobe_path", "ffprobe"))
                total_duration += info.get("duration", 0.0)
            tasks.append(
                FFmpegTask(
                    cmd=cmd,
                    input_path=group[0].path,
                    output_path=out_path,
                    duration=total_duration,
                    label=f"group_{gi:03d}.mp4",
                )
            )

        self._run_worker(tasks, out_dir, ui)

    def _create_concat_list(self, group: list[GroupFile]) -> str:
        fd, path = tempfile.mkstemp(prefix="video_tool_concat_", suffix=".txt")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as fh:
            for item in group:
                escaped = item.path.replace("'", "'\\''")
                fh.write(f"file '{escaped}'\n")
        self._temp_paths.append(path)
        return path

    def _rebuild_concat_groups_batch(self) -> None:
        files = [GroupFile(path=f, original_index=i) for i, f in enumerate(self._imported_files)]
        self._concat_groups = [files] if files else []
        self._refresh_concat_preview_batch()

    def _refresh_concat_preview_batch(self) -> None:
        preview: QListWidget = self._concat_ui["preview"]
        preview.clear()
        if not self._concat_groups:
            preview.addItem("Chưa có video nào trong timeline.")
            return
        group = self._concat_groups[0]
        total_duration = 0.0
        header = QListWidgetItem(f"Timeline hiện tại • {len(group)} video")
        header.setFlags(Qt.ItemFlag.ItemIsEnabled)
        preview.addItem(header)
        visible_items = group[:CONCAT_PREVIEW_VISIBLE_LIMIT]
        pending_count = 0
        for index, item in enumerate(visible_items, 1):
            info = self._probe_cache.get(item.path)
            if info is None:
                pending_count += 1
                duration = 0.0
                duration_text = "(đang đọc metadata)"
            else:
                duration = float(info.get("duration", 0.0) or 0.0)
                duration_text = f"({duration:.3f}s)"
            start = total_duration
            total_duration += duration
            preview.addItem(
                f"{index:02d}. {_fmt_time(start)} -> {_fmt_time(total_duration)}  "
                f"{duration_text}  {Path(item.path).name}"
            )
        if len(group) > CONCAT_PREVIEW_VISIBLE_LIMIT:
            preview.addItem(f"... và {len(group) - CONCAT_PREVIEW_VISIBLE_LIMIT} video khác")
        if pending_count > 0:
            preview.addItem(f"Đang đọc metadata cho {pending_count} video hiển thị.")

    def _start_concat_batch(self) -> None:
        ui = self._concat_ui
        out_dir = ui["dir_picker"].path()
        if not self._validate_start(out_dir):
            return
        if not self._concat_groups or not self._concat_groups[0]:
            QMessageBox.warning(self, "Thiếu video", "Chưa có video nào trong timeline để nối.")
            return

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        group = self._concat_groups[0]
        suffix = ui["suffix"].text().strip() or "_timeline_join"
        list_path = self._create_concat_list(group)
        out_path = unique_output_path(out_dir, "timeline_merged", suffix, ".mp4")
        marker_path = os.path.splitext(out_path)[0] + ".txt"
        cmd = [
            ffmpeg,
            "-y",
            "-fflags",
            "+discardcorrupt",
            "-err_detect",
            "ignore_err",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            list_path,
            "-c:v",
            "libx264",
            "-crf",
            str(ui["crf"].value()),
            "-preset",
            ui["preset"].currentText(),
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            out_path,
        ]
        total_duration = 0.0
        for item in group:
            info = self._probe_media(item.path)
            total_duration += float(info.get("duration", 0.0) or 0.0)
        if ui.get("txt_checkbox") and ui["txt_checkbox"].isChecked():
            self._write_concat_timeline_txt(group, marker_path)
        self._run_worker(
            [
                FFmpegTask(
                    cmd=cmd,
                    input_path=group[0].path,
                    output_path=out_path,
                    duration=total_duration,
                    label=Path(out_path).name,
                )
            ],
            out_dir,
            ui,
        )

    def _write_concat_timeline_txt(self, group: list[GroupFile], txt_path: str) -> None:
        total_duration = 0.0
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write("# Timeline markers for merged export\n")
            for index, item in enumerate(group, 1):
                info = self._probe_media(item.path)
                duration = float(info.get("duration", 0.0) or 0.0)
                start = total_duration
                end = total_duration + duration
                fh.write(f"# {index:02d} | {item.path}\n")
                fh.write(f"start={_fmt_time(start)},end={_fmt_time(end)},name={Path(item.path).name}\n")
                total_duration = end

    def _toggle_scene_playback(self) -> None:
        if self._scene_action_busy():
            self._scene_ui["play_btn"].setChecked(False)
            return
        if not self._scene_source:
            self._scene_ui["play_btn"].setChecked(False)
            return
        state = self._scene_player.playbackState()
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._scene_autoplay_sequence = False
            self._scene_scrubbing = False
            self._scene_scrub_timer.stop()
            self._scene_pending_seek_seconds = None
            self._apply_scene_audio_state()
            self._scene_player.pause()
        else:
            self._scene_scrubbing = False
            self._apply_scene_audio_state()
            start_seconds = 0.0 if self._scene_is_at_end() else self._scene_global_playhead
            if start_seconds <= 0.0:
                self._set_scene_global_playhead(0.0)
                self._scene_ui["overview_timeline"].set_playhead_seconds(0.0)
                self._update_scene_time_label(0.0)
            self._play_scene_from_global(start_seconds)

    def _stop_scene_preview(self) -> None:
        self._scene_autoplay_sequence = False
        self._scene_scrubbing = False
        self._scene_playing_segment_id = ""
        self._scene_expected_source_seconds = None
        self._scene_resume_after_seek = False
        self._scene_resume_timer.stop()
        self._scene_scrub_timer.stop()
        self._scene_bg_preview_timer.stop()
        self._scene_bg_preview_seconds = None
        self._scene_pending_seek_seconds = None
        self._apply_scene_audio_state()
        self._scene_player.pause()
        self._scene_player.setPosition(0)
        self._set_scene_global_playhead(0.0)
        self._scene_ui["overview_timeline"].set_playhead_seconds(0.0)
        self._scene_ui["play_btn"].setChecked(False)
        self._update_scene_preview_thumbnail(0.0, True)

    def _preview_scene_at(self, seconds: float) -> None:
        seconds = min(max(seconds, 0.0), self._scene_end_seconds())
        if abs(seconds - self._scene_global_playhead) < 0.01 and self._scene_pending_seek_seconds is not None:
            return
        self._set_scene_global_playhead(seconds)
        self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
        self._update_scene_time_label(seconds)
        clip, _seg, local_seconds = self._scene_segment_at_timeline_seconds(seconds)
        if clip is None:
            return
        self._scene_autoplay_sequence = False
        self._scene_playing_segment_id = clip.path
        self._scene_ui["overview_timeline"].set_selected_paths({clip.path})
        self._scene_ui["overview_timeline"].set_active_path(clip.path)
        source_seconds = self._scene_absolute_seconds(clip.path, local_seconds)
        if self._scene_thumb_tiles:
            self._update_scene_preview_thumbnail(source_seconds, True)
        else:
            self._scene_ui["preview_thumb"].hide()
        self._schedule_scene_scrub(seconds)

    def _seek_scene_preview(self, seconds: float) -> None:
        seconds = min(max(seconds, 0.0), self._scene_end_seconds())
        self._scene_autoplay_sequence = False
        self._scene_scrubbing = False
        self._scene_resume_timer.stop()
        self._scene_scrub_timer.stop()
        self._scene_bg_preview_timer.stop()
        self._scene_bg_preview_seconds = None
        self._scene_pending_seek_seconds = None
        self._apply_scene_audio_state()
        if self._scene_uses_global_timeline_proxy():
            self._ensure_scene_player_source(start_seconds=seconds)
        self._preview_scene_at(seconds)
        self._flush_scene_scrub_seek()

    def _toggle_scene_split_mode(self, enabled: bool) -> None:
        if self._scene_action_busy():
            self._scene_ui["split_toggle_btn"].blockSignals(True)
            self._scene_ui["split_toggle_btn"].setChecked(self._scene_split_mode)
            self._scene_ui["split_toggle_btn"].blockSignals(False)
            return
        self._scene_split_mode = enabled
        self._scene_ui["split_toggle_btn"].setText("Hủy Tách" if enabled else "Bật Tách")
        self._scene_ui["overview_timeline"].set_split_mode(enabled)

    def _toggle_scene_bg_panel(self, enabled: bool) -> None:
        self._scene_bg_enabled = enabled
        self._scene_ui["bg_panel"].setVisible(enabled)
        self._scene_ui["bg_toggle_btn"].setText("▴  Ảnh nền" if enabled else "▾  Ảnh nền")
        if enabled and self._scene_bg_end <= 0 and self._scene_end_seconds() > 0:
            self._scene_bg_start = 0.0
            self._scene_bg_end = self._scene_end_seconds()
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _on_scene_bg_changed(self) -> None:
        self._scene_bg_path = self._scene_ui["bg_picker"].path().strip()
        self._scene_bg_cached_path = ""
        self._scene_bg_cached_pixmap = QPixmap()
        self._preview_scaled_cache.clear()
        self._scene_bg_mask_mode = str(self._scene_ui["bg_mask_mode"].currentData() or "none")
        self._scene_bg_rotation = int(self._scene_ui["bg_rotation"].currentData() or 0)
        self._scene_bg_position_pct = self._scene_ui["bg_position"].value()
        self._scene_bg_feather_pct = self._scene_ui["bg_feather"].value()
        if self._scene_bg_end <= 0 and self._scene_end_seconds() > 0:
            self._scene_bg_start = 0.0
            self._scene_bg_end = self._scene_end_seconds()
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _set_scene_bg_position_pct(self, value: int) -> None:
        self._scene_bg_position_pct = max(0, min(value, 100))
        self._preview_scaled_cache.clear()
        self._scene_ui["bg_position"].setValue(self._scene_bg_position_pct)
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _set_scene_bg_feather_pct(self, value: int) -> None:
        self._scene_bg_feather_pct = max(0, min(value, 100))
        self._preview_scaled_cache.clear()
        self._scene_ui["bg_feather"].setValue(self._scene_bg_feather_pct)
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _set_scene_bg_rect_pct(self, x: int, y: int, w: int, h: int) -> None:
        self._scene_bg_x_pct = max(0, min(x, 100))
        self._scene_bg_y_pct = max(0, min(y, 100))
        self._scene_bg_w_pct = max(5, min(w, 100))
        self._scene_bg_h_pct = max(5, min(h, 100))
        self._preview_scaled_cache.clear()
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _set_scene_bg_range(self, start: float, end: float) -> None:
        self._scene_bg_start = max(0.0, start)
        self._scene_bg_end = max(self._scene_bg_start, end)
        self._save_edit_settings()

    def _toggle_scene_bg_rotation(self) -> None:
        self._scene_bg_rotation = 0 if self._scene_bg_rotation == 180 else 180
        self._preview_scaled_cache.clear()
        index = self._scene_ui["bg_rotation"].findData(self._scene_bg_rotation)
        self._scene_ui["bg_rotation"].setCurrentIndex(max(0, index))
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _toggle_scene_bg_layer_order(self) -> None:
        self._scene_bg_above = not self._scene_bg_above
        self._preview_scaled_cache.clear()
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _set_scene_bg_layer_order(self, above: bool) -> None:
        self._scene_bg_above = bool(above)
        self._preview_scaled_cache.clear()
        self._sync_scene_bg_ui()
        self._save_edit_settings()

    def _sync_scene_bg_ui(self) -> None:
        duration = self._scene_end_seconds()
        if duration > 0 and self._scene_bg_end <= 0:
            self._scene_bg_end = duration
        host = self._scene_ui["preview_host"]
        bg_active = self._bg_preview_active()
        self._scene_ui["bg_overlay"].setGeometry(host.rect())
        self._scene_ui["bg_overlay"].configure(
            bg_active,
            self._scene_bg_path,
            self._scene_bg_position_pct,
            self._scene_bg_feather_pct,
            self._scene_bg_rotation,
            self._scene_bg_mask_mode,
            (self._scene_bg_x_pct, self._scene_bg_y_pct, self._scene_bg_w_pct, self._scene_bg_h_pct),
            self._scene_preview_content_rect(),
        )
        self._scene_ui["video_widget"].setVisible(not bg_active)
        if bg_active:
            self._refresh_current_scene_bg_preview()
            self._scene_ui["preview_thumb"].show()
            self._scene_ui["bg_overlay"].raise_()
        self._scene_ui["bg_track"].set_duration(duration)
        self._scene_ui["bg_track"].set_range(
            min(max(self._scene_bg_start, 0.0), duration if duration > 0 else 0.0),
            min(max(self._scene_bg_end, 0.0), duration if duration > 0 else 0.0),
        )
        self._scene_ui["bg_track"].set_above(self._scene_bg_above)
        self._scene_ui["bg_track"].setVisible(self._scene_bg_enabled and bool(self._scene_bg_path) and duration > 0)

    def _scene_preview_content_rect(self) -> QRectF:
        host: QWidget = self._scene_ui["preview_host"]
        bounds = QRectF(host.rect()).adjusted(6, 6, -6, -6)
        if bounds.width() <= 1 or bounds.height() <= 1:
            return bounds
        src_w = float(self._scene_source_width or 0)
        src_h = float(self._scene_source_height or 0)
        if src_w <= 1 or src_h <= 1:
            return bounds
        scale = min(bounds.width() / src_w, bounds.height() / src_h)
        draw_w = src_w * scale
        draw_h = src_h * scale
        left = bounds.left() + (bounds.width() - draw_w) / 2.0
        top = bounds.top() + (bounds.height() - draw_h) / 2.0
        return QRectF(left, top, draw_w, draw_h)

    def _scene_source_content_rect(self, width: int, height: int) -> QRectF:
        src_w = float(self._scene_source_width or 0)
        src_h = float(self._scene_source_height or 0)
        if width <= 1 or height <= 1 or src_w <= 1 or src_h <= 1:
            return QRectF(0.0, 0.0, float(width), float(height))
        scale = min(width / src_w, height / src_h)
        draw_w = src_w * scale
        draw_h = src_h * scale
        left = (width - draw_w) / 2.0
        top = (height - draw_h) / 2.0
        return QRectF(left, top, draw_w, draw_h)

    def _set_scene_batch_auto_split_enabled(self, checked: bool) -> None:
        self._scene_batch_auto_split_enabled = bool(checked)

    def _start_scene_batch_auto_split(self, paths: list[str]) -> None:
        queue: list[str] = []
        skipped: list[str] = []
        seen: set[str] = set()
        for path in paths:
            if path in seen:
                continue
            seen.add(path)
            if self._is_valid_video_file(path):
                queue.append(path)
            else:
                skipped.append(f"{Path(path).name}: không đọc được metadata video hợp lệ.")
        if not queue:
            if skipped:
                QMessageBox.warning(
                    self,
                    "Tách phân cảnh hàng loạt",
                    "Không có video hợp lệ để tách.\n\n" + "\n".join(skipped[:8]),
                )
            return
        self._scene_batch_auto_split_active = True
        self._scene_batch_auto_split_queue = list(queue)
        self._scene_batch_auto_split_total = len(queue)
        self._scene_batch_auto_split_done = 0
        self._scene_batch_auto_split_errors = []
        self._scene_batch_auto_split_skipped = skipped
        self._scene_batch_auto_split_restore_source = self._scene_source if self._scene_source in queue else queue[0]
        self._sync_scene_action_controls()
        self._start_next_scene_batch_auto_split()

    def _start_next_scene_batch_auto_split(self) -> None:
        if not self._scene_batch_auto_split_queue:
            self._finish_scene_batch_auto_split()
            return
        next_path = self._scene_batch_auto_split_queue.pop(0)
        if next_path != self._scene_source:
            self._load_scene_source(next_path, cancel_batch=False, load_assets=False)
        if not self._scene_source or self._scene_source != next_path or self._scene_duration <= 0:
            self._scene_batch_auto_split_errors.append(f"{Path(next_path).name}: không đọc được thời lượng video.")
            self._scene_batch_auto_split_done += 1
            self._start_next_scene_batch_auto_split()
            return
        self._start_auto_split_worker()

    def _finish_scene_batch_auto_split(self) -> None:
        self._scene_batch_auto_split_active = False
        self._scene_batch_auto_split_queue = []
        total = self._scene_batch_auto_split_total
        done = self._scene_batch_auto_split_done
        errors = list(self._scene_batch_auto_split_errors)
        skipped = list(self._scene_batch_auto_split_skipped)
        restore_source = self._scene_batch_auto_split_restore_source
        self._scene_batch_auto_split_total = 0
        self._scene_batch_auto_split_done = 0
        self._scene_batch_auto_split_errors = []
        self._scene_batch_auto_split_skipped = []
        self._scene_batch_auto_split_restore_source = ""
        self._sync_scene_action_controls()
        if restore_source and restore_source != self._scene_source and restore_source in self._imported_files:
            self._load_scene_source(restore_source)
        self._queue_scene_thumb_preload(self._imported_files)
        notes = errors + skipped
        if notes:
            QMessageBox.warning(
                self,
                "Tách phân cảnh hàng loạt",
                f"Đã xử lý {done}/{total} video.\n\n" + "\n".join(notes[:10]),
            )
            return
        QMessageBox.information(
            self,
            "Tách phân cảnh hàng loạt",
            f"Đã xử lý xong {done}/{total} video đã import.",
        )

    def _start_auto_split_worker(self) -> None:
        threshold = self._scene_ui["detect_threshold"].value() / 100.0
        progress = QProgressDialog("Đang phân tích điểm đổi cảnh...", "Hủy", 0, 100, self)
        progress.setWindowTitle("Tách phân cảnh tự động")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        if self._scene_batch_auto_split_active:
            current_index = self._scene_batch_auto_split_done + 1
            progress.setLabelText(
                f"Đang tách cảnh {current_index}/{self._scene_batch_auto_split_total}: {Path(self._scene_source).name}"
            )

        worker = SceneDetectWorker(
            self._settings.get("ffmpeg_path", "ffmpeg"),
            self._scene_source,
            self._scene_duration,
            threshold,
        )
        worker.progress.connect(progress.setValue)
        worker.result_ready.connect(self._finish_auto_split_scene)
        progress.canceled.connect(lambda: self._cancel_auto_split_scene(clear_batch=True))
        self._scene_detect_worker = worker
        self._scene_detect_progress = progress
        self._sync_scene_action_controls()
        progress.show()
        worker.start()

    def _auto_split_scene(self) -> None:
        if self._scene_action_busy():
            return
        if not self._scene_source or not os.path.isfile(self._scene_source):
            QMessageBox.warning(self, "Thiếu video", "Hãy chọn video nguồn trước khi tách phân cảnh.")
            return
        if self._scene_duration <= 0:
            QMessageBox.warning(self, "Không đọc được video", "Không lấy được thời lượng video để phân tích phân cảnh.")
            return
        if self._scene_detect_worker and self._scene_detect_worker.isRunning():
            QMessageBox.information(self, "Đang phân tích", "Tiến trình tách phân cảnh tự động vẫn đang chạy.")
            return
        batch_paths = self._media_panel.files()
        if self._scene_batch_auto_split_enabled and len(batch_paths) > 1:
            self._start_scene_batch_auto_split(batch_paths)
            return
        self._start_auto_split_worker()

    def _cancel_auto_split_scene(self, clear_batch: bool = True) -> None:
        if clear_batch:
            self._scene_batch_auto_split_queue = []
            self._scene_batch_auto_split_active = False
            self._scene_batch_auto_split_skipped = []
        if self._scene_detect_worker and self._scene_detect_worker.isRunning():
            self._scene_detect_worker.request_stop()
        self._sync_scene_action_controls()

    def _finish_auto_split_scene(self, cut_times: list[float], error_text: str) -> None:
        progress = self._scene_detect_progress
        worker = self._scene_detect_worker
        current_source = self._scene_source
        is_batch = self._scene_batch_auto_split_active
        self._scene_detect_progress = None
        self._scene_detect_worker = None
        self._sync_scene_action_controls()
        if progress is not None:
            try:
                progress.canceled.disconnect()
            except Exception:
                pass
            progress.close()
            progress.deleteLater()
        if worker is not None:
            if worker.isRunning():
                worker.finished.connect(worker.deleteLater)
            else:
                worker.deleteLater()

        if error_text:
            if error_text == "cancelled":
                self._scene_batch_auto_split_queue = []
                self._scene_batch_auto_split_active = False
                self._scene_batch_auto_split_skipped = []
                self._sync_scene_action_controls()
                return
            if is_batch:
                self._scene_batch_auto_split_errors.append(f"{Path(current_source).name}: {error_text}")
                self._scene_batch_auto_split_done += 1
                self._start_next_scene_batch_auto_split()
                return
            if error_text != "cancelled":
                QMessageBox.warning(self, "Tách phân cảnh tự động", error_text)
            return

        min_scene_seconds = self._scene_ui["min_scene_ms"].value() / 1000.0
        segments = self._segments_from_cut_times(cut_times, min_scene_seconds)
        if not segments:
            segments = [SceneSegment(0.0, self._scene_duration, 0, self._scene_source)]
        self._scene_segments = segments
        self._normalize_scene_original_indices()
        self._refresh_scene_segments(select_row=0 if self._scene_segments else -1)
        self._seek_scene_preview(0.0)
        self._queue_scene_thumb_preload([self._scene_source])
        if is_batch:
            self._scene_batch_auto_split_done += 1
            self._start_next_scene_batch_auto_split()
            return
        QMessageBox.information(
            self,
            "Tách phân cảnh tự động",
            f"Đã tạo {len(self._scene_segments)} cảnh từ video hiện tại.",
        )

    def _segments_from_cut_times(self, cut_times: list[float], min_scene_seconds: float) -> list[SceneSegment]:
        if self._scene_duration <= 0:
            return []
        source_path = self._scene_source
        cuts: list[float] = []
        for raw_seconds in sorted(cut_times):
            seconds = round(min(max(raw_seconds, 0.0), self._scene_duration), 3)
            if seconds <= 0.0 or seconds >= self._scene_duration:
                continue
            if seconds < min_scene_seconds:
                continue
            if self._scene_duration - seconds < min_scene_seconds:
                continue
            if cuts and seconds - cuts[-1] < min_scene_seconds:
                continue
            cuts.append(seconds)

        boundaries = [0.0, *cuts, self._scene_duration]
        segments: list[SceneSegment] = []
        for start, end in zip(boundaries, boundaries[1:]):
            if end - start < 0.08:
                continue
            segments.append(SceneSegment(round(start, 3), round(end, 3), len(segments), source_path))
        return segments

    def _split_scene_at(self, seconds: float) -> None:
        if not self._scene_split_mode or self._scene_duration <= 0:
            return
        seconds = round(min(max(seconds, 0.0), self._scene_duration), 3)
        for index, seg in enumerate(self._scene_segments):
            if seg.start + 0.1 < seconds < seg.end - 0.1:
                source_path = self._scene_segment_source(seg)
                left = SceneSegment(seg.start, seconds, seg.original_index, source_path)
                right = SceneSegment(seconds, seg.end, seg.original_index + 1, source_path)
                self._scene_segments[index:index + 1] = [left, right]
                self._normalize_scene_original_indices()
                self._refresh_scene_segments(select_row=index + 1)
                return

    def _normalize_scene_original_indices(self) -> None:
        grouped_indices: dict[str, list[int]] = {}
        for idx, seg in enumerate(self._scene_segments):
            grouped_indices.setdefault(self._scene_segment_source(seg), []).append(idx)
        for indices in grouped_indices.values():
            chronological = sorted(indices, key=lambda i: (self._scene_segments[i].start, self._scene_segments[i].end))
            for order, idx in enumerate(chronological):
                self._scene_segments[idx].original_index = order

    def _reset_scene_segments(self, force: bool = False) -> None:
        if self._scene_action_busy() and not force:
            return
        if self._scene_duration <= 0:
            self._scene_segments = []
        else:
            self._scene_segments = [SceneSegment(0.0, self._scene_duration, 0, self._scene_source)]
        self._refresh_scene_segments(select_row=0 if self._scene_segments else -1)

    def _seek_selected_scene_segment(self, row: int) -> None:
        if self._scene_action_busy():
            return
        if 0 <= row < len(self._scene_segments):
            timeline_start = sum(seg.duration for seg in self._scene_segments[:row])
            self._seek_scene_preview(timeline_start)

    def _move_scene_segment(self, delta: int) -> None:
        if self._scene_action_busy():
            return
        row = self._scene_ui["segment_list"].currentRow()
        if row < 0:
            return
        new_row = row + delta
        if new_row < 0 or new_row >= len(self._scene_segments):
            return
        self._scene_segments[row], self._scene_segments[new_row] = self._scene_segments[new_row], self._scene_segments[row]
        self._refresh_scene_segments(select_row=new_row)

    def _shuffle_scene_segments(self) -> None:
        if self._scene_action_busy():
            return
        if self._scene_showing_split_sources_timeline():
            changed = False
            for path in self._imported_files:
                segments = self._scene_segments_by_source.get(path)
                if not segments or len(segments) <= 1:
                    continue
                self._scene_segments_by_source[path] = self._smart_shuffle(segments, lambda item: item.original_index)
                changed = True
            if changed:
                if self._scene_source in self._scene_segments_by_source:
                    self._scene_segments = [
                        SceneSegment(seg.start, seg.end, seg.original_index, seg.source_path or self._scene_source)
                        for seg in self._scene_segments_by_source[self._scene_source]
                    ]
                self._suspend_scene_segment_snapshot = True
                try:
                    self._refresh_scene_segments(select_row=0 if self._scene_segments else -1)
                finally:
                    self._suspend_scene_segment_snapshot = False
                self._refresh_scene_timeline()
            return
        if len(self._scene_segments) <= 1:
            return
        grouped_segments: dict[str, list[SceneSegment]] = {}
        for seg in self._scene_segments:
            grouped_segments.setdefault(self._scene_segment_source(seg), []).append(seg)
        shuffled_by_source = {
            source: self._smart_shuffle(items, lambda item: item.original_index)
            for source, items in grouped_segments.items()
        }
        source_offsets = {source: 0 for source in shuffled_by_source}
        reordered: list[SceneSegment] = []
        for seg in self._scene_segments:
            source = self._scene_segment_source(seg)
            group = shuffled_by_source[source]
            offset = source_offsets[source]
            reordered.append(group[offset])
            source_offsets[source] = offset + 1
        self._scene_segments = reordered
        self._refresh_scene_segments(select_row=0 if self._scene_segments else -1)

    def _remove_scene_segment(self) -> None:
        if self._scene_action_busy():
            return
        row = self._scene_ui["segment_list"].currentRow()
        if row < 0:
            return
        self._scene_segments.pop(row)
        self._refresh_scene_segments(select_row=min(row, len(self._scene_segments) - 1))

    def _snapshot_scene_segments(self) -> list[SceneSegment]:
        return [
            SceneSegment(seg.start, seg.end, seg.original_index, self._scene_segment_source(seg))
            for seg in self._scene_segments
        ]

    def _refresh_scene_segments(self, select_row: int = -1) -> None:
        if self._scene_source and not self._suspend_scene_segment_snapshot:
            self._scene_segments_by_source[self._scene_source] = self._snapshot_scene_segments()
        lst: QListWidget = self._scene_ui["segment_list"]
        previous_blocked = lst.blockSignals(True)
        lst.clear()
        for idx, seg in enumerate(self._scene_segments, 1):
            lst.addItem(f"{idx:02d}. {_fmt_time(seg.start)}  →  {_fmt_time(seg.end)}  ({seg.duration:.2f}s)")
        if 0 <= select_row < lst.count():
            lst.setCurrentRow(select_row)
        lst.blockSignals(previous_blocked)
        self._invalidate_scene_preview_proxy()
        self._refresh_scene_timeline()
        self._scene_ui["overview_timeline"].set_active_segments([])
        self._schedule_scene_proxy_prebuild()

    def _load_scene_source_from_combo(self) -> None:
        if self._scene_action_busy():
            return
        combo = self._scene_ui["source_combo"]
        path = combo.currentData()
        if path:
            self._load_scene_source(path)
        else:
            self._clear_scene_source()

    def _load_scene_source(
        self,
        path: str,
        start_seconds: float = 0.0,
        autoplay: bool = False,
        cancel_batch: bool = True,
        load_assets: bool = True,
    ) -> None:
        if not self._is_valid_video_file(path):
            self._clear_scene_source()
            return
        self._cancel_auto_split_scene(clear_batch=cancel_batch)
        if path == self._scene_source and self._scene_duration > 0:
            max_start = self._scene_end_seconds() if (
                self._scene_showing_imported_sources_timeline() or self._scene_showing_split_sources_timeline()
            ) else self._scene_duration
            start_seconds = min(max(start_seconds, 0.0), max_start)
            self._set_scene_global_playhead(min(max(start_seconds, 0.0), self._scene_end_seconds()))
            self._refresh_scene_timeline()
            self._apply_scene_audio_state()
            if autoplay:
                self._scene_autoplay_sequence = True
                clip, _seg, local_seconds = self._scene_segment_at_timeline_seconds(self._scene_global_playhead)
                if self._bg_preview_active():
                    self._update_scene_preview_thumbnail(self._scene_absolute_seconds(clip.path, local_seconds) if clip else 0.0, True)
                else:
                    self._scene_ui["preview_thumb"].hide()
                if clip is not None:
                    self._scene_playing_segment_id = clip.path
                    self._arm_scene_transition_guard(self._scene_segment_clip_map.get(clip.path))
                    self._ensure_scene_player_source(autoplay=True, start_seconds=self._scene_global_playhead)
                    if self._scene_player_source_path:
                        self._seek_scene_player_to_source(self._scene_global_playhead, resume_playback=True)
                else:
                    self._scene_player.play()
            return
        self._scene_source = path
        info = self._probe_media(path)
        self._scene_duration = float(info.get("duration", 0.0) or 0.0)
        self._scene_source_width = int(info.get("width", 0) or 0)
        self._scene_source_height = int(info.get("height", 0) or 0)
        self._scene_has_audio = bool(info.get("has_audio", False))
        self._scene_preview_has_audio = self._scene_has_audio
        self._scene_scrubbing = False
        self._scene_playing_segment_id = ""
        self._scene_scrub_timer.stop()
        self._scene_pending_seek_seconds = None
        self._scene_thumb_tiles = []
        self._scene_thumb_times = []
        self._scene_source_clips = []
        saved_segments = self._scene_segments_by_source.get(path)
        if saved_segments:
            self._scene_segments = [
                SceneSegment(seg.start, seg.end, seg.original_index, seg.source_path or path)
                for seg in saved_segments
            ]
            self._refresh_scene_segments(select_row=0 if self._scene_segments else -1)
        else:
            self._reset_scene_segments(force=True)
        if load_assets:
            self._start_scene_assets_loading(path, self._scene_duration)
        if self._scene_bg_enabled and self._scene_bg_path:
            self._scene_bg_start = 0.0
            self._scene_bg_end = self._scene_end_seconds()
            self._schedule_save_settings()
        self._invalidate_scene_preview_proxy()
        self._scene_player_source_path = ""
        self._scene_player_uses_timeline_proxy = False
        self._scene_player.setSource(QUrl())
        start_seconds = min(max(start_seconds, 0.0), self._scene_end_seconds())
        self._set_scene_global_playhead(start_seconds)
        self._update_scene_time_label(start_seconds)
        self._refresh_scene_voice_ui()
        self._apply_scene_audio_state()
        clip, _seg, local_seconds = self._scene_segment_at_timeline_seconds(start_seconds)
        if clip is not None:
            self._scene_playing_segment_id = clip.path
            self._arm_scene_transition_guard(self._scene_segment_clip_map.get(clip.path))
            self._scene_ui["overview_timeline"].set_selected_paths({clip.path})
            self._scene_ui["overview_timeline"].set_active_path(clip.path)
            if autoplay:
                self._scene_autoplay_sequence = True
                self._ensure_scene_player_source(autoplay=True, start_seconds=start_seconds)
                if self._scene_player_source_path:
                    self._seek_scene_player_to_source(start_seconds, resume_playback=True)
        self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
        self._update_scene_preview_thumbnail(self._scene_absolute_seconds(clip.path, local_seconds) if clip else 0.0, not autoplay)
        self._sync_scene_bg_ui()
        self._schedule_scene_proxy_prebuild()
        if autoplay:
            if self._bg_preview_active():
                self._refresh_current_scene_bg_preview()
            else:
                self._scene_ui["preview_thumb"].hide()
            if clip is None:
                self._scene_player.play()

    def _clear_scene_source(self) -> None:
        self._cancel_auto_split_scene()
        self._stop_thread_worker(self._scene_assets_worker)
        self._scene_assets_worker = None
        self._stop_thread_worker(self._scene_proxy_worker)
        self._scene_proxy_worker = None
        self._stop_thread_worker(self._source_proxy_worker)
        self._source_proxy_worker = None
        self._stop_thread_worker(self._scene_thumb_preload_worker)
        self._scene_thumb_preload_worker = None
        self._scene_thumb_preload_active = False
        self._scene_thumb_preload_queue = []
        self._scene_assets_loading = False
        if self._scene_detect_progress is not None:
            self._scene_detect_progress.close()
            self._scene_detect_progress.deleteLater()
            self._scene_detect_progress = None
        self._stop_thread_worker(self._scene_detect_worker)
        self._scene_detect_worker = None
        self._scene_source = ""
        self._scene_duration = 0.0
        self._scene_source_width = 0
        self._scene_source_height = 0
        self._scene_has_audio = False
        self._scene_preview_has_audio = False
        self._scene_total_duration = 0.0
        self._scene_global_playhead = 0.0
        self._scene_autoplay_sequence = False
        self._scene_scrubbing = False
        self._scene_scrub_timer.stop()
        self._scene_pending_seek_seconds = None
        self._scene_proxy_prebuild_timer.stop()
        self._scene_playing_segment_id = ""
        self._scene_transition_guard_until_source = 0.0
        self._scene_expected_source_seconds = None
        self._scene_resume_after_seek = False
        self._scene_preview_proxy_path = ""
        self._scene_preview_signature = ""
        self._scene_player_source_path = ""
        self._scene_player_uses_timeline_proxy = False
        self._scene_proxy_pending_autoplay = False
        self._scene_proxy_pending_start = 0.0
        self._scene_proxy_signature_pending = ""
        self._source_proxy_pending_path = ""
        self._source_proxy_signature_pending = ""
        self._source_proxy_prebuild_queue = []
        self._scene_split_mode = False
        self._scene_bg_start = 0.0
        self._scene_bg_end = 0.0
        self._scene_segments.clear()
        self._scene_thumb_tiles.clear()
        self._scene_thumb_times.clear()
        self._scene_source_clips.clear()
        self._scene_timeline_clips.clear()
        self._scene_segment_clip_map.clear()
        self._preview_scaled_cache.clear()
        self._scene_ui["segment_list"].clear()
        self._scene_ui["overview_timeline"].set_clips([])
        self._scene_ui["overview_timeline"].set_selected_paths(set())
        self._scene_ui["overview_timeline"].set_active_path("")
        self._scene_ui["overview_timeline"].set_playhead_seconds(0.0)
        self._scene_ui["overview_timeline"].set_active_segments([])
        self._scene_ui["overview_timeline"].set_split_mode(False)
        self._sync_scene_bg_ui()
        self._scene_ui["time_label"].setText("00:00:00.000 / 00:00:00.000")
        self._scene_ui["split_toggle_btn"].blockSignals(True)
        self._scene_ui["split_toggle_btn"].setChecked(False)
        self._scene_ui["split_toggle_btn"].setText("Bật Tách")
        self._scene_ui["split_toggle_btn"].blockSignals(False)
        self._scene_ui["preview_thumb"].setText("Chưa có thumbnail")
        self._scene_ui["preview_thumb"].show()
        self._refresh_scene_voice_ui()
        self._apply_scene_audio_state()
        self._scene_player.stop()

    def _load_waveform(self, path: str) -> None:
        _ = path

    def _load_timeline_thumbnails(self, path: str) -> None:
        _ = path

    def _bg_preview_active(self) -> bool:
        return ENABLE_SCENE_BG_TOOLS and self._scene_bg_enabled and bool(self._scene_bg_path) and os.path.isfile(self._scene_bg_path)

    def _scene_bg_pixmap(self) -> QPixmap:
        if not self._bg_preview_active():
            self._scene_bg_cached_path = ""
            self._scene_bg_cached_pixmap = QPixmap()
            return QPixmap()
        if self._scene_bg_cached_path != self._scene_bg_path or self._scene_bg_cached_pixmap.isNull():
            pixmap = QPixmap(self._scene_bg_path)
            self._scene_bg_cached_path = self._scene_bg_path
            self._scene_bg_cached_pixmap = pixmap if not pixmap.isNull() else QPixmap()
        return self._scene_bg_cached_pixmap

    def _scene_bg_visible_at_playhead(self) -> bool:
        if not self._bg_preview_active():
            return False
        start = max(0.0, self._scene_bg_start)
        end = self._scene_bg_end if self._scene_bg_end > 0 else self._scene_end_seconds()
        duration = self._scene_end_seconds()
        if duration > 0 and abs(end - duration) <= 0.2:
            end = duration
        epsilon = 0.12
        playhead = self._scene_global_playhead
        return (start - epsilon) <= playhead <= max(start, end) + epsilon

    def _compose_scene_preview_pixmap(self, source_pixmap: QPixmap) -> QPixmap:
        if source_pixmap.isNull() or not self._scene_bg_visible_at_playhead():
            return source_pixmap
        bg_pixmap = self._scene_bg_pixmap()
        if bg_pixmap.isNull():
            return source_pixmap

        rect = self._bg_preview_rect(source_pixmap.width(), source_pixmap.height())
        bg_layer = QPixmap(source_pixmap.size())
        bg_layer.fill(Qt.GlobalColor.transparent)
        layer_painter = QPainter(bg_layer)
        layer_painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        scaled_bg = bg_pixmap.scaled(
            max(1, int(round(rect.width()))),
            max(1, int(round(rect.height()))),
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        crop_x = max(0, (scaled_bg.width() - int(round(rect.width()))) // 2)
        crop_y = max(0, (scaled_bg.height() - int(round(rect.height()))) // 2)
        piece = scaled_bg.copy(crop_x, crop_y, max(1, int(round(rect.width()))), max(1, int(round(rect.height()))))
        layer_painter.drawPixmap(rect, piece, piece.rect())
        if self._scene_bg_mask_mode == "horizontal":
            layer_painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            layer_painter.drawPixmap(0, 0, self._build_horizontal_alpha_mask(source_pixmap.size(), rect, reveal_above=self._scene_bg_rotation == 180))
        layer_painter.end()

        canvas = source_pixmap.copy()
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._scene_bg_above or self._scene_bg_mask_mode == "horizontal":
            painter.drawPixmap(0, 0, bg_layer)
        painter.end()
        return canvas

    def _build_horizontal_alpha_mask(self, size, rect: QRectF, reveal_above: bool) -> QPixmap:
        mask = QPixmap(size)
        mask.fill(Qt.GlobalColor.transparent)
        painter = QPainter(mask)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._scene_bg_feather_pct <= 0:
            center_y = rect.top() + rect.height() * (self._scene_bg_position_pct / 100.0)
            if reveal_above:
                painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), max(0.0, center_y - rect.top())), QColor(255, 255, 255))
            else:
                painter.fillRect(QRectF(rect.left(), center_y, rect.width(), max(0.0, rect.bottom() - center_y)), QColor(255, 255, 255))
            painter.end()
            return mask
        mask_top, mask_bottom = self._bg_preview_mask_bounds(rect)
        if reveal_above:
            painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), max(0.0, mask_top - rect.top())), QColor(255, 255, 255))
            grad = QLinearGradient(QPointF(0, mask_top), QPointF(0, mask_bottom))
            grad.setColorAt(0.0, QColor(255, 255, 255, 255))
            grad.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.fillRect(QRectF(rect.left(), mask_top, rect.width(), max(1.0, mask_bottom - mask_top)), grad)
        else:
            grad = QLinearGradient(QPointF(0, mask_top), QPointF(0, mask_bottom))
            grad.setColorAt(0.0, QColor(255, 255, 255, 0))
            grad.setColorAt(1.0, QColor(255, 255, 255, 255))
            painter.fillRect(QRectF(rect.left(), mask_top, rect.width(), max(1.0, mask_bottom - mask_top)), grad)
            painter.fillRect(QRectF(rect.left(), mask_bottom, rect.width(), max(0.0, rect.bottom() - mask_bottom)), QColor(255, 255, 255))
        painter.end()
        return mask

    def _schedule_scene_bg_preview(self, source_seconds: float) -> None:
        self._scene_bg_preview_seconds = max(0.0, source_seconds)
        if not self._scene_bg_preview_timer.isActive():
            self._scene_bg_preview_timer.start()

    def _flush_scene_bg_preview(self) -> None:
        if self._scene_bg_preview_seconds is None:
            return
        seconds = self._scene_bg_preview_seconds
        self._scene_bg_preview_seconds = None
        self._update_scene_preview_thumbnail(seconds, True)

    def _refresh_current_scene_bg_preview(self) -> None:
        clip, _seg, local_seconds = self._scene_segment_at_timeline_seconds(self._scene_global_playhead)
        if clip is None:
            self._update_scene_preview_thumbnail(0.0, True)
            return
        self._update_scene_preview_thumbnail(self._scene_absolute_seconds(clip.path, local_seconds), True)

    def _bg_preview_rect(self, width: int, height: int) -> QRectF:
        bounds = self._scene_source_content_rect(width, height)
        x = bounds.left() + bounds.width() * (self._scene_bg_x_pct / 100.0)
        y = bounds.top() + bounds.height() * (self._scene_bg_y_pct / 100.0)
        w = max(16.0, bounds.width() * (self._scene_bg_w_pct / 100.0))
        h = max(16.0, bounds.height() * (self._scene_bg_h_pct / 100.0))
        return QRectF(x, y, min(w, bounds.right() - x), min(h, bounds.bottom() - y))

    def _bg_preview_mask_bounds(self, rect: QRectF) -> tuple[float, float]:
        center_y = rect.top() + rect.height() * (self._scene_bg_position_pct / 100.0)
        feather_px = rect.height() * (self._scene_bg_feather_pct / 100.0) * 0.35
        top = max(rect.top(), center_y - feather_px / 2.0)
        bottom = min(rect.bottom(), center_y + feather_px / 2.0)
        return top, bottom

    def _bg_preview_handles(self, rect: QRectF) -> list[QRectF]:
        size = 8.0
        return [
            QRectF(rect.left() - size / 2, rect.top() - size / 2, size, size),
            QRectF(rect.right() - size / 2, rect.top() - size / 2, size, size),
            QRectF(rect.left() - size / 2, rect.bottom() - size / 2, size, size),
            QRectF(rect.right() - size / 2, rect.bottom() - size / 2, size, size),
        ]

    def _update_scene_preview_thumbnail(self, seconds: float, show: bool) -> None:
        label: QLabel = self._scene_ui["preview_thumb"]
        if not self._scene_thumb_tiles:
            label.setText("Đang chuẩn bị thumbnail preview..." if self._scene_assets_loading else "Không tạo được thumbnail preview")
            label.setPixmap(QPixmap())
            label.show()
            return

        if self._scene_thumb_times:
            index = min(
                range(len(self._scene_thumb_times)),
                key=lambda i: abs(self._scene_thumb_times[i] - seconds),
            )
        else:
            ratio = 0.0 if self._scene_duration <= 0 else min(max(seconds / self._scene_duration, 0.0), 1.0)
            index = min(len(self._scene_thumb_tiles) - 1, int(round(ratio * (len(self._scene_thumb_tiles) - 1))))
        source = self._scene_thumb_tiles[index]
        target_w = max(420, label.width())
        target_h = max(236, label.height())
        bg_signature = (
            self._scene_bg_position_pct,
            self._scene_bg_feather_pct,
            self._scene_bg_rotation,
            self._scene_bg_x_pct,
            self._scene_bg_y_pct,
            self._scene_bg_w_pct,
            self._scene_bg_h_pct,
        ) if self._bg_preview_active() else (0, 0, 0, 0, 0, 0, 0)
        cache_key = (index, target_w, target_h, *bg_signature)
        scaled = self._preview_scaled_cache.get(cache_key)
        if scaled is None:
            pixmap = self._compose_scene_preview_pixmap(source)
            scaled = pixmap.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._preview_scaled_cache[cache_key] = scaled
            if len(self._preview_scaled_cache) > PREVIEW_SCALE_CACHE_LIMIT:
                oldest_key = next(iter(self._preview_scaled_cache))
                self._preview_scaled_cache.pop(oldest_key, None)
        label.setPixmap(scaled)
        label.setText("")
        if show:
            label.show()
            label.raise_()
            if self._bg_preview_active():
                self._scene_ui["bg_overlay"].raise_()
        else:
            label.hide()

    def _on_scene_position_changed(self, position_ms: int) -> None:
        if self._scene_player_uses_timeline_proxy:
            timeline_seconds = min(max(position_ms / 1000.0, 0.0), self._scene_end_seconds())
            source_seconds = timeline_seconds
        else:
            source_seconds = min(max(position_ms / 1000.0, 0.0), self._scene_duration)
        if self._scene_expected_source_seconds is not None:
            expected = self._scene_expected_source_seconds
            if abs(source_seconds - expected) <= 0.08:
                self._scene_expected_source_seconds = None
                self._scene_resume_timer.stop()
                if self._scene_resume_after_seek:
                    self._scene_resume_after_seek = False
                    if self._scene_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                        self._scene_player.play()
            else:
                return
        if (
            self._scene_autoplay_sequence
            and self._scene_showing_split_sources_timeline()
            and not self._scene_player_uses_timeline_proxy
        ):
            current_clip = self._scene_timeline_clip_for_id(self._scene_playing_segment_id)
            current_seg = self._scene_segment_clip_map.get(self._scene_playing_segment_id) if current_clip is not None else None
            if (
                current_clip is not None
                and current_seg is not None
                and self._scene_segment_source(current_seg) == self._scene_source
                and source_seconds >= current_seg.end - 0.04
            ):
                next_global = current_clip.start_offset + current_clip.duration
                if next_global < self._scene_end_seconds() - 0.04:
                    self._play_scene_from_global(next_global)
                    return
        if not self._scene_player_uses_timeline_proxy:
            timeline_seconds = self._scene_timeline_seconds_for_source(self._scene_source, source_seconds)
        self._set_scene_global_playhead(timeline_seconds)
        clip, seg, local_seconds = self._scene_segment_at_timeline_seconds(timeline_seconds)
        if clip is not None:
            self._scene_playing_segment_id = clip.path
            self._scene_ui["overview_timeline"].set_selected_paths({clip.path})
            self._scene_ui["overview_timeline"].set_active_path(clip.path)
        self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
        self._update_scene_time_label(self._scene_global_playhead)
        if clip is not None and self._bg_preview_active():
            self._schedule_scene_bg_preview(self._scene_absolute_seconds(clip.path, local_seconds))
        if (
            clip is not None
            and seg is not None
            and self._scene_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState
            and not self._scene_scrubbing
        ):
            self._update_scene_preview_thumbnail(self._scene_absolute_seconds(clip.path, local_seconds), True)

    def _on_scene_duration_changed(self, duration_ms: int) -> None:
        self._scene_duration = max(self._scene_duration, duration_ms / 1000.0)
        self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
        self._update_scene_time_label(self._scene_global_playhead)

    def _on_scene_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._scene_ui["play_btn"].blockSignals(True)
            self._scene_ui["play_btn"].setChecked(True)
            self._scene_ui["play_btn"].setText("⏸  Pause")
            self._scene_ui["play_btn"].blockSignals(False)
            if self._bg_preview_active():
                self._scene_ui["preview_thumb"].show()
                self._scene_ui["preview_thumb"].raise_()
                self._scene_ui["bg_overlay"].raise_()
                self._refresh_current_scene_bg_preview()
            else:
                self._scene_ui["preview_thumb"].hide()
        else:
            self._scene_ui["play_btn"].blockSignals(True)
            self._scene_ui["play_btn"].setChecked(False)
            self._scene_ui["play_btn"].setText("▶  Play")
            self._scene_ui["play_btn"].blockSignals(False)
            if self._scene_scrubbing and not self._bg_preview_active():
                self._scene_ui["preview_thumb"].hide()
            elif self._bg_preview_active():
                self._refresh_current_scene_bg_preview()
            else:
                if self._scene_player_uses_timeline_proxy:
                    clip, _seg, local_seconds = self._scene_segment_at_timeline_seconds(self._scene_global_playhead)
                    self._update_scene_preview_thumbnail(self._scene_absolute_seconds(clip.path, local_seconds) if clip else 0.0, True)
                else:
                    self._update_scene_preview_thumbnail(self._scene_player.position() / 1000.0, True)
        self._apply_scene_audio_state()

    def _update_scene_time_label(self, current_sec: float) -> None:
        self._scene_ui["time_label"].setText(f"{_fmt_time(current_sec)} / {_fmt_time(self._scene_end_seconds())}")

    def _on_scene_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if status in {
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.BufferingMedia,
        }:
            if self._scene_resume_after_seek and self._scene_expected_source_seconds is not None:
                target_ms = int(self._scene_expected_source_seconds * 1000)
                if abs(self._scene_player.position() - target_ms) > 40:
                    self._scene_player.setPosition(target_ms)
                self._scene_resume_timer.start()
            return
        if status != QMediaPlayer.MediaStatus.EndOfMedia:
            return
        if self._scene_autoplay_sequence and not self._scene_player_uses_timeline_proxy and (
            self._scene_showing_imported_sources_timeline() or self._scene_showing_split_sources_timeline()
        ):
            current_clip = self._scene_timeline_clip_for_id(self._scene_playing_segment_id)
            if current_clip is None:
                current_clip, _current_local = self._clip_for_global_scene_seconds(self._scene_global_playhead)
            if current_clip is not None:
                next_global = current_clip.start_offset + current_clip.duration
                if next_global >= self._scene_end_seconds() - 0.05:
                    next_global = self._scene_end_seconds()
                else:
                    next_clip, _local = self._clip_for_global_scene_seconds(next_global + 0.001)
                    next_source = self._scene_clip_source_path(next_clip.path) if next_clip is not None else ""
                    if next_clip is not None and next_clip.path != current_clip.path and next_source:
                        self._load_scene_source(next_source, start_seconds=next_global, autoplay=True)
                        return
        self._scene_resume_timer.stop()
        self._scene_autoplay_sequence = False
        self._scene_scrubbing = False
        self._scene_scrub_timer.stop()
        self._scene_pending_seek_seconds = None
        self._set_scene_global_playhead(self._scene_end_seconds())
        self._scene_ui["overview_timeline"].set_playhead_seconds(self._scene_global_playhead)
        self._apply_scene_audio_state()

    def _on_scene_error(self, *_args) -> None:
        error_text = " ".join(str(arg) for arg in _args if arg)
        if "aac" in error_text.lower() and not self._scene_muted:
            self._scene_muted = True
            self._apply_scene_audio_state()
        if error_text:
            self._scene_ui["time_label"].setText(f"Lỗi preview: {error_text[:120]}")
        current_source = self._scene_player_source_path
        if current_source and self._is_preview_proxy_cache_path(current_source):
            try:
                os.remove(current_source)
            except OSError:
                pass
            if current_source == self._scene_preview_proxy_path:
                self._scene_preview_proxy_path = ""
                self._scene_preview_signature = ""
            self._scene_player_source_path = ""
            self._scene_player_uses_timeline_proxy = False
            self._scene_player.stop()
            self._scene_player.setSource(QUrl())
            self._schedule_scene_proxy_prebuild()

    def _start_scene_export(self) -> None:
        ui = self._scene_ui
        out_dir = ui["dir_picker"].path()
        if not self._validate_start(out_dir):
            return
        if not self._scene_source or not os.path.isfile(self._scene_source):
            QMessageBox.warning(self, "Thiếu video", "Chưa chọn video nguồn để cắt cảnh.")
            return
        if not self._scene_segments:
            QMessageBox.warning(self, "Thiếu đoạn", "Chưa có cảnh nào để ghép.")
            return
        if self._scene_bg_enabled and (not self._scene_bg_path or not os.path.isfile(self._scene_bg_path)):
            QMessageBox.warning(self, "Thiếu ảnh nền", "Hãy chọn file ảnh nền hợp lệ hoặc tắt Ảnh nền.")
            return

        voice_path = self._scene_voice_map.get(self._scene_source, "").strip()
        if voice_path and not os.path.isfile(voice_path):
            QMessageBox.warning(self, "Thiếu voice", "File voice gán cho video nguồn hiện tại không còn tồn tại.")
            return

        export_all = bool(ui.get("export_all_checkbox") and ui["export_all_checkbox"].isChecked())
        target_sources = self._scene_export_sources(export_all)
        if not target_sources:
            QMessageBox.warning(self, "Thiáº¿u video", "KhĂ´ng cĂ³ video nĂ o há»£p lá»‡ Ä‘á»ƒ xuáº¥t.")
            return
        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        suffix = ui["suffix"].text().strip() or "_scene_shuffle"
        txt_enabled = bool(ui.get("txt_checkbox") and ui["txt_checkbox"].isChecked())
        tasks: list[FFmpegTask] = []
        notes: list[str] = []
        for source_path in target_sources:
            task, task_notes, error_text = self._build_scene_export_task(
                source_path,
                ffmpeg,
                out_dir,
                suffix,
                ui["crf"].value(),
                ui["preset"].currentText(),
                txt_enabled,
            )
            if error_text:
                QMessageBox.warning(self, "KhĂ´ng thá»ƒ xuáº¥t", error_text)
                return
            if task is not None:
                tasks.append(task)
            notes.extend(task_notes)
        if not tasks:
            QMessageBox.warning(self, "KhĂ´ng cĂ³ task", "KhĂ´ng táº¡o Ä‘Æ°á»£c video xuáº¥t nĂ o.")
            return
        self._run_worker(tasks, out_dir, ui)
        for line in notes:
            self._on_log_line(line)

    def _scene_export_sources(self, export_all: bool) -> list[str]:
        if not export_all:
            return [self._scene_source] if self._scene_source else []
        seen: set[str] = set()
        ordered: list[str] = []
        for path in self._media_panel.files():
            if path in seen:
                continue
            seen.add(path)
            if self._is_valid_video_file(path):
                ordered.append(path)
        return ordered

    def _scene_segments_for_export(self, source_path: str) -> list[SceneSegment]:
        if source_path == self._scene_source and self._scene_segments:
            return self._snapshot_scene_segments()
        saved_segments = self._scene_segments_by_source.get(source_path)
        if saved_segments:
            return [
                SceneSegment(seg.start, seg.end, seg.original_index, seg.source_path or source_path)
                for seg in saved_segments
            ]
        duration = float(self._probe_media(source_path).get("duration", 0.0) or 0.0)
        if duration <= 0:
            return []
        return [SceneSegment(0.0, duration, 0, source_path)]

    def _build_scene_export_task(
        self,
        source_path: str,
        ffmpeg: str,
        out_dir: str,
        suffix: str,
        crf: int,
        preset: str,
        txt_enabled: bool,
    ) -> tuple[Optional[FFmpegTask], list[str], str]:
        if not source_path or not os.path.isfile(source_path):
            return None, [], "Có video nguồn không còn tồn tại trên ổ đĩa."
        segments = self._scene_segments_for_export(source_path)
        if not segments:
            return None, [], f"{Path(source_path).name}: chưa có cảnh hợp lệ để xuất."
        voice_path = self._scene_voice_map.get(source_path, "").strip()
        if voice_path and not os.path.isfile(voice_path):
            return None, [], f"{Path(source_path).name}: file voice đã gán không còn tồn tại."
        out_path = unique_output_path(out_dir, Path(source_path).stem, suffix, Path(source_path).suffix)
        marker_path = os.path.splitext(out_path)[0] + ".txt"
        cmd, export_duration, notes = self._scene_concat_cmd(
            ffmpeg,
            source_path,
            segments,
            crf,
            preset,
            voice_path,
        )
        cmd.append(out_path)
        if txt_enabled:
            self._write_scene_timeline_txt(segments, marker_path)
        task = FFmpegTask(
            cmd=cmd,
            input_path=source_path,
            output_path=out_path,
            duration=export_duration,
            label=os.path.basename(out_path),
        )
        prefix = f"[{Path(source_path).name}] "
        return task, [prefix + line for line in notes], ""

    def _scene_concat_cmd(
        self,
        ffmpeg: str,
        source: str,
        segments: list[SceneSegment],
        crf: int,
        preset: str,
        voice_path: str = "",
    ) -> tuple[list[str], float, list[str]]:
        bg_enabled = (
            self._scene_bg_enabled
            and bool(self._scene_bg_path)
            and os.path.isfile(self._scene_bg_path)
            and (self._scene_bg_above or self._scene_bg_mask_mode == "horizontal")
        )
        total_duration = sum(seg.duration for seg in segments)
        source_has_audio = bool(self._probe_media(source).get("has_audio", False))
        notes: list[str] = []
        parts: list[str] = []
        if voice_path:
            voice_duration = float(self._probe_media(voice_path).get("duration", 0.0) or 0.0)
            if voice_duration > 0:
                speed_profile, effective_duration = self._build_scene_speed_profile(segments, voice_duration, f"{source}|{voice_path}")
                for idx, (seg, speed) in enumerate(zip(segments, speed_profile)):
                    parts.append(
                        f"[0:v]trim=start={seg.start:.3f}:end={seg.end:.3f},setpts=(PTS-STARTPTS)/{speed:.6f}[v{idx}]"
                    )
                    if source_has_audio and self._scene_keep_original_audio_with_voice:
                        parts.append(
                            f"[0:a]atrim=start={seg.start:.3f}:end={seg.end:.3f},asetpts=PTS-STARTPTS,"
                            f"{_scene_atempo_filter(speed)}[amix{idx}]"
                        )
                concat_inputs = "".join(f"[v{idx}]" for idx in range(len(segments)))
                parts.append(f"{concat_inputs}concat=n={len(segments)}:v=1:a=0[vcat]")
                final_video = "[vcat]"
                if abs(effective_duration - voice_duration) > 0.03:
                    if effective_duration < voice_duration:
                        pad_duration = voice_duration - effective_duration
                        parts.append(f"{final_video}tpad=stop_mode=clone:stop_duration={pad_duration:.3f}[vvoice]")
                        final_video = "[vvoice]"
                        notes.append(
                            f"⚠ Voice dài hơn mức co giãn tối đa, app giữ khung cuối thêm {pad_duration:.3f}s để khớp voice."
                        )
                    else:
                        parts.append(f"{final_video}trim=duration={voice_duration:.3f},setpts=PTS-STARTPTS[vvoice]")
                        final_video = "[vvoice]"
                        notes.append(
                            "⚠ Voice ngắn hơn mức tăng tốc tối đa, app cắt bớt đuôi video sau khi đã tăng tốc trong giới hạn."
                        )
                notes.append(
                    f"Voice: {Path(voice_path).name} • thời lượng {_fmt_time(voice_duration)} • video gốc {_fmt_time(total_duration)}"
                )
                notes.append(
                    f"Tự động co hoặc giãn {len(speed_profile)} cảnh trong khoảng {SCENE_MIN_SPEED:.1f}x - {SCENE_MAX_SPEED:.1f}x."
                )
                parts.append(f"[1:a]atrim=start=0:end={voice_duration:.3f},asetpts=PTS-STARTPTS[avoice]")
                if source_has_audio and self._scene_keep_original_audio_with_voice:
                    audio_inputs = "".join(f"[amix{idx}]" for idx in range(len(segments)))
                    parts.append(f"{audio_inputs}concat=n={len(segments)}:v=0:a=1[aorig]")
                    parts.append("[aorig][avoice]amix=inputs=2:duration=first:dropout_transition=2[aout]")
                    notes.append("Giữ thêm âm gốc: bật.")
                else:
                    parts.append("[avoice]anull[aout]")
                    notes.append("Giữ thêm âm gốc: tắt.")
                return (
                    self._scene_export_cmd(
                        ffmpeg,
                        source,
                        voice_path,
                        ";".join(parts),
                        final_video,
                        "[aout]",
                        crf,
                        preset,
                        bg_enabled,
                    ),
                    voice_duration,
                    notes,
                )
        if source_has_audio:
            for idx, seg in enumerate(segments):
                parts.append(
                    f"[0:v]trim=start={seg.start:.3f}:end={seg.end:.3f},setpts=PTS-STARTPTS[v{idx}]"
                )
                parts.append(
                    f"[0:a]atrim=start={seg.start:.3f}:end={seg.end:.3f},asetpts=PTS-STARTPTS[a{idx}]"
                )
            concat_inputs = "".join(f"[v{idx}][a{idx}]" for idx in range(len(segments)))
            parts.append(f"{concat_inputs}concat=n={len(segments)}:v=1:a=1[vcat][aout]")
            return (
                self._scene_export_cmd(ffmpeg, source, "", ";".join(parts), "[vcat]", "[aout]", crf, preset, bg_enabled),
                total_duration,
                notes,
            )

        for idx, seg in enumerate(segments):
            parts.append(
                f"[0:v]trim=start={seg.start:.3f}:end={seg.end:.3f},setpts=PTS-STARTPTS[v{idx}]"
            )
        concat_inputs = "".join(f"[v{idx}]" for idx in range(len(segments)))
        parts.append(f"{concat_inputs}concat=n={len(segments)}:v=1:a=0[vcat]")
        return (
            self._scene_export_cmd(ffmpeg, source, "", ";".join(parts), "[vcat]", "", crf, preset, bg_enabled),
            total_duration,
            notes,
        )

    def _build_scene_speed_profile(
        self,
        segments: list[SceneSegment],
        target_duration: float,
        seed_text: str,
    ) -> tuple[list[float], float]:
        durations = [max(0.001, seg.duration) for seg in segments]
        total_duration = sum(durations)
        min_total = sum(duration / SCENE_MAX_SPEED for duration in durations)
        max_total = sum(duration / SCENE_MIN_SPEED for duration in durations)
        effective_duration = min(max(target_duration, min_total), max_total)
        base_ratio = effective_duration / max(total_duration, 0.001)
        targets = [duration * base_ratio for duration in durations]
        min_targets = [duration / SCENE_MAX_SPEED for duration in durations]
        max_targets = [duration / SCENE_MIN_SPEED for duration in durations]

        rng_seed = int(hashlib.md5(seed_text.encode("utf-8")).hexdigest()[:8], 16)
        rng = random.Random(rng_seed)
        if len(targets) >= 2:
            for _ in range(max(24, len(targets) * 20)):
                i, j = rng.sample(range(len(targets)), 2)
                src, dst = (i, j) if rng.random() < 0.5 else (j, i)
                can_give = max(0.0, targets[src] - min_targets[src])
                can_take = max(0.0, max_targets[dst] - targets[dst])
                room = min(can_give, can_take)
                if room <= 0.001:
                    continue
                delta = min(room, rng.uniform(0.005, max(0.005, room * 0.55)))
                targets[src] -= delta
                targets[dst] += delta

        diff = effective_duration - sum(targets)
        if abs(diff) > 0.0005:
            order = list(range(len(targets)))
            rng.shuffle(order)
            for index in order:
                if diff > 0:
                    delta = min(max_targets[index] - targets[index], diff)
                else:
                    delta = -min(targets[index] - min_targets[index], -diff)
                if abs(delta) <= 0.0001:
                    continue
                targets[index] += delta
                diff -= delta
                if abs(diff) <= 0.0005:
                    break

        speeds = [
            min(SCENE_MAX_SPEED, max(SCENE_MIN_SPEED, durations[index] / max(targets[index], 0.001)))
            for index in range(len(durations))
        ]
        actual_duration = sum(durations[index] / speeds[index] for index in range(len(durations)))
        return speeds, actual_duration

    def _write_scene_timeline_txt(self, segments: list[SceneSegment], txt_path: str) -> None:
        total_duration = 0.0
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write("# Timeline markers for scene shuffle export\n")
            fh.write(f"# source={self._scene_source}\n")
            for index, seg in enumerate(segments, 1):
                start = total_duration
                end = total_duration + seg.duration
                fh.write(
                    f"# {index:02d} | source_start={_fmt_time(seg.start)} | source_end={_fmt_time(seg.end)}\n"
                )
                fh.write(
                    f"start={_fmt_time(start)},end={_fmt_time(end)},name=scene_{index:02d},"
                    f"source_start={_fmt_time(seg.start)},source_end={_fmt_time(seg.end)}\n"
                )
                total_duration = end

    def _refresh_recut_summary(self) -> None:
        if not hasattr(self, "_recut_ui"):
            return
        video_path = self._recut_ui["video_picker"].path()
        txt_path = self._recut_ui["txt_picker"].path()
        if not video_path and not txt_path:
            self._recut_ui["files_label"].setText("Chọn 1 video dài và 1 file .txt để bắt đầu.")
            return
        if not os.path.isfile(video_path) or not os.path.isfile(txt_path):
            self._recut_ui["files_label"].setText("Thiếu video dài hoặc file .txt hợp lệ.")
            return
        segments, errors = parse_cut_txt(txt_path)
        valid_count = len(segments)
        info = self._probe_media(video_path)
        duration = float(info.get("duration", 0.0) or 0.0)
        suffix = f" • {len(errors)} dòng lỗi" if errors else ""
        self._recut_ui["files_label"].setText(
            f"Video dài: {_fmt_time(duration)} • {valid_count} mốc hợp lệ{suffix}"
        )

    def _start_recut_from_txt(self) -> None:
        ui = self._recut_ui
        out_dir = ui["dir_picker"].path()
        if self._worker and self._worker.isRunning():
            QMessageBox.warning(self, "Đang chạy", "Hãy dừng tiến trình hiện tại trước.")
            return
        if not out_dir:
            QMessageBox.warning(self, "Thiếu", "Chưa chọn thư mục xuất.")
            return
        video_path = ui["video_picker"].path()
        txt_path = ui["txt_picker"].path()
        if not os.path.isfile(video_path):
            QMessageBox.warning(self, "Thiếu video", "Chưa chọn video dài hợp lệ.")
            return
        if not os.path.isfile(txt_path):
            QMessageBox.warning(self, "Thiếu TXT", "Chưa chọn file .txt hợp lệ.")
            return
        os.makedirs(out_dir, exist_ok=True)

        parsed_segments, parse_errors = parse_cut_txt(txt_path)
        segments: list[dict[str, object]] = []
        for index, item in enumerate(parsed_segments, 1):
            start_sec = _parse_timecode(str(item.get("start", "0")))
            end_sec = _parse_timecode(str(item.get("end", "0")))
            if end_sec <= start_sec:
                parse_errors.append(f"Dòng hợp lệ {index}: end phải lớn hơn start.")
                continue
            segments.append(
                {
                    "index": index,
                    "name": item.get("name") or f"scene_{index:02d}",
                    "start": start_sec,
                    "end": end_sec,
                }
            )
        if not segments:
            QMessageBox.warning(self, "TXT không hợp lệ", "Không đọc được mốc thời gian hợp lệ nào từ file .txt.")
            return

        info = self._probe_media(video_path)
        duration = float(info.get("duration", 0.0) or 0.0)
        has_audio = bool(info.get("has_audio", False))
        if duration <= 0:
            QMessageBox.warning(self, "Không đọc được video", "Không lấy được thời lượng video dài để cắt.")
            return

        txt_duration = max(float(item["end"]) for item in segments)
        if txt_duration <= 0:
            QMessageBox.warning(self, "TXT không hợp lệ", "Tổng thời lượng trong file .txt không hợp lệ.")
            return

        scale_ratio = 1.0
        mismatch = duration - txt_duration
        mismatch_tol = max(TIMELINE_TXT_MISMATCH_TOLERANCE, txt_duration * 0.002)
        if abs(mismatch) > mismatch_tol:
            scale_ratio = duration / txt_duration

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        suffix = ui["suffix"].text().strip() or "_recut_split"
        tasks: list[FFmpegTask] = []
        notes: list[str] = []
        if parse_errors:
            notes.extend(f"⚠️ {text}" for text in parse_errors)
        notes.append(f"TXT duration: {_fmt_time(txt_duration)} | Video duration: {_fmt_time(duration)}")
        if scale_ratio != 1.0:
            notes.append(
                f"⚠️ Tổng thời lượng lệch {mismatch:+.3f}s, áp hệ số co/giãn timeline {scale_ratio:.6f} để khớp video dài."
            )

        for pos, item in enumerate(segments, 1):
            start_sec = float(item["start"]) * scale_ratio
            end_sec = float(item["end"]) * scale_ratio
            if pos == len(segments):
                end_sec = duration
            start_sec = min(max(0.0, start_sec), duration)
            end_sec = min(max(0.0, end_sec), duration)
            if end_sec - start_sec < 0.04:
                notes.append(f"⚠️ Bỏ qua đoạn {pos:02d} vì thời lượng sau hiệu chỉnh quá ngắn.")
                continue
            stem = f"{Path(video_path).stem}_{pos:03d}_{_safe_name(str(item['name']))}"
            out_path = unique_output_path(out_dir, stem, suffix, ".mp4")
            cmd = self._recut_segment_cmd(
                ffmpeg,
                video_path,
                start_sec,
                end_sec,
                has_audio,
                ui["crf"].value(),
                ui["preset"].currentText(),
                out_path,
            )
            tasks.append(
                FFmpegTask(
                    cmd=cmd,
                    input_path=video_path,
                    output_path=out_path,
                    duration=end_sec - start_sec,
                    label=Path(out_path).name,
                )
            )

        if not tasks:
            QMessageBox.warning(self, "Không tạo được task", "Không có đoạn hợp lệ nào để xuất.")
            return

        self._run_worker(tasks, out_dir, ui)
        for line in notes:
            self._on_log_line(line)

    def _recut_segment_cmd(
        self,
        ffmpeg: str,
        source: str,
        start_sec: float,
        end_sec: float,
        has_audio: bool,
        crf: int,
        preset: str,
        out_path: str,
    ) -> list[str]:
        parts = [f"[0:v]trim=start={start_sec:.3f}:end={end_sec:.3f},setpts=PTS-STARTPTS[vout]"]
        if has_audio:
            parts.append(f"[0:a]atrim=start={start_sec:.3f}:end={end_sec:.3f},asetpts=PTS-STARTPTS[aout]")
        cmd = [
            ffmpeg,
            "-y",
            "-fflags",
            "+discardcorrupt",
            "-err_detect",
            "ignore_err",
            "-i",
            source,
            "-filter_complex",
            ";".join(parts),
            "-map",
            "[vout]",
        ]
        if has_audio:
            cmd.extend(["-map", "[aout]", "-c:a", "aac"])
        else:
            cmd.append("-an")
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-crf",
                str(crf),
                "-preset",
                preset,
                "-movflags",
                "+faststart",
                out_path,
            ]
        )
        return cmd

    def _scene_export_cmd(
        self,
        ffmpeg: str,
        source: str,
        voice_path: str,
        base_filter: str,
        video_label: str,
        audio_label: str,
        crf: int,
        preset: str,
        bg_enabled: bool,
    ) -> list[str]:
        filter_complex = base_filter
        inputs = [ffmpeg, "-y", "-fflags", "+discardcorrupt", "-err_detect", "ignore_err", "-i", source]
        if voice_path:
            inputs.extend(["-i", voice_path])
        final_video = "[vout]"
        if bg_enabled:
            inputs.extend(["-loop", "1", "-i", self._scene_bg_path])
            filter_complex += ";" + self._scene_bg_filter(video_label, 2 if voice_path else 1)
        else:
            filter_complex += f";{video_label}format=yuv420p[vout]"
        cmd = [
            *inputs,
            "-filter_complex",
            filter_complex,
            "-map",
            final_video,
        ]
        if audio_label:
            cmd.extend(["-map", audio_label, "-c:a", "aac"])
        else:
            cmd.append("-an")
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-crf",
                str(crf),
                "-preset",
                preset,
                "-movflags",
                "+faststart",
            ]
        )
        return cmd

    def _scene_bg_filter(self, video_label: str, bg_input_index: int = 1) -> str:
        width_pct = max(0.05, min(self._scene_bg_w_pct / 100.0, 1.0))
        height_pct = max(0.05, min(self._scene_bg_h_pct / 100.0, 1.0))
        x_pct = min(max(self._scene_bg_x_pct / 100.0, 0.0), 1.0)
        y_pct = min(max(self._scene_bg_y_pct / 100.0, 0.0), 1.0)
        start = max(0.0, self._scene_bg_start)
        end = max(start + 0.05, self._scene_bg_end if self._scene_bg_end > 0 else self._scene_end_seconds())
        prep = f"[{bg_input_index}:v]{video_label}scale2ref=w=main_w*{width_pct:.4f}:h=main_h*{height_pct:.4f}[bg][vbase]"
        if self._scene_bg_mask_mode == "horizontal":
            alpha_expr = self._scene_bg_alpha_expr()
            prep += f";[bg]format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='{alpha_expr}'[bgmask]"
        else:
            prep += ";[bg]format=rgba[bgmask]"
        return (
            prep
            + f";[vbase][bgmask]overlay=x=main_w*{x_pct:.4f}:y=main_h*{y_pct:.4f}:enable='between(t\\,{start:.3f}\\,{end:.3f})',format=yuv420p[vout]"
        )

    def _scene_bg_alpha_expr(self) -> str:
        if self._scene_bg_mask_mode != "horizontal":
            return "255"
        position = min(max(self._scene_bg_position_pct, 0), 100) / 100.0
        feather = min(max(self._scene_bg_feather_pct, 0), 100) / 100.0
        center = f"(H*{position:.4f})"
        feather_span = max(0.0, feather * 0.35)
        if feather_span <= 0.0001:
            if self._scene_bg_rotation == 180:
                return f"if(lte(Y\\,{center})\\,255\\,0)"
            return f"if(gte(Y\\,{center})\\,255\\,0)"
        half = feather_span / 2.0
        start = f"(H*{max(0.0, position - half):.4f})"
        end = f"(H*{min(1.0, position + half):.4f})"
        if self._scene_bg_rotation == 180:
            return f"if(lte(Y\\,{start})\\,255\\,if(gte(Y\\,{end})\\,0\\,255*({end}-Y)/max(1\\,({end}-{start}))))"
        return f"if(lte(Y\\,{start})\\,0\\,if(gte(Y\\,{end})\\,255\\,255*(Y-{start})/max(1\\,({end}-{start}))))"

    def _smart_shuffle(self, items: list, index_getter) -> list:
        if len(items) <= 2:
            return list(reversed(items)) if len(items) == 2 else list(items)
        original = list(items)
        best = list(items)
        best_score = 10**9
        for _ in range(200):
            candidate = list(items)
            random.shuffle(candidate)
            score = 0
            for idx, item in enumerate(candidate):
                original_index = index_getter(item)
                if idx == original_index:
                    score += 3
                if idx > 0 and abs(index_getter(candidate[idx - 1]) - original_index) <= 1:
                    score += 4
            if score < best_score:
                best = candidate
                best_score = score
            if score == 0:
                return candidate
        if best_score == 10**9:
            return list(reversed(original))
        return best

    def _validate_start(self, out_dir: str) -> bool:
        if self._worker and self._worker.isRunning():
            QMessageBox.warning(self, "Đang chạy", "Hãy dừng tiến trình hiện tại trước.")
            return False
        if not out_dir:
            QMessageBox.warning(self, "Thiếu", "Chưa chọn thư mục xuất.")
            return False
        if not self._imported_files:
            QMessageBox.warning(self, "Thiếu", "Chưa import video nào.")
            return False
        os.makedirs(out_dir, exist_ok=True)
        return True

    def _run_worker(self, tasks: list[FFmpegTask], out_dir: str, ui: Dict[str, object]) -> None:
        if not tasks:
            QMessageBox.warning(self, "Lỗi", "Không tạo được task nào.")
            return
        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        self._output_dir = out_dir
        self._active_ui = ui
        ui["progress"].reset()
        ui["log"].clear_log()
        ui["controls"].set_running(True)

        self._worker = FFmpegWorker(tasks, ffmpeg)
        self._worker.overall_progress.connect(self._on_overall_progress)
        self._worker.file_progress.connect(self._on_file_progress)
        self._worker.log_line.connect(self._on_log_line)
        self._worker.task_started.connect(self._on_task_started)
        self._worker.all_finished.connect(self._on_done)
        self._worker.start()

    def _write_edit_settings(self) -> None:
        values: dict[str, object] = {
            "edit_video.imported_files": [path for path in self._imported_files if os.path.isfile(path)],
            "edit_video.concat_suffix": self._concat_ui["suffix"].text(),
            "edit_video.concat_crf": self._concat_ui["crf"].value(),
            "edit_video.concat_preset": self._concat_ui["preset"].currentText(),
            "edit_video.scene_suffix": self._scene_ui["suffix"].text(),
            "edit_video.scene_crf": self._scene_ui["crf"].value(),
            "edit_video.scene_preset": self._scene_ui["preset"].currentText(),
            "edit_video.scene_export_all": bool(self._scene_ui.get("export_all_checkbox") and self._scene_ui["export_all_checkbox"].isChecked()),
            "edit_video.scene_source": self._scene_ui["source_combo"].currentData() or "",
            "edit_video.scene_voice_map": {
                path: voice
                for path, voice in self._scene_voice_map.items()
                if path in self._imported_files and isinstance(voice, str) and voice.strip()
            },
            "edit_video.scene_keep_original_audio_with_voice": self._scene_keep_original_audio_with_voice,
            "edit_video.scene_muted": self._scene_muted,
            "edit_video.scene_detect_threshold": self._scene_ui["detect_threshold"].value(),
            "edit_video.scene_min_ms": self._scene_ui["min_scene_ms"].value(),
            "edit_video.scene_bg_enabled": self._scene_bg_enabled,
            "edit_video.scene_bg_path": self._scene_bg_path,
            "edit_video.scene_bg_above": self._scene_bg_above,
            "edit_video.scene_bg_mask_mode": self._scene_bg_mask_mode,
            "edit_video.scene_bg_rotation": self._scene_bg_rotation,
            "edit_video.scene_bg_position_pct": self._scene_bg_position_pct,
            "edit_video.scene_bg_feather_pct": self._scene_bg_feather_pct,
            "edit_video.scene_bg_x_pct": self._scene_bg_x_pct,
            "edit_video.scene_bg_y_pct": self._scene_bg_y_pct,
            "edit_video.scene_bg_w_pct": self._scene_bg_w_pct,
            "edit_video.scene_bg_h_pct": self._scene_bg_h_pct,
            "edit_video.scene_bg_start": round(self._scene_bg_start, 3),
            "edit_video.scene_bg_end": round(self._scene_bg_end, 3),
            "edit_video.recut_suffix": self._recut_ui["suffix"].text(),
            "edit_video.recut_crf": self._recut_ui["crf"].value(),
            "edit_video.recut_preset": self._recut_ui["preset"].currentText(),
            "edit_video.recut_video_path": self._recut_ui["video_picker"].path(),
            "edit_video.recut_txt_path": self._recut_ui["txt_picker"].path(),
        }
        if hasattr(self, "_tabs"):
            values["edit_video.active_tab"] = self._tabs.currentIndex()
        if "group_size" in self._concat_ui:
            values["edit_video.group_size"] = self._concat_ui["group_size"].value()
        if self._concat_ui.get("txt_checkbox") is not None:
            values["edit_video.concat_export_txt"] = self._concat_ui["txt_checkbox"].isChecked()
        if self._scene_ui.get("txt_checkbox") is not None:
            values["edit_video.scene_export_txt"] = self._scene_ui["txt_checkbox"].isChecked()
        if self._concat_ui["dir_picker"].path():
            values["export.output_dir"] = self._concat_ui["dir_picker"].path()
        elif self._scene_ui["dir_picker"].path():
            values["export.output_dir"] = self._scene_ui["dir_picker"].path()
        elif self._recut_ui["dir_picker"].path():
            values["export.output_dir"] = self._recut_ui["dir_picker"].path()
        self._settings.set_many(values)

    def _on_overall_progress(self, pct: int) -> None:
        if self._active_ui:
            self._active_ui["progress"].set_overall(pct)

    def _on_file_progress(self, pct: int) -> None:
        if self._active_ui:
            self._active_ui["progress"].set_file(pct)

    def _on_log_line(self, text: str) -> None:
        if self._active_ui:
            self._active_ui["log"].append_line(text)

    def _on_task_started(self, label: str) -> None:
        if self._active_ui:
            self._active_ui["progress"].set_status(f"Đang: {label}")

    def _stop(self) -> None:
        if self._worker:
            self._worker.request_stop()
        self._cancel_auto_split_scene()

    def _on_done(self) -> None:
        if self._active_ui:
            self._active_ui["controls"].set_running(False)
            self._active_ui["progress"].set_status("✅  Hoàn thành!")
        for path in self._temp_paths:
            try:
                os.remove(path)
            except OSError:
                pass
        self._temp_paths.clear()
        self._flush_edit_settings()

    def _open_folder(self, path: str) -> None:
        target = path or self._output_dir
        if target and os.path.isdir(target):
            os.startfile(target) if os.name == "nt" else os.system(f'xdg-open "{target}"')

    def _load_settings(self) -> None:
        self._suspend_settings_save = True
        out = self._settings.get("export.output_dir", "")
        if out:
            self._concat_ui["dir_picker"].set_path(out)
            self._scene_ui["dir_picker"].set_path(out)
            self._recut_ui["dir_picker"].set_path(out)
        if "group_size" in self._concat_ui:
            self._concat_ui["group_size"].setValue(self._settings.get("edit_video.group_size", 4))
        self._concat_ui["suffix"].setText(self._settings.get("edit_video.concat_suffix", "_timeline_join"))
        self._concat_ui["crf"].setValue(self._settings.get("edit_video.concat_crf", 23))
        self._concat_ui["preset"].setCurrentText(self._settings.get("edit_video.concat_preset", "fast"))
        if self._concat_ui.get("txt_checkbox") is not None:
            self._concat_ui["txt_checkbox"].setChecked(bool(self._settings.get("edit_video.concat_export_txt", True)))
        self._scene_ui["suffix"].setText(self._settings.get("edit_video.scene_suffix", "_scene_shuffle"))
        self._scene_ui["crf"].setValue(self._settings.get("edit_video.scene_crf", 23))
        self._scene_ui["preset"].setCurrentText(self._settings.get("edit_video.scene_preset", "fast"))
        if self._scene_ui.get("export_all_checkbox") is not None:
            self._scene_ui["export_all_checkbox"].setChecked(bool(self._settings.get("edit_video.scene_export_all", True)))
        if self._scene_ui.get("txt_checkbox") is not None:
            self._scene_ui["txt_checkbox"].setChecked(bool(self._settings.get("edit_video.scene_export_txt", True)))
        self._recut_ui["suffix"].setText(self._settings.get("edit_video.recut_suffix", "_recut_split"))
        self._recut_ui["crf"].setValue(self._settings.get("edit_video.recut_crf", 23))
        self._recut_ui["preset"].setCurrentText(self._settings.get("edit_video.recut_preset", "fast"))
        self._recut_ui["video_picker"].set_path(self._settings.get("edit_video.recut_video_path", ""))
        self._recut_ui["txt_picker"].set_path(self._settings.get("edit_video.recut_txt_path", ""))
        self._refresh_recut_summary()
        self._scene_ui["detect_threshold"].setValue(self._settings.get("edit_video.scene_detect_threshold", 35))
        self._scene_ui["min_scene_ms"].setValue(self._settings.get("edit_video.scene_min_ms", 500))
        self._scene_bg_enabled = bool(self._settings.get("edit_video.scene_bg_enabled", False))
        self._scene_bg_path = self._settings.get("edit_video.scene_bg_path", "")
        self._scene_bg_above = bool(self._settings.get("edit_video.scene_bg_above", True))
        self._scene_bg_mask_mode = self._settings.get("edit_video.scene_bg_mask_mode", "none")
        self._scene_bg_rotation = int(self._settings.get("edit_video.scene_bg_rotation", 0))
        self._scene_bg_position_pct = int(self._settings.get("edit_video.scene_bg_position_pct", 70))
        self._scene_bg_feather_pct = int(self._settings.get("edit_video.scene_bg_feather_pct", 0))
        self._scene_bg_x_pct = int(self._settings.get("edit_video.scene_bg_x_pct", 25))
        self._scene_bg_y_pct = int(self._settings.get("edit_video.scene_bg_y_pct", 25))
        self._scene_bg_w_pct = int(self._settings.get("edit_video.scene_bg_w_pct", 50))
        self._scene_bg_h_pct = int(self._settings.get("edit_video.scene_bg_h_pct", 50))
        self._scene_bg_start = float(self._settings.get("edit_video.scene_bg_start", 0.0) or 0.0)
        self._scene_bg_end = float(self._settings.get("edit_video.scene_bg_end", 0.0) or 0.0)
        if not ENABLE_SCENE_BG_TOOLS:
            self._scene_bg_enabled = False
            self._scene_bg_path = ""
        self._scene_ui["bg_toggle_btn"].setChecked(self._scene_bg_enabled)
        self._scene_ui["bg_panel"].setVisible(self._scene_bg_enabled)
        self._scene_ui["bg_picker"].set_path(self._scene_bg_path)
        mask_idx = self._scene_ui["bg_mask_mode"].findData(self._scene_bg_mask_mode)
        self._scene_ui["bg_mask_mode"].setCurrentIndex(max(0, mask_idx))
        bg_idx = self._scene_ui["bg_rotation"].findData(self._scene_bg_rotation)
        self._scene_ui["bg_rotation"].setCurrentIndex(max(0, bg_idx))
        self._scene_ui["bg_position"].setValue(self._scene_bg_position_pct)
        self._scene_ui["bg_feather"].setValue(self._scene_bg_feather_pct)
        self._sync_scene_bg_ui()
        saved_voice_map = self._settings.get("edit_video.scene_voice_map", {})
        if isinstance(saved_voice_map, dict):
            self._scene_voice_map = {
                str(video_path): str(voice_path)
                for video_path, voice_path in saved_voice_map.items()
                if isinstance(video_path, str) and isinstance(voice_path, str) and voice_path.strip()
            }
        else:
            self._scene_voice_map = {}
        self._scene_keep_original_audio_with_voice = bool(
            self._settings.get("edit_video.scene_keep_original_audio_with_voice", False)
        )
        self._scene_muted = bool(self._settings.get("edit_video.scene_muted", False))
        self._refresh_scene_voice_ui()
        self._apply_scene_audio_state()
        saved_files = [
            path
            for path in self._settings.get("edit_video.imported_files", [])
            if isinstance(path, str) and Path(path).suffix.lower() in VIDEO_EXTS
        ]
        active_tab = int(self._settings.get("edit_video.active_tab", 0) or 0)
        self._suspend_settings_save = False
        if saved_files:
            self._media_panel.load_files_direct(saved_files, emit_signal=False)
            self.set_files(saved_files)
        if hasattr(self, "_tabs"):
            self._tabs.setCurrentIndex(max(0, min(active_tab, self._tabs.count() - 1)))

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._shutdown_background_workers()
        self._flush_edit_settings()
        super().closeEvent(event)
