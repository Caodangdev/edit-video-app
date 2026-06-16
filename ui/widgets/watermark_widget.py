"""
Animated watermark UI and FFmpeg command builder.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.ffmpeg_worker import FFmpegTask, FFmpegWorker
from core.settings_manager import SettingsManager
from core.video_utils import (
    DEFAULT_WATERMARK_MODE,
    VIDEO_EXTS,
    WATERMARK_MOTION_MODES,
    escape_drawtext,
    motion_phases,
    normalize_watermark_mode,
    probe,
    spaced_text_variant,
    unique_output_path,
)
from ui.widgets.common import (
    Card,
    DirPicker,
    ExportControls,
    LogBox,
    MediaInputPanel,
    ProgressSection,
    form_row,
    h_separator,
    layout_row,
    make_btn,
    make_scroll_page,
)


MOTION_MODE_HELP = {
    "classic": "Ngẫu nhiên hiện tại: sin/cos mềm, mỗi video có phase riêng.",
    "lissajous": "Lissajous: dao động vuông góc với tần số lệch nhau, quỹ đạo rất khó đoán.",
    "brown": "Bụi Brown: tách watermark thành nhiều hạt nhỏ, mỗi hạt tự dao động độc lập.",
    "pulse_rotate": "Hô hấp + xoay: watermark phóng/thu nhẹ, dao động opacity và xoay theo chu kỳ.",
    "morph": "Biến hình: luân phiên giữa 3 biến thể watermark trong lúc di chuyển.",
    "ghost": "Ghost trails: giữ lại nhiều vị trí trước đó với opacity giảm dần.",
}

WATERMARK_FONT_CHOICES = [
    "Arial",
    "Segoe UI",
    "Tahoma",
    "Verdana",
    "Times New Roman",
    "Georgia",
    "Impact",
    "Trebuchet MS",
    "Comic Sans MS",
    "Consolas",
    "Courier New",
]


def _font_value(cfg: Dict[str, object]) -> str:
    widget = cfg["font"]
    if hasattr(widget, "currentText"):
        value = widget.currentText().strip()
    else:
        value = widget.text().strip()
    return value or "Arial"


class WatermarkPreviewWidget(QWidget):
    running_changed = Signal(bool)
    _REF_WIDTH = 1280.0
    _REF_HEIGHT = 720.0

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._mode = "text"
        self._text_cfg: Optional[Dict[str, object]] = None
        self._image_cfg: Optional[Dict[str, object]] = None
        self._video_cfg: Optional[Dict[str, object]] = None
        self._motion_cfg: Optional[Dict[str, object]] = None
        self._time = 0.0
        self._phases = motion_phases("preview.mp4")
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._advance)
        self.setMinimumHeight(260)

    def configure(
        self,
        mode: str,
        text_cfg: Optional[Dict[str, object]] = None,
        image_cfg: Optional[Dict[str, object]] = None,
        video_cfg: Optional[Dict[str, object]] = None,
        motion_cfg: Optional[Dict[str, object]] = None,
    ) -> None:
        self._mode = mode
        self._text_cfg = text_cfg
        self._image_cfg = image_cfg
        self._video_cfg = video_cfg
        self._motion_cfg = motion_cfg
        self.update()

    def set_source_key(self, source_key: str) -> None:
        self._phases = motion_phases(source_key or "preview.mp4")
        self.update()

    def toggle_play(self) -> None:
        if self._timer.isActive():
            self._timer.stop()
            self.running_changed.emit(False)
        else:
            self._timer.start()
            self.running_changed.emit(True)

    def reset_animation(self) -> None:
        self._time = 0.0
        self.update()

    def _advance(self) -> None:
        self._time += self._timer.interval() / 1000.0
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#0F172A"))

        canvas = self._canvas_rect()
        square = 18
        c1 = QColor(255, 255, 255, 18)
        c2 = QColor(255, 255, 255, 8)
        for row in range(int(canvas.height() // square) + 2):
            for col in range(int(canvas.width() // square) + 2):
                color = c1 if (row + col) % 2 == 0 else c2
                painter.fillRect(
                    QRectF(canvas.left() + col * square, canvas.top() + row * square, square, square),
                    color,
                )

        painter.setPen(QPen(QColor("#475569"), 1, Qt.PenStyle.DashLine))
        painter.drawRoundedRect(canvas, 14, 14)
        painter.setPen(QColor("#94A3B8"))
        painter.drawText(QRectF(canvas.left() + 12, canvas.top() + 10, 260, 24), "Demo chuyển động 1280x720")
        self._draw_motion_guides(painter, canvas)

        if self._mode == "text":
            painter.save()
            painter.setClipRect(canvas)
            self._draw_text_mode(painter, canvas, phase_shift=0.0)
            painter.restore()
        elif self._mode == "image":
            painter.save()
            painter.setClipRect(canvas)
            self._draw_image_mode(painter, canvas, phase_shift=0.0)
            painter.restore()
        elif self._mode == "video":
            painter.save()
            painter.setClipRect(canvas)
            self._draw_video_mode(painter, canvas, phase_shift=0.0)
            painter.restore()
        else:
            painter.save()
            painter.setClipRect(canvas)
            self._draw_image_mode(painter, canvas, phase_shift=0.0)
            self._draw_text_mode(painter, canvas, phase_shift=1.57)
            painter.restore()

    def _canvas_rect(self) -> QRectF:
        margin = 20.0
        width = self.width() - margin * 2
        height = self.height() - margin * 2
        ratio = 16.0 / 9.0
        if width / height > ratio:
            width = height * ratio
        else:
            height = width / ratio
        return QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height)

    def _draw_motion_guides(self, painter: QPainter, canvas: QRectF) -> None:
        painter.setPen(QPen(QColor("#334155"), 1))
        painter.drawLine(QPointF(canvas.center().x(), canvas.top()), QPointF(canvas.center().x(), canvas.bottom()))
        painter.drawLine(QPointF(canvas.left(), canvas.center().y()), QPointF(canvas.right(), canvas.center().y()))
        painter.setPen(QPen(QColor("#1E293B"), 1, Qt.PenStyle.DashLine))
        painter.drawEllipse(
            canvas.adjusted(
                canvas.width() * 0.2,
                canvas.height() * 0.2,
                -canvas.width() * 0.2,
                -canvas.height() * 0.2,
            )
        )

    def _draw_text_mode(self, painter: QPainter, canvas: QRectF, phase_shift: float) -> None:
        cfg = self._text_cfg
        if not cfg:
            return
        mode = self._motion_mode()
        if mode == "ghost":
            text_size = self._text_preview_rect(cfg)
            for trail in range(6, -1, -1):
                state = self._motion_state(canvas, text_size.width(), text_size.height(), phase_shift, time_offset=trail * 0.18)
                self._draw_text_layer(cfg, painter, state, alpha_mul=0.14 + (6 - trail) * 0.1)
            return
        if mode == "brown":
            for particle in range(18):
                state = self._motion_state(canvas, 90, 34, phase_shift, particle_index=particle)
                self._draw_text_particle(cfg, painter, state, particle)
            return
        if mode == "morph":
            weights = self._morph_weights()
            for idx, variant in enumerate(self._text_variants(cfg)):
                text_size = self._text_preview_rect(cfg, variant)
                state = self._motion_state(canvas, text_size.width(), text_size.height(), phase_shift + idx * 0.15)
                self._draw_text_layer(cfg, painter, state, alpha_mul=weights[idx], text_override=variant)
            return
        text_size = self._text_preview_rect(cfg)
        state = self._motion_state(canvas, text_size.width(), text_size.height(), phase_shift)
        self._draw_text_layer(cfg, painter, state)

    def _draw_text_layer(
        self,
        cfg: Dict[str, object],
        painter: QPainter,
        state: Dict[str, float],
        *,
        alpha_mul: float = 1.0,
        text_override: Optional[str] = None,
    ) -> None:
        text = text_override if text_override is not None else (cfg["text"].text().strip() or "@username")
        font = QFont(_font_value(cfg))
        font.setPixelSize(max(10, int(round(self._preview_text_px(cfg["size"].value()) * state["scale"]))))
        painter.save()
        painter.setFont(font)
        metrics = QFontMetricsF(font)
        lines = [line if line else " " for line in (text.splitlines() or [" "])]
        widths = [metrics.horizontalAdvance(line) for line in lines]
        max_width = max(widths) if widths else metrics.horizontalAdvance(text)
        line_height = metrics.lineSpacing()
        text_rect = QRectF(0, 0, max_width + 24, line_height * len(lines) + 18)
        center = QPointF(state["x"] + text_rect.width() / 2.0, state["y"] + text_rect.height() / 2.0)
        painter.translate(center)
        painter.rotate(state["rotation"])
        painter.translate(-text_rect.width() / 2.0, -text_rect.height() / 2.0)

        alpha = max(0.0, min(1.0, cfg["opacity"].value() / 100.0 * state["opacity"] * alpha_mul))
        color = QColor(cfg["color"])
        color.setAlphaF(alpha)
        border = QColor("#0B1220")
        border.setAlphaF(min(max(alpha * 0.7, 0.0), 1.0))

        baseline = metrics.ascent() + 9
        for idx, line in enumerate(lines):
            line_width = widths[idx]
            x = 12 + (max_width - line_width) / 2
            y = baseline + idx * line_height
            painter.setPen(border)
            painter.drawText(QPointF(x + 1, y + 1), line)
            painter.setPen(color)
            painter.drawText(QPointF(x, y), line)
        painter.restore()

    def _draw_text_particle(self, cfg: Dict[str, object], painter: QPainter, state: Dict[str, float], particle: int) -> None:
        source = cfg["text"].text().strip() or "@username"
        chars = [ch for ch in source if not ch.isspace()] or list("@WM")
        char = chars[particle % len(chars)]
        font = QFont(_font_value(cfg))
        font.setPixelSize(max(7, int(self._preview_text_px(cfg["size"].value()) * (0.22 + (particle % 4) * 0.05))))
        color = QColor(cfg["color"])
        color.setAlphaF(max(0.06, min(0.8, cfg["opacity"].value() / 100.0 * state["opacity"] * 0.75)))
        painter.save()
        painter.setFont(font)
        painter.setPen(color)
        painter.translate(state["x"], state["y"])
        painter.rotate(state["rotation"])
        painter.drawText(QPointF(0, 0), char)
        painter.restore()

    def _draw_image_mode(self, painter: QPainter, canvas: QRectF, phase_shift: float) -> None:
        cfg = self._image_cfg
        if not cfg:
            return
        mode = self._motion_mode()
        if mode == "ghost":
            for trail in range(6, -1, -1):
                state = self._motion_state(canvas, 100, 100, phase_shift, time_offset=trail * 0.16)
                self._draw_image_layer(cfg, painter, state, alpha_mul=0.12 + (6 - trail) * 0.1)
            return
        if mode == "brown":
            for particle in range(16):
                state = self._motion_state(canvas, 42, 42, phase_shift, particle_index=particle)
                self._draw_image_layer(cfg, painter, state, alpha_mul=0.35, size_mul=0.24 + (particle % 5) * 0.06)
            return
        if mode == "morph":
            weights = self._morph_weights()
            for idx in range(3):
                state = self._motion_state(canvas, 100, 100, phase_shift + idx * 0.15)
                self._draw_image_layer(cfg, painter, state, alpha_mul=weights[idx], variant=idx)
            return
        state = self._motion_state(canvas, 100, 100, phase_shift)
        self._draw_image_layer(cfg, painter, state)

    def _draw_image_layer(
        self,
        cfg: Dict[str, object],
        painter: QPainter,
        state: Dict[str, float],
        *,
        alpha_mul: float = 1.0,
        size_mul: float = 1.0,
        variant: int = 0,
    ) -> None:
        side = max(12.0, self._preview_image_px(cfg["size"].value()) * state["scale"] * size_mul)
        draw_rect = QRectF(state["x"], state["y"], side, side)
        opacity = max(0.04, min(1.0, cfg["opacity"].value() / 100.0 * state["opacity"] * alpha_mul))
        path = cfg["path"].text().strip()
        pixmap = QPixmap(path) if path and os.path.isfile(path) else QPixmap()

        painter.save()
        center = draw_rect.center()
        painter.translate(center)
        painter.rotate(state["rotation"])
        painter.translate(-draw_rect.width() / 2.0, -draw_rect.height() / 2.0)

        if not pixmap.isNull():
            scaled = pixmap.scaled(
                int(side),
                int(side),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            if variant == 1:
                painter.setOpacity(opacity * 0.82)
            elif variant == 2:
                painter.setOpacity(opacity * 0.68)
            else:
                painter.setOpacity(opacity)
            pix_x = (draw_rect.width() - scaled.width()) / 2
            pix_y = (draw_rect.height() - scaled.height()) / 2
            painter.drawPixmap(int(pix_x), int(pix_y), scaled)
            painter.setOpacity(1.0)
        else:
            fill = QColor("#E2E8F0")
            fill.setAlphaF(opacity)
            painter.setPen(QPen(QColor("#60A5FA"), 1.5))
            painter.setBrush(fill)
            painter.drawRoundedRect(QRectF(0, 0, draw_rect.width(), draw_rect.height()), 12, 12)
            painter.setPen(QColor("#0F172A"))
            icon_font = QFont("Segoe UI Emoji")
            icon_font.setPixelSize(max(18, int(side * 0.28)))
            painter.setFont(icon_font)
            painter.drawText(QRectF(0, 0, draw_rect.width(), draw_rect.height()), Qt.AlignmentFlag.AlignCenter, "IMG")
        painter.restore()

    def _draw_video_mode(self, painter: QPainter, canvas: QRectF, phase_shift: float) -> None:
        cfg = self._video_cfg
        if not cfg:
            return
        mode = self._motion_mode()
        if mode == "ghost":
            for trail in range(6, -1, -1):
                state = self._motion_state(canvas, 160, 90, phase_shift, time_offset=trail * 0.16)
                self._draw_video_layer(cfg, painter, state, alpha_mul=0.12 + (6 - trail) * 0.1)
            return
        if mode == "brown":
            for particle in range(12):
                state = self._motion_state(canvas, 90, 50, phase_shift, particle_index=particle)
                self._draw_video_layer(cfg, painter, state, alpha_mul=0.35, size_mul=0.30 + (particle % 5) * 0.07)
            return
        if mode == "morph":
            weights = self._morph_weights()
            for idx in range(3):
                state = self._motion_state(canvas, 160, 90, phase_shift + idx * 0.15)
                self._draw_video_layer(cfg, painter, state, alpha_mul=weights[idx], variant=idx)
            return
        state = self._motion_state(canvas, 160, 90, phase_shift)
        self._draw_video_layer(cfg, painter, state)

    def _draw_video_layer(
        self,
        cfg: Dict[str, object],
        painter: QPainter,
        state: Dict[str, float],
        *,
        alpha_mul: float = 1.0,
        size_mul: float = 1.0,
        variant: int = 0,
    ) -> None:
        width = max(24.0, self._preview_image_px(cfg["size"].value()) * state["scale"] * size_mul)
        height = width * 9.0 / 16.0
        draw_rect = QRectF(state["x"], state["y"], width, height)
        opacity = max(0.04, min(1.0, cfg["opacity"].value() / 100.0 * state["opacity"] * alpha_mul))

        painter.save()
        center = draw_rect.center()
        painter.translate(center)
        painter.rotate(state["rotation"])
        painter.translate(-draw_rect.width() / 2.0, -draw_rect.height() / 2.0)
        painter.setOpacity(opacity * (0.82 if variant == 1 else 0.68 if variant == 2 else 1.0))
        painter.setPen(QPen(QColor("#60A5FA"), 1.5))
        painter.setBrush(QColor("#111827"))
        painter.drawRoundedRect(QRectF(0, 0, draw_rect.width(), draw_rect.height()), 10, 10)
        painter.setPen(QColor("#93C5FD"))
        painter.drawLine(QPointF(0, draw_rect.height() * 0.72), QPointF(draw_rect.width(), draw_rect.height() * 0.72))
        painter.setPen(QColor("#E2E8F0"))
        font = QFont("Segoe UI")
        font.setPixelSize(max(10, int(draw_rect.height() * 0.22)))
        painter.setFont(font)
        label = Path(cfg["path"].text().strip()).name if cfg["path"].text().strip() else "VIDEO"
        painter.drawText(QRectF(6, 4, draw_rect.width() - 12, draw_rect.height() - 8), Qt.AlignmentFlag.AlignCenter, label)
        painter.setOpacity(1.0)
        painter.restore()

    def _motion_state(
        self,
        canvas: QRectF,
        width: float,
        height: float,
        phase_shift: float,
        *,
        time_offset: float = 0.0,
        particle_index: int = 0,
    ) -> Dict[str, float]:
        speed_x, speed_y = self._motion_speeds()
        mode = self._motion_mode()
        t = max(0.0, self._time - time_offset)
        px = self._phases["px"] + phase_shift + particle_index * 0.61
        py = self._phases["py"] + phase_shift + particle_index * 0.47
        max_y = max(canvas.height() - height, 1.0)
        x_pos = self._travel_x_position(canvas, width, t, speed_x, self._phases["px"], particle_index)
        x_pos += self._random_x_jitter(canvas, width, t, px, py, particle_index)

        if mode == "lissajous":
            ny = self._lissajous_axis(t, speed_x, speed_y, px, py, axis="y")
            scale = 1.0
            opacity = 1.0
            rotation = 0.0
        elif mode == "brown":
            ny = self._brown_axis(t, speed_x, speed_y, px, py, particle_index, axis="y")
            scale = 0.85 + 0.18 * math.sin(t * 1.9 + particle_index)
            opacity = 0.75 + 0.2 * math.sin(t * 2.2 + particle_index * 0.3)
            rotation = 18.0 * math.sin(t * 1.3 + particle_index * 0.5)
        elif mode == "pulse_rotate":
            ny = self._waypoint_axis(t, px, py, axis="y")
            scale = 1.0 + 0.1 * math.sin(t * 3.0 + px)
            opacity = 0.78 + 0.22 * math.sin(t * 2.6 + py)
            rotation = 15.0 * math.sin(t * 1.7 + px)
        elif mode == "morph":
            ny = self._waypoint_axis(t, px, py + 0.45, axis="y")
            scale = 0.94 + 0.12 * math.sin(t * 2.0 + px)
            opacity = 0.85 + 0.15 * math.sin(t * 2.8 + py)
            rotation = 8.0 * math.sin(t * 1.2 + px * 0.7)
        else:
            ny = self._waypoint_axis(t, px, py, axis="y")
            scale = 1.0
            opacity = 1.0
            rotation = 0.0

        ny = max(0.0, min(1.0, ny))
        x_pos = x_pos + self._particle_x_offset(mode, particle_index) * canvas.width()
        x_pos = max(canvas.left(), min(canvas.right() - width, x_pos))
        return {
            "x": x_pos,
            "y": canvas.top() + max_y * ny,
            "scale": max(0.18, scale),
            "opacity": max(0.08, min(1.0, opacity)),
            "rotation": rotation,
        }

    def _particle_x_offset(self, mode: str, particle_index: int) -> float:
        if mode != "brown":
            return 0.0
        return ((particle_index % 5) - 2) * 0.018

    def _travel_x_position(
        self,
        canvas: QRectF,
        width: float,
        t: float,
        speed_x: float,
        seed: float,
        particle_index: int = 0,
    ) -> float:
        duration = max(4.5, 8.5 / max(speed_x * 2.4, 0.18))
        phase_shift = (seed * 0.07 + particle_index * 0.025) % 1.0
        phase = (t / duration + phase_shift) % 1.0
        smooth = phase * phase * (3.0 - 2.0 * phase)
        span = max(canvas.width() - width, 1.0)
        return canvas.left() + span * smooth

    def _random_x_jitter(
        self,
        canvas: QRectF,
        width: float,
        t: float,
        px: float,
        py: float,
        particle_index: int = 0,
    ) -> float:
        span = max(canvas.width() - width, 1.0)
        noise = self._waypoint_axis(t * 1.15 + particle_index * 0.13, px + 1.37, py + 0.83, axis="x")
        centered = (noise - 0.5) * 2.0
        amplitude = min(span * 0.10, canvas.width() * 0.08)
        return centered * amplitude

    def _sweep_axis(self, t: float, speed_x: float, px: float, particle_index: int = 0) -> float:
        duration = max(3.2, 6.6 / max(speed_x * 2.8, 0.18))
        phase = (t / duration + ((px * 0.03 + particle_index * 0.02) % 0.04)) % 1.0
        smooth = phase * phase * (3.0 - 2.0 * phase)
        return 0.002 + 0.996 * smooth

    def _waypoint_axis(self, t: float, px: float, py: float, *, axis: str) -> float:
        segment = 1.45 if axis == "x" else 1.75
        u = t / segment
        index = math.floor(u)
        local_t = u - index
        smooth = local_t * local_t * (3.0 - 2.0 * local_t)
        if axis == "x":
            p0 = self._waypoint_value(index, px * 1.7 + py * 0.23 + 0.9)
            p1 = self._waypoint_value(index + 1, px * 1.7 + py * 0.23 + 0.9)
            value = p0 * (1.0 - smooth) + p1 * smooth
        else:
            p0 = self._waypoint_value(index, py * 1.5 + px * 0.31 + 1.7)
            p1 = self._waypoint_value(index + 1, py * 1.5 + px * 0.31 + 1.7)
            value = p0 * (1.0 - smooth) + p1 * smooth
        return max(0.02, min(0.98, value))

    def _waypoint_value(self, index: int, seed: float) -> float:
        raw = seed * 0.754877666 + (index + 1.0) * 0.61803398875
        frac = raw - math.floor(raw)
        return 0.03 + 0.94 * frac

    def _wander_axis(
        self,
        t: float,
        speed_x: float,
        speed_y: float,
        px: float,
        py: float,
        *,
        axis: str,
        amplitude: float,
    ) -> float:
        if axis == "x":
            wave = (
                0.62 * math.sin(t * speed_x * 0.95 + px)
                + 0.24 * math.sin(t * speed_x * 0.41 + py * 0.7 + 1.2)
                + 0.14 * math.cos(t * speed_y * 1.37 + px * 0.6 + 0.35)
            )
        else:
            wave = (
                0.58 * math.cos(t * speed_y * 1.03 + py)
                + 0.26 * math.sin(t * speed_y * 0.47 + px * 0.55 + 0.8)
                + 0.16 * math.sin(t * speed_x * 1.21 + py * 0.45 + 2.1)
            )
        return 0.5 + amplitude * wave

    def _lissajous_axis(
        self,
        t: float,
        speed_x: float,
        speed_y: float,
        px: float,
        py: float,
        *,
        axis: str,
    ) -> float:
        if axis == "x":
            return 0.5 + 0.47 * (
                0.78 * math.sin(t * speed_x * 3.17 + px + 0.9)
                + 0.22 * math.sin(t * speed_x * 1.13 + py * 0.6 + 2.0)
            )
        return 0.5 + 0.47 * (
            0.76 * math.sin(t * speed_y * 5.11 + py)
            + 0.24 * math.cos(t * speed_x * 1.41 + px * 0.55 + 0.5)
        )

    def _brown_axis(
        self,
        t: float,
        speed_x: float,
        speed_y: float,
        px: float,
        py: float,
        particle_index: int,
        *,
        axis: str,
    ) -> float:
        mx = 0.95 + (particle_index % 4) * 0.11
        my = 0.88 + (particle_index % 5) * 0.09
        if axis == "x":
            return 0.5 + 0.34 * (
                0.60 * math.sin(t * speed_x * mx + px)
                + 0.24 * math.sin(t * speed_x * 0.52 + py * 0.5 + 1.4)
                + 0.16 * math.sin(t * speed_x * 2.2 + px * 1.1 + particle_index * 0.2)
            )
        return 0.5 + 0.34 * (
            0.58 * math.cos(t * speed_y * my + py)
            + 0.26 * math.sin(t * speed_y * 0.56 + px * 0.45 + 0.9)
            + 0.16 * math.sin(t * speed_y * 2.05 + py * 1.05 + particle_index * 0.24)
        )

    def _motion_mode(self) -> str:
        if not self._motion_cfg:
            return DEFAULT_WATERMARK_MODE
        return normalize_watermark_mode(self._motion_cfg["mode"].currentData())

    def _motion_speeds(self) -> tuple[float, float]:
        if not self._motion_cfg:
            return 0.30, 0.25
        return self._motion_cfg["speed_x"].value() / 100.0, self._motion_cfg["speed_y"].value() / 100.0

    def _morph_weights(self) -> List[float]:
        base = self._time * 2.4
        raw = [
            max(0.0, 0.2 + 0.8 * math.sin(base) ** 2),
            max(0.0, 0.2 + 0.8 * math.sin(base + 2.09) ** 2),
            max(0.0, 0.2 + 0.8 * math.sin(base + 4.18) ** 2),
        ]
        total = sum(raw) or 1.0
        return [value / total for value in raw]

    def _text_variants(self, cfg: Dict[str, object]) -> List[str]:
        text = cfg["text"].text().strip() or "@username"
        return [text, text.upper(), spaced_text_variant(text)]

    def _text_preview_rect(self, cfg: Dict[str, object], text_override: Optional[str] = None) -> QRectF:
        text = text_override if text_override is not None else (cfg["text"].text().strip() or "@username")
        font = QFont(_font_value(cfg))
        font.setPixelSize(self._preview_text_px(cfg["size"].value()))
        metrics = QFontMetricsF(font)
        lines = [line if line else " " for line in (text.splitlines() or [" "])]
        widths = [metrics.horizontalAdvance(line) for line in lines]
        max_width = max(widths) if widths else metrics.horizontalAdvance(text)
        line_height = metrics.lineSpacing()
        return QRectF(0, 0, max_width + 24, line_height * len(lines) + 18)

    def _preview_scale(self) -> float:
        return max(self._canvas_rect().width() / self._REF_WIDTH, 0.15)

    def _preview_text_px(self, source_px: int) -> int:
        return max(10, int(round(source_px * self._preview_scale())))

    def _preview_image_px(self, source_px: int) -> float:
        return max(20.0, float(source_px) * self._preview_scale())


class WatermarkWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._settings = SettingsManager()
        self._imported_files: List[str] = []
        self._worker: Optional[FFmpegWorker] = None
        self._output_dir = ""
        self._active_ui: Optional[Dict[str, object]] = None
        self._build_ui()
        self._load_settings()

    def set_files(self, files: List[str]) -> None:
        self._imported_files = files
        count_text = f"{len(files)} file sẵn sàng"
        for ui in (self._text_ui, self._image_ui, self._video_ui, self._both_ui):
            ui["files_label"].setText(count_text)
            ui["preview_cfg"]["preview"].set_source_key(files[0] if files else "preview.mp4")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)
        self._media_panel = MediaInputPanel(
            "Nguồn Video",
            "Chọn video hoặc cả thư mục video trong chính chức năng watermark.",
            "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)",
            VIDEO_EXTS,
        )
        self._media_panel.files_changed.connect(self.set_files)
        root.addWidget(self._media_panel)

        tabs = QTabWidget()
        self._text_ui = self._build_text_tab()
        self._image_ui = self._build_image_tab()
        self._video_ui = self._build_video_tab()
        self._both_ui = self._build_both_tab()
        tabs.addTab(make_scroll_page(self._text_ui["page"]), "Text Watermark")
        tabs.addTab(make_scroll_page(self._image_ui["page"]), "Image Watermark")
        tabs.addTab(make_scroll_page(self._video_ui["page"]), "Video Watermark")
        tabs.addTab(make_scroll_page(self._both_ui["page"]), "Text + Image")
        root.addWidget(tabs, 1)

    def _build_text_tab(self) -> Dict[str, object]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        text_cfg = self._create_text_config_card("Thông số Text Watermark")
        motion_cfg = self._create_motion_card()
        preview = self._create_preview_card("text", text_cfg=text_cfg, motion_cfg=motion_cfg)
        export = self._create_export_section("_wm_text", self._start_text)
        lay.addWidget(text_cfg["card"])
        lay.addWidget(motion_cfg["card"])
        lay.addWidget(preview["card"])
        lay.addWidget(export["card"])
        lay.addWidget(export["progress"])
        lay.addWidget(export["controls"])
        lay.addWidget(export["log"], 1)
        return {"page": page, "text_cfg": text_cfg, "motion_cfg": motion_cfg, "preview_cfg": preview, **export}

    def _build_image_tab(self) -> Dict[str, object]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        image_cfg = self._create_image_config_card("Thông số Image Watermark")
        motion_cfg = self._create_motion_card()
        preview = self._create_preview_card("image", image_cfg=image_cfg, motion_cfg=motion_cfg)
        export = self._create_export_section("_wm_image", self._start_image)
        lay.addWidget(image_cfg["card"])
        lay.addWidget(motion_cfg["card"])
        lay.addWidget(preview["card"])
        lay.addWidget(export["card"])
        lay.addWidget(export["progress"])
        lay.addWidget(export["controls"])
        lay.addWidget(export["log"], 1)
        return {"page": page, "image_cfg": image_cfg, "motion_cfg": motion_cfg, "preview_cfg": preview, **export}

    def _build_video_tab(self) -> Dict[str, object]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        video_cfg = self._create_video_config_card("Thông số Video Watermark")
        motion_cfg = self._create_motion_card()
        preview = self._create_preview_card("video", video_cfg=video_cfg, motion_cfg=motion_cfg)
        export = self._create_export_section("_wm_video", self._start_video)
        lay.addWidget(video_cfg["card"])
        lay.addWidget(motion_cfg["card"])
        lay.addWidget(preview["card"])
        lay.addWidget(export["card"])
        lay.addWidget(export["progress"])
        lay.addWidget(export["controls"])
        lay.addWidget(export["log"], 1)
        return {"page": page, "video_cfg": video_cfg, "motion_cfg": motion_cfg, "preview_cfg": preview, **export}

    def _build_both_tab(self) -> Dict[str, object]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        text_cfg = self._create_text_config_card("Thông số Text")
        image_cfg = self._create_image_config_card("Thông số Image")
        motion_cfg = self._create_motion_card()
        preview = self._create_preview_card("both", text_cfg=text_cfg, image_cfg=image_cfg, motion_cfg=motion_cfg)
        export = self._create_export_section("_wm_both", self._start_both)
        lay.addWidget(text_cfg["card"])
        lay.addWidget(image_cfg["card"])
        lay.addWidget(motion_cfg["card"])
        lay.addWidget(preview["card"])
        lay.addWidget(export["card"])
        lay.addWidget(export["progress"])
        lay.addWidget(export["controls"])
        lay.addWidget(export["log"], 1)
        return {
            "page": page,
            "text_cfg": text_cfg,
            "image_cfg": image_cfg,
            "motion_cfg": motion_cfg,
            "preview_cfg": preview,
            **export,
        }

    def _create_text_config_card(self, title: str) -> Dict[str, object]:
        card = Card(title)

        text = QLineEdit()
        text.setPlaceholderText("@username")
        card.inner.addLayout(form_row("Nội dung:", text))

        font = QComboBox()
        font.setEditable(False)
        font.addItems(WATERMARK_FONT_CHOICES)
        font.setCurrentText("Arial")
        card.inner.addLayout(form_row("Font name:", font))

        size = QSpinBox()
        size.setRange(8, 200)
        size.setValue(32)
        card.inner.addLayout(form_row("Font size (px):", size))

        color_row = QHBoxLayout()
        color_value = QLabel("●  #FFFFFF")
        color_value.setStyleSheet("color:#FFFFFF; font-size:20px;")
        color_btn = make_btn("Chọn màu")
        color_row.addWidget(color_value)
        color_row.addWidget(color_btn)
        color_row.addStretch()
        card.inner.addWidget(layout_row("Màu chữ:", color_row))

        opacity_row = QHBoxLayout()
        opacity = QSlider(Qt.Orientation.Horizontal)
        opacity.setRange(0, 100)
        opacity.setValue(45)
        opacity_label = QLabel("45%")
        opacity_label.setFixedWidth(38)
        opacity.valueChanged.connect(lambda v: opacity_label.setText(f"{v}%"))
        opacity_row.addWidget(opacity, 1)
        opacity_row.addWidget(opacity_label)
        card.inner.addWidget(layout_row("Opacity:", opacity_row))

        preview = QLabel()
        preview.setWordWrap(True)
        preview.setStyleSheet("color:#94A3B8; font-size:12px; font-family:monospace;")
        card.inner.addWidget(h_separator())
        card.inner.addWidget(preview)

        cfg = {
            "card": card,
            "text": text,
            "font": font,
            "size": size,
            "color": "#FFFFFF",
            "color_value": color_value,
            "opacity": opacity,
            "preview": preview,
            "preview_widgets": [],
        }
        color_btn.clicked.connect(lambda: self._pick_text_color(cfg))
        text.textChanged.connect(lambda: self._update_text_preview(cfg))
        font.currentTextChanged.connect(lambda _v: self._update_text_preview(cfg))
        size.valueChanged.connect(lambda _v: self._update_text_preview(cfg))
        opacity.valueChanged.connect(lambda _v: self._update_text_preview(cfg))
        text.textChanged.connect(lambda _v: self._save_text_settings(cfg))
        font.currentTextChanged.connect(lambda _v: self._save_text_settings(cfg))
        size.valueChanged.connect(lambda _v: self._save_text_settings(cfg))
        opacity.valueChanged.connect(lambda _v: self._save_text_settings(cfg))
        self._update_text_preview(cfg)
        return cfg

    def _create_image_config_card(self, title: str) -> Dict[str, object]:
        card = Card(title)

        path_row = QHBoxLayout()
        path = QLineEdit()
        path.setPlaceholderText("Chọn ảnh watermark (PNG khuyến nghị)...")
        browse = make_btn("Duyệt")
        path_row.addWidget(path, 1)
        path_row.addWidget(browse)
        card.inner.addWidget(layout_row("Ảnh watermark:", path_row))

        size = QSpinBox()
        size.setRange(10, 500)
        size.setValue(50)
        size.setSuffix(" px")
        card.inner.addLayout(form_row("Kích thước:", size))

        opacity_row = QHBoxLayout()
        opacity = QSlider(Qt.Orientation.Horizontal)
        opacity.setRange(0, 100)
        opacity.setValue(50)
        opacity_label = QLabel("50%")
        opacity_label.setFixedWidth(38)
        opacity.valueChanged.connect(lambda v: opacity_label.setText(f"{v}%"))
        opacity_row.addWidget(opacity, 1)
        opacity_row.addWidget(opacity_label)
        card.inner.addWidget(layout_row("Opacity:", opacity_row))

        cfg = {"card": card, "path": path, "size": size, "opacity": opacity, "preview_widgets": []}
        browse.clicked.connect(lambda: self._pick_wm_image(path))
        path.textChanged.connect(lambda _v: self._save_image_settings(cfg))
        size.valueChanged.connect(lambda _v: self._save_image_settings(cfg))
        opacity.valueChanged.connect(lambda _v: self._save_image_settings(cfg))
        return cfg

    def _create_video_config_card(self, title: str) -> Dict[str, object]:
        card = Card(title)

        path_row = QHBoxLayout()
        path = QLineEdit()
        path.setPlaceholderText("Chọn video watermark...")
        browse = make_btn("Duyệt")
        path_row.addWidget(path, 1)
        path_row.addWidget(browse)
        card.inner.addWidget(layout_row("Video watermark:", path_row))

        size = QSpinBox()
        size.setRange(20, 1000)
        size.setValue(240)
        size.setSuffix(" px")
        card.inner.addLayout(form_row("Chiều rộng:", size))

        opacity_row = QHBoxLayout()
        opacity = QSlider(Qt.Orientation.Horizontal)
        opacity.setRange(0, 100)
        opacity.setValue(70)
        opacity_label = QLabel("70%")
        opacity_label.setFixedWidth(38)
        opacity.valueChanged.connect(lambda v: opacity_label.setText(f"{v}%"))
        opacity_row.addWidget(opacity, 1)
        opacity_row.addWidget(opacity_label)
        card.inner.addWidget(layout_row("Opacity:", opacity_row))

        info = QLabel("Video watermark sẽ tự lặp nếu ngắn hơn video gốc và tự cắt theo thời lượng video gốc khi xuất.")
        info.setProperty("role", "subtitle")
        info.setWordWrap(True)
        card.inner.addWidget(info)

        cfg = {"card": card, "path": path, "size": size, "opacity": opacity, "preview_widgets": []}
        browse.clicked.connect(lambda: self._pick_wm_video(path))
        path.textChanged.connect(lambda _v: self._save_video_settings(cfg))
        size.valueChanged.connect(lambda _v: self._save_video_settings(cfg))
        opacity.valueChanged.connect(lambda _v: self._save_video_settings(cfg))
        return cfg

    def _create_motion_card(self) -> Dict[str, object]:
        card = Card("Chuyển Động")

        info = QLabel("Chọn mode chuyển động cho watermark. Dropdown giúp gọn UI hơn.")
        info.setProperty("role", "subtitle")
        info.setWordWrap(True)
        card.inner.addWidget(info)
        card.inner.addWidget(h_separator())

        mode = QComboBox()
        for key, label in WATERMARK_MOTION_MODES:
            mode.addItem(label, key)
        card.inner.addLayout(form_row("Chế độ:", mode))

        mode_help = QLabel(MOTION_MODE_HELP[DEFAULT_WATERMARK_MODE])
        mode_help.setWordWrap(True)
        mode_help.setProperty("role", "subtitle")
        card.inner.addWidget(mode_help)

        speed_x_row = QHBoxLayout()
        speed_x = QSlider(Qt.Orientation.Horizontal)
        speed_x.setRange(5, 80)
        speed_x.setValue(30)
        speed_x_label = QLabel("0.30")
        speed_x_label.setFixedWidth(38)
        speed_x.valueChanged.connect(lambda v: speed_x_label.setText(f"{v/100:.2f}"))
        speed_x_row.addWidget(speed_x, 1)
        speed_x_row.addWidget(speed_x_label)
        card.inner.addWidget(layout_row("Tốc độ ngang:", speed_x_row))

        speed_y_row = QHBoxLayout()
        speed_y = QSlider(Qt.Orientation.Horizontal)
        speed_y.setRange(5, 80)
        speed_y.setValue(25)
        speed_y_label = QLabel("0.25")
        speed_y_label.setFixedWidth(38)
        speed_y.valueChanged.connect(lambda v: speed_y_label.setText(f"{v/100:.2f}"))
        speed_y_row.addWidget(speed_y, 1)
        speed_y_row.addWidget(speed_y_label)
        card.inner.addWidget(layout_row("Tốc độ dọc:", speed_y_row))

        cfg = {
            "card": card,
            "mode": mode,
            "mode_help": mode_help,
            "speed_x": speed_x,
            "speed_y": speed_y,
        }
        mode.currentIndexChanged.connect(lambda _i: self._on_motion_mode_changed(cfg))
        speed_x.valueChanged.connect(lambda _v: self._save_motion_settings(cfg))
        speed_y.valueChanged.connect(lambda _v: self._save_motion_settings(cfg))
        return cfg

    def _create_preview_card(
        self,
        mode: str,
        text_cfg: Optional[Dict[str, object]] = None,
        image_cfg: Optional[Dict[str, object]] = None,
        video_cfg: Optional[Dict[str, object]] = None,
        motion_cfg: Optional[Dict[str, object]] = None,
    ) -> Dict[str, object]:
        card = Card("Demo Vị Trí & Chuyển Động")

        top_row = QHBoxLayout()
        info = QLabel("Xem trước watermark trong khung demo. Bấm Play để xem quỹ đạo trước khi xuất.")
        info.setProperty("role", "subtitle")
        info.setWordWrap(True)
        top_row.addWidget(info, 1)

        play_btn = QPushButton("Play")
        reset_btn = QPushButton("Reset")
        top_row.addWidget(play_btn)
        top_row.addWidget(reset_btn)
        card.inner.addLayout(top_row)

        preview = WatermarkPreviewWidget()
        preview.configure(mode, text_cfg=text_cfg, image_cfg=image_cfg, video_cfg=video_cfg, motion_cfg=motion_cfg)
        card.inner.addWidget(preview)

        play_btn.clicked.connect(preview.toggle_play)
        reset_btn.clicked.connect(preview.reset_animation)
        preview.running_changed.connect(lambda running: play_btn.setText("Pause" if running else "Play"))

        if text_cfg:
            text_cfg["preview_widgets"].append(preview)
            text_cfg["text"].textChanged.connect(preview.update)
            text_cfg["font"].currentTextChanged.connect(lambda _v: preview.update())
            text_cfg["size"].valueChanged.connect(lambda _v: preview.update())
            text_cfg["opacity"].valueChanged.connect(lambda _v: preview.update())
        if image_cfg:
            image_cfg["preview_widgets"].append(preview)
            image_cfg["path"].textChanged.connect(preview.update)
            image_cfg["size"].valueChanged.connect(lambda _v: preview.update())
            image_cfg["opacity"].valueChanged.connect(lambda _v: preview.update())
        if video_cfg:
            video_cfg["preview_widgets"].append(preview)
            video_cfg["path"].textChanged.connect(preview.update)
            video_cfg["size"].valueChanged.connect(lambda _v: preview.update())
            video_cfg["opacity"].valueChanged.connect(lambda _v: preview.update())
        if motion_cfg:
            motion_cfg["mode"].currentIndexChanged.connect(lambda _v: preview.update())
            motion_cfg["speed_x"].valueChanged.connect(lambda _v: preview.update())
            motion_cfg["speed_y"].valueChanged.connect(lambda _v: preview.update())

        return {"card": card, "preview": preview, "play_btn": play_btn, "reset_btn": reset_btn}

    def _create_export_section(self, default_suffix: str, start_handler) -> Dict[str, object]:
        card = Card("Xuất Video")

        dir_picker = DirPicker("Thư mục xuất:")
        card.inner.addWidget(dir_picker)

        suffix = QLineEdit(default_suffix)
        card.inner.addLayout(form_row("Hậu tố:", suffix))

        codec = QComboBox()
        codec.addItems(["libx264", "libx265"])
        card.inner.addLayout(form_row("Codec:", codec))

        crf = QSpinBox()
        crf.setRange(0, 51)
        crf.setValue(23)
        card.inner.addLayout(form_row("CRF:", crf))

        preset = QComboBox()
        preset.addItems(["ultrafast", "veryfast", "fast", "medium", "slow"])
        preset.setCurrentText("fast")
        card.inner.addLayout(form_row("Preset:", preset))

        keep_audio = QCheckBox("Giữ âm thanh gốc")
        keep_audio.setChecked(True)
        card.inner.addWidget(keep_audio)

        files_label = QLabel("0 file sẵn sàng")
        files_label.setProperty("role", "subtitle")
        card.inner.addWidget(files_label)

        progress = ProgressSection()
        controls = ExportControls()
        log = LogBox()

        controls.start_clicked.connect(start_handler)
        controls.stop_clicked.connect(self._stop)
        controls.open_folder_clicked.connect(lambda: self._open_folder(dir_picker.path()))
        cfg = {
            "card": card,
            "dir_picker": dir_picker,
            "suffix": suffix,
            "codec": codec,
            "crf": crf,
            "preset": preset,
            "keep_audio": keep_audio,
            "files_label": files_label,
            "progress": progress,
            "controls": controls,
            "log": log,
        }
        dir_picker.path_changed.connect(lambda _v: self._save_export_settings(cfg))
        suffix.textChanged.connect(lambda _v: self._save_export_settings(cfg))
        codec.currentTextChanged.connect(lambda _v: self._save_export_settings(cfg))
        crf.valueChanged.connect(lambda _v: self._save_export_settings(cfg))
        preset.currentTextChanged.connect(lambda _v: self._save_export_settings(cfg))
        keep_audio.toggled.connect(lambda _v: self._save_export_settings(cfg))
        return cfg

    def _pick_text_color(self, cfg: Dict[str, object]) -> None:
        color = QColorDialog.getColor(QColor(cfg["color"]), self)
        if color.isValid():
            hex_color = color.name().upper()
            cfg["color"] = hex_color
            cfg["color_value"].setText(f"●  {hex_color}")
            cfg["color_value"].setStyleSheet(f"color:{hex_color}; font-size:20px;")
            self._update_text_preview(cfg)
            self._save_text_settings(cfg)

    def _update_text_preview(self, cfg: Dict[str, object]) -> None:
        cfg["preview"].setText(
            f"Text: {cfg['text'].text() or '@username'}\n"
            f"Font: {_font_value(cfg)}  Size: {cfg['size'].value()}px\n"
            f"Color: {cfg['color']}  Opacity: {cfg['opacity'].value()}%"
        )
        for preview in cfg.get("preview_widgets", []):
            preview.update()

    def _pick_wm_image(self, path_edit: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Chọn ảnh watermark", "", "Image (*.png *.jpg *.jpeg *.webp)")
        if path:
            path_edit.setText(path)

    def _pick_wm_video(self, path_edit: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Chọn video watermark", "", "Video (*.mp4 *.mov *.mkv *.avi *.webm)")
        if path:
            path_edit.setText(path)

    def _save_text_settings(self, cfg: Dict[str, object]) -> None:
        self._settings.set("watermark.text", cfg["text"].text())
        self._settings.set("watermark.font_name", _font_value(cfg))
        self._settings.set("watermark.font_size", cfg["size"].value())
        self._settings.set("watermark.color", cfg["color"])
        self._settings.set("watermark.opacity", cfg["opacity"].value())

    def _save_image_settings(self, cfg: Dict[str, object]) -> None:
        self._settings.set("watermark.image_path", cfg["path"].text().strip())
        self._settings.set("watermark.image_size", cfg["size"].value())
        self._settings.set("watermark.image_opacity", cfg["opacity"].value())

    def _save_video_settings(self, cfg: Dict[str, object]) -> None:
        self._settings.set("watermark.video_path", cfg["path"].text().strip())
        self._settings.set("watermark.video_size", cfg["size"].value())
        self._settings.set("watermark.video_opacity", cfg["opacity"].value())

    def _on_motion_mode_changed(self, motion_cfg: Dict[str, object]) -> None:
        mode = normalize_watermark_mode(motion_cfg["mode"].currentData())
        motion_cfg["mode_help"].setText(MOTION_MODE_HELP.get(mode, MOTION_MODE_HELP[DEFAULT_WATERMARK_MODE]))
        self._save_motion_settings(motion_cfg)

    def _save_motion_settings(self, motion_cfg: Dict[str, object]) -> None:
        self._settings.set("watermark.motion_mode", normalize_watermark_mode(motion_cfg["mode"].currentData()))
        self._settings.set("watermark.speed_x", round(motion_cfg["speed_x"].value() / 100.0, 2))
        self._settings.set("watermark.speed_y", round(motion_cfg["speed_y"].value() / 100.0, 2))

    def _save_export_settings(self, ui: Dict[str, object]) -> None:
        self._settings.set("export.output_dir", ui["dir_picker"].path())
        self._settings.set("export.suffix", ui["suffix"].text())
        self._settings.set("export.codec", ui["codec"].currentText())
        self._settings.set("export.crf", ui["crf"].value())
        self._settings.set("export.preset", ui["preset"].currentText())
        self._settings.set("export.keep_audio", ui["keep_audio"].isChecked())

    def _start_text(self) -> None:
        self._start_mode("text", self._text_ui)

    def _start_image(self) -> None:
        self._start_mode("image", self._image_ui)

    def _start_video(self) -> None:
        self._start_mode("video", self._video_ui)

    def _start_both(self) -> None:
        self._start_mode("both", self._both_ui)

    def _start_mode(self, mode: str, ui: Dict[str, object]) -> None:
        if self._worker and self._worker.isRunning():
            QMessageBox.warning(self, "Đang chạy", "Hãy dừng tiến trình hiện tại trước.")
            return

        out_dir = ui["dir_picker"].path()
        if not out_dir:
            QMessageBox.warning(self, "Thiếu thông tin", "Chưa chọn thư mục xuất.")
            return
        if not self._imported_files:
            QMessageBox.warning(self, "Thiếu file", "Chưa import file nào.")
            return
        os.makedirs(out_dir, exist_ok=True)

        tasks = self._build_tasks(mode, ui, out_dir)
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

    def _build_tasks(self, mode: str, ui: Dict[str, object], out_dir: str) -> List[FFmpegTask]:
        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        codec = ui["codec"].currentText()
        crf = str(ui["crf"].value())
        preset = ui["preset"].currentText()
        suffix = ui["suffix"].text().strip() or "_watermark"
        motion_mode = normalize_watermark_mode(ui["motion_cfg"]["mode"].currentData())
        speed_x = ui["motion_cfg"]["speed_x"].value() / 100.0
        speed_y = ui["motion_cfg"]["speed_y"].value() / 100.0
        keep_audio = ui["keep_audio"].isChecked()
        tasks: List[FFmpegTask] = []

        for path in self._imported_files:
            if not os.path.isfile(path):
                continue
            p = Path(path)
            out_path = unique_output_path(out_dir, p.stem, suffix, p.suffix)
            info = probe(path, self._settings.get("ffprobe_path", "ffprobe"))
            phases = motion_phases(path)
            duration = info.get("duration", 0)

            if mode == "text":
                if not ui["text_cfg"]["text"].text().strip():
                    ui["log"].append_line(f"Bỏ qua {p.name}: chưa nhập nội dung text.")
                    continue
                cmd = self._text_cmd(ffmpeg, path, codec, crf, preset, ui["text_cfg"], motion_mode, speed_x, speed_y, phases)
            elif mode == "image":
                image_path = ui["image_cfg"]["path"].text().strip()
                if not image_path or not os.path.isfile(image_path):
                    ui["log"].append_line(f"Bỏ qua {p.name}: ảnh watermark không hợp lệ.")
                    continue
                cmd = self._image_cmd(
                    ffmpeg, path, image_path, codec, crf, preset, ui["image_cfg"], motion_mode, speed_x, speed_y, phases
                )
            elif mode == "video":
                video_path = ui["video_cfg"]["path"].text().strip()
                if not video_path or not os.path.isfile(video_path):
                    ui["log"].append_line(f"Bỏ qua {p.name}: video watermark không hợp lệ.")
                    continue
                cmd = self._video_cmd(
                    ffmpeg, path, video_path, codec, crf, preset, ui["video_cfg"], motion_mode, speed_x, speed_y, phases
                )
            else:
                image_path = ui["image_cfg"]["path"].text().strip()
                if not image_path or not os.path.isfile(image_path):
                    ui["log"].append_line(f"Bỏ qua {p.name}: ảnh watermark không hợp lệ.")
                    continue
                if not ui["text_cfg"]["text"].text().strip():
                    ui["log"].append_line(f"Bỏ qua {p.name}: chưa nhập nội dung text.")
                    continue
                cmd = self._both_cmd(
                    ffmpeg,
                    path,
                    image_path,
                    codec,
                    crf,
                    preset,
                    ui["text_cfg"],
                    ui["image_cfg"],
                    motion_mode,
                    speed_x,
                    speed_y,
                    phases,
                )

            cmd.extend(self._audio_args(keep_audio))
            cmd.append(out_path)
            tasks.append(FFmpegTask(cmd=cmd, input_path=path, output_path=out_path, duration=duration, label=p.name))

        return tasks

    def _audio_args(self, keep_audio: bool) -> List[str]:
        if keep_audio:
            return ["-map", "[vout]", "-map", "0:a?", "-c:a", "copy", "-shortest"]
        return ["-map", "[vout]", "-an", "-shortest"]

    def _text_cmd(
        self,
        ffmpeg: str,
        inp: str,
        codec: str,
        crf: str,
        preset: str,
        cfg: Dict[str, object],
        motion_mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
    ) -> List[str]:
        filt = self._build_text_filter("[0:v]", "vout", cfg, motion_mode, sx, sy, ph, 0.0)
        return [ffmpeg, "-y", "-i", inp, "-filter_complex", filt, "-c:v", codec, "-crf", crf, "-preset", preset]

    def _image_cmd(
        self,
        ffmpeg: str,
        inp: str,
        image: str,
        codec: str,
        crf: str,
        preset: str,
        cfg: Dict[str, object],
        motion_mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
    ) -> List[str]:
        filt = self._build_image_filter("[0:v]", "[1:v]", "vout", cfg, motion_mode, sx, sy, ph, 0.0)
        return [ffmpeg, "-y", "-i", inp, "-i", image, "-filter_complex", filt, "-c:v", codec, "-crf", crf, "-preset", preset]

    def _video_cmd(
        self,
        ffmpeg: str,
        inp: str,
        video: str,
        codec: str,
        crf: str,
        preset: str,
        cfg: Dict[str, object],
        motion_mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
    ) -> List[str]:
        filt = self._build_video_filter("[0:v]", "[1:v]", "vout", cfg, motion_mode, sx, sy, ph, 0.0)
        return [
            ffmpeg,
            "-y",
            "-i",
            inp,
            "-stream_loop",
            "-1",
            "-i",
            video,
            "-filter_complex",
            filt,
            "-c:v",
            codec,
            "-crf",
            crf,
            "-preset",
            preset,
        ]

    def _both_cmd(
        self,
        ffmpeg: str,
        inp: str,
        image: str,
        codec: str,
        crf: str,
        preset: str,
        text_cfg: Dict[str, object],
        image_cfg: Dict[str, object],
        motion_mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
    ) -> List[str]:
        image_chain = self._build_image_filter("[0:v]", "[1:v]", "vimg", image_cfg, motion_mode, sx, sy, ph, 0.0)
        text_chain = self._build_text_filter("[vimg]", "vout", text_cfg, motion_mode, sx, sy, ph, 1.57)
        filt = f"{image_chain};{text_chain}"
        return [ffmpeg, "-y", "-i", inp, "-i", image, "-filter_complex", filt, "-c:v", codec, "-crf", crf, "-preset", preset]

    def _build_text_filter(
        self,
        src_label: str,
        out_label: str,
        cfg: Dict[str, object],
        motion_mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
        phase_shift: float,
    ) -> str:
        text = cfg["text"].text().strip() or "@username"
        font = _font_value(cfg)
        font_size = cfg["size"].value()
        alpha = round(cfg["opacity"].value() / 100.0, 2)
        color = cfg["color"].lstrip("#")
        safe_text = escape_drawtext(text)

        if motion_mode == "ghost":
            base = src_label
            parts: List[str] = []
            for idx in range(7):
                x_expr, y_expr = self._xy_expr("classic", sx, sy, ph, phase_shift, f"max(t-{idx * 0.18:.2f},0)", "text_w", "text_h")
                out = out_label if idx == 6 else f"txtg{idx}"
                layer_alpha = round(max(0.08, alpha * (0.2 + idx * 0.11)), 2)
                parts.append(
                    f"{base}drawtext=font='{font}':text='{safe_text}':fontsize={font_size}:"
                    f"fontcolor=0x{color}@{layer_alpha}:x='{x_expr}':y='{y_expr}'[{out}]"
                )
                base = f"[{out}]"
            return ";".join(parts)

        if motion_mode == "brown":
            chars = [ch for ch in text if not ch.isspace()] or list("@WM")
            base = src_label
            parts = []
            for idx in range(16):
                char = escape_drawtext(chars[idx % len(chars)])
                out = out_label if idx == 15 else f"txtb{idx}"
                x_expr, y_expr = self._brown_xy_expr(sx, sy, ph, phase_shift, idx, "text_w", "text_h")
                size = max(8, int(font_size * (0.22 + (idx % 4) * 0.05)))
                layer_alpha = round(max(0.06, alpha * 0.45), 2)
                parts.append(
                    f"{base}drawtext=font='{font}':text='{char}':fontsize={size}:"
                    f"fontcolor=0x{color}@{layer_alpha}:x='{x_expr}':y='{y_expr}'[{out}]"
                )
                base = f"[{out}]"
            return ";".join(parts)

        if motion_mode == "morph":
            variants = [
                (safe_text, 0.50, "between(mod(t\\,1.5)\\,0\\,0.5)"),
                (escape_drawtext(text.upper()), 0.42, "between(mod(t\\,1.5)\\,0.5\\,1.0)"),
                (escape_drawtext(spaced_text_variant(text)), 0.36, "between(mod(t\\,1.5)\\,1.0\\,1.5)"),
            ]
            base = src_label
            parts = []
            for idx, (variant_text, layer_alpha, enable_expr) in enumerate(variants):
                out = out_label if idx == len(variants) - 1 else f"txtm{idx}"
                x_expr, y_expr = self._xy_expr("morph", sx, sy, ph, phase_shift, "t", "text_w", "text_h")
                parts.append(
                    f"{base}drawtext=font='{font}':text='{variant_text}':fontsize={font_size}:"
                    f"fontcolor=0x{color}@{round(alpha * layer_alpha, 2)}:x='{x_expr}':y='{y_expr}':enable='{enable_expr}'[{out}]"
                )
                base = f"[{out}]"
            return ";".join(parts)

        mode_for_xy = "classic" if motion_mode == "pulse_rotate" else motion_mode
        x_expr, y_expr = self._xy_expr(mode_for_xy, sx, sy, ph, phase_shift, "t", "text_w", "text_h")
        if motion_mode == "pulse_rotate":
            size_expr = f"{font_size}*(1+0.10*sin(t*3.0+{ph['px'] + phase_shift:.4f}))"
            alpha_expr = round(alpha * 0.7, 2)
            return (
                f"{src_label}drawtext=font='{font}':text='{safe_text}':fontsize='{size_expr}':"
                f"fontcolor=0x{color}@{alpha_expr}:x='{x_expr}':y='{y_expr}'[{out_label}]"
            )
        return (
            f"{src_label}drawtext=font='{font}':text='{safe_text}':fontsize={font_size}:"
            f"fontcolor=0x{color}@{alpha}:x='{x_expr}':y='{y_expr}'[{out_label}]"
        )

    def _build_image_filter(
        self,
        src_label: str,
        img_label: str,
        out_label: str,
        cfg: Dict[str, object],
        motion_mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
        phase_shift: float,
    ) -> str:
        alpha = round(cfg["opacity"].value() / 100.0, 2)
        size = cfg["size"].value()

        if motion_mode == "ghost":
            split_labels = [f"g{i}" for i in range(7)]
            parts = [f"{img_label}scale={size}:{size},format=rgba,split=7" + "".join(f"[{label}]" for label in split_labels)]
            base = src_label
            for idx, label in enumerate(split_labels):
                x_expr, y_expr = self._xy_expr("classic", sx, sy, ph, phase_shift, f"max(t-{idx * 0.16:.2f},0)", "w", "h")
                layer_alpha = round(max(0.06, alpha * (0.22 + idx * 0.11)), 2)
                wm = f"ghostwm{idx}"
                out = out_label if idx == len(split_labels) - 1 else f"ghostv{idx}"
                parts.append(f"[{label}]colorchannelmixer=aa={layer_alpha}[{wm}]")
                parts.append(f"{base}[{wm}]overlay=x='{x_expr}':y='{y_expr}'[{out}]")
                base = f"[{out}]"
            return ";".join(parts)

        if motion_mode == "brown":
            count = 12
            split_labels = [f"b{i}" for i in range(count)]
            parts = [f"{img_label}format=rgba,split={count}" + "".join(f"[{label}]" for label in split_labels)]
            base = src_label
            for idx, label in enumerate(split_labels):
                factor = 0.22 + (idx % 5) * 0.06
                psize = max(12, int(size * factor))
                x_expr, y_expr = self._brown_xy_expr(sx, sy, ph, phase_shift, idx, "w", "h")
                layer_alpha = round(max(0.06, alpha * 0.4), 2)
                wm = f"brownwm{idx}"
                out = out_label if idx == count - 1 else f"brownv{idx}"
                parts.append(f"[{label}]scale={psize}:{psize},colorchannelmixer=aa={layer_alpha}[{wm}]")
                parts.append(f"{base}[{wm}]overlay=x='{x_expr}':y='{y_expr}'[{out}]")
                base = f"[{out}]"
            return ";".join(parts)

        if motion_mode == "morph":
            x_expr, y_expr = self._xy_expr("morph", sx, sy, ph, phase_shift, "t", "w", "h")
            parts = [
                f"{img_label}scale={size}:{size},format=rgba,split=3[m0][m1][m2]",
                f"[m0]colorchannelmixer=aa={round(alpha * 0.5, 2)}[mm0]",
                f"[m1]hue=s=0,colorchannelmixer=aa={round(alpha * 0.42, 2)}[mm1]",
                f"[m2]eq=contrast=1.25:brightness=0.04,colorchannelmixer=aa={round(alpha * 0.36, 2)}[mm2]",
                f"{src_label}[mm0]overlay=x='{x_expr}':y='{y_expr}':enable='between(mod(t\\,1.5)\\,0\\,0.5)'[mv0]",
                f"[mv0][mm1]overlay=x='{x_expr}':y='{y_expr}':enable='between(mod(t\\,1.5)\\,0.5\\,1.0)'[mv1]",
                f"[mv1][mm2]overlay=x='{x_expr}':y='{y_expr}':enable='between(mod(t\\,1.5)\\,1.0\\,1.5)'[{out_label}]",
            ]
            return ";".join(parts)

        mode_for_xy = "classic" if motion_mode == "pulse_rotate" else motion_mode
        x_expr, y_expr = self._xy_expr(mode_for_xy, sx, sy, ph, phase_shift, "t", "w", "h")
        if motion_mode == "pulse_rotate":
            dynamic_size = f"trunc({size}*(1+0.10*sin(t*3.0+{ph['px'] + phase_shift:.4f}))/2)*2"
            rotate_expr = f"0.261799*sin(t*1.7+{ph['px'] + phase_shift:.4f})"
            return (
                f"{img_label}scale='{dynamic_size}':'{dynamic_size}':eval=frame,format=rgba,"
                f"colorchannelmixer=aa={alpha},rotate='{rotate_expr}':ow='rotw(iw)':oh='roth(ih)':c=none[pwm];"
                f"{src_label}[pwm]overlay=x='{x_expr}':y='{y_expr}'[{out_label}]"
            )

        return (
            f"{img_label}scale={size}:{size},format=rgba,colorchannelmixer=aa={alpha}[wm];"
            f"{src_label}[wm]overlay=x='{x_expr}':y='{y_expr}'[{out_label}]"
        )

    def _build_video_filter(
        self,
        src_label: str,
        video_label: str,
        out_label: str,
        cfg: Dict[str, object],
        motion_mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
        phase_shift: float,
    ) -> str:
        alpha = round(cfg["opacity"].value() / 100.0, 2)
        size = cfg["size"].value()
        mode_for_xy = "classic" if motion_mode == "pulse_rotate" else motion_mode
        x_expr, y_expr = self._xy_expr(mode_for_xy, sx, sy, ph, phase_shift, "t", "w", "h")

        if motion_mode == "pulse_rotate":
            dynamic_size = f"trunc({size}*(1+0.10*sin(t*3.0+{ph['px'] + phase_shift:.4f}))/2)*2"
            rotate_expr = f"0.261799*sin(t*1.7+{ph['px'] + phase_shift:.4f})"
            return (
                f"{video_label}setpts=PTS-STARTPTS,scale='{dynamic_size}':-2:eval=frame,format=rgba,"
                f"colorchannelmixer=aa={alpha},rotate='{rotate_expr}':ow='rotw(iw)':oh='roth(ih)':c=none[vwm];"
                f"{src_label}[vwm]overlay=x='{x_expr}':y='{y_expr}':shortest=1[{out_label}]"
            )

        return (
            f"{video_label}setpts=PTS-STARTPTS,scale={size}:-2,format=rgba,colorchannelmixer=aa={alpha}[vwm];"
            f"{src_label}[vwm]overlay=x='{x_expr}':y='{y_expr}':shortest=1[{out_label}]"
        )

    def _xy_expr(
        self,
        mode: str,
        sx: float,
        sy: float,
        ph: Dict[str, float],
        phase_shift: float,
        t_expr: str,
        w_var: str,
        h_var: str,
    ) -> tuple[str, str]:
        px = ph["px"] + phase_shift
        py = ph["py"] + phase_shift
        x = self._travel_x_expr(t_expr, sx, ph["px"], w_var)
        if mode == "lissajous":
            y = (
                f"(H-{h_var})*(0.5+0.47*(0.76*sin(({t_expr})*{sy * 5.11:.4f}+{py:.4f})"
                f"+0.24*cos(({t_expr})*{sx * 1.41:.4f}+{px * 0.55 + 0.5:.4f})))"
            )
            return x, y
        if mode == "morph":
            y = (
                f"(H-{h_var})*{self._waypoint_expr(t_expr, px, py + 0.45, axis='y')}"
            )
            return x, y
        y = f"(H-{h_var})*{self._waypoint_expr(t_expr, px, py, axis='y')}"
        return x, y

    def _brown_xy_expr(
        self,
        sx: float,
        sy: float,
        ph: Dict[str, float],
        phase_shift: float,
        particle: int,
        w_var: str,
        h_var: str,
    ) -> tuple[str, str]:
        px = ph["px"] + phase_shift + particle * 0.61
        py = ph["py"] + phase_shift + particle * 0.47
        mx = 0.95 + (particle % 4) * 0.11
        my = 0.88 + (particle % 5) * 0.09
        x_offset = ((particle % 5) - 2) * 0.018
        x = f"max(0,min(W-{w_var},({self._travel_x_expr('t', sx, ph['px'], w_var, particle)}+{x_offset:.4f}*W)))"
        y = (
            f"(H-{h_var})*(0.5+0.34*(0.58*cos(t*{sy * my:.4f}+{py:.4f})"
            f"+0.26*sin(t*{sy * 0.56:.4f}+{px * 0.45 + 0.9:.4f})"
            f"+0.16*sin(t*{sy * 2.05:.4f}+{py * 1.05 + particle * 0.24:.4f})))"
        )
        return x, y

    def _travel_x_expr(
        self,
        t_expr: str,
        sx: float,
        seed: float,
        w_var: str,
        particle_index: int = 0,
    ) -> str:
        duration = max(4.5, 8.5 / max(sx * 2.4, 0.18))
        phase_shift = (seed * 0.07 + particle_index * 0.025) % 1.0
        phase = f"mod((({t_expr})/{duration:.4f})+{phase_shift:.4f},1)"
        smooth = f"(({phase})*({phase})*(3-2*({phase})))"
        base = f"((W-{w_var})*{smooth})"
        jitter = self._random_x_jitter_expr(t_expr, px=seed + 1.37, py=seed + 0.83, w_var=w_var, particle_index=particle_index)
        return f"max(0,min(W-{w_var},({base})+({jitter})))"

    def _sweep_expr(self, t_expr: str, sx: float, px: float, particle_index: int = 0) -> str:
        duration = max(3.2, 6.6 / max(sx * 2.8, 0.18))
        phase_shift = (px * 0.03 + particle_index * 0.02) % 0.04
        phase = f"mod((({t_expr})/{duration:.4f})+{phase_shift:.4f},1)"
        smooth = f"(({phase})*({phase})*(3-2*({phase})))"
        return f"(0.002+0.996*{smooth})"

    def _waypoint_expr(self, t_expr: str, px: float, py: float, *, axis: str) -> str:
        segment = 1.45 if axis == "x" else 1.75
        seg_expr = f"(({t_expr})/{segment:.4f})"
        idx_expr = f"floor({seg_expr})"
        frac_expr = f"({seg_expr}-{idx_expr})"
        smooth_expr = f"({frac_expr}*{frac_expr}*(3-2*{frac_expr}))"
        if axis == "x":
            seed = px * 1.7 + py * 0.23 + 0.9
            p0 = self._waypoint_rand_expr(idx_expr, seed)
            p1 = self._waypoint_rand_expr(f"({idx_expr}+1)", seed)
            blend = f"(({p0})*(1-{smooth_expr})+({p1})*{smooth_expr})"
            return f"max(0.02,min(0.98,{blend}))"
        seed = py * 1.5 + px * 0.31 + 1.7
        p0 = self._waypoint_rand_expr(idx_expr, seed)
        p1 = self._waypoint_rand_expr(f"({idx_expr}+1)", seed)
        blend = f"(({p0})*(1-{smooth_expr})+({p1})*{smooth_expr})"
        return f"max(0.02,min(0.98,{blend}))"

    def _waypoint_rand_expr(self, index_expr: str, seed: float) -> str:
        raw = f"({seed:.6f}*0.754877666+(({index_expr})+1)*0.61803398875)"
        frac = f"(({raw})-floor({raw}))"
        return f"(0.03+0.94*{frac})"

    def _random_x_jitter_expr(
        self,
        t_expr: str,
        px: float,
        py: float,
        w_var: str,
        particle_index: int = 0,
    ) -> str:
        noise = self._waypoint_expr(f"(({t_expr})*1.15+{particle_index * 0.13:.4f})", px, py, axis="x")
        centered = f"((({noise})-0.5)*2)"
        amplitude = f"min((W-{w_var})*0.10,W*0.08)"
        return f"(({centered})*({amplitude}))"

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
            self._active_ui["progress"].set_status(f"Đang xử lý: {label}")

    def _stop(self) -> None:
        if self._worker:
            self._worker.request_stop()

    def _on_done(self) -> None:
        if self._active_ui:
            self._active_ui["controls"].set_running(False)
            self._active_ui["progress"].set_status("Hoàn thành")
            self._active_ui["log"].append_line("\nTất cả tác vụ đã xong.")

    def _open_folder(self, path: str) -> None:
        target = path or self._output_dir
        if target and os.path.isdir(target):
            os.startfile(target) if os.name == "nt" else os.system(f'xdg-open "{target}"')

    def _load_settings(self) -> None:
        saved_out = self._settings.get("export.output_dir", "")
        for ui in (self._text_ui, self._image_ui, self._video_ui, self._both_ui):
            if saved_out:
                ui["dir_picker"].set_path(saved_out)
            ui["suffix"].setText(self._settings.get("export.suffix", ui["suffix"].text()))
            ui["codec"].setCurrentText(self._settings.get("export.codec", "libx264"))
            ui["crf"].setValue(self._settings.get("export.crf", 23))
            ui["preset"].setCurrentText(self._settings.get("export.preset", "fast"))
            ui["keep_audio"].setChecked(self._settings.get("export.keep_audio", True))

        for cfg in (self._text_ui["text_cfg"], self._both_ui["text_cfg"]):
            cfg["text"].setText(self._settings.get("watermark.text", "@username"))
            cfg["font"].setCurrentText(self._settings.get("watermark.font_name", "Arial"))
            cfg["size"].setValue(self._settings.get("watermark.font_size", 32))
            cfg["color"] = self._settings.get("watermark.color", "#FFFFFF")
            cfg["color_value"].setText(f"●  {cfg['color']}")
            cfg["color_value"].setStyleSheet(f"color:{cfg['color']}; font-size:20px;")
            cfg["opacity"].setValue(self._settings.get("watermark.opacity", 45))
            self._update_text_preview(cfg)

        for cfg in (self._image_ui["image_cfg"], self._both_ui["image_cfg"]):
            cfg["path"].setText(self._settings.get("watermark.image_path", ""))
            cfg["size"].setValue(self._settings.get("watermark.image_size", 50))
            cfg["opacity"].setValue(self._settings.get("watermark.image_opacity", 50))

        self._video_ui["video_cfg"]["path"].setText(self._settings.get("watermark.video_path", ""))
        self._video_ui["video_cfg"]["size"].setValue(self._settings.get("watermark.video_size", 240))
        self._video_ui["video_cfg"]["opacity"].setValue(self._settings.get("watermark.video_opacity", 70))

        saved_mode = normalize_watermark_mode(self._settings.get("watermark.motion_mode", DEFAULT_WATERMARK_MODE))
        speed_x = int(round(self._settings.get("watermark.speed_x", 0.30) * 100))
        speed_y = int(round(self._settings.get("watermark.speed_y", 0.25) * 100))
        for motion_cfg in (self._text_ui["motion_cfg"], self._image_ui["motion_cfg"], self._video_ui["motion_cfg"], self._both_ui["motion_cfg"]):
            mode_index = motion_cfg["mode"].findData(saved_mode)
            motion_cfg["mode"].setCurrentIndex(max(0, mode_index))
            motion_cfg["speed_x"].setValue(speed_x)
            motion_cfg["speed_y"].setValue(speed_y)
            self._on_motion_mode_changed(motion_cfg)
