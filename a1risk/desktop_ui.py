"""Shared Qt widgets and artwork for the portable desktop client."""

from . import motion
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)

# The platform theme can be light, including on the PCs running the portable build.
# Give Fusion the same colours as the painted controls, popups and scroll areas.
STYLE = """
QWidget {color:#d8dbe3; font-family:"Microsoft YaHei UI","Segoe UI"; font-size:14px;
         selection-background-color:#354052; selection-color:#e9eef7;}
QMainWindow, QWidget#base {background:#111214;}
QDialog, QMessageBox, QMenu, QFrame#bar {background:#16171b;}
QFrame#bar {border-bottom:1px solid #2c2e34;}
QFrame#card {background:#191a1e; border:1px solid #303238; border-radius:8px;}
QLabel {background:transparent;}
QLabel#title {font-size:22px; font-weight:700; color:#e6e8ed;}
QLabel#hero {font-size:28px; font-weight:700; color:#f5f7fa;}
QLabel#brand {font-size:17px; font-weight:700; color:#e6e8ed;}
QLabel#build {font:12px "Cascadia Mono","Consolas"; color:#a4afbe; padding:2px 5px;
              background:#22242a; border:1px solid #323844; border-radius:4px;}
QLabel#muted {font-size:13px; color:#a2adbc;}
QLabel#accent {font-weight:600; color:#aec0dd;}
QLabel#scope {font-size:13px; color:#bcc6d4; padding:0 5px;}
QLabel#badge {font-size:12px; color:#c5d1e4; background:#2c3443; border-radius:4px; padding:4px 9px;}
QLabel#warn {color:#ffca81; background:#32271c; border:1px solid #55412b; padding:8px 11px; border-radius:5px;}
QLabel#image {background:#101114; color:#aeb9ca; border-radius:6px; padding:4px;}
QPushButton {font-weight:500; color:#d8dbe3; background:#20242b; border:1px solid #373e49;
                          border-radius:5px; padding:7px 13px; min-height:18px;}
QPushButton:hover {background:#292f38; border-color:#515c6b; color:#fff;}
QPushButton:pressed, QPushButton:checked {color:#d5deec; background:#282e3a; border-color:#4e5f78;}
QPushButton#primary {color:#171a22; font-weight:600; background:#dfe5ee; border-color:#dfe5ee; padding:8px 18px;}
QPushButton#primary:hover {background:#f1f4f9; border-color:#f1f4f9;}
QPushButton#primary:pressed {background:#c4cedf;}
QPushButton#link {background:transparent; border:1px solid transparent; color:#bac4d2; padding:4px 6px;}
QPushButton#link:hover {background:#242932; color:#e2e8f2;}
QPushButton#danger {color:#e4a49f; border-color:#593938; background:#2c1d21;}
QPushButton#danger:checked, QPushButton#danger:hover {background:#49272a; border-color:#bf6964;}
QPushButton#good {color:#b6c7c4;}
QPushButton#good:hover {color:#f1f4f9; border-color:#637887;}
QPushButton#tab {padding:6px 7px; font-size:13px; color:#afb9c9; background:#1d2129; border:1px solid #32353d;}
QPushButton#tab:hover {background:#272e38;}
QPushButton#tab:checked {color:#d5deec; background:#2d3442; border-color:#55627b;}
QPushButton#preview {padding:2px; background:#111214; border:2px solid transparent;}
QPushButton#preview:checked {border-color:#aec0dd;}
QPushButton:focus, QPushButton#good:focus, QPushButton#link:focus, QPushButton#tab:focus {border-color:#aec0dd;}
QPushButton#primary:focus {border-color:#ffffff;}
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#good:disabled, QPushButton#danger:disabled,
QPushButton#link:disabled, QPushButton#tab:disabled {
 color:#7c8797; background:#1a1e24; border-color:#2b3039;}
QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit {
 background:#131417; color:#e2e7ee; border:1px solid #363d49; border-radius:5px; padding:6px 9px;}
QSpinBox, QDoubleSpinBox {padding-right:14px;}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {width:20px;}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDateEdit:focus {border-color:#91a3c4;}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QCheckBox:disabled {color:#8691a1;}
QCheckBox, QRadioButton {spacing:7px; padding:3px;}
QComboBox QAbstractItemView {background:#1a1f26; color:#d8dbe3; selection-background-color:#374054; selection-color:#e6ebf4;}
QSlider::groove:horizontal {height:4px; background:#333a45; border-radius:2px;}
QSlider::sub-page:horizontal {background:#a5b5d3; border-radius:2px;}
QSlider::handle:horizontal {background:#e6ebf5; border-radius:6px; width:12px; margin:-4px 0;}
QListWidget, QTreeView, QTableView {border:1px solid #303238; border-radius:5px; background:#191a1e;
 alternate-background-color:#1c1f25; gridline-color:#303238; outline:0;
 selection-background-color:#2c3443; selection-color:#e0e8f5;}
QHeaderView::section, QTableCornerButton::section {background:#22242a; color:#b1bdcd; padding:6px;
 border:0; border-bottom:1px solid #323946; font-size:13px; font-weight:600;}
QTableView::item, QTreeView::item {border:0; border-bottom:1px solid #252a32;}
QListWidget::item {padding:9px; border:1px solid transparent; border-radius:4px; margin:1px;}
QListWidget::item:selected {color:#e3eaf5; background:#2c3443; border-color:#53607b;}
QListWidget::item:hover:!selected {background:#252b34;}
QMenu {padding:4px; border:1px solid #373e49; border-radius:5px;}
QMenu::item {padding:7px 23px; border-radius:3px;}
QMenu::item:selected {background:#2c3443; color:#d9e2f4;}
QMenu::item:disabled {color:#7b8593;}
QMenu::separator {height:1px; background:#303642; margin:4px;}
QScrollArea {background:transparent; border:0;}
QScrollBar:vertical {background:transparent; width:10px; margin:0;}
QScrollBar:horizontal {background:transparent; height:10px; margin:0;}
QScrollBar::handle {background:#414b5a; border-radius:4px; min-width:26px; min-height:26px; margin:1px;}
QScrollBar::handle:hover {background:#66758a;}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {width:0; height:0; background:transparent;}
QToolTip {background:#282a31; color:#ebf0f8; border:1px solid #454f5e; padding:5px;}
"""


