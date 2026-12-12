"""Shared Qt widgets and artwork for the portable contribution client."""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

STYLE = """
QWidget { color:#193438; font: 14px "Microsoft YaHei UI"; }
QMainWindow, QWidget#base { background:#f1f5f4; }
QDialog, QMenu, QFrame#bar { background:white; }
QFrame#bar { border-bottom:1px solid #dce6e2; }
QFrame#card { background:white; border:1px solid #dae5e1; border-radius:16px; }
QLabel#title { font-size:23px; font-weight:700; }
QLabel#hero { font-size:27px; font-weight:700; }
QLabel#brand { font-size:18px; font-weight:700; }
QLabel#muted { font-size:13px; color:#57716f; }
QLabel#accent { font-weight:600; color:#067863; }
QLabel#badge { font-size:12px; color:#12725c; background:#e4f6ef; border-radius:6px; padding:4px 9px; }
QLabel#warn { color:#894923; background:#fff0d7; padding:9px; border-radius:7px; }
QLabel#image { background:#172a2c; color:#bdd1cd; border-radius:10px; padding:4px; }
QPushButton, QLineEdit, QPlainTextEdit {
 background:white; border:1px solid #d0dedb; border-radius:8px; padding:9px 14px; }
QPushButton { font-weight:500; }
QPushButton:hover, QPushButton:focus, QLineEdit:focus { background:#eff9f6; border-color:#54a48e; }
QPushButton:pressed, QPushButton:checked { color:#006351; background:#d9f5eb; border-color:#158568; }
QPushButton#primary { color:white; font-weight:600; background:#00745e; border-color:#00745e; padding:10px 21px; }
QPushButton#primary:hover { background:#005846; }
QPushButton#link { background:transparent; border:none; color:#006853; padding:5px 7px; }
QPushButton#link:hover { background:#e4eeeb; }
QPushButton#danger { color:#b44430; }
QPushButton#danger:checked { background:#ffefe9; border-color:#c76749; }
QPushButton#good { color:#007258; }
QPushButton#tab { padding:7px 8px; font-size:13px; border:0; }
QPushButton#preview { padding:2px; background:#edf3f3; border:2px solid transparent; }
QPushButton#preview:checked { border-color:#0b9072; }
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#good:disabled, QPushButton#danger:disabled {
 color:#91a4a2; background:#e8efed; border-color:#e8efed; }
QLineEdit, QPlainTextEdit { padding:8px; background:#f7fafa; selection-background-color:#098770; }
QCheckBox { spacing:7px; padding:3px; }
QComboBox, QSpinBox {background:#f5faf8; color:#123d35; border:1px solid #b7d1c9; border-radius:6px; padding:4px 8px;}
QComboBox QAbstractItemView {background:white; color:#153d35; selection-background-color:#d9f5eb; selection-color:#084637;}
QSlider::groove:horizontal {height:5px; background:#d4e8e0; border-radius:2px;}
QSlider::sub-page:horizontal {background:#13896c; border-radius:2px;}
QSlider::handle:horizontal {background:#08735c; border-radius:7px; width:14px; margin:-5px 0;}
QListWidget { border:none; background:white; outline:0; }
QListWidget::item { padding:10px 9px; border-radius:9px; margin:2px 0; }
QListWidget::item:selected { color:#075e4c; background:#def3eb; }
QListWidget::item:hover:!selected { background:#f0f6f5; }
QMenu::item { padding:8px 24px; }
QMenu::item:selected { background:#e6f5ef; }
QToolTip { background:white; color:#254740; border:1px solid #dbe6e3; padding:5px; }
"""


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
    item = QPushButton(text)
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

    def preview(self, text):
        area = QPlainTextEdit()
        area.setPlainText(text)
        area.setReadOnly(True)
        area.setMinimumHeight(195)
        self.body.addWidget(area, 1)
        self.resize(625, 480)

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
        box(0, 0, 128, 128, "#006954", 29)
        for i, color in enumerate(["#54c6a1", "#a3ecd2", "#ffffff"]):
            sheet(64, 86 - i * 22, 48, 22, color)
    else:
        box(14, 6, 292, 256, "#edf8f4", 36)
        p.setBrush(QColor("#dbeee6"))
        p.drawEllipse(42, 219, 240, 19)
        box(59, 41, 14, 166, "#29494b")
        box(244, 41, 14, 166, "#29494b")
        box(53, 36, 211, 14, "#668883")
        box(42, 198, 235, 28, "#244749", 11)
        box(39, 194, 240, 12, "#739b94")
        box(219, 212, 28, 5, "#7de5be", 2)
        for y, color in [(181, "#096451"), (171, "#0e8870"), (161, "#3cba95"), (151, "#71dcaf")]:
            sheet(159, y, 72, 23, color)
        box(48, 77, 222, 10, "#8eada8")
        box(137, 61, 49, 47, "#193e40", 10)
        box(144, 68, 35, 31, "#3f6666")
        box(151, 76, 21, 15, "#bff6da", 5)
        box(154, 108, 15, 9, "#d79a4b", 3)
        p.setPen(QPen(QColor("#16ab86"), 3))
        p.drawLine(161, 118, 161, 143)
    p.end()
    canvas.setDevicePixelRatio(2)
    return canvas
