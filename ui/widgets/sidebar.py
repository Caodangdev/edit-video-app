"""
Common / reusable UI components shared across feature widgets.
"""
from __future__ import annotations

import os
from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QProgressBar, QSizePolicy, QTextEdit, QVBoxLayout, QWidget,
)


# ------------------------------------------------------------------ #
# Helpers                                                             #
# ------------------------------------------------------------------ #

def make_btn(text: str, role: str = "", tooltip: str = "") -> QPushButton:
    btn = QPushButton(text)
    if role:
        btn.setProperty("role", role)
        btn.style().unpolish(btn)
        btn.style().polish(btn)
    if tooltip:
        btn.setToolTip(tooltip)
    return btn


def label(text: str, role: str = "") -> QLabel:
    lbl = QLabel(text)
    if role:
        lbl.setProperty("role", role)
    return lbl


# ------------------------------------------------------------------ #
# Card frame                                                          #
# ------------------------------------------------------------------ #

class Card(QFrame):
    """Styled card with optional title."""

    def __init__(self, title: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setProperty("card", "true")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(16, 14, 16, 14)
        self._layout.setSpacing(10)

        if title:
            lbl = QLabel(title)
            lbl.setProperty("role", "section")
            self._layout.addWidget(lbl)

    @property
    def inner(self) -> QVBoxLayout:
        return self._layout


# ------------------------------------------------------------------ #
# Log box                                                             #
# ------------------------------------------------------------------ #

class LogBox(QTextEdit):
    """Read-only terminal-style log viewer."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setMinimumHeight(140)
        self._max_lines = 2000

    def append_line(self, text: str) -> None:
        self.append(text)
        # Auto-scroll and trim
        doc = self.document()
        if doc.blockCount() > self._max_lines:
            cursor = self.textCursor()
            cursor.movePosition(cursor.MoveOperation.Start)
            cursor.select(cursor.SelectionType.LineUnderCursor)
            cursor.removeSelectedText()
            cursor.deleteChar()
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def clear_log(self) -> None:
        self.clear()


# ------------------------------------------------------------------ #
# Progress section                                                    #
# ------------------------------------------------------------------ #

class ProgressSection(QWidget):
    """Overall + per-file progress bars with status label."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._status = QLabel("Chờ…")
        self._status.setProperty("role", "subtitle")
        layout.addWidget(self._status)

        self._overall = QProgressBar()
        self._overall.setRange(0, 100)
        self._overall.setValue(0)
        self._overall.setFormat("Tổng: %p%")
        layout.addWidget(self._overall)

        self._file = QProgressBar()
        self._file.setRange(0, 100)
        self._file.setValue(0)
        self._file.setFormat("File hiện tại: %p%")
        layout.addWidget(self._file)

    def set_overall(self, pct: int) -> None:
        self._overall.setValue(pct)

    def set_file(self, pct: int) -> None:
        self._file.setValue(pct)

    def set_status(self, text: str) -> None:
        self._status.setText(text)

    def reset(self) -> None:
        self._overall.setValue(0)
        self._file.setValue(0)
        self._status.setText("Chờ…")


# ------------------------------------------------------------------ #
# Directory picker row                                                #
# ------------------------------------------------------------------ #

class DirPicker(QWidget):
    """Label + QLineEdit + Browse button for directory selection."""

    path_changed = Signal(str)

    def __init__(self, label_text: str = "Thư mục:", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        lbl = QLabel(label_text)
        lbl.setFixedWidth(110)
        layout.addWidget(lbl)

        self._edit = QLineEdit()
        self._edit.setPlaceholderText("Chọn thư mục…")
        self._edit.textChanged.connect(self.path_changed)
        layout.addWidget(self._edit, 1)

        btn = QPushButton("📁  Duyệt")
        btn.setFixedWidth(100)
        btn.clicked.connect(self._browse)
        layout.addWidget(btn)

    def _browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        path = QFileDialog.getExistingDirectory(self, "Chọn thư mục", self._edit.text())
        if path:
            self._edit.setText(path)

    def path(self) -> str:
        return self._edit.text().strip()

    def set_path(self, p: str) -> None:
        self._edit.setText(p)


# ------------------------------------------------------------------ #
# File picker row                                                     #
# ------------------------------------------------------------------ #

class FilePicker(QWidget):
    """Label + QLineEdit + Browse button for a single file."""

    path_changed = Signal(str)

    def __init__(
        self,
        label_text: str = "File:",
        filter_str: str = "All Files (*)",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._filter = filter_str
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        lbl = QLabel(label_text)
        lbl.setFixedWidth(110)
        layout.addWidget(lbl)

        self._edit = QLineEdit()
        self._edit.setPlaceholderText("Chọn file…")
        self._edit.textChanged.connect(self.path_changed)
        layout.addWidget(self._edit, 1)

        btn = QPushButton("📄  Duyệt")
        btn.setFixedWidth(100)
        btn.clicked.connect(self._browse)
        layout.addWidget(btn)

    def _browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(self, "Chọn file", self._edit.text(), self._filter)
        if path:
            self._edit.setText(path)

    def path(self) -> str:
        return self._edit.text().strip()

    def set_path(self, p: str) -> None:
        self._edit.setText(p)


# ------------------------------------------------------------------ #
# Export control bar (start / stop / open folder)                    #
# ------------------------------------------------------------------ #

class ExportControls(QWidget):
    """Start / Stop / Open-folder button trio."""

    start_clicked = Signal()
    stop_clicked = Signal()
    open_folder_clicked = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self._start = make_btn("▶  Bắt Đầu", "success")
        self._stop = make_btn("⏹  Dừng", "danger")
        self._stop.setEnabled(False)
        self._open = make_btn("📂  Mở Thư Mục Xuất")

        self._start.clicked.connect(self.start_clicked)
        self._stop.clicked.connect(self.stop_clicked)
        self._open.clicked.connect(self.open_folder_clicked)

        layout.addWidget(self._start)
        layout.addWidget(self._stop)
        layout.addWidget(self._open)
        layout.addStretch()

    def set_running(self, running: bool) -> None:
        self._start.setEnabled(not running)
        self._stop.setEnabled(running)

    def open_btn(self) -> QPushButton:
        return self._open


# ------------------------------------------------------------------ #
# Page header                                                         #
# ------------------------------------------------------------------ #

class PageHeader(QWidget):
    def __init__(self, title: str, description: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 8)
        layout.setSpacing(2)

        t = QLabel(title)
        t.setProperty("role", "title")
        layout.addWidget(t)

        if description:
            d = QLabel(description)
            d.setProperty("role", "subtitle")
            layout.addWidget(d)


# ------------------------------------------------------------------ #
# Form row helpers                                                    #
# ------------------------------------------------------------------ #

def form_row(label_text: str, widget: QWidget, label_width: int = 160) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(10)
    lbl = QLabel(label_text)
    lbl.setFixedWidth(label_width)
    row.addWidget(lbl)
    row.addWidget(widget, 1)
    return row


def h_separator() -> QFrame:
    sep = QFrame()
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet("background:#334155; max-height:1px; border:none;")
    return sep