"""
Add one or many title text overlays to selected videos.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QSpinBox, QTextEdit, QVBoxLayout, QWidget,
)

from core.ffmpeg_worker import FFmpegTask, FFmpegWorker
from core.settings_manager import SettingsManager
from core.video_utils import VIDEO_EXTS, probe, unique_output_path
from ui.widgets.common import (
    Card, DirPicker, ExportControls, LogBox, MediaInputPanel,
    ProgressSection, form_row, h_separator, layout_row, make_btn,
    make_scroll_page,
)


_POSITION_MODES = [
    "Top Left",
    "Top Center",
    "Top Right",
    "Center",
    "Bottom Left",
    "Bottom Center",
    "Bottom Right",
    "Custom",
]


def _font_choices() -> list[str]:
    families = QFontDatabase.families()
    if "Arial" not in families:
        families = ["Arial", *families]
    return list(dict.fromkeys(families))


@dataclass
class TextLayer:
    text: str = "Tiêu đề"
    font_name: str = "Arial"
    font_size: int = 48
    color: str = "#FFFFFF"
    border_color: str = "#000000"
    border_width: int = 2
    position_mode: str = "Top Center"
    x_pct: float = 50.0
    y_pct: float = 10.0
    start_time: str = "0"
    end_time: str = ""


class TextPreviewWidget(QWidget):
    position_changed = Signal(float, float)
    font_size_changed = Signal(int)
    layer_selected = Signal(int)
    _REF_WIDTH = 1280.0
    _REF_HEIGHT = 720.0
    _CTRL_SIZE = 22.0
    _CTRL_GAP = 6.0
    _CTRL_MARGIN = 14.0
    _CTRL_FONT_PX = 14

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._layers: list[TextLayer] = []
        self._selected = -1
        self._dragging = False
        self._drag_offset = QPointF()
        self._preview_tokens = {
            "part": "1",
            "part_total": "10",
            "part_index": "1",
            "total_parts": "10",
            "video_name": "video_demo",
        }
        self.setMinimumHeight(260)

    def set_layers(self, layers: list[TextLayer]) -> None:
        self._layers = layers
        self.update()

    def set_selected_index(self, index: int) -> None:
        self._selected = index
        self.update()

    def set_preview_tokens(self, tokens: dict[str, str]) -> None:
        self._preview_tokens = tokens
        self.update()

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if not self._layers:
            return

        hit_index = self._hit_test_layer(event.position())
        if hit_index >= 0:
            self.layer_selected.emit(hit_index)

        if self._selected < 0 or self._selected >= len(self._layers):
            return

        layer = self._layers[self._selected]
        rect = self._layer_rect(layer)
        minus_rect, plus_rect = self._resize_button_rects()
        if minus_rect.contains(event.position()):
            self.font_size_changed.emit(max(8, layer.font_size - 4))
            return
        if plus_rect.contains(event.position()):
            self.font_size_changed.emit(min(300, layer.font_size + 4))
            return
        if hit_index == self._selected and rect.contains(event.position()):
            self._dragging = True
            self._drag_offset = event.position() - rect.topLeft()

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if not self._dragging or self._selected < 0 or self._selected >= len(self._layers):
            return
        layer = self._layers[self._selected]
        canvas = self._canvas_rect()
        text_rect = self._text_rect(layer)
        max_x = max(canvas.width() - text_rect.width(), 1.0)
        max_y = max(canvas.height() - text_rect.height(), 1.0)
        x = min(max(event.position().x() - self._drag_offset.x() - canvas.left(), 0.0), max_x)
        y = min(max(event.position().y() - self._drag_offset.y() - canvas.top(), 0.0), max_y)
        self.position_changed.emit(round(x / max_x * 100.0, 2), round(y / max_y * 100.0, 2))

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        self._dragging = False
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        canvas = self._canvas_rect()
        painter.fillRect(self.rect(), QColor("#0F172A"))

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
        painter.drawRoundedRect(canvas, 12, 12)

        painter.setPen(QColor("#94A3B8"))
        painter.drawText(QRectF(canvas.left() + 12, canvas.top() + 10, 220, 24), "Demo vị trí 1280x720")

        for index, layer in enumerate(self._layers):
            rect = self._layer_rect(layer)
            self._draw_layer(painter, layer, rect.topLeft())
            if index == self._selected:
                painter.setPen(QPen(QColor("#60A5FA"), 2))
                painter.drawRoundedRect(rect.adjusted(-6, -6, 6, 6), 10, 10)
                self._draw_resize_controls(painter)

    def _canvas_rect(self) -> QRectF:
        margin = 20.0
        width = self.width() - margin * 2
        height = self.height() - margin * 2
        ratio = 16.0 / 9.0
        if width / height > ratio:
            width = height * ratio
        else:
            height = width / ratio
        left = (self.width() - width) / 2
        top = (self.height() - height) / 2
        return QRectF(left, top, width, height)

    def _text_rect(self, layer: TextLayer) -> QRectF:
        widths, max_width, line_height, total_height = self._line_metrics(layer)
        return QRectF(0, 0, max_width + 20, total_height + 16)

    def _layer_rect(self, layer: TextLayer) -> QRectF:
        canvas = self._canvas_rect()
        text_rect = self._text_rect(layer)
        margin_x = canvas.width() * 40.0 / self._REF_WIDTH
        margin_y = canvas.height() * 40.0 / self._REF_HEIGHT
        x = canvas.left() + margin_x
        y = canvas.top() + margin_y

        if layer.position_mode == "Top Center":
            x = canvas.left() + (canvas.width() - text_rect.width()) / 2
        elif layer.position_mode == "Top Right":
            x = canvas.right() - text_rect.width() - margin_x
        elif layer.position_mode == "Center":
            x = canvas.left() + (canvas.width() - text_rect.width()) / 2
            y = canvas.top() + (canvas.height() - text_rect.height()) / 2
        elif layer.position_mode == "Bottom Left":
            y = canvas.bottom() - text_rect.height() - margin_y
        elif layer.position_mode == "Bottom Center":
            x = canvas.left() + (canvas.width() - text_rect.width()) / 2
            y = canvas.bottom() - text_rect.height() - margin_y
        elif layer.position_mode == "Bottom Right":
            x = canvas.right() - text_rect.width() - margin_x
            y = canvas.bottom() - text_rect.height() - margin_y
        elif layer.position_mode == "Custom":
            max_x = max(canvas.width() - text_rect.width(), 1.0)
            max_y = max(canvas.height() - text_rect.height(), 1.0)
            x = canvas.left() + (layer.x_pct / 100.0) * max_x
            y = canvas.top() + (layer.y_pct / 100.0) * max_y

        return QRectF(x, y, text_rect.width(), text_rect.height())

    def _draw_layer(self, painter: QPainter, layer: TextLayer, point: QPointF) -> None:
        font = QFont(layer.font_name or "Arial")
        font.setPixelSize(self._preview_font_px(layer.font_size))
        painter.setFont(font)
        lines = self._normalized_lines(self._preview_text(layer.text))
        widths, max_width, line_height, _ = self._line_metrics(layer)
        metrics = QFontMetricsF(font)
        baseline_offset = metrics.ascent() + 8

        for index, line in enumerate(lines):
            line_width = widths[index]
            x = point.x() + 10 + (max_width - line_width) / 2
            y = point.y() + baseline_offset + index * line_height

            if layer.border_width > 0:
                border_width = self._preview_border_px(layer.border_width)
                border_pen = QPen(QColor(layer.border_color))
                painter.setPen(border_pen)
                for dx in range(-border_width, border_width + 1):
                    for dy in range(-border_width, border_width + 1):
                        if dx == 0 and dy == 0:
                            continue
                        painter.drawText(QPointF(x + dx, y + dy), line)

            painter.setPen(QColor(layer.color))
            painter.drawText(QPointF(x, y), line)

    def _resize_button_rects(self) -> tuple[QRectF, QRectF]:
        canvas = self._canvas_rect()
        size = self._CTRL_SIZE
        gap = self._CTRL_GAP
        top = canvas.top() + self._CTRL_MARGIN
        right = canvas.right() - self._CTRL_MARGIN
        minus_rect = QRectF(right - size * 2 - gap, top, size, size)
        plus_rect = QRectF(right - size, top, size, size)
        return minus_rect, plus_rect

    def _draw_resize_controls(self, painter: QPainter) -> None:
        minus_rect, plus_rect = self._resize_button_rects()
        ctrl_font = QFont("Segoe UI")
        ctrl_font.setPixelSize(self._CTRL_FONT_PX)
        ctrl_font.setBold(True)
        painter.setFont(ctrl_font)
        for rect, text in ((minus_rect, "-"), (plus_rect, "+")):
            painter.setPen(QPen(QColor("#60A5FA"), 1.5))
            painter.setBrush(QColor("#0F172A"))
            painter.drawRoundedRect(rect, 7, 7)
            painter.setPen(QColor("#E5E7EB"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _normalized_lines(self, text: str) -> list[str]:
        lines = text.splitlines() or [""]
        return [line if line else " " for line in lines]

    def _line_metrics(self, layer: TextLayer) -> tuple[list[float], float, float, float]:
        font = QFont(layer.font_name or "Arial")
        font.setPixelSize(self._preview_font_px(layer.font_size))
        metrics = QFontMetricsF(font)
        lines = self._normalized_lines(self._preview_text(layer.text or "Tiêu đề"))
        widths = [metrics.horizontalAdvance(line) for line in lines]
        max_width = max(widths) if widths else metrics.horizontalAdvance("Tiêu đề")
        line_height = metrics.lineSpacing()
        total_height = line_height * len(lines)
        return widths, max_width, line_height, total_height

    def _preview_text(self, text: str) -> str:
        rendered = text
        for key, value in self._preview_tokens.items():
            rendered = rendered.replace(f"{{{key}}}", value)
        return rendered

    def _hit_test_layer(self, pos: QPointF) -> int:
        for index in range(len(self._layers) - 1, -1, -1):
            if self._layer_rect(self._layers[index]).contains(pos):
                return index
        return -1

    def _preview_scale(self) -> float:
        return max(self._canvas_rect().width() / self._REF_WIDTH, 0.15)

    def _preview_font_px(self, source_px: int) -> int:
        return max(8, int(round(source_px * self._preview_scale())))

    def _preview_border_px(self, source_px: int) -> int:
        return max(1, int(round(source_px * self._preview_scale())))


class TextTitleWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._settings = SettingsManager()
        self._imported_files: List[str] = []
        self._worker: Optional[FFmpegWorker] = None
        self._output_dir = ""
        self._layers: list[TextLayer] = [TextLayer()]
        self._series_groups: dict[str, str] = {}
        self._last_added_paths: list[str] = []
        self._current_index = 0
        self._loading_layer = False
        self._build_ui()
        self._refresh_layer_list()
        self._select_layer(0)
        self._load_settings()

    def set_files(self, files: List[str]) -> None:
        previous = set(self._imported_files)
        self._imported_files = files
        existing = dict(self._series_groups)
        self._series_groups = {path: existing.get(path, self._default_series_group(path)) for path in files}
        self._last_added_paths = [path for path in files if path not in previous]
        self._lbl_files.setText(f"📋  {len(files)} video sẵn sàng")
        self._refresh_series_list()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)
        self._media_panel = MediaInputPanel(
            "Nguồn Video",
            "Có thể chọn nhiều file video hoặc cả thư mục video để xử lý hàng loạt.",
            "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)",
            VIDEO_EXTS,
        )
        self._media_panel.files_changed.connect(self.set_files)
        root.addWidget(self._media_panel)

        series_card = Card("Nhóm Seri")
        series_info = QLabel("Chọn nhiều file bên dưới rồi gán cùng một tên nhóm để Part đếm riêng cho từng cụm video.")
        series_info.setProperty("role", "subtitle")
        series_info.setWordWrap(True)
        series_card.inner.addWidget(series_info)

        self._series_list = QListWidget()
        self._series_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._series_list.setMaximumHeight(140)
        series_card.inner.addWidget(self._series_list)

        series_row = QHBoxLayout()
        self._series_name = QLineEdit()
        self._series_name.setPlaceholderText("Tên nhóm, ví dụ: Video A")
        self._btn_assign_series = make_btn("Gán Nhóm", "primary")
        self._btn_auto_series = make_btn("Tự Nhóm")
        series_row.addWidget(self._series_name, 1)
        series_row.addWidget(self._btn_assign_series)
        series_row.addWidget(self._btn_auto_series)
        series_card.inner.addLayout(series_row)

        self._series_hint = QLabel("Mỗi nhóm sẽ có bộ đếm Part riêng.")
        self._series_hint.setProperty("role", "subtitle")
        series_card.inner.addWidget(self._series_hint)
        root.addWidget(series_card)

        demo_card = Card("Demo Vị Trí")
        demo_info = QLabel("Kéo text đang chọn trong khung demo để căn vị trí thủ công. Nền là khung giả lập trong suốt 1280x720.")
        demo_info.setProperty("role", "subtitle")
        demo_info.setWordWrap(True)
        demo_card.inner.addWidget(demo_info)

        demo_split = QHBoxLayout()
        demo_split.setSpacing(16)

        self._preview = TextPreviewWidget()
        demo_split.addWidget(self._preview, 2)

        layer_panel = QWidget()
        layer_panel.setMinimumWidth(300)
        layer_layout = QVBoxLayout(layer_panel)
        layer_layout.setContentsMargins(0, 0, 0, 0)
        layer_layout.setSpacing(10)

        layer_title = QLabel("Danh Sách Text")
        layer_title.setProperty("role", "section")
        layer_layout.addWidget(layer_title)

        layer_btns = QHBoxLayout()
        self._btn_add_layer = make_btn("➕  Thêm Text", "primary")
        self._btn_dup_layer = make_btn("⧉  Nhân Bản")
        self._btn_del_layer = make_btn("🗑  Xóa Text", "danger")
        layer_btns.addWidget(self._btn_add_layer)
        layer_btns.addWidget(self._btn_dup_layer)
        layer_btns.addWidget(self._btn_del_layer)
        layer_layout.addLayout(layer_btns)

        self._layer_list = QListWidget()
        self._layer_list.setMinimumHeight(260)
        layer_layout.addWidget(self._layer_list, 1)

        demo_split.addWidget(layer_panel, 1)
        demo_card.inner.addLayout(demo_split)
        root.addWidget(demo_card)

        card = Card("Thông Số Text Đang Chọn")
        self._txt = QTextEdit()
        self._txt.setMinimumHeight(78)
        self._txt.setMaximumHeight(110)
        card.inner.addLayout(form_row("Nội dung:", self._txt))
        token_hint = QLabel("Mẹo: nhấn Enter để xuống dòng. Dùng token như {part}, {part_total}, {video_name}.")
        token_hint.setProperty("role", "subtitle")
        card.inner.addWidget(token_hint)

        self._font_name = QComboBox()
        self._font_name.setEditable(False)
        self._font_name.addItems(_font_choices())
        self._font_name.setCurrentText("Arial")
        card.inner.addLayout(form_row("Font name:", self._font_name))

        self._font_size = QSpinBox()
        self._font_size.setRange(8, 300)
        self._font_size.setValue(48)
        self._font_size.setSuffix(" px")
        card.inner.addLayout(form_row("Font size:", self._font_size))

        color_row = QHBoxLayout()
        self._color_lbl = QLabel("●  #FFFFFF")
        self._color_lbl.setStyleSheet("color:#FFFFFF; font-size:20px;")
        self._color_btn = make_btn("🎨  Màu chữ")
        color_row.addWidget(self._color_lbl)
        color_row.addWidget(self._color_btn)
        color_row.addStretch()
        card.inner.addWidget(layout_row("Màu chữ:", color_row))

        border_row = QHBoxLayout()
        self._border_lbl = QLabel("●  #000000")
        self._border_lbl.setStyleSheet("color:#000000; font-size:20px; background:#888; border-radius:4px; padding:0 4px;")
        self._border_btn = make_btn("🎨  Màu viền")
        border_row.addWidget(self._border_lbl)
        border_row.addWidget(self._border_btn)
        border_row.addStretch()
        card.inner.addWidget(layout_row("Màu viền:", border_row))

        self._border_w = QSpinBox()
        self._border_w.setRange(0, 20)
        self._border_w.setValue(2)
        card.inner.addLayout(form_row("Độ dày viền:", self._border_w))
        card.inner.addWidget(h_separator())

        self._pos_preset = QComboBox()
        self._pos_preset.addItems(_POSITION_MODES)
        card.inner.addLayout(form_row("Vị trí nhanh:", self._pos_preset))

        self._pos_x = QDoubleSpinBox()
        self._pos_x.setRange(0, 100)
        self._pos_x.setDecimals(2)
        self._pos_x.setSuffix(" %")
        card.inner.addLayout(form_row("X thủ công:", self._pos_x))

        self._pos_y = QDoubleSpinBox()
        self._pos_y.setRange(0, 100)
        self._pos_y.setDecimals(2)
        self._pos_y.setSuffix(" %")
        card.inner.addLayout(form_row("Y thủ công:", self._pos_y))
        card.inner.addWidget(h_separator())

        self._start_t = QLineEdit("0")
        card.inner.addLayout(form_row("Bắt đầu (giây):", self._start_t))

        self._end_t = QLineEdit()
        self._end_t.setPlaceholderText("Để trống = hết video")
        card.inner.addLayout(form_row("Kết thúc (giây):", self._end_t))
        root.addWidget(card)

        exp_card = Card("Xuất Video")
        self._dir_picker = DirPicker("Thư mục xuất:")
        exp_card.inner.addWidget(self._dir_picker)

        self._suffix = QLineEdit("_title")
        exp_card.inner.addLayout(form_row("Hậu tố:", self._suffix))

        self._codec = QComboBox()
        self._codec.addItems(["libx264", "libx265"])
        exp_card.inner.addLayout(form_row("Codec:", self._codec))

        self._crf = QSpinBox()
        self._crf.setRange(0, 51)
        self._crf.setValue(23)
        exp_card.inner.addLayout(form_row("CRF:", self._crf))

        self._preset = QComboBox()
        self._preset.addItems(["ultrafast", "veryfast", "fast", "medium"])
        self._preset.setCurrentText("fast")
        exp_card.inner.addLayout(form_row("Preset:", self._preset))

        self._keep_audio = QCheckBox("Giữ âm thanh gốc")
        self._keep_audio.setChecked(True)
        exp_card.inner.addWidget(self._keep_audio)

        self._lbl_files = QLabel("0 video sẵn sàng")
        self._lbl_files.setProperty("role", "subtitle")
        exp_card.inner.addWidget(self._lbl_files)

        self._progress = ProgressSection()
        exp_card.inner.addWidget(self._progress)

        self._controls = ExportControls()
        exp_card.inner.addWidget(self._controls)
        root.addWidget(exp_card)

        self._log = LogBox()
        root.addWidget(self._log, 1)
        outer.addWidget(make_scroll_page(page))

        self._btn_add_layer.clicked.connect(self._add_layer)
        self._btn_dup_layer.clicked.connect(self._duplicate_layer)
        self._btn_del_layer.clicked.connect(self._delete_layer)
        self._btn_assign_series.clicked.connect(self._assign_series_group)
        self._btn_auto_series.clicked.connect(self._auto_series_group)
        self._layer_list.currentRowChanged.connect(self._select_layer)
        self._preview.layer_selected.connect(self._on_preview_layer_selected)
        self._preview.position_changed.connect(self._on_preview_drag)
        self._preview.font_size_changed.connect(self._on_preview_font_resize)
        self._controls.start_clicked.connect(self._start)
        self._controls.stop_clicked.connect(self._stop)
        self._controls.open_folder_clicked.connect(self._open_folder)
        self._color_btn.clicked.connect(lambda: self._pick_color("text"))
        self._border_btn.clicked.connect(lambda: self._pick_color("border"))

        self._txt.textChanged.connect(self._update_current_layer)
        self._font_name.currentTextChanged.connect(self._update_current_layer)
        self._font_size.valueChanged.connect(self._update_current_layer)
        self._border_w.valueChanged.connect(self._update_current_layer)
        self._pos_preset.currentTextChanged.connect(self._update_current_layer)
        self._pos_x.valueChanged.connect(self._update_current_layer)
        self._pos_y.valueChanged.connect(self._update_current_layer)
        self._start_t.textChanged.connect(self._update_current_layer)
        self._end_t.textChanged.connect(self._update_current_layer)

    def _add_layer(self) -> None:
        self._layers.append(TextLayer(text=f"Tiêu đề {len(self._layers) + 1}"))
        self._refresh_layer_list()
        self._select_layer(len(self._layers) - 1)

    def _duplicate_layer(self) -> None:
        layer = self._current_layer()
        if not layer:
            return
        self._layers.append(TextLayer(**layer.__dict__))
        self._refresh_layer_list()
        self._select_layer(len(self._layers) - 1)

    def _delete_layer(self) -> None:
        if len(self._layers) == 1:
            QMessageBox.warning(self, "Không thể xóa", "Phải giữ lại ít nhất một text.")
            return
        row = self._layer_list.currentRow()
        if row < 0:
            return
        self._layers.pop(row)
        self._refresh_layer_list()
        self._select_layer(max(0, row - 1))

    def _assign_series_group(self) -> None:
        name = self._series_name.text().strip()
        if not name:
            QMessageBox.warning(self, "Thiếu tên nhóm", "Nhập tên nhóm trước khi gán.")
            return
        items = self._series_list.selectedItems()
        if not items:
            QMessageBox.warning(self, "Chưa chọn file", "Chọn một hoặc nhiều file để gán nhóm.")
            return
        for item in items:
            path = item.data(Qt.ItemDataRole.UserRole)
            self._series_groups[path] = name
        self._refresh_series_list()

    def _auto_series_group(self) -> None:
        self._series_groups = {path: self._default_series_group(path) for path in self._imported_files}
        self._refresh_series_list()

    def _refresh_layer_list(self) -> None:
        self._layer_list.blockSignals(True)
        self._layer_list.clear()
        for idx, layer in enumerate(self._layers, 1):
            item = QListWidgetItem(f"{idx}. {layer.text or 'Text trống'}")
            self._layer_list.addItem(item)
        self._layer_list.blockSignals(False)
        self._preview.set_layers(self._layers)

    def _refresh_series_list(self) -> None:
        if not hasattr(self, "_series_list"):
            return
        selected_batch = set(self._last_added_paths)
        self._series_list.setUpdatesEnabled(False)
        blocker = QSignalBlocker(self._series_list)
        self._series_list.clear()
        group_counts: dict[str, int] = {}
        for path in self._imported_files:
            group = self._series_groups.get(path, self._default_series_group(path))
            group_counts[group] = group_counts.get(group, 0) + 1
            item = QListWidgetItem(f"[{group}] {Path(path).name}")
            item.setToolTip(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self._series_list.addItem(item)
            if path in selected_batch:
                item.setSelected(True)
        del blocker
        self._series_list.setUpdatesEnabled(True)
        if group_counts:
            summary = " • ".join(f"{name}: {count}" for name, count in sorted(group_counts.items()))
            if selected_batch:
                self._series_hint.setText(f"Đã tự chọn {len(selected_batch)} file vừa thêm. Nhóm hiện tại: {summary}")
            else:
                self._series_hint.setText(f"Nhóm hiện tại: {summary}")
        else:
            self._series_hint.setText("Mỗi nhóm sẽ có bộ đếm Part riêng.")
        self._update_preview_tokens()

    def _update_preview_tokens(self) -> None:
        if not hasattr(self, "_preview"):
            return
        path = self._selected_preview_path()
        if path:
            meta = self._build_series_metadata()
            part, total = meta.get(path, (1, 1))
            tokens = {
                "part": str(part),
                "part_total": str(total),
                "part_index": str(part),
                "total_parts": str(total),
                "video_name": Path(path).stem,
            }
        else:
            tokens = {
                "part": "1",
                "part_total": "1",
                "part_index": "1",
                "total_parts": "1",
                "video_name": "video_demo",
            }
        self._preview.set_preview_tokens(tokens)

    def _selected_preview_path(self) -> str:
        items = self._series_list.selectedItems() if hasattr(self, "_series_list") else []
        if items:
            return items[0].data(Qt.ItemDataRole.UserRole)
        return self._imported_files[0] if self._imported_files else ""

    def _select_layer(self, index: int) -> None:
        if index < 0 or index >= len(self._layers):
            return
        self._current_index = index
        self._layer_list.blockSignals(True)
        self._layer_list.setCurrentRow(index)
        self._layer_list.blockSignals(False)
        self._loading_layer = True
        layer = self._layers[index]
        self._txt.setPlainText(layer.text)
        self._font_name.setCurrentText(layer.font_name)
        self._font_size.setValue(layer.font_size)
        self._set_color_labels(layer.color, layer.border_color)
        self._border_w.setValue(layer.border_width)
        self._pos_preset.setCurrentText(layer.position_mode)
        self._pos_x.setValue(layer.x_pct)
        self._pos_y.setValue(layer.y_pct)
        self._start_t.setText(layer.start_time)
        self._end_t.setText(layer.end_time)
        self._toggle_custom_position_fields()
        self._loading_layer = False
        self._preview.set_selected_index(index)
        self._preview.set_layers(self._layers)

    def _current_layer(self) -> Optional[TextLayer]:
        if 0 <= self._current_index < len(self._layers):
            return self._layers[self._current_index]
        return None

    def _set_color_labels(self, color: str, border_color: str) -> None:
        self._color_lbl.setText(f"●  {color}")
        self._color_lbl.setStyleSheet(f"color:{color}; font-size:20px;")
        self._border_lbl.setText(f"●  {border_color}")
        self._border_lbl.setStyleSheet(
            f"color:{border_color}; font-size:20px; background:#888; border-radius:4px; padding:0 4px;"
        )

    def _toggle_custom_position_fields(self) -> None:
        custom = self._pos_preset.currentText() == "Custom"
        self._pos_x.setEnabled(custom)
        self._pos_y.setEnabled(custom)

    def _update_current_layer(self, *_args) -> None:
        if self._loading_layer:
            return
        layer = self._current_layer()
        if not layer:
            return
        layer.text = self._txt.toPlainText()
        layer.font_name = self._font_name.currentText().strip() or "Arial"
        layer.font_size = self._font_size.value()
        layer.border_width = self._border_w.value()
        layer.position_mode = self._pos_preset.currentText()
        layer.x_pct = self._pos_x.value()
        layer.y_pct = self._pos_y.value()
        layer.start_time = self._start_t.text().strip() or "0"
        layer.end_time = self._end_t.text().strip()
        self._toggle_custom_position_fields()
        self._refresh_layer_list()
        self._preview.set_selected_index(self._current_index)

    def _pick_color(self, target: str) -> None:
        from PySide6.QtGui import QColor

        layer = self._current_layer()
        if not layer:
            return
        current = layer.color if target == "text" else layer.border_color
        color = QColorDialog.getColor(QColor(current), self)
        if not color.isValid():
            return
        hex_col = color.name().upper()
        if target == "text":
            layer.color = hex_col
        else:
            layer.border_color = hex_col
        self._set_color_labels(layer.color, layer.border_color)
        self._preview.set_layers(self._layers)

    def _on_preview_drag(self, x_pct: float, y_pct: float) -> None:
        layer = self._current_layer()
        if not layer:
            return
        layer.position_mode = "Custom"
        layer.x_pct = x_pct
        layer.y_pct = y_pct
        self._loading_layer = True
        self._pos_preset.setCurrentText("Custom")
        self._pos_x.setValue(x_pct)
        self._pos_y.setValue(y_pct)
        self._toggle_custom_position_fields()
        self._loading_layer = False
        self._preview.set_layers(self._layers)

    def _on_preview_font_resize(self, size: int) -> None:
        layer = self._current_layer()
        if not layer:
            return
        layer.font_size = size
        self._loading_layer = True
        self._font_size.setValue(size)
        self._loading_layer = False
        self._refresh_layer_list()
        self._preview.set_selected_index(self._current_index)

    def _on_preview_layer_selected(self, index: int) -> None:
        self._select_layer(index)
        self._txt.setFocus()

    def _start(self) -> None:
        out_dir = self._dir_picker.path()
        if not out_dir:
            QMessageBox.warning(self, "Thiếu", "Chưa chọn thư mục xuất.")
            return
        if not self._imported_files:
            QMessageBox.warning(self, "Thiếu", "Chưa chọn video nào.")
            return
        if not any(layer.text.strip() for layer in self._layers):
            QMessageBox.warning(self, "Thiếu", "Chưa có text nào hợp lệ.")
            return

        os.makedirs(out_dir, exist_ok=True)
        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        tasks = self._build_tasks(out_dir, ffmpeg)
        if not tasks:
            QMessageBox.warning(self, "Lỗi", "Không tạo được task nào.")
            return

        self._output_dir = out_dir
        self._progress.reset()
        self._log.clear_log()
        self._controls.set_running(True)

        self._worker = FFmpegWorker(tasks, ffmpeg)
        self._worker.overall_progress.connect(self._progress.set_overall)
        self._worker.file_progress.connect(self._progress.set_file)
        self._worker.log_line.connect(self._log.append_line)
        self._worker.task_started.connect(lambda label: self._progress.set_status(f"Đang: {label}"))
        self._worker.all_finished.connect(self._on_done)
        self._worker.start()

    def _stop(self) -> None:
        if self._worker:
            self._worker.request_stop()

    def _on_done(self) -> None:
        self._controls.set_running(False)
        self._progress.set_status("✅  Hoàn thành!")

    def _open_folder(self) -> None:
        path = self._output_dir or self._dir_picker.path()
        if path and os.path.isdir(path):
            os.startfile(path) if os.name == "nt" else os.system(f'xdg-open "{path}"')

    def _build_tasks(self, out_dir: str, ffmpeg: str) -> List[FFmpegTask]:
        tasks: List[FFmpegTask] = []
        suffix = self._suffix.text().strip() or "_title"
        codec = self._codec.currentText()
        crf = str(self._crf.value())
        preset = self._preset.currentText()
        series_meta = self._build_series_metadata()

        for path in self._imported_files:
            if not os.path.isfile(path):
                continue
            p = Path(path)
            out_path = unique_output_path(out_dir, p.stem, suffix, p.suffix)
            info = probe(path, self._settings.get("ffprobe_path", "ffprobe"))
            duration = info.get("duration", 0)
            vf = ",".join(
                self._layer_to_filter(layer, path, series_meta)
                for layer in self._layers
                if layer.text.strip()
            )
            cmd = [ffmpeg, "-y", "-i", path, "-vf", vf, "-c:v", codec, "-crf", crf, "-preset", preset]
            cmd += ["-c:a", "copy" if self._keep_audio.isChecked() else "none", out_path]
            tasks.append(FFmpegTask(cmd=cmd, input_path=path, output_path=out_path, duration=duration, label=p.name))
        return tasks

    def _layer_to_filter(self, layer: TextLayer, path: str, series_meta: dict[str, tuple[int, int]]) -> str:
        lines = self._render_layer_lines(layer, path, series_meta)
        if not lines:
            return ""
        widths, max_width, line_height, _ = self._measure_lines(layer, lines)
        filters: list[str] = []
        for index, line in enumerate(lines):
            safe_text = line.replace("'", "\\'").replace(":", "\\:")
            x_expr, y_expr = self._layer_position_expr(layer, widths[index], max_width, line_height, index, len(lines))
            enable_expr = f"between(t,{layer.start_time},{layer.end_time})" if layer.end_time else f"gte(t,{layer.start_time})"
            font_name = (layer.font_name or "Arial").replace("'", "\\'")
            font_color = "0x" + layer.color.lstrip("#")
            border_color = "0x" + layer.border_color.lstrip("#")
            filters.append(
                f"drawtext=font='{font_name}':text='{safe_text}':"
                f"fontsize={layer.font_size}:fontcolor={font_color}:"
                f"borderw={layer.border_width}:bordercolor={border_color}:"
                f"x='{x_expr}':y='{y_expr}':enable='{enable_expr}'"
            )
        return ",".join(filters)

    def _layer_position_expr(
        self,
        layer: TextLayer,
        line_width: float,
        block_width: float,
        line_height: float,
        line_index: int,
        line_count: int,
    ) -> tuple[str, str]:
        block_height = line_height * line_count
        y_offset = line_index * line_height
        margin_x_expr = "(w*0.03125)"
        margin_y_expr = "(h*0.0555556)"
        if layer.position_mode == "Top Left":
            return margin_x_expr, f"{margin_y_expr}+{y_offset:.2f}"
        if layer.position_mode == "Top Center":
            return "(w-text_w)/2", f"{margin_y_expr}+{y_offset:.2f}"
        if layer.position_mode == "Top Right":
            return f"w-text_w-{margin_x_expr}", f"{margin_y_expr}+{y_offset:.2f}"
        if layer.position_mode == "Center":
            center_y = f"((h-{block_height:.2f})/2)+{y_offset:.2f}"
            return "(w-text_w)/2", center_y
        if layer.position_mode == "Bottom Left":
            return margin_x_expr, f"(h-{block_height:.2f}-{margin_y_expr})+{y_offset:.2f}"
        if layer.position_mode == "Bottom Center":
            return "(w-text_w)/2", f"(h-{block_height:.2f}-{margin_y_expr})+{y_offset:.2f}"
        if layer.position_mode == "Bottom Right":
            return f"w-text_w-{margin_x_expr}", f"(h-{block_height:.2f}-{margin_y_expr})+{y_offset:.2f}"
        base_x = f"(({layer.x_pct}/100)*(w-{block_width:.2f}))+{(block_width - line_width) / 2:.2f}"
        base_y = f"(({layer.y_pct}/100)*(h-{block_height:.2f}))+{y_offset:.2f}"
        return base_x, base_y

    def _measure_lines(self, layer: TextLayer, lines: list[str]) -> tuple[list[float], float, float, float]:
        font = QFont(layer.font_name or "Arial")
        font.setPixelSize(layer.font_size)
        metrics = QFontMetricsF(font)
        safe_lines = [line if line else " " for line in lines]
        widths = [metrics.horizontalAdvance(line) for line in safe_lines]
        max_width = max(widths) if widths else metrics.horizontalAdvance("Tiêu đề")
        line_height = metrics.lineSpacing()
        total_height = line_height * len(safe_lines)
        return widths, max_width, line_height, total_height

    def _render_layer_lines(self, layer: TextLayer, path: str, series_meta: dict[str, tuple[int, int]]) -> list[str]:
        part, total = series_meta.get(path, (1, 1))
        stem = Path(path).stem
        text = layer.text.replace("{part}", str(part)).replace("{part_total}", str(total))
        text = text.replace("{part_index}", str(part)).replace("{total_parts}", str(total))
        text = text.replace("{video_name}", stem)
        return text.splitlines() or [text]

    def _build_series_metadata(self) -> dict[str, tuple[int, int]]:
        groups: dict[str, list[str]] = {}
        for path in self._imported_files:
            key = self._series_groups.get(path, self._default_series_group(path))
            groups.setdefault(key, []).append(path)

        meta: dict[str, tuple[int, int]] = {}
        for paths in groups.values():
            total = len(paths)
            for index, path in enumerate(paths, 1):
                meta[path] = (index, total)
        return meta

    def _default_series_group(self, path: str) -> str:
        p = Path(path)
        stem = re.sub(r"([_\-\s]?\d+)$", "", p.stem).strip("_- ")
        return stem or p.stem

    def _load_settings(self) -> None:
        out = self._settings.get("export.output_dir", "")
        if out:
            self._dir_picker.set_path(out)
