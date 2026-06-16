"""
Common / reusable UI components shared across feature widgets.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressDialog,
    QPushButton,
    QProgressBar,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


def make_btn(text: str, role: str = "", tooltip: str = "") -> QPushButton:
    btn = QPushButton(text)
    if role:
        btn.setProperty("role", role)
        btn.style().unpolish(btn)
        btn.style().polish(btn)
    if tooltip:
        btn.setToolTip(tooltip)
    return btn


def _transparent_container(widget: QWidget) -> None:
    widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
    widget.setAutoFillBackground(False)


def label(text: str, role: str = "") -> QLabel:
    lbl = QLabel(text)
    if role:
        lbl.setProperty("role", role)
    return lbl


class Card(QFrame):
    """Styled card with an optional title."""

    def __init__(self, title: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setProperty("card", "true")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(16, 14, 16, 14)
        self._layout.setSpacing(10)

        if title:
            title_label = QLabel(title)
            title_label.setProperty("role", "section")
            self._layout.addWidget(title_label)

    @property
    def inner(self) -> QVBoxLayout:
        return self._layout


class LogBox(QTextEdit):
    """Read-only terminal-style log viewer."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setMinimumHeight(140)
        self._max_lines = 2000

    def append_line(self, text: str) -> None:
        self.append(text)
        document = self.document()
        if document.blockCount() > self._max_lines:
            cursor = self.textCursor()
            cursor.movePosition(cursor.MoveOperation.Start)
            cursor.select(cursor.SelectionType.LineUnderCursor)
            cursor.removeSelectedText()
            cursor.deleteChar()
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def clear_log(self) -> None:
        self.clear()