def apply_theme(app):
    from PySide6.QtGui import QPalette
    app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    app.setStyle("Fusion")
    pal = app.palette()
    for role, color in (
        (QPalette.Window, "#111214"), (QPalette.Base, "#131417"), (QPalette.AlternateBase, "#1c1f25"),
        (QPalette.Button, "#22242a"), (QPalette.ButtonText, "#e6e8ed"), (QPalette.WindowText, "#e6e8ed"),
        (QPalette.Text, "#e6e8ed"), (QPalette.PlaceholderText, "#909daf"), (QPalette.Highlight, "#333d50"),
        (QPalette.HighlightedText, "#f0f3f9"), (QPalette.Link, "#aec0dd"), (QPalette.LinkVisited, "#adbcff"),
        (QPalette.Accent, "#aec0dd"), (QPalette.ToolTipBase, "#282a31"), (QPalette.ToolTipText, "#e6e8ed"),
        (QPalette.Light, "#485262"), (QPalette.Mid, "#333b46"), (QPalette.Dark, "#15191e"),
    ):
        pal.setColor(role, QColor(color))
    for role in (QPalette.ButtonText, QPalette.Text, QPalette.WindowText):
        pal.setColor(QPalette.Disabled, role, QColor("#7c8797"))
    app.setPalette(pal)
    app.setStyleSheet(STYLE)
    motion.install(app)


def layout(parent=None, *, horizontal=False, gap=10, margin=0):
    box = (QHBoxLayout if horizontal else QVBoxLayout)(parent)
    box.setContentsMargins(margin, margin, margin, margin)
    box.setSpacing(gap)
    return box


def card(box, style="card", margin=20, horizontal=False, stretch=0):
    panel = QFrame()
    panel.setObjectName(style)
    box.addWidget(panel, stretch)
    return layout(panel, horizontal=horizontal, margin=margin)


def label(box, text, style="", wrap=False, stretch=0):
    item = QLabel()
    item.setTextFormat(Qt.PlainText)
    item.setText(text)
    item.setObjectName(style)
    item.setWordWrap(wrap)
    box.addWidget(item, stretch)
    return item


def button(box, text, callback, style="", stretch=0):
    item = motion.ActionButton(text)
    item.setObjectName(style)
    item.setCursor(Qt.PointingHandCursor)
    item.clicked.connect(lambda: callback())
    box.addWidget(item, stretch)
    return item


