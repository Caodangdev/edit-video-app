"""
Cài Đặt – configure FFmpeg paths, default directories, and export presets.
"""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

from core.cache_manager import app_temp_dirs, cleanup_app_cache
from core.settings_manager import SettingsManager
from core.video_utils import check_binary
from ui.widgets.common import (
    Card, DirPicker, form_row, h_separator, layout_row, make_btn,
    make_scroll_page,
)


class SettingsWidget(QWidget):
    """Application settings page."""

    settings_changed = Signal()   # emitted after any save

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._settings = SettingsManager()
        self._build_ui()
        self._load()

    # ---------------------------------------------------------------- #
    # UI                                                                #
    # ---------------------------------------------------------------- #

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)
        # ── FFmpeg paths ──────────────────────────────────────────────
        ff_card = Card("Đường Dẫn FFmpeg / FFprobe")

        # ffmpeg
        ffmpeg_row = QHBoxLayout()
        self._ffmpeg_path = QLineEdit()
        self._ffmpeg_path.setPlaceholderText("ffmpeg  (hoặc đường dẫn đầy đủ)")
        btn_browse_ffmpeg = make_btn("📄  Duyệt")
        btn_browse_ffmpeg.clicked.connect(lambda: self._browse_binary(self._ffmpeg_path))
        self._ffmpeg_status = QLabel()
        self._ffmpeg_status.setFixedWidth(260)
        ffmpeg_row.addWidget(self._ffmpeg_path, 1)
        ffmpeg_row.addWidget(btn_browse_ffmpeg)
        ff_card.inner.addWidget(layout_row("ffmpeg:", ffmpeg_row))
        ff_card.inner.addWidget(self._ffmpeg_status)

        ff_card.inner.addWidget(h_separator())

        # ffprobe
        ffprobe_row = QHBoxLayout()
        self._ffprobe_path = QLineEdit()
        self._ffprobe_path.setPlaceholderText("ffprobe  (hoặc đường dẫn đầy đủ)")
        btn_browse_ffprobe = make_btn("📄  Duyệt")
        btn_browse_ffprobe.clicked.connect(lambda: self._browse_binary(self._ffprobe_path))
        self._ffprobe_status = QLabel()
        self._ffprobe_status.setFixedWidth(260)
        ffprobe_row.addWidget(self._ffprobe_path, 1)
        ffprobe_row.addWidget(btn_browse_ffprobe)
        ff_card.inner.addWidget(layout_row("ffprobe:", ffprobe_row))
        ff_card.inner.addWidget(self._ffprobe_status)

        ff_card.inner.addWidget(h_separator())

        # Check buttons
        check_row = QHBoxLayout()
        btn_check = make_btn("🔍  Kiểm Tra Cả Hai", "primary")
        btn_check.clicked.connect(self._check_binaries)
        check_row.addWidget(btn_check)
        check_row.addStretch()
        ff_card.inner.addLayout(check_row)

        root.addWidget(ff_card)

        # ── Default directories ───────────────────────────────────────
        dir_card = Card("Thư Mục Mặc Định")

        self._import_dir = DirPicker("Import:")
        dir_card.inner.addWidget(self._import_dir)

        self._output_dir = DirPicker("Xuất video:")
        dir_card.inner.addWidget(self._output_dir)

        root.addWidget(dir_card)

        # ── Export defaults ───────────────────────────────────────────
        exp_card = Card("Cài Đặt Xuất Mặc Định")

        self._suffix = QLineEdit()
        self._suffix.setPlaceholderText("_output")
        exp_card.inner.addLayout(form_row("Hậu tố file:", self._suffix))

        self._codec = QComboBox()
        self._codec.addItems(["libx264", "libx265", "copy"])
        exp_card.inner.addLayout(form_row("Codec mặc định:", self._codec))

        self._crf = QSpinBox()
        self._crf.setRange(0, 51)
        self._crf.setValue(23)
        exp_card.inner.addLayout(form_row("CRF mặc định:", self._crf))

        self._preset = QComboBox()
        self._preset.addItems(["ultrafast", "veryfast", "fast", "medium", "slow"])
        self._preset.setCurrentText("fast")
        exp_card.inner.addLayout(form_row("Preset mặc định:", self._preset))

        self._keep_audio = QCheckBox("Giữ âm thanh gốc theo mặc định")
        self._keep_audio.setChecked(True)
        exp_card.inner.addWidget(self._keep_audio)

        root.addWidget(exp_card)

        cache_card = Card("Dọn Cache / File Tạm")
        cache_hint = QLabel("Xóa proxy preview, frame cache, thumbnail cache và file tạm app đã sinh.")
        cache_hint.setWordWrap(True)
        cache_hint.setProperty("role", "subtitle")
        cache_card.inner.addWidget(cache_hint)

        self._cache_paths = QLabel("\n".join(str(path) for path in app_temp_dirs()))
        self._cache_paths.setWordWrap(True)
        self._cache_paths.setProperty("role", "subtitle")
        cache_card.inner.addWidget(self._cache_paths)

        cache_row = QHBoxLayout()
        btn_cleanup = make_btn("🧹  Dọn Cache / Temp", "danger")
        btn_cleanup.clicked.connect(self._cleanup_temp_files)
        cache_row.addWidget(btn_cleanup)
        cache_row.addStretch()
        cache_card.inner.addLayout(cache_row)

        root.addWidget(cache_card)

        # ── Save / Reset ──────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_save  = make_btn("💾  Lưu Cài Đặt", "success")
        btn_reset = make_btn("↩️  Khôi Phục Mặc Định", "danger")
        btn_save.clicked.connect(self._save)
        btn_reset.clicked.connect(self._reset)
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_reset)
        btn_row.addStretch()
        root.addLayout(btn_row)

        root.addStretch()
        outer.addWidget(make_scroll_page(page))

    # ---------------------------------------------------------------- #
    # Slots                                                             #
    # ---------------------------------------------------------------- #

    def _browse_binary(self, edit: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Chọn file thực thi", edit.text(),
            "Executable (*.exe);;All Files (*)" if os.name == "nt" else "All Files (*)"
        )
        if path:
            edit.setText(path)

    def _check_binaries(self) -> None:
        for path_edit, status_lbl in (
            (self._ffmpeg_path,  self._ffmpeg_status),
            (self._ffprobe_path, self._ffprobe_status),
        ):
            p = path_edit.text().strip() or path_edit.placeholderText().split()[0]
            ok, msg = check_binary(p)
            if ok:
                status_lbl.setText(f"✅  {msg[:60]}")
                status_lbl.setProperty("role", "badge-ok")
            else:
                status_lbl.setText(f"❌  {msg[:60]}")
                status_lbl.setProperty("role", "badge-err")
            status_lbl.style().unpolish(status_lbl)
            status_lbl.style().polish(status_lbl)

    def _save(self) -> None:
        s = self._settings

        s.set("ffmpeg_path",        self._ffmpeg_path.text().strip() or "ffmpeg")
        s.set("ffprobe_path",       self._ffprobe_path.text().strip() or "ffprobe")
        s.set("default_import_dir", self._import_dir.path())
        s.set("default_output_dir", self._output_dir.path())
        s.set("export.output_dir",  self._output_dir.path())
        s.set("export.suffix",      self._suffix.text().strip() or "_output")
        s.set("export.codec",       self._codec.currentText())
        s.set("export.crf",         self._crf.value())
        s.set("export.preset",      self._preset.currentText())
        s.set("export.keep_audio",  self._keep_audio.isChecked())

        QMessageBox.information(self, "Đã lưu", "Cài đặt đã được lưu thành công.")
        self.settings_changed.emit()

    def _reset(self) -> None:
        r = QMessageBox.question(
            self, "Xác nhận",
            "Khôi phục tất cả cài đặt về mặc định?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if r == QMessageBox.StandardButton.Yes:
            from core.settings_manager import _DEFAULTS
            self._settings._data = {}
            from core.settings_manager import _deep_merge
            self._settings._data = _deep_merge({}, _DEFAULTS)
            self._settings.save()
            self._load()
            self.settings_changed.emit()

    def _cleanup_temp_files(self) -> None:
        count, removed = cleanup_app_cache(Path.cwd())
        self.settings_changed.emit()
        if count:
            preview = "\n".join(removed[:8])
            extra = "" if len(removed) <= 8 else f"\n... và {len(removed) - 8} mục khác"
            QMessageBox.information(
                self,
                "Đã dọn xong",
                f"Đã xóa {count} mục cache / temp.\n\n{preview}{extra}",
            )
        else:
            QMessageBox.information(self, "Không có gì để dọn", "Hiện không có cache / file tạm nào cần xóa.")

    # ---------------------------------------------------------------- #
    # Load                                                              #
    # ---------------------------------------------------------------- #

    def _load(self) -> None:
        s = self._settings
        self._ffmpeg_path.setText( s.get("ffmpeg_path",  "ffmpeg"))
        self._ffprobe_path.setText(s.get("ffprobe_path", "ffprobe"))
        self._import_dir.set_path( s.get("default_import_dir", ""))
        self._output_dir.set_path( s.get("default_output_dir", "") or s.get("export.output_dir", ""))
        self._suffix.setText(      s.get("export.suffix",  "_output"))
        self._codec.setCurrentText(s.get("export.codec",   "libx264"))
        self._crf.setValue(        s.get("export.crf",     23))
        self._preset.setCurrentText(s.get("export.preset", "fast"))
        self._keep_audio.setChecked(s.get("export.keep_audio", True))

        # Reset status labels
        for lbl in (self._ffmpeg_status, self._ffprobe_status):
            lbl.setText("")
            lbl.setProperty("role", "")
            lbl.style().unpolish(lbl)
            lbl.style().polish(lbl)
