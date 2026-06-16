"""
Import Media – manage the global list of files to process.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QScrollArea, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from core.settings_manager import SettingsManager
from core.video_utils import collect_media, file_type, format_size, MEDIA_EXTS
from ui.widgets.common import Card, ExportControls, make_btn


_VIDEO_FILTER = "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)"
_IMAGE_FILTER = "Image Files (*.jpg *.jpeg *.png *.webp)"
_ALL_FILTER   = "Media Files (*.mp4 *.mov *.mkv *.avi *.webm *.jpg *.jpeg *.png *.webp)"

_COL_IDX   = 0
_COL_NAME  = 1
_COL_TYPE  = 2
_COL_PATH  = 3
_COL_SIZE  = 4
_COL_STATE = 5


class ImportMediaWidget(QWidget):
    """Manages the global list of imported media files."""

    files_changed = Signal(list)   # emitted when the list is updated

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._settings = SettingsManager()
        self._files: List[str] = []
        self._build_ui()
        self._load_saved()

    # ---------------------------------------------------------------- #
    # Public                                                            #
    # ---------------------------------------------------------------- #

    def get_files(self) -> List[str]:
        return list(self._files)

    # ---------------------------------------------------------------- #
    # UI build                                                          #
    # ---------------------------------------------------------------- #

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)

        # ── Action buttons ──
        btn_card = Card()
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self._btn_files  = make_btn("➕  Chọn File",    "primary")
        self._btn_folder = make_btn("📂  Chọn Thư Mục", "primary")
        self._btn_clear  = make_btn("🗑  Xóa Danh Sách",  "danger")
        self._btn_save   = make_btn("💾  Lưu Đường Dẫn")
        self._btn_reload = make_btn("🔄  Tải Lại")

        for btn in (self._btn_files, self._btn_folder, self._btn_clear,
                    self._btn_save, self._btn_reload):
            btn_row.addWidget(btn)
        btn_row.addStretch()
        btn_card.inner.addLayout(btn_row)

        self._btn_files.clicked.connect(self._select_files)
        self._btn_folder.clicked.connect(self._select_folder)
        self._btn_clear.clicked.connect(self._clear_list)
        self._btn_save.clicked.connect(self._save_paths)
        self._btn_reload.clicked.connect(self._load_saved)

        root.addWidget(btn_card)

        # ── Stats row ──
        self._lbl_count = QLabel("0 file")
        self._lbl_count.setProperty("role", "subtitle")
        root.addWidget(self._lbl_count)

        # ── Table ──
        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["#", "Tên file", "Loại", "Đường dẫn", "Dung lượng", "Trạng thái"]
        )
        self._table.setAlternatingRowColors(True)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(False)

        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed);  self._table.setColumnWidth(0, 40)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed);  self._table.setColumnWidth(2, 60)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed);  self._table.setColumnWidth(4, 90)
        hh.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed);  self._table.setColumnWidth(5, 110)

        root.addWidget(self._table, 1)

    # ---------------------------------------------------------------- #
    # Slots                                                             #
    # ---------------------------------------------------------------- #

    def _select_files(self) -> None:
        start = self._settings.get("default_import_dir", "")
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Chọn file", start, _ALL_FILTER
        )
        self._add_paths(paths)

    def _select_folder(self) -> None:
        start = self._settings.get("default_import_dir", "")
        folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục", start)
        if folder:
            self._add_paths(collect_media(folder))

    def _clear_list(self) -> None:
        if self._files:
            r = QMessageBox.question(
                self, "Xác nhận", "Xóa toàn bộ danh sách?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if r == QMessageBox.StandardButton.Yes:
                self._files.clear()
                self._refresh_table()

    def _save_paths(self) -> None:
        self._settings.set("imported_files", self._files)
        QMessageBox.information(self, "Đã lưu", f"Đã lưu {len(self._files)} đường dẫn.")

    def _load_saved(self) -> None:
        saved: List[str] = self._settings.get("imported_files", [])
        self._files = [p for p in saved if isinstance(p, str)]
        self._refresh_table()

    # ---------------------------------------------------------------- #
    # Internal                                                          #
    # ---------------------------------------------------------------- #

    def _add_paths(self, paths: List[str]) -> None:
        existing = set(self._files)
        added = 0
        for p in paths:
            if Path(p).suffix.lower() in MEDIA_EXTS and p not in existing:
                self._files.append(p)
                existing.add(p)
                added += 1
        if added:
            self._refresh_table()

    def _refresh_table(self) -> None:
        self._table.setRowCount(0)
        for idx, path in enumerate(self._files):
            exists = os.path.isfile(path)
            size_str = format_size(os.path.getsize(path)) if exists else "—"
            state = "✅ OK" if exists else "❌ Không tìm thấy"

            self._table.insertRow(idx)
            self._set_cell(idx, _COL_IDX,   str(idx + 1))
            self._set_cell(idx, _COL_NAME,  Path(path).name)
            self._set_cell(idx, _COL_TYPE,  file_type(path))
            self._set_cell(idx, _COL_PATH,  path)
            self._set_cell(idx, _COL_SIZE,  size_str)

            state_item = QTableWidgetItem(state)
            if not exists:
                state_item.setForeground(Qt.GlobalColor.red)
            else:
                state_item.setForeground(Qt.GlobalColor.green)
            self._table.setItem(idx, _COL_STATE, state_item)

        self._lbl_count.setText(f"{len(self._files)} file đã import")
        self.files_changed.emit(self._files)

    def _set_cell(self, row: int, col: int, text: str) -> None:
        item = QTableWidgetItem(text)
        item.setToolTip(text)
        self._table.setItem(row, col, item)