class ProgressSection(QWidget):
    """Overall + per-file progress bars with status label."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        _transparent_container(self)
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


class DirPicker(QWidget):
    """Label + QLineEdit + Browse button for directory selection."""

    path_changed = Signal(str)

    def __init__(self, label_text: str = "Thư mục:", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        _transparent_container(self)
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

    def set_path(self, path: str) -> None:
        self._edit.setText(path)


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
        _transparent_container(self)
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

    def set_path(self, path: str) -> None:
        self._edit.setText(path)


class ExportControls(QWidget):
    """Start / Stop / Open-folder button trio."""

    start_clicked = Signal()
    stop_clicked = Signal()
    open_folder_clicked = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        _transparent_container(self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self._start = make_btn("▶  Bắt đầu", "success")
        self._stop = make_btn("⏹  Dừng", "danger")
        self._stop.setEnabled(False)
        self._open = make_btn("📂  Mở thư mục xuất")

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


class PageHeader(QWidget):
    def __init__(self, title: str, description: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        _transparent_container(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 8)
        layout.setSpacing(2)

        title_label = QLabel(title)
        title_label.setProperty("role", "title")
        layout.addWidget(title_label)

        if description:
            description_label = QLabel(description)
            description_label.setProperty("role", "subtitle")
            description_label.setWordWrap(True)
            layout.addWidget(description_label)


class FolderScanWorker(QThread):
    progress = Signal(int, int)
    finished_scan = Signal(list, bool)

    def __init__(self, folder: str, allowed_exts: set[str]) -> None:
        super().__init__()
        self._folder = folder
        self._allowed_exts = {ext.lower() for ext in allowed_exts}
        self._stop = False

    def request_stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        matches: list[str] = []
        scanned = 0
        for root, _, names in os.walk(self._folder):
            if self._stop:
                self.finished_scan.emit(sorted(matches), True)
                return
            for name in names:
                if self._stop:
                    self.finished_scan.emit(sorted(matches), True)
                    return
                path = os.path.join(root, name)
                if Path(path).suffix.lower() in self._allowed_exts:
                    matches.append(path)
                scanned += 1
                if scanned % 200 == 0:
                    self.progress.emit(scanned, len(matches))
        self.progress.emit(scanned, len(matches))
        self.finished_scan.emit(sorted(matches), False)


class MediaInputPanel(QWidget):
    """Compact file/folder picker for feature-local media selection."""

    files_changed = Signal(list)

    def __init__(
        self,
        title: str,
        description: str,
        file_filter: str,
        allowed_exts: Iterable[str],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        _transparent_container(self)
        self._file_filter = file_filter
        self._allowed_exts = {ext.lower() for ext in allowed_exts}
        self._files: list[str] = []
        self._pending_import_paths: list[str] = []
        self._pending_import_seen: set[str] = set()
        self._pending_import_result: list[str] = []
        self._pending_import_replace = False
        self._pending_import_total = 0
        self._pending_import_processed = 0
        self._pending_import_progress: Optional[QProgressDialog] = None
        self._folder_scan_worker: Optional[FolderScanWorker] = None
        self._folder_scan_progress: Optional[QProgressDialog] = None
        self._details_expanded = False
        self._details_dirty = True
        self._import_timer = QTimer(self)
        self._import_timer.setSingleShot(True)
        self._import_timer.timeout.connect(self._process_import_batch)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        card = Card(title)
        root.addWidget(card)

        if description:
            desc = QLabel(description)
            desc.setProperty("role", "subtitle")
            desc.setWordWrap(True)
            card.inner.addWidget(desc)

        buttons = QHBoxLayout()
        self._btn_files = make_btn("➕  Chọn file", "primary")
        self._btn_folder = make_btn("📁  Chọn thư mục", "primary")
        self._btn_clear = make_btn("🗑  Xóa danh sách", "danger")
        buttons.addWidget(self._btn_files)
        buttons.addWidget(self._btn_folder)
        buttons.addWidget(self._btn_clear)
        buttons.addStretch()
        card.inner.addLayout(buttons)

        stats = QHBoxLayout()
        stats.setSpacing(10)

        self._count = QLabel("0 file")
        self._count.setProperty("role", "badge-ok")
        stats.addWidget(self._count)

        self._folders = QLabel("0 thư mục")
        self._folders.setProperty("role", "subtitle")
        stats.addWidget(self._folders)
        stats.addStretch()
        card.inner.addLayout(stats)

        self._summary = QLabel("Chưa có file nào được chọn")
        self._summary.setProperty("role", "subtitle")
        card.inner.addWidget(self._summary)

        details_row = QHBoxLayout()
        details_row.setSpacing(8)
        self._details_label = QLabel("Danh sách nguồn")
        self._details_label.setProperty("role", "subtitle")
        self._toggle_details_btn = make_btn("▾  Hiện danh sách")
        details_row.addWidget(self._details_label)
        details_row.addStretch()
        details_row.addWidget(self._toggle_details_btn)
        card.inner.addLayout(details_row)

        self._details = QTextEdit()
        self._details.setReadOnly(True)
        self._details.setMinimumHeight(72)
        self._details.setMaximumHeight(96)
        self._details.setPlaceholderText("Danh sách file đã chọn sẽ hiển thị ở đây…")
        self._details.hide()
        card.inner.addWidget(self._details)

        self._btn_files.clicked.connect(self._select_files)
        self._btn_folder.clicked.connect(self._select_folder_async)
        self._btn_clear.clicked.connect(self.clear)
        self._toggle_details_btn.clicked.connect(self._toggle_details)
        self._sync_details_visibility()

    def files(self) -> list[str]:
        return list(self._files)

    def set_files(self, files: list[str], show_progress: bool = True) -> None:
        self._start_import_batches(files, replace=True, show_progress=show_progress)

    def load_files_direct(self, files: list[str], emit_signal: bool = True) -> None:
        self._reset_import_state()
        deduped: list[str] = []
        seen: set[str] = set()
        for path in files:
            if self._accept(path) and path not in seen:
                deduped.append(path)
                seen.add(path)
        self._files = deduped
        self._details_dirty = True
        self._refresh_summary()
        if emit_signal:
            self.files_changed.emit(self.files())

    def clear(self) -> None:
        self._cancel_folder_scan()
        self._reset_import_state()
        self._files = []
        self._details_expanded = False
        self._details_dirty = True
        self._refresh_summary()
        self.files_changed.emit([])

    def _toggle_details(self) -> None:
        if not self._files:
            self._details_expanded = False
        else:
            self._details_expanded = not self._details_expanded
        self._sync_details_visibility()

    def _select_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Chọn file", "", self._file_filter)
        self._add_paths(paths)

    def _select_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục", "")
        if not folder:
            return

        progress = QProgressDialog("Đang quét thư mục import...", "Hủy", 0, 0, self)
        progress.setWindowTitle("Đang quét file")
        progress.setMinimumDuration(0)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.show()
        QApplication.processEvents()

        paths: list[str] = []
        scanned = 0
        for root, _, names in os.walk(folder):
            if progress.wasCanceled():
                break
            for name in names:
                path = os.path.join(root, name)
                if self._accept(path):
                    paths.append(path)
                scanned += 1
                if scanned % 200 == 0:
                    progress.setLabelText(f"Đang quét thư mục import...\nĐã kiểm tra {scanned} file")
                    QApplication.processEvents()
                    if progress.wasCanceled():
                        break
        progress.close()
        self._add_paths(sorted(paths))

    def _add_paths(self, paths: list[str]) -> None:
        if not paths:
            return
        self._start_import_batches(paths, replace=False, show_progress=True)

    def _select_folder_async(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Chon thu muc", "")
        if not folder:
            return
        self._cancel_folder_scan()
        progress = QProgressDialog("Dang quet thu muc import...", "Huy", 0, 0, self)
        progress.setWindowTitle("Dang quet file")
        progress.setMinimumDuration(0)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.canceled.connect(self._cancel_folder_scan)
        progress.show()
        self._folder_scan_progress = progress

        worker = FolderScanWorker(folder, self._allowed_exts)
        worker.progress.connect(self._on_folder_scan_progress)
        worker.finished_scan.connect(self._on_folder_scan_finished)
        self._folder_scan_worker = worker
        worker.start()
        return
        folder = QFileDialog.getExistingDirectory(self, "Chá»n thÆ° má»¥c", "")
        if not folder:
            return
        self._cancel_folder_scan()
        progress = QProgressDialog("Äang quĂ©t thÆ° má»¥c import...", "Há»§y", 0, 0, self)
        progress.setWindowTitle("Äang quĂ©t file")
        progress.setMinimumDuration(0)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.canceled.connect(self._cancel_folder_scan)
        progress.show()
        self._folder_scan_progress = progress

        worker = FolderScanWorker(folder, self._allowed_exts)
        worker.progress.connect(self._on_folder_scan_progress)
        worker.finished_scan.connect(self._on_folder_scan_finished)
        self._folder_scan_worker = worker
        worker.start()

    def _cancel_folder_scan(self) -> None:
        if self._folder_scan_worker and self._folder_scan_worker.isRunning():
            self._folder_scan_worker.request_stop()

    def _on_folder_scan_progress(self, scanned: int, matched: int) -> None:
        if self._folder_scan_progress:
            self._folder_scan_progress.setLabelText(
                f"Dang quet thu muc import...\nDa kiem tra {scanned} file, tim thay {matched} file hop le"
            )
        return
        if self._folder_scan_progress:
            self._folder_scan_progress.setLabelText(
                f"Äang quĂ©t thÆ° má»¥c import...\nÄÃ£ kiá»ƒm tra {scanned} file, tĂ¬m tháº¥y {matched} file há»£p lá»‡"
            )

    def _on_folder_scan_finished(self, paths: list[str], canceled: bool) -> None:
        if self._folder_scan_progress:
            self._folder_scan_progress.close()
            self._folder_scan_progress = None
        if self._folder_scan_worker is not None:
            self._folder_scan_worker.deleteLater()
            self._folder_scan_worker = None
        if not canceled and paths:
            self._add_paths(paths)

    def _accept(self, path: str) -> bool:
        return Path(path).suffix.lower() in self._allowed_exts

    def _refresh_summary(self) -> None:
        if not self._files:
            self._count.setText("0 file")
            self._folders.setText("0 thư mục")
            self._summary.setText("Chưa có file nào được chọn")
            self._details.clear()
            self._details_dirty = False
            self._sync_details_visibility()
            return

        parent_dirs = sorted({str(Path(path).parent) for path in self._files})
        preview = " • ".join(Path(path).name for path in self._files[:3])
        extra = f" • +{len(self._files) - 3} file khác" if len(self._files) > 3 else ""

        self._count.setText(f"{len(self._files)} file")
        self._folders.setText(f"{len(parent_dirs)} thư mục nguồn")
        self._summary.setText(f"Xem nhanh: {preview}{extra}")
        self._details_dirty = True
        self._sync_details_visibility()

    def _sync_details_visibility(self) -> None:
        has_files = bool(self._files)
        expanded = has_files and self._details_expanded
        self._details.setVisible(expanded)
        self._details_label.setVisible(has_files)
        if expanded and self._details_dirty:
            cap = 400
            lines = [f"{index + 1}. {path}" for index, path in enumerate(self._files[:cap])]
            if len(self._files) > cap:
                lines.append(f"... và {len(self._files) - cap} file khác")
            self._details.setPlainText("\n".join(lines))
            self._details_dirty = False
        if not has_files:
            self._toggle_details_btn.setText("▾  Hiện danh sách")
            self._toggle_details_btn.setEnabled(False)
            return
        self._toggle_details_btn.setEnabled(True)
        self._toggle_details_btn.setText("▴  Ẩn danh sách" if expanded else "▾  Hiện danh sách")

    def _start_import_batches(self, paths: list[str], replace: bool, show_progress: bool) -> None:
        self._reset_import_state()
        self._pending_import_paths = list(paths)
        self._pending_import_replace = replace
        self._pending_import_result = [] if replace else list(self._files)
        self._pending_import_seen = set() if replace else set(self._files)
        self._pending_import_total = len(self._pending_import_paths)
        self._pending_import_processed = 0
        if not self._pending_import_paths:
            self._files = list(self._pending_import_result)
            self._refresh_summary()
            self.files_changed.emit(self.files())
            return

        if show_progress and self._pending_import_total >= 120:
            self._pending_import_progress = QProgressDialog("Đang import file...", "Hủy", 0, self._pending_import_total, self)
            self._pending_import_progress.setWindowTitle("Đang import")
            self._pending_import_progress.setMinimumDuration(0)
            self._pending_import_progress.setWindowModality(Qt.WindowModality.WindowModal)
            self._pending_import_progress.setValue(0)
            self._pending_import_progress.show()
        else:
            self._pending_import_progress = None
        self._import_timer.start(0)

    def _process_import_batch(self) -> None:
        if not self._pending_import_paths:
            self._finish_import_batches()
            return
        progress = self._pending_import_progress
        batch_size = 250
        batch = self._pending_import_paths[:batch_size]
        self._pending_import_paths = self._pending_import_paths[batch_size:]
        for path in batch:
            if self._accept(path) and path not in self._pending_import_seen:
                self._pending_import_result.append(path)
                self._pending_import_seen.add(path)
            elif path not in self._pending_import_seen:
                self._pending_import_seen.add(path)
            self._pending_import_processed += 1

        self._files = list(self._pending_import_result)
        self._refresh_summary()
        if progress:
            progress.setLabelText(f"Đang import file...\n{self._pending_import_processed}/{self._pending_import_total}")
            progress.setValue(self._pending_import_processed)
            if progress.wasCanceled():
                self._pending_import_paths.clear()

        if self._pending_import_paths:
            self._import_timer.start(0)
        else:
            self._finish_import_batches()

    def _finish_import_batches(self) -> None:
        if self._pending_import_progress:
            self._pending_import_progress.close()
            self._pending_import_progress = None
        self._files = list(self._pending_import_result)
        self._pending_import_paths = []
        self._pending_import_seen = set()
        self._pending_import_result = []
        self._pending_import_total = 0
        self._pending_import_processed = 0
        self._refresh_summary()
        self.files_changed.emit(self.files())

    def _reset_import_state(self) -> None:
        if self._import_timer.isActive():
            self._import_timer.stop()
        if self._pending_import_progress:
            self._pending_import_progress.close()
            self._pending_import_progress = None
        self._pending_import_paths = []
        self._pending_import_seen = set()
        self._pending_import_result = []
        self._pending_import_replace = False
        self._pending_import_total = 0
        self._pending_import_processed = 0


def form_row(label_text: str, widget: QWidget, label_width: int = 160) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(10)

    lbl = QLabel(label_text)
    lbl.setFixedWidth(label_width)
    row.addWidget(lbl)
    row.addWidget(widget, 1)
    return row


def layout_row(label_text: str, layout: QHBoxLayout | QVBoxLayout, label_width: int = 160) -> QWidget:
    row_widget = QWidget()
    row = QHBoxLayout(row_widget)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(10)

    lbl = QLabel(label_text)
    lbl.setFixedWidth(label_width)
    row.addWidget(lbl)
    row.addLayout(layout, 1)
    return row_widget


def make_scroll_page(content: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setWidget(content)
    return area


def h_separator() -> QFrame:
    separator = QFrame()
    separator.setFrameShape(QFrame.Shape.HLine)
    separator.setStyleSheet("background:#334155; max-height:1px; border:none;")
    return separator
