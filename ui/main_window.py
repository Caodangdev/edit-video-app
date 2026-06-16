"""
Main application window with sidebar navigation and stacked pages.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.settings_manager import SettingsManager
from ui.styles.dark_theme import DARK_THEME
from ui.widgets.audio_widget import AudioWidget
from ui.widgets.cut_video_widget import CutVideoWidget
from ui.widgets.common import make_scroll_page
from ui.widgets.edit_video_widget import EditVideoWidget
from ui.widgets.settings_widget import SettingsWidget
from ui.widgets.text_title_widget import TextTitleWidget
from ui.widgets.watermark_widget import WatermarkWidget


class _NavButton(QPushButton):
    def __init__(self, icon: str, text: str, parent=None) -> None:
        super().__init__(f"{icon}  {text}", parent)
        self.setCheckable(True)
        self.setProperty("nav", "true")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(42)


class _Sidebar(QWidget):
    _NAV_ITEMS = [
        ("💧", "Watermark"),
        ("🔤", "Text Tiêu Đề"),
        ("✂️", "Cắt Video"),
        ("🎧", "Âm Thanh"),
        ("🎞", "Edit Video"),
        ("⚙️", "Cài Đặt"),
    ]

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedWidth(208)
        self.setProperty("sidebar", "true")

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 16, 10, 16)
        root.setSpacing(4)

        title = QLabel("🎬 Video Tool")
        title.setProperty("role", "title")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size:15px; font-weight:700; color:#F1F5F9; padding:8px 0 16px 0;")
        root.addWidget(title)

        self._buttons: list[_NavButton] = []
        for icon, text in self._NAV_ITEMS:
            btn = _NavButton(icon, text)
            btn.clicked.connect(lambda _checked, b=btn: self._on_click(b))
            root.addWidget(btn)
            self._buttons.append(btn)

        root.addStretch()

        version = QLabel("v1.1.0")
        version.setAlignment(Qt.AlignmentFlag.AlignCenter)
        version.setProperty("role", "subtitle")
        root.addWidget(version)

        self._active: _NavButton | None = None
        self.select(0)

    def select(self, index: int) -> None:
        if self._active:
            self._active.setChecked(False)
        self._active = self._buttons[index]
        self._active.setChecked(True)

    def _on_click(self, btn: _NavButton) -> None:
        if self._active and self._active is not btn:
            self._active.setChecked(False)
        self._active = btn
        btn.setChecked(True)

    @property
    def buttons(self) -> list[_NavButton]:
        return self._buttons


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self._settings = SettingsManager()
        self.setWindowTitle("Video Editor Tool")
        self.resize(
            int(self._settings.get("window.width", 1200) or 1200),
            int(self._settings.get("window.height", 780) or 780),
        )
        self.setMinimumSize(900, 600)
        self.setStyleSheet(DARK_THEME + _SIDEBAR_EXTRA)
        self._build_ui()
        self._connect_signals()
        self._go_to(int(self._settings.get("window.page_index", 0) or 0))

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)

        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._sidebar = _Sidebar()
        root.addWidget(self._sidebar)

        divider = QWidget()
        divider.setFixedWidth(1)
        divider.setStyleSheet("background:#1E293B;")
        root.addWidget(divider)

        self._stack = QStackedWidget()
        root.addWidget(self._stack, 1)
        self._page_factories = {
            0: WatermarkWidget,
            1: TextTitleWidget,
            2: CutVideoWidget,
            3: lambda: make_scroll_page(AudioWidget()),
            4: EditVideoWidget,
            5: SettingsWidget,
        }
        self._loaded_pages: dict[int, QWidget] = {}
        for _index in range(len(self._page_factories)):
            self._stack.addWidget(QWidget())

    def _connect_signals(self) -> None:
        for index, button in enumerate(self._sidebar.buttons):
            button.clicked.connect(lambda _checked, page_index=index: self._go_to(page_index))

    def _ensure_page(self, index: int) -> QWidget:
        page = self._loaded_pages.get(index)
        if page is not None:
            return page
        factory = self._page_factories[index]
        page = factory() if callable(factory) else factory
        placeholder = self._stack.widget(index)
        self._stack.removeWidget(placeholder)
        placeholder.deleteLater()
        self._stack.insertWidget(index, page)
        self._loaded_pages[index] = page
        if isinstance(page, SettingsWidget):
            page.settings_changed.connect(self._on_settings_changed)
        return page

    def _go_to(self, index: int) -> None:
        index = max(0, min(index, self._stack.count() - 1))
        self._ensure_page(index)
        self._sidebar.select(index)
        self._stack.setCurrentIndex(index)
        self._settings.set("window.page_index", index)

    def _on_settings_changed(self) -> None:
        page = self._loaded_pages.get(4)
        if isinstance(page, EditVideoWidget):
            page.handle_external_cache_cleanup()

    def closeEvent(self, event: QCloseEvent) -> None:  # type: ignore[override]
        self._settings.set("window.width", self.width())
        self._settings.set("window.height", self.height())
        super().closeEvent(event)


_SIDEBAR_EXTRA = """
QWidget[sidebar="true"] {
    background-color: #0F172A;
    border-right: 1px solid #1E293B;
}

QPushButton[nav="true"] {
    background: transparent;
    color: #94A3B8;
    text-align: left;
    padding: 8px 14px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 500;
    border: none;
}
QPushButton[nav="true"]:hover {
    background: #1E293B;
    color: #E5E7EB;
}
QPushButton[nav="true"]:checked {
    background: #1D4ED8;
    color: #FFFFFF;
    font-weight: 600;
}
"""
