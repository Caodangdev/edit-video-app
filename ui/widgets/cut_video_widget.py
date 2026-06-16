"""
Batch video cutting tools.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QRadioButton,
    QSpinBox,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.ffmpeg_worker import FFmpegTask, FFmpegWorker
from core.settings_manager import SettingsManager
from core.video_utils import VIDEO_EXTS, calc_segments, parse_cut_txt, probe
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


class CutVideoWidget(QWidget):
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
        self._imported_files = [path for path in files if Path(path).suffix.lower() in VIDEO_EXTS]
        count_text = f"{len(self._imported_files)} video sẵn sàng"
        self._seconds_ui["files_label"].setText(count_text)
        self._txt_ui["files_label"].setText(count_text)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)

        self._media_panel = MediaInputPanel(
            "Nguồn video",
            "Chọn video hoặc cả thư mục video ngay trong chức năng cắt video.",
            "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)",
            VIDEO_EXTS,
        )
        self._media_panel.files_changed.connect(self.set_files)
        root.addWidget(self._media_panel)

        tabs = QTabWidget()
        self._seconds_ui = self._build_seconds_tab()
        self._txt_ui = self._build_txt_tab()
        tabs.addTab(make_scroll_page(self._seconds_ui["page"]), "⏱  Cắt theo số giây")
        tabs.addTab(make_scroll_page(self._txt_ui["page"]), "📄  Cắt theo file TXT")
        root.addWidget(tabs, 1)

    def _build_seconds_tab(self) -> Dict[str, object]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        config = Card("Cắt theo số giây")
        seg_secs = QSpinBox()
        seg_secs.setRange(1, 3600)
        seg_secs.setValue(30)
        seg_secs.setSuffix(" giây")
        config.inner.addLayout(form_row("Độ dài mỗi đoạn:", seg_secs))

        keep_last = QCheckBox("Giữ lại đoạn cuối dù ngắn hơn quy định")
        keep_last.setChecked(True)
        config.inner.addWidget(keep_last)

        info = QLabel(
            "Ví dụ: video 2 phút, cắt 30 giây sẽ tạo 4 đoạn riêng.\n"
            "Nếu đoạn cuối quá ngắn bạn có thể bỏ qua bằng cách tắt tùy chọn giữ đoạn cuối."
        )
        info.setProperty("role", "subtitle")
        info.setWordWrap(True)
        config.inner.addWidget(info)
        layout.addWidget(config)

        export = self._create_cut_export_section("_cut", self._start_seconds)
        layout.addWidget(export["card"])
        layout.addWidget(export["progress"])
        layout.addWidget(export["controls"])
        layout.addWidget(export["log"], 1)

        return {
            "page": page,
            "seg_secs": seg_secs,
            "keep_last": keep_last,
            **export,
        }

    def _build_txt_tab(self) -> Dict[str, object]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        config = Card("Cắt theo file TXT")
        txt_picker = FilePicker("File TXT:", "Text Files (*.txt)")
        config.inner.addWidget(txt_picker)

        info = QLabel(
            "Định dạng hỗ trợ:\n\n"
            "  Format A:\n"
            "    00:00:00 - 00:00:10\n"
            "    00:00:15 - 00:00:30\n\n"
            "  Format B:\n"
            "    start=00:00:00,end=00:00:10,name=intro\n"
            "    start=00:00:15,end=00:00:30,name=part_1"
        )
        info.setProperty("role", "subtitle")
        info.setWordWrap(True)
        config.inner.addWidget(info)
        config.inner.addWidget(h_separator())

        validate_btn = make_btn("🔎  Kiểm tra file TXT", "primary")
        validate_result = QTextEdit()
        validate_result.setReadOnly(True)
        validate_result.setMaximumHeight(120)
        validate_result.setPlaceholderText("Kết quả kiểm tra sẽ hiển thị ở đây…")
        validate_btn.clicked.connect(lambda: self._validate_txt(txt_picker, validate_result))
        config.inner.addWidget(validate_btn)
        config.inner.addWidget(validate_result)
        layout.addWidget(config)

        export = self._create_cut_export_section("_cut", self._start_txt)
        layout.addWidget(export["card"])
        layout.addWidget(export["progress"])
        layout.addWidget(export["controls"])
        layout.addWidget(export["log"], 1)

        return {
            "page": page,
            "txt_picker": txt_picker,
            "validate_result": validate_result,
            **export,
        }

    def _create_cut_export_section(self, default_suffix: str, start_handler) -> Dict[str, object]:
        card = Card("Xuất video")

        dir_picker = DirPicker("Thư mục xuất:")
        card.inner.addWidget(dir_picker)

        suffix = QLineEdit(default_suffix)
        card.inner.addLayout(form_row("Hậu tố:", suffix))

        enc_fast = QRadioButton("Nhanh - copy stream (không re-encode)")
        enc_exact = QRadioButton("Chính xác - re-encode (libx264)")
        enc_fast.setChecked(True)
        card.inner.addWidget(enc_fast)
        card.inner.addWidget(enc_exact)

        crf = QSpinBox()
        crf.setRange(0, 51)
        crf.setValue(23)
        card.inner.addLayout(form_row("CRF (nếu re-encode):", crf))

        preset = QComboBox()
        preset.addItems(["ultrafast", "veryfast", "fast", "medium"])
        preset.setCurrentText("fast")
        card.inner.addLayout(form_row("Preset:", preset))

        files_label = QLabel("0 video sẵn sàng")
        files_label.setProperty("role", "subtitle")
        card.inner.addWidget(files_label)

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
            "enc_fast": enc_fast,
            "enc_exact": enc_exact,
            "crf": crf,
            "preset": preset,
            "files_label": files_label,
            "progress": progress,
            "controls": controls,
            "log": log,
        }
        dir_picker.path_changed.connect(lambda _v: self._save_cut_settings())
        suffix.textChanged.connect(lambda _v: self._save_cut_settings())
        enc_fast.toggled.connect(lambda _v: self._save_cut_settings())
        crf.valueChanged.connect(lambda _v: self._save_cut_settings())
        preset.currentTextChanged.connect(lambda _v: self._save_cut_settings())
        return ui

    def _validate_txt(self, txt_picker: FilePicker, output: QTextEdit) -> None:
        path = txt_picker.path()
        if not path or not os.path.isfile(path):
            output.setText("❌ File không tồn tại.")
            return

        segments, errors = parse_cut_txt(path)
        lines = [f"✅ {len(segments)} đoạn hợp lệ"]
        if errors:
            lines.append(f"⚠ {len(errors)} lỗi:")
            lines.extend(f"  • {error}" for error in errors)
        else:
            lines.append("Không có lỗi.")
        output.setText("\n".join(lines))

    def _start_seconds(self) -> None:
        ui = self._seconds_ui
        out_dir = ui["dir_picker"].path()
        if not self._validate_start(out_dir):
            return

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        tasks: List[FFmpegTask] = []
        seg_secs = ui["seg_secs"].value()
        keep_last = ui["keep_last"].isChecked()
        suffix = ui["suffix"].text().strip() or "_cut"
        encode_args = self._encode_args(ui)

        for path in self._imported_files:
            if not os.path.isfile(path):
                continue
            info = probe(path, self._settings.get("ffprobe_path", "ffprobe"))
            duration = info.get("duration", 0.0)
            if duration <= 0:
                ui["log"].append_line(f"⚠ Bỏ qua {Path(path).name}: không lấy được thời lượng.")
                continue

            segments = calc_segments(duration, seg_secs, keep_last)
            segment_dir = os.path.join(out_dir, f"{Path(path).stem}{suffix}")
            os.makedirs(segment_dir, exist_ok=True)

            for index, (start, end) in enumerate(segments, 1):
                output_name = f"{Path(path).stem}_{index:03d}{Path(path).suffix}"
                output_path = os.path.join(segment_dir, output_name)
                cmd = [ffmpeg, "-y", "-ss", str(start), "-to", str(end), "-i", path] + encode_args + [output_path]
                tasks.append(
                    FFmpegTask(
                        cmd=cmd,
                        input_path=path,
                        output_path=output_path,
                        duration=end - start,
                        label=output_name,
                    )
                )

        self._run_worker(tasks, out_dir, ui)

    def _start_txt(self) -> None:
        ui = self._txt_ui
        out_dir = ui["dir_picker"].path()
        if not self._validate_start(out_dir):
            return

        txt_path = ui["txt_picker"].path()
        if not txt_path or not os.path.isfile(txt_path):
            QMessageBox.warning(self, "Lỗi", "File TXT không tồn tại.")
            return

        segments, errors = parse_cut_txt(txt_path)
        if errors:
            message = "\n".join(errors)
            reply = QMessageBox.question(
                self,
                "Có lỗi trong file TXT",
                f"Tìm thấy {len(errors)} lỗi:\n{message}\n\nTiếp tục với các đoạn hợp lệ?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.No:
                return
        if not segments:
            QMessageBox.warning(self, "Lỗi", "Không có đoạn nào hợp lệ.")
            return

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        tasks: List[FFmpegTask] = []
        suffix = ui["suffix"].text().strip() or "_cut"
        encode_args = self._encode_args(ui)

        for path in self._imported_files:
            if not os.path.isfile(path):
                continue

            output_dir = os.path.join(out_dir, f"{Path(path).stem}{suffix}")
            os.makedirs(output_dir, exist_ok=True)

            for index, segment in enumerate(segments, 1):
                name_stem = segment["name"] or f"{Path(path).stem}_cut_{index:03d}"
                output_path = os.path.join(output_dir, f"{name_stem}{Path(path).suffix}")
                cmd = [ffmpeg, "-y", "-ss", segment["start"], "-to", segment["end"], "-i", path] + encode_args + [output_path]
                tasks.append(
                    FFmpegTask(
                        cmd=cmd,
                        input_path=path,
                        output_path=output_path,
                        label=os.path.basename(output_path),
                    )
                )

        self._run_worker(tasks, out_dir, ui)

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

    def _encode_args(self, ui: Dict[str, object]) -> List[str]:
        if ui["enc_fast"].isChecked():
            return ["-c", "copy"]
        return [
            "-c:v",
            "libx264",
            "-crf",
            str(ui["crf"].value()),
            "-preset",
            ui["preset"].currentText(),
            "-c:a",
            "aac",
        ]

    def _run_worker(self, tasks: List[FFmpegTask], out_dir: str, ui: Dict[str, object]) -> None:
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

    def _save_cut_settings(self) -> None:
        active_mode = "fast" if self._seconds_ui["enc_fast"].isChecked() else "exact"
        self._settings.set("cut.mode", active_mode)
        self._settings.set("export.suffix", self._seconds_ui["suffix"].text())
        output_dir = self._seconds_ui["dir_picker"].path() or self._txt_ui["dir_picker"].path()
        self._settings.set("export.output_dir", output_dir)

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
            self._active_ui["progress"].set_status("✅ Hoàn thành.")

    def _open_folder(self, path: str) -> None:
        target = path or self._output_dir
        if target and os.path.isdir(target):
            os.startfile(target) if os.name == "nt" else os.system(f'xdg-open "{target}"')

    def _load_settings(self) -> None:
        out_dir = self._settings.get("export.output_dir", "")
        suffix = self._settings.get("export.suffix", "_cut")
        mode = self._settings.get("cut.mode", "fast")

        for ui in (self._seconds_ui, self._txt_ui):
            if out_dir:
                ui["dir_picker"].set_path(out_dir)
            ui["suffix"].setText(suffix if suffix else ui["suffix"].text())
            ui["enc_fast"].setChecked(mode == "fast")
            ui["enc_exact"].setChecked(mode != "fast")
