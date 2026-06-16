"""
Apply a background image under videos with a horizontal feathered mask.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.ffmpeg_worker import FFmpegTask, FFmpegWorker
from core.settings_manager import SettingsManager
from core.video_utils import IMAGE_EXTS, VIDEO_EXTS, probe, unique_output_path
from ui.widgets.common import (
    Card,
    DirPicker,
    ExportControls,
    FilePicker,
    LogBox,
    MediaInputPanel,
    ProgressSection,
    form_row,
)


class _MaskPreviewWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._background = QPixmap()
        self._position_pct = 70
        self._feather_pct = 0
        self._rotation = 0
        self.setMinimumHeight(280)

    def configure(self, bg_path: str, position_pct: int, feather_pct: int, rotation: int) -> None:
        self._position_pct = max(0, min(position_pct, 100))
        self._feather_pct = max(0, min(feather_pct, 100))
        self._rotation = 180 if rotation == 180 else 0
        if bg_path and os.path.isfile(bg_path):
            pixmap = QPixmap(bg_path)
            self._background = pixmap if not pixmap.isNull() else QPixmap()
        else:
            self._background = QPixmap()
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#0F172A"))

        canvas = self._canvas_rect()
        painter.setPen(QPen(QColor("#475569"), 1, Qt.PenStyle.DashLine))
        painter.drawRoundedRect(canvas, 12, 12)

        if not self._background.isNull():
            scaled = self._background.scaled(
                int(canvas.width()),
                int(canvas.height()),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            crop_x = max(0, (scaled.width() - int(canvas.width())) // 2)
            crop_y = max(0, (scaled.height() - int(canvas.height())) // 2)
            painter.drawPixmap(canvas.topLeft().toPoint(), scaled.copy(crop_x, crop_y, int(canvas.width()), int(canvas.height())))
        else:
            painter.fillRect(canvas, QColor("#84CC16"))

        gradient_top, gradient_bottom = self._mask_bounds(canvas)
        video_rect = QRectF(canvas)
        alpha_fill = QColor(255, 255, 255, 24)
        painter.fillRect(video_rect, alpha_fill)

        if self._feather_pct <= 0:
            masked = QRectF(canvas)
            if self._rotation == 180:
                masked.setBottom(gradient_top)
            else:
                masked.setTop(gradient_bottom)
            painter.fillRect(masked, QColor(0, 0, 0, 0))
            painter.fillRect(masked, QColor(132, 204, 22, 140))
        else:
            if self._rotation == 180:
                solid = QRectF(canvas.left(), gradient_bottom, canvas.width(), canvas.bottom() - gradient_bottom)
                painter.fillRect(QRectF(canvas.left(), canvas.top(), canvas.width(), max(0.0, gradient_top - canvas.top())), QColor(132, 204, 22))
                grad = QLinearGradient(QPointF(canvas.left(), gradient_top), QPointF(canvas.left(), gradient_bottom))
                grad.setColorAt(0.0, QColor(132, 204, 22, 255))
                grad.setColorAt(1.0, QColor(132, 204, 22, 0))
                painter.fillRect(QRectF(canvas.left(), gradient_top, canvas.width(), max(1.0, gradient_bottom - gradient_top)), grad)
                painter.fillRect(solid, QColor(0, 0, 0, 0))
            else:
                solid = QRectF(canvas.left(), canvas.top(), canvas.width(), max(0.0, gradient_top - canvas.top()))
                painter.fillRect(QRectF(canvas.left(), gradient_bottom, canvas.width(), canvas.bottom() - gradient_bottom), QColor(132, 204, 22))
                grad = QLinearGradient(QPointF(canvas.left(), gradient_top), QPointF(canvas.left(), gradient_bottom))
                grad.setColorAt(0.0, QColor(132, 204, 22, 0))
                grad.setColorAt(1.0, QColor(132, 204, 22, 255))
                painter.fillRect(QRectF(canvas.left(), gradient_top, canvas.width(), max(1.0, gradient_bottom - gradient_top)), grad)
                painter.fillRect(solid, QColor(0, 0, 0, 0))

        painter.setPen(QPen(QColor("#FFFFFF"), 1))
        painter.drawLine(
            QPointF(canvas.left(), (gradient_top + gradient_bottom) / 2.0),
            QPointF(canvas.right(), (gradient_top + gradient_bottom) / 2.0),
        )
        painter.setPen(QColor("#E2E8F0"))
        painter.drawText(QRectF(canvas.left() + 12, canvas.top() + 10, 280, 22), "Preview mặt nạ ngang")

    def _canvas_rect(self) -> QRectF:
        margin = 20.0
        width = self.width() - margin * 2
        height = self.height() - margin * 2
        ratio = 9.0 / 16.0
        if width / height > ratio:
            width = height * ratio
        else:
            height = width / ratio
        return QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height)

    def _mask_bounds(self, canvas: QRectF) -> tuple[float, float]:
        center_y = canvas.top() + canvas.height() * (self._position_pct / 100.0)
        feather_px = canvas.height() * (self._feather_pct / 100.0) * 0.35
        top = max(canvas.top(), center_y - feather_px / 2.0)
        bottom = min(canvas.bottom(), center_y + feather_px / 2.0)
        return top, bottom


class _SliderSpinField(QWidget):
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
        self.spin.setFixedWidth(96)
        layout.addWidget(self.spin)

        self.slider.valueChanged.connect(self.spin.setValue)
        self.spin.valueChanged.connect(self.slider.setValue)

    def value(self) -> int:
        return self.spin.value()

    def setValue(self, value: int) -> None:
        self.spin.setValue(value)


class BackgroundMaskWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._settings = SettingsManager()
        self._imported_files: List[str] = []
        self._worker: Optional[FFmpegWorker] = None
        self._output_dir = ""
        self._build_ui()
        self._load_settings()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)

        self._media_panel = MediaInputPanel(
            "Nguồn Video",
            "Chọn video cần chèn ảnh nền phía dưới rồi áp mặt nạ ngang có lông vũ.",
            "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)",
            VIDEO_EXTS,
        )
        self._media_panel.files_changed.connect(self.set_files)
        root.addWidget(self._media_panel)

        editor_card = Card("Ảnh nền + Mặt nạ")
        self._bg_picker = FilePicker("Ảnh nền:", "Image Files (*.png *.jpg *.jpeg *.webp)")
        editor_card.inner.addWidget(self._bg_picker)

        self._preview = _MaskPreviewWidget()
        editor_card.inner.addWidget(self._preview)

        self._mask_type = QComboBox()
        self._mask_type.addItem("Ngang")
        self._mask_type.setEnabled(False)
        editor_card.inner.addLayout(form_row("Mặt nạ:", self._mask_type))

        self._rotation = QComboBox()
        self._rotation.addItem("0°", 0)
        self._rotation.addItem("180°", 180)
        editor_card.inner.addLayout(form_row("Xoay:", self._rotation))

        self._position = _SliderSpinField(0, 100, 70, "%")
        editor_card.inner.addLayout(form_row("Vị trí mask:", self._position))

        self._feather = _SliderSpinField(0, 100, 0, "%")
        editor_card.inner.addLayout(form_row("Lông vũ:", self._feather))

        help_text = QLabel(
            "Lông vũ 0% giữ mép cắt cứng. Lông vũ 100% làm vùng chuyển giữa video và ảnh nền mờ dần như demo."
        )
        help_text.setProperty("role", "subtitle")
        help_text.setWordWrap(True)
        editor_card.inner.addWidget(help_text)
        root.addWidget(editor_card)

        export_card = Card("Xuất video")
        self._dir_picker = DirPicker("Thư mục xuất:")
        export_card.inner.addWidget(self._dir_picker)

        self._suffix = QLineEdit("_bg_mask")
        export_card.inner.addLayout(form_row("Hậu tố:", self._suffix))

        self._crf = QSpinBox()
        self._crf.setRange(0, 51)
        self._crf.setValue(23)
        export_card.inner.addLayout(form_row("CRF:", self._crf))

        self._preset = QComboBox()
        self._preset.addItems(["ultrafast", "veryfast", "fast", "medium", "slow"])
        self._preset.setCurrentText("fast")
        export_card.inner.addLayout(form_row("Preset:", self._preset))

        self._files_label = QLabel("0 video sẵn sàng")
        self._files_label.setProperty("role", "subtitle")
        export_card.inner.addWidget(self._files_label)
        root.addWidget(export_card)

        self._progress = ProgressSection()
        root.addWidget(self._progress)
        self._controls = ExportControls()
        self._controls.start_clicked.connect(self._start)
        self._controls.stop_clicked.connect(self._stop)
        self._controls.open_folder_clicked.connect(lambda: self._open_folder(self._dir_picker.path()))
        root.addWidget(self._controls)
        self._log = LogBox()
        root.addWidget(self._log, 1)

        self._bg_picker.path_changed.connect(lambda _v: self._on_editor_changed())
        self._rotation.currentIndexChanged.connect(lambda _v: self._on_editor_changed())
        self._position.slider.valueChanged.connect(lambda _v: self._on_editor_changed())
        self._feather.slider.valueChanged.connect(lambda _v: self._on_editor_changed())
        self._dir_picker.path_changed.connect(lambda _v: self._save_settings())
        self._suffix.textChanged.connect(lambda _v: self._save_settings())
        self._crf.valueChanged.connect(lambda _v: self._save_settings())
        self._preset.currentTextChanged.connect(lambda _v: self._save_settings())

    def set_files(self, files: List[str]) -> None:
        self._imported_files = [path for path in files if Path(path).suffix.lower() in VIDEO_EXTS]
        self._files_label.setText(f"{len(self._imported_files)} video sẵn sàng")
        self._save_settings()

    def _on_editor_changed(self) -> None:
        self._preview.configure(
            self._bg_picker.path(),
            self._position.value(),
            self._feather.value(),
            self._rotation.currentData() or 0,
        )
        self._save_settings()

    def _validate_start(self, out_dir: str) -> bool:
        if self._worker and self._worker.isRunning():
            QMessageBox.warning(self, "Đang chạy", "Hãy dừng tiến trình hiện tại trước.")
            return False
        if not self._imported_files:
            QMessageBox.warning(self, "Thiếu video", "Chưa import video nào.")
            return False
        bg_path = self._bg_picker.path()
        if not bg_path or not os.path.isfile(bg_path) or Path(bg_path).suffix.lower() not in IMAGE_EXTS:
            QMessageBox.warning(self, "Thiếu ảnh nền", "Hãy chọn file ảnh nền hợp lệ.")
            return False
        if not out_dir:
            QMessageBox.warning(self, "Thiếu", "Chưa chọn thư mục xuất.")
            return False
        os.makedirs(out_dir, exist_ok=True)
        return True

    def _start(self) -> None:
        out_dir = self._dir_picker.path()
        if not self._validate_start(out_dir):
            return

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        ffprobe = self._settings.get("ffprobe_path", "ffprobe")
        bg_path = self._bg_picker.path()
        suffix = self._suffix.text().strip() or "_bg_mask"
        tasks: List[FFmpegTask] = []

        self._log.clear_log()
        for path in self._imported_files:
            if not os.path.isfile(path):
                continue
            info = probe(path, ffprobe)
            duration = float(info.get("duration", 0.0) or 0.0)
            width = int(info.get("width", 0) or 0)
            height = int(info.get("height", 0) or 0)
            has_audio = bool(info.get("has_audio", False))
            if duration <= 0 or width <= 0 or height <= 0:
                self._log.append_line(f"Bỏ qua {Path(path).name}: không đọc được thông tin video.")
                continue
            out_path = unique_output_path(out_dir, Path(path).stem, suffix, Path(path).suffix)
            cmd = self._build_cmd(
                ffmpeg=ffmpeg,
                video_path=path,
                bg_path=bg_path,
                out_path=out_path,
                width=width,
                height=height,
                has_audio=has_audio,
            )
            tasks.append(
                FFmpegTask(
                    cmd=cmd,
                    input_path=path,
                    output_path=out_path,
                    duration=duration,
                    label=Path(out_path).name,
                )
            )

        if not tasks:
            QMessageBox.warning(self, "Không có task", "Không tạo được video đầu ra nào.")
            return

        self._output_dir = out_dir
        self._progress.reset()
        self._controls.set_running(True)
        self._worker = FFmpegWorker(tasks, ffmpeg)
        self._worker.overall_progress.connect(self._progress.set_overall)
        self._worker.file_progress.connect(self._progress.set_file)
        self._worker.log_line.connect(self._log.append_line)
        self._worker.task_started.connect(lambda label: self._progress.set_status(f"Đang: {label}"))
        self._worker.all_finished.connect(self._on_done)
        self._worker.start()

    def _build_cmd(
        self,
        *,
        ffmpeg: str,
        video_path: str,
        bg_path: str,
        out_path: str,
        width: int,
        height: int,
        has_audio: bool,
    ) -> List[str]:
        alpha_expr = self._alpha_expr(height)
        filter_complex = (
            f"[1:v]scale={width}:{height},setsar=1,format=rgba[bg];"
            f"[0:v]setsar=1,format=rgba,"
            f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='{alpha_expr}'[fg];"
            f"[bg][fg]overlay=0:0:format=auto,format=yuv420p[vout]"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            video_path,
            "-loop",
            "1",
            "-i",
            bg_path,
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-c:v",
            "libx264",
            "-crf",
            str(self._crf.value()),
            "-preset",
            self._preset.currentText(),
        ]
        if has_audio:
            cmd.extend(["-map", "0:a?", "-c:a", "aac"])
        else:
            cmd.append("-an")
        cmd.extend(["-shortest", "-movflags", "+faststart", out_path])
        return cmd

    def _alpha_expr(self, height: int) -> str:
        position_y = height * (self._position.value() / 100.0)
        feather_px = height * (self._feather.value() / 100.0) * 0.35
        rotation = self._rotation.currentData() or 0
        if feather_px <= 1.0:
            if rotation == 180:
                return f"if(gte(Y\\,{position_y:.2f})\\,255\\,0)"
            return f"if(lte(Y\\,{position_y:.2f})\\,255\\,0)"

        start = max(0.0, position_y - feather_px / 2.0)
        end = min(float(height), position_y + feather_px / 2.0)
        span = max(1.0, end - start)
        if rotation == 180:
            return (
                f"if(gte(Y\\,{end:.2f})\\,255\\,"
                f"if(lte(Y\\,{start:.2f})\\,0\\,255*(Y-{start:.2f})/{span:.2f}))"
            )
        return (
            f"if(lte(Y\\,{start:.2f})\\,255\\,"
            f"if(gte(Y\\,{end:.2f})\\,0\\,255*({end:.2f}-Y)/{span:.2f}))"
        )

    def _stop(self) -> None:
        if self._worker:
            self._worker.request_stop()

    def _on_done(self) -> None:
        self._controls.set_running(False)
        self._progress.set_status("✅  Hoàn thành!")

    def _open_folder(self, path: str) -> None:
        target = path or self._output_dir
        if target and os.path.isdir(target):
            os.startfile(target) if os.name == "nt" else os.system(f'xdg-open "{target}"')

    def _save_settings(self) -> None:
        self._settings.set("bg_mask.image_path", self._bg_picker.path())
        self._settings.set("bg_mask.rotation", int(self._rotation.currentData() or 0))
        self._settings.set("bg_mask.position_pct", self._position.value())
        self._settings.set("bg_mask.feather_pct", self._feather.value())
        self._settings.set("bg_mask.output_dir", self._dir_picker.path())
        self._settings.set("bg_mask.suffix", self._suffix.text())
        self._settings.set("bg_mask.crf", self._crf.value())
        self._settings.set("bg_mask.preset", self._preset.currentText())

    def _load_settings(self) -> None:
        self._bg_picker.set_path(self._settings.get("bg_mask.image_path", ""))
        rotation = int(self._settings.get("bg_mask.rotation", 0))
        index = self._rotation.findData(rotation)
        self._rotation.setCurrentIndex(max(0, index))
        self._position.setValue(self._settings.get("bg_mask.position_pct", 70))
        self._feather.setValue(self._settings.get("bg_mask.feather_pct", 0))
        self._dir_picker.set_path(
            self._settings.get("bg_mask.output_dir", "") or self._settings.get("export.output_dir", "")
        )
        self._suffix.setText(self._settings.get("bg_mask.suffix", "_bg_mask"))
        self._crf.setValue(self._settings.get("bg_mask.crf", 23))
        self._preset.setCurrentText(self._settings.get("bg_mask.preset", "fast"))
        self._on_editor_changed()