class Form(QDialog):
    """Dialogs collect inputs locally. Callers dispatch work only on acceptance."""

    def __init__(self, parent, title, *, cancel="取消"):
        super().__init__(parent)
        self.finished.connect(self.deleteLater)
        self.setWindowTitle("a1炸单检测套件")
        self.setMinimumWidth(495)
        root = layout(self, margin=22, gap=15)
        label(root, title, "brand")
        self.body = layout(gap=9)
        self.actions = layout(horizontal=True)
        root.addLayout(self.body)
        root.addLayout(self.actions)
        self.actions.addStretch()
        button(self.actions, cancel, self.reject)

    def note(self, text):
        return label(self.body, text, "muted", True)

    def field(self, title, value="", password=False):
        self.note(title)
        item = QLineEdit(value)
        if password:
            item.setEchoMode(QLineEdit.Password)
            item.setMaxLength(8)
        self.body.addWidget(item)
        return item

    def toggle(self, title, checked=False):
        item = QCheckBox(title)
        item.setChecked(checked)
        self.body.addWidget(item)
        return item

    def confirm(self, title):
        button(self.actions, title, self.accept, "primary").setDefault(True)
        return self.exec() == QDialog.Accepted


def artwork(mark=False):
    """Render the layered app mark or the first-run gantry at high DPI."""
    w, h = (128, 128) if mark else (320, 268)
    canvas = QPixmap(w * 2, h * 2)
    canvas.fill(Qt.transparent)
    p = QPainter(canvas)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(2, 2)
    p.setPen(Qt.NoPen)

    def box(x, y, width, height, fill, r=6):
        p.setBrush(QColor(fill))
        p.drawRoundedRect(QRectF(x, y, width, height), r, r)

    def sheet(x, y, width, height, fill):
        p.setBrush(QColor(fill))
        p.drawPolygon(
            QPolygonF(
                [
                    QPointF(x - width, y),
                    QPointF(x, y - height),
                    QPointF(x + width, y),
                    QPointF(x, y + height),
                ]
            )
        )

    if mark:
        # Three offset build layers stay distinct in the small tray icon.
        box(0, 0, 128, 128, "#aec0dd", 24)
        for i, color in enumerate(("#6a82a4", "#415473", "#18202e")):
            sheet(64, 87 - i * 23, 47, 22, color)
    else:
        # Registration marks and a real print gantry drawn on a dark dotted bed.
        box(8, 6, 304, 256, "#12151a", 12)
        p.setPen(QPen(QColor("#2e3641"), 1.7, Qt.SolidLine, Qt.RoundCap))
        for x in range(28, 300, 14):
            for y in range(23, 256, 14):
                p.drawPoint(x, y)
        p.setPen(QPen(QColor("#637083"), 1.4))
        for x, dx in ((22, 11), (298, -11)):
            for y, dy in ((20, 11), (248, -11)):
                p.drawLine(x, y, x + dx, y)
                p.drawLine(x, y, x, y + dy)
        p.setPen(Qt.NoPen)
        for x in (60, 245):
            box(x, 42, 14, 162, "#505d70", 3)
            box(x + 4, 47, 3, 148, "#8694a6", 1)
        box(54, 36, 211, 14, "#8391a5", 4)
        box(42, 198, 235, 28, "#394351", 6)
        box(39, 194, 240, 10, "#8090a4", 3)
        box(219, 212, 28, 5, "#aec0dd", 2)
        for y, color in [(181, "#384860"), (171, "#617595"), (161, "#879ab7"), (151, "#aec0dd")]:
            sheet(159, y, 72, 23, color)
        box(48, 77, 222, 10, "#a8b4c7", 2)
        box(137, 60, 49, 48, "#303b49", 7)
        box(144, 67, 35, 33, "#657486", 4)
        p.setBrush(QColor("#17202a"))
        p.drawEllipse(149, 71, 25, 25)
        p.setBrush(QColor("#a4b1c0"))
        p.drawEllipse(157, 79, 9, 9)
        box(154, 108, 15, 9, "#ffc06b", 2)
        p.setPen(QPen(QColor("#aec0dd"), 2))
        p.drawLine(161, 118, 161, 143)
    p.end()
    canvas.setDevicePixelRatio(2)
    return canvas
