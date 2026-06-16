DARK_THEME = """
/* ── Base ─────────────────────────────────────────────────────────── */
QWidget {
    background-color: #111827;
    color: #E5E7EB;
    font-family: "Segoe UI", "Inter", Arial, sans-serif;
    font-size: 13px;
    selection-background-color: #1D4ED8;
    selection-color: #FFFFFF;
}

QMainWindow, QDialog {
    background-color: #111827;
}

QLabel, QCheckBox, QRadioButton, QGroupBox {
    background: transparent;
}

/* ── Scrollbars ───────────────────────────────────────────────────── */
QScrollBar:vertical {
    background: #0B1220;
    width: 14px;
    margin: 2px;
    border-radius: 7px;
}
QScrollBar::handle:vertical {
    background: #475569;
    border: 2px solid #0B1220;
    border-radius: 7px;
    min-height: 36px;
}
QScrollBar::handle:vertical:hover { background: #64748B; }
QScrollBar::handle:vertical:pressed { background: #94A3B8; }
QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical,
QScrollBar::sub-page:vertical {
    background: transparent;
    border-radius: 7px;
}

QScrollBar:horizontal {
    background: #0B1220;
    height: 14px;
    margin: 2px;
    border-radius: 7px;
}
QScrollBar::handle:horizontal {
    background: #475569;
    border: 2px solid #0B1220;
    border-radius: 7px;
    min-width: 36px;
}
QScrollBar::handle:horizontal:hover { background: #64748B; }
QScrollBar::handle:horizontal:pressed { background: #94A3B8; }
QScrollBar::add-line:horizontal,
QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal,
QScrollBar::sub-page:horizontal {
    background: transparent;
    border-radius: 7px;
}

QScrollArea, QAbstractScrollArea {
    border: none;
    background: transparent;
}

/* ── Cards / Frames ──────────────────────────────────────────────── */
QFrame[card="true"] {
    background-color: #1E293B;
    border: 1px solid #334155;
    border-radius: 14px;
}

/* ── Inputs ──────────────────────────────────────────────────────── */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: #0F172A;
    border: 1px solid #334155;
    border-radius: 10px;
    padding: 6px 12px;
    color: #E5E7EB;
    min-height: 28px;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border-color: #3B82F6;
}
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {
    color: #64748B;
    background-color: #0c1424;
}

QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {
    width: 18px;
    background: #1E293B;
    border: none;
}
QSpinBox::up-button, QDoubleSpinBox::up-button {
    border-top-right-radius: 9px;
}
QSpinBox::down-button, QDoubleSpinBox::down-button {
    border-bottom-right-radius: 9px;
}
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {
    background: #334155;
}

QComboBox::drop-down {
    border: none;
    width: 24px;
    border-top-right-radius: 10px;
    border-bottom-right-radius: 10px;
}
QComboBox QAbstractItemView {
    background: #1E293B;
    border: 1px solid #334155;
    border-radius: 10px;
    selection-background-color: #1D4ED8;
    outline: none;
}

QTextEdit, QPlainTextEdit {
    background-color: #0A0F1A;
    border: 1px solid #334155;
    border-radius: 10px;
    padding: 8px 10px;
    color: #CBD5E1;
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 12px;
}

/* ── Buttons ─────────────────────────────────────────────────────── */
QPushButton {
    background-color: #334155;
    color: #E5E7EB;
    border: none;
    border-radius: 10px;
    padding: 7px 18px;
    font-weight: 500;
    min-height: 30px;
}
QPushButton:hover  { background-color: #475569; }
QPushButton:pressed { background-color: #1E293B; }
QPushButton:disabled { background-color: #1E293B; color: #475569; }

QPushButton[iconOnly="true"] {
    padding: 0;
    min-height: 0;
    min-width: 0;
}

QPushButton[role="primary"] {
    background-color: #3B82F6;
    color: #FFFFFF;
}
QPushButton[role="primary"]:hover  { background-color: #2563EB; }
QPushButton[role="primary"]:pressed { background-color: #1D4ED8; }

QPushButton[role="success"] {
    background-color: #10B981;
    color: #FFFFFF;
}
QPushButton[role="success"]:hover  { background-color: #059669; }
QPushButton[role="success"]:pressed { background-color: #047857; }

QPushButton[role="danger"] {
    background-color: #EF4444;
    color: #FFFFFF;
}
QPushButton[role="danger"]:hover  { background-color: #DC2626; }
QPushButton[role="danger"]:pressed { background-color: #B91C1C; }

/* ── Tab Widget ──────────────────────────────────────────────────── */
QTabWidget::pane {
    background: #1E293B;
    border: 1px solid #334155;
    border-radius: 12px;
}
QTabBar {
    background: transparent;
}
QTabBar::tab {
    background: #0F172A;
    color: #94A3B8;
    padding: 8px 22px;
    border: none;
    border-bottom: 2px solid transparent;
    margin-right: 2px;
    font-weight: 500;
    border-radius: 6px 6px 0 0;
}
QTabBar::tab:selected {
    background: #1E293B;
    color: #E5E7EB;
    border-bottom: 2px solid #3B82F6;
}
QTabBar::tab:hover:!selected {
    background: #162032;
    color: #CBD5E1;
}

/* ── Table ───────────────────────────────────────────────────────── */
QTableWidget {
    background-color: #0F172A;
    alternate-background-color: #111e31;
    border: 1px solid #334155;
    border-radius: 10px;
    gridline-color: #1E293B;
}
QTableWidget::item {
    padding: 5px 8px;
    color: #CBD5E1;
    border: none;
}
QTableWidget::item:selected {
    background-color: #1E3A5F;
    color: #E5E7EB;
}
QHeaderView::section {
    background-color: #1E293B;
    color: #94A3B8;
    padding: 6px 8px;
    border: none;
    border-right: 1px solid #334155;
    border-bottom: 1px solid #334155;
    font-weight: 600;
    font-size: 12px;
}
QTableCornerButton::section {
    background-color: #1E293B;
    border: none;
}

/* ── Progress Bar ────────────────────────────────────────────────── */
QProgressBar {
    background-color: #0F172A;
    border: 1px solid #334155;
    border-radius: 10px;
    text-align: center;
    color: #94A3B8;
    font-size: 11px;
    height: 18px;
}
QProgressBar::chunk {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
        stop:0 #2563EB, stop:1 #3B82F6);
    border-radius: 8px;
}

/* ── Slider ──────────────────────────────────────────────────────── */
QSlider::groove:horizontal {
    height: 4px;
    background: #334155;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #3B82F6;
    width: 14px;
    height: 14px;
    border-radius: 7px;
    margin: -5px 0;
}
QSlider::handle:horizontal:hover { background: #60A5FA; }
QSlider::sub-page:horizontal {
    background: #3B82F6;
    border-radius: 2px;
}

/* ── Checkbox / Radio ────────────────────────────────────────────── */
QCheckBox { spacing: 8px; color: #E5E7EB; }
QCheckBox::indicator {
    width: 16px; height: 16px;
    border-radius: 4px;
    border: 1px solid #475569;
    background: #0F172A;
}
QCheckBox::indicator:checked {
    background: #3B82F6;
    border-color: #3B82F6;
    image: url(none);
}
QCheckBox::indicator:hover { border-color: #3B82F6; }

QRadioButton { spacing: 8px; color: #E5E7EB; }
QRadioButton::indicator {
    width: 14px; height: 14px;
    border-radius: 7px;
    border: 1px solid #475569;
    background: #0F172A;
}
QRadioButton::indicator:checked {
    background: #3B82F6;
    border-color: #3B82F6;
}

/* ── Labels ──────────────────────────────────────────────────────── */
QLabel[role="title"] {
    font-size: 18px;
    font-weight: 700;
    color: #F1F5F9;
}
QLabel[role="subtitle"] {
    font-size: 12px;
    color: #94A3B8;
}
QLabel[role="section"] {
    font-size: 13px;
    font-weight: 600;
    color: #CBD5E1;
}
QLabel[role="badge-ok"] {
    background: #064E3B;
    color: #6EE7B7;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
}
QLabel[role="badge-err"] {
    background: #450A0A;
    color: #FCA5A5;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
}

/* ── Tooltip ─────────────────────────────────────────────────────── */
QToolTip {
    background: #1E293B;
    color: #E5E7EB;
    border: 1px solid #334155;
    border-radius: 4px;
    padding: 4px 8px;
}

/* ── Splitter ────────────────────────────────────────────────────── */
QSplitter::handle { background: #334155; }
QSplitter::handle:horizontal { width: 1px; }
"""
