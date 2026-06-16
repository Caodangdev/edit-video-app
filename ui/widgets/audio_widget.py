"""
Batch audio editing for imported videos.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import QPointF, QSize, QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.ffmpeg_worker import FFmpegTask, FFmpegWorker
from core.settings_manager import SettingsManager
from core.video_utils import VIDEO_EXTS, probe, unique_output_path
from ui.widgets.common import (
    Card,
    DirPicker,
    ExportControls,
    FilePicker,
    LogBox,
    MediaInputPanel,
    ProgressSection,
    form_row,
    make_btn,
)

_AUDIO_FILTER = "Audio Files (*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.opus *.wma)"

MODE_KEEP = "keep"
MODE_MUTE = "mute"
MODE_REPLACE = "replace"
MODE_MIX = "mix"
MODE_VOICE = "voice"


def _reset_icon() -> QIcon:
    pixmap = QPixmap(18, 18)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor("#E5E7EB"), 2)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawArc(3, 3, 12, 12, 35 * 16, 285 * 16)
    painter.setBrush(QColor("#E5E7EB"))
    painter.drawPolygon(
        QPolygonF(
            [
                QPointF(4.0, 3.0),
                QPointF(4.5, 8.0),
                QPointF(8.4, 5.0),
            ]
        )
    )
    painter.end()
    return QIcon(pixmap)


@dataclass
class MainAudioAssignment:
    path: str
    mode: str = MODE_KEEP
    audio_path: str = ""
    volume_pct: int = 100
    speed: float = 1.0
    video_speed: float = 1.0


@dataclass
class BgmAssignment:
    path: str
    enabled: bool = False
    audio_path: str = ""
    volume_pct: int = 35
    speed: float = 1.0


class SliderField(QWidget):
    def __init__(
        self,
        minimum: int,
        maximum: int,
        value: int,
        formatter,
        reset_value: Optional[int] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._formatter = formatter
        self._reset_value = value if reset_value is None else reset_value
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(minimum, maximum)
        self.slider.setValue(value)
        self.slider.setSingleStep(1)
        layout.addWidget(self.slider, 1)

        self.value_label = QLabel("")
        self.value_label.setMinimumWidth(64)
        self.value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.value_label)

        self.reset_btn = QPushButton()
        self.reset_btn.setIcon(_reset_icon())
        self.reset_btn.setIconSize(QSize(18, 18))
        self.reset_btn.setFixedSize(34, 34)
        self.reset_btn.setProperty("iconOnly", "true")
        self.reset_btn.setToolTip("Đặt lại giá trị mặc định")
        self.reset_btn.clicked.connect(lambda: self.setValue(self._reset_value))
        layout.addWidget(self.reset_btn)

        self.slider.valueChanged.connect(self._sync_text)
        self._sync_text(value)

    def _sync_text(self, value: int) -> None:
        self.value_label.setText(self._formatter(value))

    def value(self) -> int:
        return self.slider.value()

    def setValue(self, value: int) -> None:
        self.slider.setValue(value)


class AudioWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._settings = SettingsManager()
        self._imported_files: List[str] = []
        self._main_assignments: dict[str, MainAudioAssignment] = {}
        self._bgm_assignments: dict[str, BgmAssignment] = {}
        self._selected_path = ""
        self._updating_form = False
        self._worker: Optional[FFmpegWorker] = None
        self._output_dir = ""
        self._preview_context = "main"
        self._preview_player = QMediaPlayer(self)
        self._preview_audio = QAudioOutput(self)
        self._preview_player.setAudioOutput(self._preview_audio)
        self._build_ui()
        self._connect_preview_signals()
        self._load_settings()

    def set_files(self, files: List[str]) -> None:
        self._imported_files = [path for path in files if Path(path).suffix.lower() in VIDEO_EXTS]
        old_main = dict(self._main_assignments)
        old_bgm = dict(self._bgm_assignments)
        self._main_assignments = {}
        self._bgm_assignments = {}
        for path in self._imported_files:
            self._main_assignments[path] = old_main.get(path, self._default_main_assignment(path))
            self._bgm_assignments[path] = old_bgm.get(path, self._default_bgm_assignment(path))
        if self._selected_path not in self._main_assignments:
            self._selected_path = self._imported_files[0] if self._imported_files else ""
        count_text = f"{len(self._imported_files)} video sẵn sàng"
        self._ui["files_label"].setText(count_text)
        self._refresh_main_table()
        self._refresh_bgm_table()
        self._load_selected_forms()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(16)

        self._media_panel = MediaInputPanel(
            "Nguồn video",
            "Quản lý âm thanh chính và nhạc nền riêng cho từng video.",
            "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)",
            VIDEO_EXTS,
        )
        self._media_panel.files_changed.connect(self.set_files)
        root.addWidget(self._media_panel)

        tabs = QTabWidget()
        self._main_tab_ui = self._build_main_audio_tab()
        self._bgm_tab_ui = self._build_bgm_tab()
        tabs.addTab(self._main_tab_ui["page"], "Âm thanh chính")
        tabs.addTab(self._bgm_tab_ui["page"], "Nhạc nền")
        root.addWidget(tabs)

        export = self._build_export_section()
        root.addWidget(export["card"])
        root.addWidget(export["progress"])
        root.addWidget(export["controls"])
        root.addWidget(export["log"], 1)

        self._ui = {
            "tabs": tabs,
            **export,
        }

    def _build_main_audio_tab(self) -> Dict[str, object]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        editor_card = Card("Âm thanh chính cho video đang chọn")
        selected_label = QLabel("Chưa chọn video")
        selected_label.setProperty("role", "subtitle")
        editor_card.inner.addWidget(selected_label)

        quick_row = QHBoxLayout()
        keep_btn = make_btn("Giữ âm video này")
        mute_btn = make_btn("Tắt âm video này", "danger")
        quick_row.addWidget(keep_btn)
        quick_row.addWidget(mute_btn)
        quick_row.addStretch()
        editor_card.inner.addLayout(quick_row)

        mode_combo = QComboBox()
        mode_combo.addItem("Giữ nguyên âm thanh gốc", MODE_KEEP)
        mode_combo.addItem("Tắt toàn bộ âm thanh", MODE_MUTE)
        mode_combo.addItem("Dùng voice ngoài", MODE_VOICE)
        editor_card.inner.addLayout(form_row("Âm thanh chính:", mode_combo))

        mode_help = QLabel("")
        mode_help.setProperty("role", "subtitle")
        mode_help.setWordWrap(True)
        editor_card.inner.addWidget(mode_help)

        voice_picker = FilePicker("Voice cho video này:", _AUDIO_FILTER)
        editor_card.inner.addWidget(voice_picker)

        keep_original_with_voice = QCheckBox("Trộn thêm âm gốc khi có voice")
        keep_original_with_voice.setChecked(False)
        editor_card.inner.addWidget(keep_original_with_voice)

        assign_voices_by_order_btn = make_btn("Chọn nhiều voice và gán vào danh sách video", "primary")
        assign_hint = QLabel("Dùng khi có nhiều video và nhiều file voice. Voice được gán lần lượt theo thứ tự tên file vào thứ tự video trong bảng.")
        assign_hint.setProperty("role", "subtitle")
        assign_hint.setWordWrap(True)
        editor_card.inner.addWidget(assign_voices_by_order_btn)
        editor_card.inner.addWidget(assign_hint)

        voice_volume = SliderField(0, 300, 100, lambda value: f"{value}%", reset_value=100)
        editor_card.inner.addLayout(form_row("Âm lượng voice:", voice_volume))

        voice_speed = SliderField(50, 200, 100, lambda value: f"{value / 100:.2f}x", reset_value=100)
        editor_card.inner.addLayout(form_row("Tốc độ voice:", voice_speed))

        video_speed = SliderField(50, 200, 100, lambda value: f"{value / 100:.2f}x", reset_value=100)
        editor_card.inner.addLayout(form_row("Tốc độ video:", video_speed))

        tips = QLabel(
            "Dùng cho lồng tiếng / voice riêng của từng video.\n"
            "Video dài hơn voice thì voice sẽ tự lặp. Voice dài hơn video thì phần dư sẽ tự cắt."
        )
        tips.setProperty("role", "subtitle")
        tips.setWordWrap(True)
        editor_card.inner.addWidget(tips)
        layout.addWidget(editor_card)

        table_card = Card("Danh sách video")
        table = QTableWidget(0, 6)
        table.setMinimumHeight(300)
        table.setHorizontalHeaderLabels(["Video", "Chế độ", "Voice ngoài", "Voice", "Video", "Âm lượng"])
        self._style_table(table)
        table_card.inner.addWidget(table)

        bulk_row = QHBoxLayout()
        keep_all_btn = make_btn("Giữ âm tất cả")
        mute_all_btn = make_btn("Tắt âm tất cả", "danger")
        apply_voice_all_btn = make_btn("Áp voice hiện tại cho tất cả", "primary")
        apply_voice_speed_all_btn = make_btn("Áp tốc độ voice cho tất cả")
        apply_voice_volume_all_btn = make_btn("Áp âm lượng voice cho tất cả")
        apply_video_speed_all_btn = make_btn("Áp tốc độ video cho tất cả")
        clear_voice_btn = make_btn("Xóa voice của video này")
        bulk_row.addWidget(keep_all_btn)
        bulk_row.addWidget(mute_all_btn)
        bulk_row.addWidget(apply_voice_all_btn)
        bulk_row.addWidget(apply_voice_speed_all_btn)
        bulk_row.addWidget(apply_voice_volume_all_btn)
        bulk_row.addWidget(apply_video_speed_all_btn)
        bulk_row.addWidget(clear_voice_btn)
        bulk_row.addStretch()
        table_card.inner.addLayout(bulk_row)
        layout.addWidget(table_card)

        preview_card = Card("Nghe thử voice ngoài")
        preview_status = QLabel("Chưa phát voice.")
        preview_status.setProperty("role", "subtitle")
        preview_card.inner.addWidget(preview_status)

        preview_row = QHBoxLayout()
        preview_play_btn = make_btn("▶  Play", "primary")
        preview_pause_btn = make_btn("⏸  Pause")
        preview_stop_btn = make_btn("⏹  Stop", "danger")
        preview_row.addWidget(preview_play_btn)
        preview_row.addWidget(preview_pause_btn)
        preview_row.addWidget(preview_stop_btn)
        preview_row.addStretch()
        preview_card.inner.addLayout(preview_row)
        layout.addWidget(preview_card)

        table.itemSelectionChanged.connect(lambda: self._on_table_selection_changed("main"))
        mode_combo.currentIndexChanged.connect(self._on_main_form_changed)
        voice_picker.path_changed.connect(lambda _v: self._on_main_form_changed())
        keep_original_with_voice.toggled.connect(lambda _v: self._on_main_form_changed())
        voice_volume.slider.valueChanged.connect(lambda _v: self._on_main_form_changed())
        voice_speed.slider.valueChanged.connect(lambda _v: self._on_main_form_changed())
        video_speed.slider.valueChanged.connect(lambda _v: self._on_main_form_changed())
        keep_btn.clicked.connect(lambda: self._set_selected_main_mode(MODE_KEEP))
        mute_btn.clicked.connect(lambda: self._set_selected_main_mode(MODE_MUTE))
        assign_voices_by_order_btn.clicked.connect(self._assign_voice_files_by_order)
        keep_all_btn.clicked.connect(lambda: self._set_all_main_modes(MODE_KEEP))
        mute_all_btn.clicked.connect(lambda: self._set_all_main_modes(MODE_MUTE))
        apply_voice_all_btn.clicked.connect(self._apply_selected_voice_to_all)
        apply_voice_speed_all_btn.clicked.connect(self._apply_selected_voice_speed_to_all)
        apply_voice_volume_all_btn.clicked.connect(self._apply_selected_voice_volume_to_all)
        apply_video_speed_all_btn.clicked.connect(self._apply_selected_video_speed_to_all)
        clear_voice_btn.clicked.connect(self._clear_selected_voice)
        preview_play_btn.clicked.connect(lambda: self._start_preview("main"))
        preview_pause_btn.clicked.connect(self._toggle_preview_pause)
        preview_stop_btn.clicked.connect(self._stop_preview)

        return {
            "page": page,
            "selected_label": selected_label,
            "mode_combo": mode_combo,
            "mode_help": mode_help,
            "voice_picker": voice_picker,
            "keep_original_with_voice": keep_original_with_voice,
            "voice_volume": voice_volume,
            "voice_speed": voice_speed,
            "video_speed": video_speed,
            "table": table,
            "preview_status": preview_status,
            "preview_play_btn": preview_play_btn,
            "preview_pause_btn": preview_pause_btn,
            "preview_stop_btn": preview_stop_btn,
        }

    def _build_bgm_tab(self) -> Dict[str, object]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        editor_card = Card("Nhạc nền cho video đang chọn")
        selected_label = QLabel("Chưa chọn video")
        selected_label.setProperty("role", "subtitle")
        editor_card.inner.addWidget(selected_label)

        enabled_checkbox = QCheckBox("Bật nhạc nền cho video này")
        editor_card.inner.addWidget(enabled_checkbox)

        bgm_picker = FilePicker("Nhạc nền:", _AUDIO_FILTER)
        editor_card.inner.addWidget(bgm_picker)

        bgm_volume = SliderField(0, 300, 35, lambda value: f"{value}%", reset_value=35)
        editor_card.inner.addLayout(form_row("Âm lượng nhạc:", bgm_volume))

        bgm_speed = SliderField(50, 200, 100, lambda value: f"{value / 100:.2f}x", reset_value=100)
        editor_card.inner.addLayout(form_row("Tốc độ nhạc:", bgm_speed))

        tips = QLabel(
            "Nhạc nền sẽ được trộn sau cùng lên âm thanh chính.\n"
            "Video dài hơn nhạc thì nhạc sẽ lặp. Nhạc dài hơn video thì phần dư sẽ tự cắt."
        )
        tips.setProperty("role", "subtitle")
        tips.setWordWrap(True)
        editor_card.inner.addWidget(tips)
        layout.addWidget(editor_card)

        table_card = Card("Danh sách nhạc nền")
        table = QTableWidget(0, 4)
        table.setMinimumHeight(300)
        table.setHorizontalHeaderLabels(["Video", "Bật", "Nhạc nền", "Âm lượng / Tốc độ"])
        self._style_table(table)
        table_card.inner.addWidget(table)

        bulk_row = QHBoxLayout()
        enable_all_btn = make_btn("Bật nhạc tất cả")
        disable_all_btn = make_btn("Tắt nhạc tất cả", "danger")
        apply_bgm_all_btn = make_btn("Áp nhạc hiện tại cho tất cả", "primary")
        clear_bgm_btn = make_btn("Xóa nhạc của video này")
        bulk_row.addWidget(enable_all_btn)
        bulk_row.addWidget(disable_all_btn)
        bulk_row.addWidget(apply_bgm_all_btn)
        bulk_row.addWidget(clear_bgm_btn)
        bulk_row.addStretch()
        table_card.inner.addLayout(bulk_row)
        layout.addWidget(table_card)

        preview_card = Card("Nghe thử nhạc nền")
        preview_status = QLabel("Chưa phát nhạc nền.")
        preview_status.setProperty("role", "subtitle")
        preview_card.inner.addWidget(preview_status)

        preview_row = QHBoxLayout()
        preview_play_btn = make_btn("▶  Play", "primary")
        preview_pause_btn = make_btn("⏸  Pause")
        preview_stop_btn = make_btn("⏹  Stop", "danger")
        preview_row.addWidget(preview_play_btn)
        preview_row.addWidget(preview_pause_btn)
        preview_row.addWidget(preview_stop_btn)
        preview_row.addStretch()
        preview_card.inner.addLayout(preview_row)
        layout.addWidget(preview_card)

        table.itemSelectionChanged.connect(lambda: self._on_table_selection_changed("bgm"))
        enabled_checkbox.toggled.connect(lambda _v: self._on_bgm_form_changed())
        bgm_picker.path_changed.connect(lambda _v: self._on_bgm_form_changed())
        bgm_volume.slider.valueChanged.connect(lambda _v: self._on_bgm_form_changed())
        bgm_speed.slider.valueChanged.connect(lambda _v: self._on_bgm_form_changed())
        enable_all_btn.clicked.connect(lambda: self._set_all_bgm_enabled(True))
        disable_all_btn.clicked.connect(lambda: self._set_all_bgm_enabled(False))
        apply_bgm_all_btn.clicked.connect(self._apply_selected_bgm_to_all)
        clear_bgm_btn.clicked.connect(self._clear_selected_bgm)
        preview_play_btn.clicked.connect(lambda: self._start_preview("bgm"))
        preview_pause_btn.clicked.connect(self._toggle_preview_pause)
        preview_stop_btn.clicked.connect(self._stop_preview)

        return {
            "page": page,
            "selected_label": selected_label,
            "enabled_checkbox": enabled_checkbox,
            "bgm_picker": bgm_picker,
            "bgm_volume": bgm_volume,
            "bgm_speed": bgm_speed,
            "table": table,
            "preview_status": preview_status,
            "preview_play_btn": preview_play_btn,
            "preview_pause_btn": preview_pause_btn,
            "preview_stop_btn": preview_stop_btn,
        }

    def _build_export_section(self) -> Dict[str, object]:
        card = Card("Xuất video")
        dir_picker = DirPicker("Thư mục xuất:")
        card.inner.addWidget(dir_picker)

        suffix = QLineEdit("_audio")
        card.inner.addLayout(form_row("Hậu tố:", suffix))

        files_label = QLabel("0 video sẵn sàng")
        files_label.setProperty("role", "subtitle")
        card.inner.addWidget(files_label)

        progress = ProgressSection()
        controls = ExportControls()
        log = LogBox()

        controls.start_clicked.connect(self._start_export)
        controls.stop_clicked.connect(self._stop_worker)
        controls.open_folder_clicked.connect(lambda: self._open_folder(dir_picker.path()))
        dir_picker.path_changed.connect(lambda _v: self._save_settings())
        suffix.textChanged.connect(lambda _v: self._save_settings())

        return {
            "card": card,
            "dir_picker": dir_picker,
            "suffix": suffix,
            "files_label": files_label,
            "progress": progress,
            "controls": controls,
            "log": log,
        }

    def _style_table(self, table: QTableWidget) -> None:
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setStretchLastSection(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)

    def _connect_preview_signals(self) -> None:
        self._preview_player.playbackStateChanged.connect(self._on_preview_state_changed)
        self._preview_player.mediaStatusChanged.connect(self._on_preview_media_status_changed)

    def _default_main_assignment(self, path: str) -> MainAudioAssignment:
        return MainAudioAssignment(
            path=path,
            mode=self._settings.get("audio.default_mode", MODE_KEEP),
            audio_path=self._settings.get("audio.last_audio_path", ""),
            volume_pct=self._settings.get("audio.default_volume_pct", 100),
            speed=float(self._settings.get("audio.default_speed", 1.0)),
            video_speed=float(self._settings.get("audio.default_video_speed", 1.0)),
        )

    def _default_bgm_assignment(self, path: str) -> BgmAssignment:
        bgm_path = self._settings.get("audio.bgm_last_audio_path", "")
        return BgmAssignment(
            path=path,
            enabled=bool(bgm_path),
            audio_path=bgm_path,
            volume_pct=self._settings.get("audio.bgm_default_volume_pct", 35),
            speed=float(self._settings.get("audio.bgm_default_speed", 1.0)),
        )

    def _on_table_selection_changed(self, source: str) -> None:
        table = self._main_tab_ui["table"] if source == "main" else self._bgm_tab_ui["table"]
        row = table.currentRow()
        if row < 0 or row >= len(self._imported_files):
            return
        self._selected_path = self._imported_files[row]
        self._sync_selected_rows(source)
        self._load_selected_forms()

    def _sync_selected_rows(self, source: str) -> None:
        target_table = self._bgm_tab_ui["table"] if source == "main" else self._main_tab_ui["table"]
        row = self._imported_files.index(self._selected_path) if self._selected_path in self._imported_files else -1
        if row < 0:
            return
        with QSignalBlocker(target_table):
            target_table.selectRow(row)

    def _load_selected_forms(self) -> None:
        self._updating_form = True
        try:
            self._load_main_form()
            self._load_bgm_form()
        finally:
            self._updating_form = False

    def _load_main_form(self) -> None:
        ui = self._main_tab_ui
        assignment = self._main_assignments.get(self._selected_path)
        if assignment is None:
            ui["selected_label"].setText("Chưa chọn video")
            ui["mode_combo"].setCurrentIndex(0)
            ui["mode_help"].setText(self._main_mode_help_text(MODE_KEEP))
            ui["voice_picker"].set_path("")
            ui["keep_original_with_voice"].setChecked(False)
            ui["voice_volume"].setValue(100)
            ui["voice_speed"].setValue(100)
            ui["video_speed"].setValue(100)
            self._set_main_form_enabled(False)
            return

        ui["selected_label"].setText(Path(assignment.path).name)
        self._set_combo_data(ui["mode_combo"], self._ui_mode_for_assignment(assignment.mode))
        ui["mode_help"].setText(self._main_mode_help_text(assignment.mode))
        ui["voice_picker"].set_path(assignment.audio_path)
        ui["keep_original_with_voice"].setChecked(assignment.mode == MODE_MIX)
        ui["voice_volume"].setValue(assignment.volume_pct)
        ui["voice_speed"].setValue(int(round(assignment.speed * 100)))
        ui["video_speed"].setValue(int(round(assignment.video_speed * 100)))
        self._set_main_form_enabled(True)
        self._update_main_voice_state()

    def _load_bgm_form(self) -> None:
        ui = self._bgm_tab_ui
        assignment = self._bgm_assignments.get(self._selected_path)
        if assignment is None:
            ui["selected_label"].setText("Chưa chọn video")
            ui["enabled_checkbox"].setChecked(False)
            ui["bgm_picker"].set_path("")
            ui["bgm_volume"].setValue(35)
            ui["bgm_speed"].setValue(100)
            self._set_bgm_form_enabled(False)
            return

        ui["selected_label"].setText(Path(assignment.path).name)
        ui["enabled_checkbox"].setChecked(assignment.enabled)
        ui["bgm_picker"].set_path(assignment.audio_path)
        ui["bgm_volume"].setValue(assignment.volume_pct)
        ui["bgm_speed"].setValue(int(round(assignment.speed * 100)))
        self._set_bgm_form_enabled(True)
        self._update_bgm_state()

    def _set_main_form_enabled(self, enabled: bool) -> None:
        for key in (
            "mode_combo",
            "voice_picker",
            "keep_original_with_voice",
            "voice_volume",
            "voice_speed",
            "video_speed",
            "preview_play_btn",
            "preview_pause_btn",
            "preview_stop_btn",
        ):
            self._main_tab_ui[key].setEnabled(enabled)

    def _set_bgm_form_enabled(self, enabled: bool) -> None:
        for key in ("enabled_checkbox", "bgm_picker", "bgm_volume", "bgm_speed", "preview_play_btn", "preview_pause_btn", "preview_stop_btn"):
            self._bgm_tab_ui[key].setEnabled(enabled)

    def _set_combo_data(self, combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        combo.setCurrentIndex(max(index, 0))

    def _ui_mode_for_assignment(self, mode: str) -> str:
        if mode in {MODE_REPLACE, MODE_MIX}:
            return MODE_VOICE
        return mode

    def _voice_assignment_mode(self) -> str:
        return MODE_MIX if self._main_tab_ui["keep_original_with_voice"].isChecked() else MODE_REPLACE

    def _on_main_form_changed(self) -> None:
        if self._updating_form or not self._selected_path:
            return
        assignment = self._main_assignments[self._selected_path]
        selected_mode = self._main_tab_ui["mode_combo"].currentData()
        assignment.mode = self._voice_assignment_mode() if selected_mode == MODE_VOICE else selected_mode
        assignment.audio_path = self._main_tab_ui["voice_picker"].path()
        assignment.volume_pct = self._main_tab_ui["voice_volume"].value()
        assignment.speed = self._main_tab_ui["voice_speed"].value() / 100.0
        assignment.video_speed = self._main_tab_ui["video_speed"].value() / 100.0
        self._main_tab_ui["mode_help"].setText(self._main_mode_help_text(assignment.mode))
        self._update_main_voice_state()
        self._refresh_main_table()
        self._update_preview_settings()
        self._save_settings()

    def _on_bgm_form_changed(self) -> None:
        if self._updating_form or not self._selected_path:
            return
        assignment = self._bgm_assignments[self._selected_path]
        assignment.enabled = self._bgm_tab_ui["enabled_checkbox"].isChecked()
        assignment.audio_path = self._bgm_tab_ui["bgm_picker"].path()
        assignment.volume_pct = self._bgm_tab_ui["bgm_volume"].value()
        assignment.speed = self._bgm_tab_ui["bgm_speed"].value() / 100.0
        self._update_bgm_state()
        self._refresh_bgm_table()
        self._update_preview_settings()
        self._save_settings()

    def _update_main_voice_state(self) -> None:
        mode = self._main_tab_ui["mode_combo"].currentData()
        needs_voice = mode == MODE_VOICE
        self._main_tab_ui["voice_picker"].setEnabled(needs_voice)
        self._main_tab_ui["keep_original_with_voice"].setEnabled(needs_voice)
        self._main_tab_ui["voice_volume"].setEnabled(bool(self._selected_path))
        self._main_tab_ui["voice_speed"].setEnabled(bool(self._selected_path))
        self._main_tab_ui["video_speed"].setEnabled(bool(self._selected_path))

    def _update_bgm_state(self) -> None:
        enabled = self._bgm_tab_ui["enabled_checkbox"].isChecked()
        self._bgm_tab_ui["bgm_picker"].setEnabled(enabled)
        self._bgm_tab_ui["bgm_volume"].setEnabled(enabled)
        self._bgm_tab_ui["bgm_speed"].setEnabled(enabled)

    def _refresh_main_table(self) -> None:
        table: QTableWidget = self._main_tab_ui["table"]
        table.setUpdatesEnabled(False)
        blocker = QSignalBlocker(table)
        table.clearContents()
        table.setRowCount(len(self._imported_files))
        for row, path in enumerate(self._imported_files):
            assignment = self._main_assignments[path]
            values = [
                Path(path).name,
                self._main_mode_label(assignment.mode),
                Path(assignment.audio_path).name if assignment.audio_path else "—",
                f"{assignment.speed:.2f}x",
                f"{assignment.video_speed:.2f}x",
                f"{assignment.volume_pct}%",
            ]
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))
        del blocker
        table.setUpdatesEnabled(True)
        self._reselect_row(table)

    def _refresh_bgm_table(self) -> None:
        table: QTableWidget = self._bgm_tab_ui["table"]
        table.setUpdatesEnabled(False)
        blocker = QSignalBlocker(table)
        table.clearContents()
        table.setRowCount(len(self._imported_files))
        for row, path in enumerate(self._imported_files):
            assignment = self._bgm_assignments[path]
            values = [
                Path(path).name,
                "Bật" if assignment.enabled else "Tắt",
                Path(assignment.audio_path).name if assignment.audio_path else "—",
                f"{assignment.volume_pct}% / {assignment.speed:.2f}x",
            ]
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))
        del blocker
        table.setUpdatesEnabled(True)
        self._reselect_row(table)

    def _reselect_row(self, table: QTableWidget) -> None:
        if not self._selected_path:
            table.clearSelection()
            return
        if self._selected_path in self._imported_files:
            row = self._imported_files.index(self._selected_path)
            with QSignalBlocker(table):
                table.selectRow(row)

    def _main_mode_label(self, mode: str) -> str:
        labels = {
            MODE_KEEP: "Giữ âm gốc",
            MODE_MUTE: "Tắt toàn bộ âm",
            MODE_REPLACE: "Voice, tắt âm gốc",
            MODE_MIX: "Voice + âm gốc",
        }
        return labels.get(mode, mode)

    def _main_mode_help_text(self, mode: str) -> str:
        texts = {
            MODE_KEEP: "Giữ nguyên tiếng hiện có trong video. Không dùng file voice ngoài dù bạn đã chọn.",
            MODE_MUTE: "Xóa toàn bộ tiếng của video. Video xuất ra sẽ không còn âm thanh chính.",
            MODE_REPLACE: "Dùng file voice ngoài làm âm thanh chính và tắt âm gốc để không bị chồng tiếng.",
            MODE_MIX: "Dùng file voice ngoài và vẫn giữ thêm âm gốc của video.",
        }
        return texts.get(mode, "")

    def _set_selected_main_mode(self, mode: str) -> None:
        if not self._selected_path:
            return
        self._main_assignments[self._selected_path].mode = mode
        self._load_selected_forms()
        self._refresh_main_table()
        self._save_settings()

    def _set_all_main_modes(self, mode: str) -> None:
        for path in self._imported_files:
            self._main_assignments[path].mode = mode
        self._load_selected_forms()
        self._refresh_main_table()
        self._save_settings()

    def _apply_selected_voice_to_all(self) -> None:
        if not self._selected_path:
            return
        source = self._main_assignments[self._selected_path]
        for path in self._imported_files:
            assignment = self._main_assignments[path]
            assignment.audio_path = source.audio_path
            assignment.volume_pct = source.volume_pct
            assignment.speed = source.speed
            if source.audio_path and assignment.mode in {MODE_KEEP, MODE_MUTE}:
                assignment.mode = self._voice_assignment_mode()
        self._refresh_main_table()
        self._load_selected_forms()
        self._main_tab_ui["preview_status"].setText(f"Đã áp voice hiện tại cho {len(self._imported_files)} video.")
        self._save_settings()

    def _assign_voice_files_by_order(self) -> None:
        if not self._imported_files:
            QMessageBox.warning(self, "Thiếu video", "Chưa import video nào để gán voice.")
            return

        voice_paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Chọn nhiều file voice để gán theo thứ tự video",
            "",
            _AUDIO_FILTER,
        )
        if not voice_paths:
            return

        voice_paths = sorted(voice_paths, key=lambda path: Path(path).name.lower())
        assign_count = min(len(self._imported_files), len(voice_paths))
        volume_pct = self._main_tab_ui["voice_volume"].value()
        speed = self._main_tab_ui["voice_speed"].value() / 100.0

        for index in range(assign_count):
            video_path = self._imported_files[index]
            assignment = self._main_assignments[video_path]
            assignment.mode = self._voice_assignment_mode()
            assignment.audio_path = voice_paths[index]
            assignment.volume_pct = volume_pct
            assignment.speed = speed

        if self._selected_path not in self._main_assignments and self._imported_files:
            self._selected_path = self._imported_files[0]

        self._refresh_main_table()
        self._load_selected_forms()
        self._save_settings()

        if len(voice_paths) != len(self._imported_files):
            QMessageBox.information(
                self,
                "Đã gán voice",
                f"Đã gán {assign_count} voice cho {len(self._imported_files)} video. "
                f"Số voice đã chọn: {len(voice_paths)}.",
            )

    def _apply_selected_voice_speed_to_all(self) -> None:
        if not self._selected_path:
            return
        speed = self._main_tab_ui["voice_speed"].value() / 100.0
        for path in self._imported_files:
            self._main_assignments[path].speed = speed
        self._refresh_main_table()
        self._load_selected_forms()
        self._main_tab_ui["preview_status"].setText(f"Đã áp tốc độ {speed:.2f}x cho {len(self._imported_files)} video.")
        self._save_settings()

    def _apply_selected_voice_volume_to_all(self) -> None:
        if not self._selected_path:
            return
        volume_pct = self._main_tab_ui["voice_volume"].value()
        for path in self._imported_files:
            self._main_assignments[path].volume_pct = volume_pct
        self._refresh_main_table()
        self._load_selected_forms()
        self._main_tab_ui["preview_status"].setText(f"Đã áp âm lượng {volume_pct}% cho {len(self._imported_files)} video.")
        self._save_settings()

    def _apply_selected_video_speed_to_all(self) -> None:
        if not self._selected_path:
            return
        video_speed = self._main_tab_ui["video_speed"].value() / 100.0
        for path in self._imported_files:
            self._main_assignments[path].video_speed = video_speed
        self._refresh_main_table()
        self._load_selected_forms()
        self._main_tab_ui["preview_status"].setText(f"Đã áp tốc độ video {video_speed:.2f}x cho {len(self._imported_files)} video.")
        self._save_settings()

    def _clear_selected_voice(self) -> None:
        if not self._selected_path:
            return
        assignment = self._main_assignments[self._selected_path]
        assignment.audio_path = ""
        if assignment.mode in {MODE_REPLACE, MODE_MIX}:
            assignment.mode = MODE_KEEP
        self._refresh_main_table()
        self._load_selected_forms()
        self._save_settings()

    def _set_all_bgm_enabled(self, enabled: bool) -> None:
        for path in self._imported_files:
            self._bgm_assignments[path].enabled = enabled
        self._refresh_bgm_table()
        self._load_selected_forms()
        self._save_settings()

    def _apply_selected_bgm_to_all(self) -> None:
        if not self._selected_path:
            return
        source = self._bgm_assignments[self._selected_path]
        for path in self._imported_files:
            assignment = self._bgm_assignments[path]
            assignment.enabled = source.enabled
            assignment.audio_path = source.audio_path
            assignment.volume_pct = source.volume_pct
            assignment.speed = source.speed
        self._refresh_bgm_table()
        self._load_selected_forms()
        self._save_settings()

    def _clear_selected_bgm(self) -> None:
        if not self._selected_path:
            return
        assignment = self._bgm_assignments[self._selected_path]
        assignment.enabled = False
        assignment.audio_path = ""
        self._refresh_bgm_table()
        self._load_selected_forms()
        self._save_settings()

    def _start_preview(self, context: str) -> None:
        self._preview_context = context
        path = self._selected_preview_path(context)
        if not path or not os.path.isfile(path):
            label = "voice" if context == "main" else "nhạc nền"
            QMessageBox.warning(self, "Thiếu audio", f"Video đang chọn chưa có file {label} hợp lệ.")
            return
        self._preview_player.setSource(QUrl.fromLocalFile(os.path.abspath(path)))
        self._update_preview_settings()
        self._preview_player.play()

    def _selected_preview_path(self, context: str) -> str:
        if context == "main":
            assignment = self._main_assignments.get(self._selected_path)
            return assignment.audio_path if assignment else ""
        assignment = self._bgm_assignments.get(self._selected_path)
        return assignment.audio_path if assignment else ""

    def _toggle_preview_pause(self) -> None:
        state = self._preview_player.playbackState()
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._preview_player.pause()
        elif state == QMediaPlayer.PlaybackState.PausedState:
            self._preview_player.play()

    def _stop_preview(self) -> None:
        self._preview_player.stop()

    def _update_preview_settings(self) -> None:
        if self._preview_context == "main":
            volume = self._main_tab_ui["voice_volume"].value()
            speed = self._main_tab_ui["voice_speed"].value() / 100.0
        else:
            volume = self._bgm_tab_ui["bgm_volume"].value()
            speed = self._bgm_tab_ui["bgm_speed"].value() / 100.0
        self._preview_audio.setVolume(max(0.0, min(1.0, volume / 100.0)))
        self._preview_player.setPlaybackRate(speed)

    def _on_preview_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        ui = self._main_tab_ui if self._preview_context == "main" else self._bgm_tab_ui
        if state == QMediaPlayer.PlaybackState.PlayingState:
            text = "Đang phát voice ngoài…" if self._preview_context == "main" else "Đang phát nhạc nền…"
        elif state == QMediaPlayer.PlaybackState.PausedState:
            text = "Preview đang tạm dừng."
        else:
            text = "Chưa phát voice." if self._preview_context == "main" else "Chưa phát nhạc nền."
        ui["preview_status"].setText(text)

    def _on_preview_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if status != QMediaPlayer.MediaStatus.EndOfMedia:
            return
        ui = self._main_tab_ui if self._preview_context == "main" else self._bgm_tab_ui
        ui["preview_status"].setText("Preview đã phát xong.")

    def _start_export(self) -> None:
        out_dir = self._ui["dir_picker"].path()
        if not self._validate_start(out_dir):
            return

        errors = self._validate_assignments()
        if errors:
            QMessageBox.warning(self, "Thiếu cấu hình audio", "\n".join(errors[:12]))
            return

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        suffix = self._ui["suffix"].text().strip() or "_audio"
        tasks: List[FFmpegTask] = []
        for path in self._imported_files:
            if not os.path.isfile(path):
                continue
            main = self._main_assignments[path]
            bgm = self._bgm_assignments[path]
            out_path = unique_output_path(out_dir, Path(path).stem, suffix, Path(path).suffix)
            info = probe(path, self._settings.get("ffprobe_path", "ffprobe"))
            duration = float(info.get("duration", 0.0) or 0.0)
            has_audio = bool(info.get("has_audio", False))
            cmd = self._build_audio_command(ffmpeg, path, main, bgm, has_audio)
            cmd.append(out_path)
            tasks.append(
                FFmpegTask(
                    cmd=cmd,
                    input_path=path,
                    output_path=out_path,
                    duration=duration,
                    label=Path(out_path).name,
                )
            )
        self._run_worker(tasks, out_dir)

    def _validate_assignments(self) -> List[str]:
        errors: List[str] = []
        for path in self._imported_files:
            main = self._main_assignments[path]
            bgm = self._bgm_assignments[path]
            if main.mode in {MODE_REPLACE, MODE_MIX} and not os.path.isfile(main.audio_path):
                errors.append(f"{Path(path).name}: thiếu file voice ngoài.")
            if bgm.enabled and not os.path.isfile(bgm.audio_path):
                errors.append(f"{Path(path).name}: thiếu file nhạc nền.")
        return errors

    def _build_audio_command(
        self,
        ffmpeg: str,
        video_path: str,
        main: MainAudioAssignment,
        bgm: BgmAssignment,
        has_audio: bool,
    ) -> List[str]:
        video_speed = max(0.5, min(2.0, main.video_speed))
        video_speed_changed = abs(video_speed - 1.0) >= 0.001

        if main.mode == MODE_MUTE and not bgm.enabled and not video_speed_changed:
            return [ffmpeg, "-y", "-i", video_path, "-map", "0:v", "-c:v", "copy", "-an"]

        cmd = [ffmpeg, "-y", "-i", video_path]
        filters: List[str] = []
        input_index = 1
        video_map = "0:v"

        if video_speed_changed:
            filters.append(f"[0:v]setpts=PTS/{video_speed:.4f}[vout]")
            video_map = "[vout]"

        voice_label = ""
        if main.mode in {MODE_REPLACE, MODE_MIX} and main.audio_path:
            voice_index = input_index
            input_index += 1
            cmd.extend(["-stream_loop", "-1", "-i", main.audio_path])
            voice_label = self._add_filtered_audio(filters, voice_index, "voice", main.volume_pct, main.speed)

        bgm_label = ""
        if bgm.enabled and bgm.audio_path:
            bgm_index = input_index
            cmd.extend(["-stream_loop", "-1", "-i", bgm.audio_path])
            bgm_label = self._add_filtered_audio(filters, bgm_index, "bgm", bgm.volume_pct, bgm.speed)

        base_label = ""
        if main.mode == MODE_KEEP:
            base_label = self._add_original_audio_filter(filters, video_speed) if has_audio and video_speed_changed else "[0:a]" if has_audio else ""
        elif main.mode == MODE_MUTE:
            base_label = ""
        elif main.mode == MODE_REPLACE:
            base_label = voice_label
        elif main.mode == MODE_MIX:
            if has_audio and voice_label:
                original_label = self._add_original_audio_filter(filters, video_speed) if video_speed_changed else "[0:a]"
                filters.append(f"{original_label}{voice_label}amix=inputs=2:duration=first:dropout_transition=2[mainmix]")
                base_label = "[mainmix]"
            elif has_audio:
                base_label = self._add_original_audio_filter(filters, video_speed) if video_speed_changed else "[0:a]"
            else:
                base_label = voice_label

        final_audio = base_label
        if bgm_label:
            if final_audio:
                filters.append(f"{final_audio}{bgm_label}amix=inputs=2:duration=first:dropout_transition=2[aout]")
                final_audio = "[aout]"
            else:
                final_audio = bgm_label

        if not final_audio and not video_speed_changed:
            return [ffmpeg, "-y", "-i", video_path, "-map", "0:v", "-c:v", "copy", "-an"]
        if not filters and final_audio == "[0:a]":
            return [ffmpeg, "-y", "-i", video_path, "-c", "copy"]

        if not final_audio:
            cmd.extend(
                [
                    "-filter_complex",
                    ";".join(filters),
                    "-map",
                    video_map,
                    "-c:v",
                    "libx264",
                    "-crf",
                    "23",
                    "-preset",
                    "fast",
                    "-an",
                    "-movflags",
                    "+faststart",
                ]
            )
            return cmd

        cmd.extend(
            [
                "-filter_complex",
                ";".join(filters),
                "-map",
                video_map,
                "-map",
                final_audio,
                "-c:v",
                "libx264" if video_speed_changed else "copy",
                *(["-crf", "23", "-preset", "fast"] if video_speed_changed else []),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                "-movflags",
                "+faststart",
            ]
        )
        return cmd

    def _add_filtered_audio(
        self,
        filters: List[str],
        input_index: int,
        name: str,
        volume_pct: int,
        speed: float,
    ) -> str:
        chain = self._audio_filter_chain(volume_pct, speed)
        filters.append(f"[{input_index}:a]{chain}[{name}]")
        return f"[{name}]"

    def _add_original_audio_filter(self, filters: List[str], video_speed: float) -> str:
        label = "[orig]"
        chain = ",".join(self._atempo_chain(video_speed))
        if not chain:
            return "[0:a]"
        filters.append(f"[0:a]{chain}{label}")
        return label

    def _audio_filter_chain(self, volume_pct: int, speed: float) -> str:
        parts = [f"volume={max(volume_pct, 0) / 100.0:.3f}"]
        parts.extend(self._atempo_chain(speed))
        return ",".join(parts)

    def _atempo_chain(self, speed: float) -> List[str]:
        target = max(0.5, min(2.0, speed))
        if abs(target - 1.0) < 0.001:
            return []
        return [f"atempo={target:.2f}"]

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

    def _run_worker(self, tasks: List[FFmpegTask], out_dir: str) -> None:
        if not tasks:
            QMessageBox.warning(self, "Lỗi", "Không tạo được task nào.")
            return

        ffmpeg = self._settings.get("ffmpeg_path", "ffmpeg")
        self._output_dir = out_dir
        self._ui["progress"].reset()
        self._ui["log"].clear_log()
        self._ui["controls"].set_running(True)

        self._worker = FFmpegWorker(tasks, ffmpeg)
        self._worker.overall_progress.connect(lambda pct: self._ui["progress"].set_overall(pct))
        self._worker.file_progress.connect(lambda pct: self._ui["progress"].set_file(pct))
        self._worker.log_line.connect(lambda text: self._ui["log"].append_line(text))
        self._worker.task_started.connect(lambda label: self._ui["progress"].set_status(f"Đang xử lý: {label}"))
        self._worker.all_finished.connect(self._on_done)
        self._worker.start()

    def _stop_worker(self) -> None:
        if self._worker:
            self._worker.request_stop()

    def _on_done(self) -> None:
        self._ui["controls"].set_running(False)
        self._ui["progress"].set_status("Hoàn thành.")

    def _open_folder(self, path: str) -> None:
        target = path or self._output_dir
        if target and os.path.isdir(target):
            os.startfile(target) if os.name == "nt" else os.system(f'xdg-open "{target}"')

    def _save_settings(self) -> None:
        if self._selected_path:
            main = self._main_assignments[self._selected_path]
            bgm = self._bgm_assignments[self._selected_path]
            self._settings.set("audio.default_mode", main.mode)
            self._settings.set("audio.last_audio_path", main.audio_path)
            self._settings.set("audio.default_volume_pct", main.volume_pct)
            self._settings.set("audio.default_speed", main.speed)
            self._settings.set("audio.default_video_speed", main.video_speed)
            self._settings.set("audio.bgm_last_audio_path", bgm.audio_path)
            self._settings.set("audio.bgm_default_volume_pct", bgm.volume_pct)
            self._settings.set("audio.bgm_default_speed", bgm.speed)
        self._settings.set("audio.suffix", self._ui["suffix"].text())
        self._settings.set("export.output_dir", self._ui["dir_picker"].path())

    def _load_settings(self) -> None:
        out_dir = self._settings.get("export.output_dir", "")
        if out_dir:
            self._ui["dir_picker"].set_path(out_dir)
        self._ui["suffix"].setText(self._settings.get("audio.suffix", "_audio"))
