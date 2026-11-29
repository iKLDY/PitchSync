"""
PitchSync  -  pitch-perfect audio sync for match footage
by KLDY

Windows desktop app (PySide6).  Give it a 4K and a 1080p recording of the same
match: it puts the 1080p audio (e.g. your preferred commentary) onto the 4K
picture with sub-millisecond accuracy.
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import traceback
from typing import Optional

from PySide6.QtCore import QPointF, QRectF, QSettings, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QIcon, QKeySequence, QLinearGradient, QPainter,
                           QPainterPath, QPalette, QPen, QShortcut)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox,
                               QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton,
                               QRadioButton, QScrollArea, QSizePolicy, QSlider, QSpinBox, QSplitter, QStyle,
                               QStyleOptionSlider,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

import pitchsync_engine as E

GREEN = "#22c55e"
GREEN_D = "#16a34a"
AMBER = "#f59e0b"
BG = "#0d1411"
CARD = "#141e19"
LINE = "#23352b"
MUTED = "#8fa69a"
VIDEO_EXT = "Video files (*.mp4 *.mkv *.ts *.m2ts *.mts *.mov *.avi *.webm *.flv *.wmv *.m4v *.mpg *.mpeg);;All files (*.*)"


def settings() -> QSettings:
    return QSettings("KLDY", "PitchSync")


def resource(name: str) -> str:
    for d in E._base_dirs():
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return name


QSS = f"""
QMainWindow {{ background: {BG}; }}
QWidget {{ color: #e8f1ec; font-family: "Segoe UI", "Inter", sans-serif; font-size: 10pt; }}
QScrollArea, QScrollArea > QWidget, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QSplitter::handle {{ background: {BG}; width: 8px; }}
QFrame#card {{ background: {CARD}; border: 1px solid {LINE}; border-radius: 14px; }}
QFrame#slot {{ background: #0f1814; border: 1px dashed #2f4a3b; border-radius: 12px; }}
QFrame#slot[loaded="true"] {{ border: 1px solid #2f4a3b; }}
QFrame#slot[drag="true"] {{ border: 2px dashed {GREEN}; background: #12241a; }}
QLabel {{ background: transparent; }}
QLabel#cardTitle {{ font-size: 12pt; font-weight: 600; color: #ffffff; }}
QLabel#step {{ background: {GREEN}; color: #04130a; font-weight: 800; border-radius: 11px;
              min-width: 22px; max-width: 22px; min-height: 22px; max-height: 22px; qproperty-alignment: AlignCenter; }}
QLabel#muted {{ color: {MUTED}; }}
QLabel#small {{ color: {MUTED}; font-size: 9pt; }}
QLabel#big {{ font-size: 26pt; font-weight: 800; color: {GREEN}; }}
QLabel#badge4k {{ background: {GREEN}; color: #04130a; font-weight: 800; border-radius: 6px; padding: 2px 8px; }}
QLabel#badgeHD {{ background: {AMBER}; color: #1a1000; font-weight: 800; border-radius: 6px; padding: 2px 8px; }}
QLabel#badgeNone {{ background: #26352d; color: {MUTED}; font-weight: 700; border-radius: 6px; padding: 2px 8px; }}
QLabel#warn {{ color: {AMBER}; }}
QLabel#overlay {{ background: rgba(0,0,0,150); color: #fff; border-radius: 6px; padding: 3px 9px; font-weight: 700; }}
QPushButton {{ background: #1c2a23; border: 1px solid #2e4438; border-radius: 8px; padding: 7px 12px; }}
QPushButton:hover {{ background: #24372d; border-color: #3b5a49; }}
QPushButton:pressed {{ background: #1a2620; }}
QPushButton:disabled {{ color: #56675e; background: #151f1a; border-color: #1f2d26; }}
QPushButton:checked {{ background: {GREEN}; color: #04130a; border-color: {GREEN}; }}
QPushButton#primary {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 {GREEN_D}, stop:1 {GREEN});
                       color: #04130a; font-weight: 800; font-size: 11.5pt; border: none; padding: 12px; }}
QPushButton#primary:hover {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #19b955, stop:1 #3ddc75); }}
QPushButton#primary:disabled {{ background: #1c2a23; color: #56675e; }}
QPushButton#pick {{ background: transparent; border: none; color: {GREEN}; font-weight: 600; padding: 4px; }}
QPushButton#pick:hover {{ color: #6ee7a0; }}
QPushButton#danger {{ background: #2a1717; border-color: #4a2626; color: #ffb4b4; }}
QPushButton#round {{ border-radius: 20px; min-width: 40px; min-height: 40px; max-width: 40px; max-height: 40px;
                     padding: 0; font-size: 13pt; background: {GREEN}; color: #04130a; border: none; }}
QRadioButton {{ background: #0f1814; border: 1px solid #2e4438; border-radius: 10px; padding: 10px; spacing: 10px; }}
QRadioButton:checked {{ border: 2px solid {GREEN}; background: #12241a; }}
QRadioButton:disabled {{ color: #56675e; }}
QCheckBox {{ spacing: 8px; background: transparent; }}
QComboBox, QSpinBox, QLineEdit {{ background: #0b120f; border: 1px solid #2e4438; border-radius: 7px; padding: 5px 8px; }}
QComboBox:disabled, QSpinBox:disabled, QLineEdit:disabled {{ color: #56675e; }}
QComboBox QAbstractItemView {{ background: #0b120f; selection-background-color: {GREEN_D}; border: 1px solid #2e4438; }}
QProgressBar {{ background: #0b120f; border: 1px solid {LINE}; border-radius: 7px; min-height: 14px; max-height: 14px;
                text-align: center; color: transparent; }}
QProgressBar::chunk {{ border-radius: 6px; background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 {GREEN_D}, stop:1 {GREEN}); }}
QSlider::groove:horizontal {{ height: 6px; background: #22332a; border-radius: 3px; }}
QSlider::sub-page:horizontal {{ background: {GREEN}; border-radius: 3px; }}
QSlider::handle:horizontal {{ background: #ffffff; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }}
QTableWidget {{ background: #0b120f; alternate-background-color: #0f1814; gridline-color: {LINE};
                border: 1px solid {LINE}; border-radius: 8px; selection-background-color: #1d3a2a; }}
QHeaderView::section {{ background: {CARD}; color: {MUTED}; border: none; border-bottom: 1px solid {LINE}; padding: 6px; font-weight: 600; }}
QToolTip {{ background: #0b120f; color: #e8f1ec; border: 1px solid {GREEN}; padding: 5px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar::handle:vertical {{ background: #2a3e33; border-radius: 5px; min-height: 30px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
"""


# --------------------------------------------------------------------------
# background worker
# --------------------------------------------------------------------------
class Worker(QThread):
    progress = Signal(float, str)
    done = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn
        self.cancel_event = threading.Event()
        self._last = 0.0

    def _emit(self, f, msg):
        now = time.monotonic()
        if now - self._last >= 0.08 or f >= 1.0:
            self._last = now
            self.progress.emit(float(f), str(msg))

    def run(self):
        try:
            res = self.fn(self._emit, self.cancel_event)
            self.done.emit(res)
        except E.Cancelled:
            self.cancelled.emit()
        except E.SyncError as e:
            self.failed.emit(str(e))
        except Exception as e:  # noqa
            self.failed.emit(f"{type(e).__name__}: {e}\n\n{traceback.format_exc(limit=4)}")

    def cancel(self):
        self.cancel_event.set()


# --------------------------------------------------------------------------
# widgets
# --------------------------------------------------------------------------
class PitchHeader(QWidget):
    """Banner painted like a football pitch."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(104)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(r, 16, 16)
        p.setClipPath(path)
        n = 12
        w = r.width() / n
        for i in range(n):
            p.fillRect(QRectF(r.left() + i * w, r.top(), w + 1, r.height()),
                       QColor("#0f5a2c") if i % 2 == 0 else QColor("#0c4d25"))
        g = QLinearGradient(r.topLeft(), r.topRight())
        g.setColorAt(0, QColor(5, 20, 12, 235))
        g.setColorAt(0.55, QColor(5, 20, 12, 120))
        g.setColorAt(1, QColor(5, 20, 12, 40))
        p.fillRect(r, g)
        pen = QPen(QColor(255, 255, 255, 70), 2)
        p.setPen(pen)
        cx = r.left() + r.width() * 0.78
        p.drawLine(QPointF(cx, r.top()), QPointF(cx, r.bottom()))
        p.drawEllipse(QPointF(cx, r.center().y()), 34, 34)
        p.setBrush(QColor(255, 255, 255, 90))
        p.drawEllipse(QPointF(cx, r.center().y()), 3, 3)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # sound-wave glyph
        p.setPen(QPen(QColor(GREEN), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        x0, cy = r.left() + 26, r.center().y()
        for i, h in enumerate([10, 22, 34, 22, 14, 28, 12]):
            x = x0 + i * 8
            p.drawLine(QPointF(x, cy - h / 2), QPointF(x, cy + h / 2))
        # title
        p.setPen(QColor("#ffffff"))
        f = QFont("Segoe UI", 24)
        f.setWeight(QFont.Weight.Black)
        p.setFont(f)
        p.drawText(QRectF(x0 + 70, r.top() + 14, 500, 44), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "Pitch")
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance("Pitch")
        p.setPen(QColor(GREEN))
        p.drawText(QRectF(x0 + 70 + tw, r.top() + 14, 500, 44), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "Sync")
        f2 = QFont("Segoe UI", 10)
        p.setFont(f2)
        p.setPen(QColor("#cfe7d8"))
        p.drawText(QRectF(x0 + 72, r.top() + 58, 600, 24), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "Pitch-perfect audio sync for 4K match footage")
        # by KLDY badge
        f3 = QFont("Segoe UI", 10)
        f3.setWeight(QFont.Weight.Bold)
        p.setFont(f3)
        label = f"by {E.AUTHOR}"
        bw = p.fontMetrics().horizontalAdvance(label) + 24
        badge = QRectF(r.right() - bw - 18, r.top() + 14, bw, 26)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 120))
        p.drawRoundedRect(badge, 13, 13)
        p.setPen(QColor("#ffffff"))
        p.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        p.setPen(QColor(255, 255, 255, 140))
        p.setFont(QFont("Segoe UI", 8))
        p.drawText(QRectF(r.right() - 200, r.bottom() - 26, 182, 20),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"v{E.APP_VERSION}")
        p.end()


def card(title: str, step: Optional[str] = None):
    f = QFrame()
    f.setObjectName("card")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(16, 14, 16, 16)
    lay.setSpacing(10)
    head = QHBoxLayout()
    head.setSpacing(10)
    if step:
        s = QLabel(step)
        s.setObjectName("step")
        head.addWidget(s)
    t = QLabel(title)
    t.setObjectName("cardTitle")
    head.addWidget(t)
    head.addStretch(1)
    lay.addLayout(head)
    return f, lay, head


class FileSlot(QFrame):
    changed = Signal()

    def __init__(self, letter: str, get_tools, parent=None):
        super().__init__(parent)
        self.letter = letter
        self.get_tools = get_tools
        self.info: Optional[E.MediaInfo] = None
        self.setObjectName("slot")
        self.setAcceptDrops(True)
        self.setMinimumHeight(96)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(4)
        top = QHBoxLayout()
        self.title = QLabel(f"<b>Video {letter}</b>")
        top.addWidget(self.title)
        self.badge = QLabel("?")
        self.badge.setObjectName("badgeNone")
        top.addWidget(self.badge)
        self.chip = QLabel("")
        self.chip.hide()
        top.addWidget(self.chip)
        top.addStretch(1)
        self.pick = QPushButton("Choose file…")
        self.pick.setObjectName("pick")
        self.pick.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pick.clicked.connect(self.browse)
        top.addWidget(self.pick)
        lay.addLayout(top)
        self.name = QLabel("Drop a video here or click “Choose file…”")
        self.name.setObjectName("muted")
        self.name.setWordWrap(True)
        lay.addWidget(self.name)
        self.details = QLabel("")
        self.details.setObjectName("small")
        self.details.setWordWrap(True)
        self.details.hide()
        lay.addWidget(self.details)
        row = QHBoxLayout()
        self.track_label = QLabel("Audio track")
        self.track_label.setObjectName("small")
        row.addWidget(self.track_label)
        self.tracks = QComboBox()
        self.tracks.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.tracks.currentIndexChanged.connect(lambda _: self.changed.emit())
        row.addWidget(self.tracks, 1)
        self.track_row = QWidget()
        self.track_row.setLayout(row)
        row.setContentsMargins(0, 2, 0, 0)
        self.track_row.hide()
        lay.addWidget(self.track_row)

    def set_role(self, role: Optional[str]):
        if role == "4k":
            self.badge.setText("4K")
            self.badge.setObjectName("badge4k")
            self.track_label.setText("Reference audio")
        elif role == "hd":
            self.badge.setText("1080p")
            self.badge.setObjectName("badgeHD")
            self.track_label.setText("Audio to use")
        else:
            self.badge.setText("?")
            self.badge.setObjectName("badgeNone")
            self.track_label.setText("Audio track")
        self.badge.style().unpolish(self.badge)
        self.badge.style().polish(self.badge)

    def track(self) -> int:
        return max(0, self.tracks.currentIndex())

    def browse(self):
        st = settings()
        path, _ = QFileDialog.getOpenFileName(self, f"Choose video {self.letter}", str(st.value("last_dir", "")),
                                              VIDEO_EXT)
        if path:
            st.setValue("last_dir", os.path.dirname(path))
            self.load(path)

    def load(self, path: str) -> bool:
        tools = self.get_tools()
        if tools is None:
            return False
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            info = E.probe(tools, path)
        except E.SyncError as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Can't open file", str(e))
            return False
        QApplication.restoreOverrideCursor()
        if not info.audio:
            QMessageBox.warning(self, "No audio", f"{info.name} has no audio track, so it can't be synced.")
            return False
        self.set_info(info)
        return True

    def set_info(self, info: E.MediaInfo, track: int = 0):
        self.info = info
        b = info.broadcaster
        if b:
            self.chip.setText(b.short)
            self.chip.setToolTip(f"Broadcaster detected: {b.name}")
            self.chip.setStyleSheet(f"background: {b.color}; color: {b.text}; font-weight: 800; border-radius: 6px;"
                                    f" padding: 2px 8px; border: 1px solid rgba(255,255,255,40);")
            self.chip.show()
        else:
            self.chip.hide()
        self.name.setText(f"<b>{info.name}</b>")
        self.name.setObjectName("")
        self.name.setStyleSheet("color: #ffffff;")
        self.details.setText(info.summary())
        self.details.show()
        self.tracks.blockSignals(True)
        self.tracks.clear()
        for t in info.audio:
            self.tracks.addItem(t.label())
        self.tracks.setCurrentIndex(min(track, len(info.audio) - 1))
        self.tracks.blockSignals(False)
        self.track_row.setVisible(True)
        self.tracks.setEnabled(len(info.audio) > 1)
        self.setProperty("loaded", "true")
        self.style().unpolish(self)
        self.style().polish(self)
        self.changed.emit()

    # drag & drop
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self.setProperty("drag", "true")
            self.style().unpolish(self)
            self.style().polish(self)

    def dragLeaveEvent(self, e):
        self.setProperty("drag", "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def dropEvent(self, e):
        self.dragLeaveEvent(e)
        urls = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if urls:
            self.load(urls[0])


class JumpSlider(QSlider):
    """Slider that jumps straight to where you click."""
    clicked_value = Signal(int)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.maximum() > 0:
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            handle = self.style().subControlRect(QStyle.ComplexControl.CC_Slider, opt,
                                                 QStyle.SubControl.SC_SliderHandle, self)
            if not handle.contains(e.position().toPoint()):
                v = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(),
                                                   int(e.position().x()), self.width())
                self.setValue(v)
                self.clicked_value.emit(v)
                e.accept()
                return
        super().mousePressEvent(e)


class ProgressPanel(QWidget):
    cancel_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        row = QHBoxLayout()
        self.status = QLabel("")
        self.status.setObjectName("muted")
        row.addWidget(self.status, 1)
        self.pct = QLabel("")
        self.pct.setStyleSheet(f"color: {GREEN}; font-weight: 700;")
        row.addWidget(self.pct)
        lay.addLayout(row)
        row2 = QHBoxLayout()
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        row2.addWidget(self.bar, 1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("danger")
        self.cancel_btn.clicked.connect(self.cancel_clicked.emit)
        row2.addWidget(self.cancel_btn)
        lay.addLayout(row2)
        self.eta = QLabel("")
        self.eta.setObjectName("small")
        lay.addWidget(self.eta)
        self._t0 = 0.0
        self.hide()

    def start(self, msg: str):
        self._t0 = time.monotonic()
        self.bar.setValue(0)
        self.status.setText(msg)
        self.pct.setText("0%")
        self.eta.setText("")
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.pct.setStyleSheet(f"color: {GREEN}; font-weight: 700;")
        self.show()

    def update_progress(self, f: float, msg: str):
        self.bar.setValue(int(f * 1000))
        self.status.setText(msg)
        self.pct.setText(f"{f * 100:.0f}%")
        el = time.monotonic() - self._t0
        if f > 0.03 and f < 1:
            left = el * (1 - f) / f
            self.eta.setText(f"Elapsed {E.fmt_time(el)}  ·  about {E.fmt_time(left)} left")
        else:
            self.eta.setText(f"Elapsed {E.fmt_time(el)}")

    def finish(self, msg: str):
        self.bar.setValue(1000)
        self.pct.setText("100%")
        self.status.setText(msg)
        self.eta.setText(f"Took {E.fmt_time(time.monotonic() - self._t0)}")
        self.cancel_btn.hide()

    def cancelled(self):
        self.status.setText("Cancelled — nothing was saved")
        self.pct.setStyleSheet("color: #f87171; font-weight: 700;")
        self.eta.setText("")
        self.cancel_btn.hide()


class OffsetMap(QWidget):
    """Timeline of the 4K video showing where the 1080p audio matched and at what offset."""
    seek_requested = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.result: Optional[E.SyncResult] = None
        self.playhead: Optional[float] = None
        self.setMinimumHeight(150)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click anywhere to jump the preview there")

    def set_result(self, r):
        self.result = r
        self.update()

    def set_playhead(self, t):
        self.playhead = t
        self.update()

    def _plot(self):
        return QRectF(self.rect()).adjusted(58, 12, -12, -34)

    def mousePressEvent(self, e):
        if not self.result:
            return
        pr = self._plot()
        x = min(max(e.position().x(), pr.left()), pr.right())
        self.seek_requested.emit((x - pr.left()) / pr.width() * self.result.duration)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(LINE), 1))
        p.setBrush(QColor("#0b120f"))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)
        pr = self._plot()
        r = self.result
        small = QFont("Segoe UI", 8)
        p.setFont(small)
        if not r:
            p.setPen(QColor(MUTED))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "The sync map appears here after analysis")
            p.end()
            return
        D = max(r.duration, 1e-6)
        offs = [s.offset_at(s.v0) + r.nudge for s in r.segments] + [s.offset_at(s.v1) + r.nudge for s in r.segments]
        lo, hi = min(offs), max(offs)
        pad = max(0.5, (hi - lo) * 0.25)
        lo, hi = lo - pad, hi + pad

        def X(t):
            return pr.left() + t / D * pr.width()

        def Y(o):
            return pr.bottom() - (o - lo) / (hi - lo) * pr.height()

        # grid
        p.setPen(QPen(QColor("#1b2a22"), 1))
        for i in range(5):
            y = pr.top() + i * pr.height() / 4
            p.drawLine(QPointF(pr.left(), y), QPointF(pr.right(), y))
            p.setPen(QColor(MUTED))
            val = hi - i * (hi - lo) / 4
            p.drawText(QRectF(2, y - 8, 52, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       f"{val:+.1f}s" if abs(val) < 100 else f"{val / 60:+.1f}m")
            p.setPen(QPen(QColor("#1b2a22"), 1))
        # piece strip
        strip = QRectF(pr.left(), pr.bottom() + 6, pr.width(), 8)
        colors = {"src": QColor(GREEN), "orig": QColor(AMBER), "silence": QColor("#3b4a42")}
        p.setPen(Qt.PenStyle.NoPen)
        for pc in r.pieces():
            p.setBrush(colors.get(pc.kind, QColor("#333")))
            p.drawRect(QRectF(X(pc.v0), strip.top(), max(1.0, X(pc.v1) - X(pc.v0)), strip.height()))
        # failed checkpoints
        for c in r.checkpoints:
            if not c.ok:
                p.setBrush(QColor(255, 255, 255, 40))
                p.drawEllipse(QPointF(X(c.t), pr.bottom() - 3), 2, 2)
        # ok checkpoints
        p.setBrush(QColor(34, 197, 94, 120))
        for c in r.checkpoints:
            if c.ok and lo <= c.offset + r.nudge <= hi:
                p.drawEllipse(QPointF(X(c.t), Y(c.offset + r.nudge)), 3, 3)
        # segments
        for s in r.segments:
            p.setPen(QPen(QColor(GREEN), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            a, b = QPointF(X(s.v0), Y(s.offset_at(s.v0) + r.nudge)), QPointF(X(s.v1), Y(s.offset_at(s.v1) + r.nudge))
            p.drawLine(a, b)
            p.setPen(QColor("#ffffff"))
            txt = E.fmt_offset(s.offset_at((s.v0 + s.v1) / 2) + r.nudge)
            p.drawText(QRectF(a.x(), a.y() - 20, max(80.0, b.x() - a.x()), 16),
                       Qt.AlignmentFlag.AlignCenter, txt)
        # axis labels
        p.setPen(QColor(MUTED))
        p.drawText(QRectF(pr.left(), strip.bottom() + 2, 80, 14), Qt.AlignmentFlag.AlignLeft, "0:00")
        p.drawText(QRectF(pr.right() - 80, strip.bottom() + 2, 80, 14), Qt.AlignmentFlag.AlignRight, E.fmt_time(D))
        p.drawText(QRectF(pr.left(), strip.bottom() + 2, pr.width(), 14), Qt.AlignmentFlag.AlignCenter,
                   "4K timeline   ■ 1080p audio   ■ original 4K audio")
        # playhead
        if self.playhead is not None and 0 <= self.playhead <= D:
            p.setPen(QPen(QColor("#ffffff"), 1.5))
            x = X(self.playhead)
            p.drawLine(QPointF(x, pr.top() - 4), QPointF(x, strip.bottom()))
        p.end()


# --------------------------------------------------------------------------
# main window
# --------------------------------------------------------------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{E.APP_NAME} — by {E.AUTHOR}")
        ico = resource("pitchsync.ico")
        if os.path.exists(ico):
            self.setWindowIcon(QIcon(ico))
        self.resize(1480, 920)
        self.setAcceptDrops(True)
        self.tools: Optional[E.Tools] = None
        self._tools_error = ""
        try:
            self.tools = E.Tools()
        except E.SyncError as e:
            self._tools_error = str(e)
        self.result: Optional[E.SyncResult] = None
        self.worker: Optional[Worker] = None
        self.clip_worker: Optional[Worker] = None
        self.preview_mode = "live"   # live | clip
        self.listen_mode = "original"
        self.d0 = 0.0
        self.d1 = 0.0
        self._last_aseek = 0.0
        self._pending_seek: Optional[int] = None
        self._live_pos_before_clip = 0
        self._clip_files = []
        self._build()
        self._wire_player()
        QTimer.singleShot(300, self._check_tools)

    # ---------------- UI -----------------
    def _build(self):
        root = QWidget()
        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 14, 14, 10)
        outer.setSpacing(12)
        outer.addWidget(PitchHeader())
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        outer.addWidget(split, 1)

        # left column ------------------------------------------------------
        left_inner = QWidget()
        L = QVBoxLayout(left_inner)
        L.setContentsMargins(0, 0, 6, 0)
        L.setSpacing(12)

        c1, l1, _ = card("Load your two videos", "1")
        self.slotA = FileSlot("A", self._get_tools)
        self.slotB = FileSlot("B", self._get_tools)
        self.slotA.changed.connect(self._files_changed)
        self.slotB.changed.connect(self._files_changed)
        l1.addWidget(self.slotA)
        l1.addWidget(self.slotB)
        L.addWidget(c1)

        c2, l2, _ = card("Which one is 4K?", "2")
        self.optA = QRadioButton("Video A is 4K   ·   Video B is 1080p")
        self.optB = QRadioButton("Video B is 4K   ·   Video A is 1080p")
        self.role_group = QButtonGroup(self)
        self.role_group.addButton(self.optA, 0)
        self.role_group.addButton(self.optB, 1)
        self.role_group.idToggled.connect(lambda _i, on: on and self._roles_changed())
        l2.addWidget(self.optA)
        l2.addWidget(self.optB)
        self.role_hint = QLabel("Load both videos first.")
        self.role_hint.setObjectName("small")
        self.role_hint.setWordWrap(True)
        l2.addWidget(self.role_hint)
        swap = QHBoxLayout()
        swap.addStretch(1)
        self.swap_btn = QPushButton("⇄  Swap A and B")
        self.swap_btn.clicked.connect(self._swap)
        swap.addWidget(self.swap_btn)
        l2.addLayout(swap)
        L.addWidget(c2)

        c3, l3, _ = card("Sync settings", "3")
        g = QGridLayout()
        g.setHorizontalSpacing(12)
        g.setVerticalSpacing(8)
        g.addWidget(QLabel("Max time difference between recordings"), 0, 0)
        self.max_off = QSpinBox()
        self.max_off.setRange(1, 240)
        self.max_off.setValue(30)
        self.max_off.setSuffix(" min")
        self.max_off.setToolTip("How far apart the two recordings may have started. Bigger = slower search.")
        g.addWidget(self.max_off, 0, 1)
        self.smart = QCheckBox("Smart break detection (half-time, ads, cuts)")
        self.smart.setChecked(True)
        self.smart.setToolTip("Finds every place where the two recordings drift apart — e.g. a longer half-time "
                              "break or ads in one of them — and syncs each part separately.")
        g.addWidget(self.smart, 1, 0, 1, 2)
        g.addWidget(QLabel("Where the 1080p has no matching sound"), 2, 0)
        self.fill = QComboBox()
        self.fill.addItem("Use original 4K audio", "original")
        self.fill.addItem("Silence", "silence")
        self.fill.addItem("Keep 1080p audio anyway", "extend")
        self.fill.setToolTip("Studio segments, ads or a different half-time show only exist in one recording.")
        self.fill.currentIndexChanged.connect(self._fill_changed)
        g.addWidget(self.fill, 2, 1)
        g.setColumnStretch(0, 1)
        l3.addLayout(g)
        self.analyze_btn = QPushButton("⚡  Analyze && Sync")
        self.analyze_btn.setObjectName("primary")
        self.analyze_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.analyze_btn.clicked.connect(self._analyze)
        l3.addWidget(self.analyze_btn)
        self.ana_prog = ProgressPanel()
        self.ana_prog.cancel_clicked.connect(self._cancel_worker)
        l3.addWidget(self.ana_prog)
        L.addWidget(c3)

        c4, l4, h4 = card("Sync result", "4")
        self.quality = QLabel("")
        self.quality.setObjectName("badgeNone")
        h4.addWidget(self.quality)
        self.quality.hide()
        self.big = QLabel("—")
        self.big.setObjectName("big")
        l4.addWidget(self.big)
        self.summary = QLabel("Run the analysis to see how the two recordings line up.")
        self.summary.setObjectName("muted")
        self.summary.setWordWrap(True)
        l4.addWidget(self.summary)
        self.map = OffsetMap()
        self.map.seek_requested.connect(self._seek_ref)
        l4.addWidget(self.map)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["From", "To", "Audio used", "Offset", "Precision"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(120)
        self.table.setToolTip("Double-click a row to preview that part")
        self.table.cellDoubleClicked.connect(self._table_jump)
        l4.addWidget(self.table)
        L.addWidget(c4)

        c5, l5, _ = card("Export", "5")
        g5 = QGridLayout()
        g5.setHorizontalSpacing(12)
        g5.setVerticalSpacing(8)
        g5.addWidget(QLabel("What to save"), 0, 0)
        self.mode = QComboBox()
        self.mode.addItem("4K video + synced audio", "video")
        self.mode.addItem("Synced audio track only  (fastest)", "audio")
        self.mode.setToolTip("Audio only: a small .mka file in seconds. Players like MPC, VLC and mpv load it "
                             "automatically when it sits next to the 4K video.")
        self.mode.currentIndexChanged.connect(self._mode_changed)
        g5.addWidget(self.mode, 0, 1)
        self.container_label = QLabel("Container")
        g5.addWidget(self.container_label, 1, 0)
        self.container = QComboBox()
        self.container.addItem("MKV  (recommended — fast merge with MKVToolNix)", ".mkv")
        self.container.addItem("MP4", ".mp4")
        self.container.currentIndexChanged.connect(self._container_changed)
        g5.addWidget(self.container, 1, 1)
        g5.addWidget(QLabel("Audio format"), 2, 0)
        self.codec = QComboBox()
        for key, (label, _a, _b) in E.AUDIO_CODECS.items():
            self.codec.addItem(label, key)
        g5.addWidget(self.codec, 2, 1)
        g5.addWidget(QLabel("Language"), 3, 0)
        self.lang = QComboBox()
        for name, code in E.LANGUAGES:
            self.lang.addItem(name, code)
        self.lang.currentIndexChanged.connect(self._lang_changed)
        g5.addWidget(self.lang, 3, 1)
        g5.addWidget(QLabel("Track name"), 4, 0)
        self.track_name = QLineEdit()
        self.track_name.setPlaceholderText("e.g. Arabic – beIN SPORTS")
        g5.addWidget(self.track_name, 4, 1)
        self.chapters = QCheckBox("Add chapters  (Pre-match · 1st half · Half-time · 2nd half)")
        self.chapters.setChecked(True)
        g5.addWidget(self.chapters, 5, 0, 1, 2)
        self.loud = QCheckBox("Match loudness to the 4K audio")
        self.loud.setToolTip("Makes the new track as loud as the original 4K audio.")
        g5.addWidget(self.loud, 6, 0, 1, 2)
        self.keep_orig = QCheckBox("Also keep the original 4K audio as a 2nd track")
        g5.addWidget(self.keep_orig, 7, 0, 1, 2)
        g5.addWidget(QLabel("Save to"), 8, 0)
        row = QHBoxLayout()
        self.out_path = QLineEdit()
        self.out_path.setPlaceholderText("Choose where to save…")
        row.addWidget(self.out_path, 1)
        b = QPushButton("Browse…")
        b.clicked.connect(self._browse_out)
        row.addWidget(b)
        g5.addLayout(row, 8, 1)
        g5.setColumnStretch(1, 1)
        l5.addLayout(g5)
        self.export_note = QLabel("")
        self.export_note.setObjectName("small")
        self.export_note.setWordWrap(True)
        l5.addWidget(self.export_note)
        self.export_btn = QPushButton("💾  Export")
        self.export_btn.setObjectName("primary")
        self.export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.export_btn.clicked.connect(self._export)
        l5.addWidget(self.export_btn)
        self.exp_prog = ProgressPanel()
        self.exp_prog.cancel_clicked.connect(self._cancel_worker)
        l5.addWidget(self.exp_prog)
        L.addWidget(c5)

        foot = QLabel(f"{E.APP_NAME} {E.APP_VERSION}  ·  made by <b>{E.AUTHOR}</b>  ·  powered by FFmpeg")
        foot.setObjectName("small")
        foot.setAlignment(Qt.AlignmentFlag.AlignCenter)
        L.addWidget(foot)
        L.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(left_inner)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(470)
        split.addWidget(scroll)

        # right column: preview -------------------------------------------
        pc, pl, ph = card("Playback preview")
        self.mode_badge = QLabel("LIVE")
        self.mode_badge.setObjectName("badge4k")
        ph.addWidget(self.mode_badge)
        self.video = QVideoWidget()
        self.video.setMinimumSize(560, 315)
        self.video.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.video.setStyleSheet("background: #000;")
        pl.addWidget(self.video, 1)

        trow = QHBoxLayout()
        self.tlabel = QLabel("0:00 / 0:00")
        self.tlabel.setObjectName("muted")
        self.tlabel.setMinimumWidth(150)
        self.slider = JumpSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.clicked_value.connect(self._seek_player)
        self.slider.sliderMoved.connect(self._slider_moved)
        self.slider.sliderReleased.connect(lambda: self._seek_player(self.slider.value()))
        trow.addWidget(self.slider, 1)
        trow.addWidget(self.tlabel)
        pl.addLayout(trow)

        ctl = QHBoxLayout()
        ctl.setSpacing(8)
        self.back_btn = QPushButton("⏪ 10s")
        self.back_btn.clicked.connect(lambda: self._jump(-10000))
        self.play_btn = QPushButton("▶")
        self.play_btn.setObjectName("round")
        self.play_btn.clicked.connect(self._toggle_play)
        self.fwd_btn = QPushButton("10s ⏩")
        self.fwd_btn.clicked.connect(lambda: self._jump(10000))
        ctl.addWidget(self.back_btn)
        ctl.addWidget(self.play_btn)
        ctl.addWidget(self.fwd_btn)
        ctl.addSpacing(16)
        lab = QLabel("Listen:")
        lab.setObjectName("muted")
        ctl.addWidget(lab)
        self.listen_group = QButtonGroup(self)
        self.listen_group.setExclusive(True)
        self.lb_synced = QPushButton("1080p audio")
        self.lb_orig = QPushButton("Original 4K audio")
        self.lb_both = QPushButton("Both together")
        for i, (b, key) in enumerate([(self.lb_synced, "synced"), (self.lb_orig, "original"), (self.lb_both, "both")]):
            b.setCheckable(True)
            b.setProperty("mode", key)
            self.listen_group.addButton(b, i)
            ctl.addWidget(b)
        self.lb_orig.setChecked(True)
        self.listen_group.buttonClicked.connect(lambda b: self._set_listen(b.property("mode")))
        ctl.addStretch(1)
        pl.addLayout(ctl)

        nrow = QHBoxLayout()
        nrow.setSpacing(6)
        lab = QLabel("Fine-tune:")
        lab.setObjectName("muted")
        nrow.addWidget(lab)
        self.nudge_btns = []
        for ms in (-100, -10, -1, 1, 10, 100):
            b = QPushButton(f"{ms:+d} ms")
            b.clicked.connect(lambda _=False, v=ms: self._nudge(v))
            b.setToolTip("Shift the 1080p audio later (+) or earlier (−)")
            nrow.addWidget(b)
            self.nudge_btns.append(b)
        self.nudge_label = QLabel("0 ms")
        self.nudge_label.setStyleSheet(f"color: {GREEN}; font-weight: 700; padding-left: 6px;")
        self.nudge_label.setMinimumWidth(70)
        nrow.addWidget(self.nudge_label)
        self.nudge_reset = QPushButton("Reset")
        self.nudge_reset.clicked.connect(lambda: self._nudge(None))
        nrow.addWidget(self.nudge_reset)
        nrow.addStretch(1)
        pl.addLayout(nrow)

        crow = QHBoxLayout()
        crow.setSpacing(8)
        lab = QLabel("Accurate check:")
        lab.setObjectName("muted")
        crow.addWidget(lab)
        self.clip_mode = QComboBox()
        self.clip_mode.addItem("Synced 1080p audio", "synced")
        self.clip_mode.addItem("Both mixed — any echo = out of sync", "mix")
        self.clip_mode.addItem("Left ear 4K · right ear 1080p", "split")
        crow.addWidget(self.clip_mode)
        self.clip_btn = QPushButton("🎯  Render 20 s clip from here")
        self.clip_btn.clicked.connect(self._render_clip)
        crow.addWidget(self.clip_btn)
        self.live_btn = QPushButton("Back to live preview")
        self.live_btn.clicked.connect(self._back_to_live)
        self.live_btn.hide()
        crow.addWidget(self.live_btn)
        crow.addStretch(1)
        pl.addLayout(crow)
        self.prev_status = QLabel("Load the videos to start the preview.  Space = play/pause, ←/→ = 5 s.")
        self.prev_status.setObjectName("small")
        self.prev_status.setWordWrap(True)
        pl.addWidget(self.prev_status)
        split.addWidget(pc)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([560, 900])

        self.setCentralWidget(root)
        self._load_settings()
        self._mode_changed()
        QShortcut(QKeySequence(Qt.Key.Key_Space), self, activated=self._toggle_play)
        QShortcut(QKeySequence(Qt.Key.Key_Left), self, activated=lambda: self._jump(-5000))
        QShortcut(QKeySequence(Qt.Key.Key_Right), self, activated=lambda: self._jump(5000))
        self._refresh_state()

    # ---------------- player -----------------
    def _wire_player(self):
        self.vplayer = QMediaPlayer(self)
        self.vaudio = QAudioOutput(self)
        self.vplayer.setAudioOutput(self.vaudio)
        self.vplayer.setVideoOutput(self.video)
        self.aplayer = QMediaPlayer(self)
        self.aaudio = QAudioOutput(self)
        self.aplayer.setAudioOutput(self.aaudio)
        self.vplayer.positionChanged.connect(self._pos_changed)
        self.vplayer.durationChanged.connect(lambda d: self.slider.setRange(0, max(0, d)))
        self.vplayer.playbackStateChanged.connect(self._state_changed)
        self.vplayer.mediaStatusChanged.connect(self._media_status)
        self.vplayer.errorOccurred.connect(lambda _e, msg: self.prev_status.setText(f"Preview error: {msg}"))
        self.aplayer.mediaStatusChanged.connect(self._amedia_status)
        self.sync_timer = QTimer(self)
        self.sync_timer.setInterval(200)
        self.sync_timer.timeout.connect(self._sync_tick)
        self.sync_timer.start()

    def _set_active_track(self, player: QMediaPlayer, idx: int):
        if hasattr(player, "setActiveAudioTrack"):
            try:
                if len(player.audioTracks()) > idx:
                    player.setActiveAudioTrack(idx)
            except Exception:
                pass

    def _media_status(self, st):
        if st in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            if self.preview_mode == "live":
                vs = self.video_slot()
                if vs:
                    self._set_active_track(self.vplayer, vs.track())
            if self._pending_seek is not None:
                self.vplayer.setPosition(self._pending_seek)
                self._pending_seek = None

    def _amedia_status(self, st):
        if st == QMediaPlayer.MediaStatus.LoadedMedia:
            ss = self.src_slot()
            if ss:
                self._set_active_track(self.aplayer, ss.track())

    def _load_preview(self):
        vs, ss = self.video_slot(), self.src_slot()
        self.vplayer.stop()
        self.aplayer.stop()
        if not vs:
            return
        self.preview_mode = "live"
        self.mode_badge.setText("LIVE")
        self.live_btn.hide()
        self.vplayer.setSource(QUrl.fromLocalFile(vs.info.path))
        if ss:
            self.aplayer.setSource(QUrl.fromLocalFile(ss.info.path))
            self.d0 = vs.info.audio_offset(vs.track())
            self.d1 = ss.info.audio_offset(ss.track())
        self.prev_status.setText(f"Previewing the 4K video: {vs.info.name}")

    def _pos_changed(self, pos):
        if not self.slider.isSliderDown():
            self.slider.setValue(pos)
        self.tlabel.setText(f"{E.fmt_time(pos / 1000)} / {E.fmt_time(self.vplayer.duration() / 1000)}")
        if self.preview_mode == "live":
            self.map.set_playhead(pos / 1000 - self.d0)

    def _state_changed(self, st):
        playing = st == QMediaPlayer.PlaybackState.PlayingState
        self.play_btn.setText("⏸" if playing else "▶")
        if not playing:
            self.aplayer.pause()

    def _toggle_play(self):
        if self.vplayer.source().isEmpty():
            return
        if self.vplayer.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.vplayer.pause()
            self.aplayer.pause()
        else:
            self.vplayer.play()
            self._last_aseek = 0
            self._sync_tick(force=True)

    def _slider_moved(self, v):
        self.tlabel.setText(f"{E.fmt_time(v / 1000)} / {E.fmt_time(self.vplayer.duration() / 1000)}")

    def _seek_player(self, ms: int):
        self.vplayer.setPosition(max(0, int(ms)))
        self._last_aseek = 0
        self._sync_tick(force=True)

    def _jump(self, delta_ms):
        if not self.vplayer.source().isEmpty():
            self._seek_player(self.vplayer.position() + delta_ms)

    def _seek_ref(self, t: float):
        """Seek to a time on the 4K audio timeline."""
        if self.preview_mode != "live":
            self._back_to_live()
        ms = int((t + self.d0) * 1000)
        if self.vplayer.mediaStatus() in (QMediaPlayer.MediaStatus.LoadingMedia, QMediaPlayer.MediaStatus.NoMedia):
            self._pending_seek = ms
        else:
            self._seek_player(ms)

    def _set_listen(self, mode):
        self.listen_mode = mode
        self._last_aseek = 0
        self._sync_tick(force=True)

    def _sync_tick(self, force=False):
        if self.preview_mode != "live":
            self.vaudio.setMuted(False)
            return
        r = self.result
        mode = self.listen_mode if r else "original"
        playing = self.vplayer.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        if mode == "original" or not r:
            self.vaudio.setMuted(False)
            self.vaudio.setVolume(1.0)
            self.aaudio.setMuted(True)
            if self.aplayer.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self.aplayer.pause()
            return
        T = self.vplayer.position() / 1000 - self.d0
        A = r.map_time(T)
        want_src = A is not None
        if mode == "both":
            self.vaudio.setMuted(False)
            self.vaudio.setVolume(0.8)
            self.aaudio.setVolume(0.8)
        else:
            self.vaudio.setVolume(1.0)
            self.aaudio.setVolume(1.0)
            self.vaudio.setMuted(not (A is None and r.fill_mode == "original"))
        self.aaudio.setMuted(not want_src)
        if not want_src or not playing:
            if self.aplayer.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self.aplayer.pause()
            if want_src and not playing:
                self.aplayer.setPosition(int((A + self.d1) * 1000))
            return
        target = int((A + self.d1) * 1000)
        now = time.monotonic()
        if self.aplayer.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self.aplayer.setPosition(target)
            self.aplayer.play()
            self._last_aseek = now
            return
        if abs(self.aplayer.position() - target) > 120 and (force or now - self._last_aseek > 1.5):
            self.aplayer.setPosition(target)
            self._last_aseek = now

    # ---------------- state -----------------
    def _get_tools(self):
        if self.tools is None:
            QMessageBox.critical(self, "FFmpeg needed", self._tools_error)
        return self.tools

    def _check_tools(self):
        if self.tools is None:
            QMessageBox.critical(self, "FFmpeg needed", self._tools_error)

    def video_slot(self) -> Optional[FileSlot]:
        if not (self.slotA.info and self.slotB.info):
            return None
        if self.optA.isChecked():
            return self.slotA
        if self.optB.isChecked():
            return self.slotB
        return None

    def src_slot(self) -> Optional[FileSlot]:
        v = self.video_slot()
        if v is None:
            return None
        return self.slotB if v is self.slotA else self.slotA

    def _files_changed(self):
        a, b = self.slotA.info, self.slotB.info
        name_a = a.name if a else "Video A"
        name_b = b.name if b else "Video B"
        self.optA.setText(f"A is 4K  —  {self._short(name_a)}\nB is 1080p  —  {self._short(name_b)}")
        self.optB.setText(f"B is 4K  —  {self._short(name_b)}\nA is 1080p  —  {self._short(name_a)}")
        if a and b and self.role_group.checkedId() < 0:
            if a.looks_4k and not b.looks_4k:
                self.optA.setChecked(True)
            elif b.looks_4k and not a.looks_4k:
                self.optB.setChecked(True)
            elif a.width * a.height > b.width * b.height:
                self.optA.setChecked(True)
            elif b.width * b.height > a.width * a.height:
                self.optB.setChecked(True)
        self._roles_changed()

    @staticmethod
    def _short(n: str, k: int = 46) -> str:
        return n if len(n) <= k else n[: k - 12] + "…" + n[-11:]

    def _roles_changed(self):
        vs, ss = self.video_slot(), self.src_slot()
        self.slotA.set_role(None)
        self.slotB.set_role(None)
        a, b = self.slotA.info, self.slotB.info
        if not (a and b):
            self.role_hint.setText("Load both videos first.")
            self.role_hint.setObjectName("small")
        elif not vs:
            self.role_hint.setText("Please choose which video is the 4K one.")
            self.role_hint.setObjectName("warn")
        else:
            vs.set_role("4k")
            ss.set_role("hd")
            det = "Auto-selected from the resolution — change it if needed." if (a.looks_4k != b.looks_4k) else \
                "Selected."
            if ss.info.width * ss.info.height > vs.info.width * vs.info.height:
                self.role_hint.setText("Heads up: the video marked 1080p actually has the higher resolution. "
                                       "Double-check your choice.")
                self.role_hint.setObjectName("warn")
            else:
                self.role_hint.setText(f"{det}  The 1080p audio will be placed onto the 4K picture.")
                self.role_hint.setObjectName("small")
            if not settings().contains("lang"):
                i = self.lang.findData(E.guess_language(ss.info, ss.track()))
                if i >= 0:
                    self.lang.setCurrentIndex(i)
            self._lang_changed()
            self._refresh_out()
        self.role_hint.style().unpolish(self.role_hint)
        self.role_hint.style().polish(self.role_hint)
        self._set_result(None)
        self._load_preview()
        self._refresh_state()

    def _swap(self):
        a, b = self.slotA.info, self.slotB.info
        if not (a and b):
            return
        ta, tb = self.slotA.track(), self.slotB.track()
        checked = self.role_group.checkedId()
        for slot in (self.slotA, self.slotB):
            slot.blockSignals(True)
        self.slotA.set_info(b, tb)
        self.slotB.set_info(a, ta)
        for slot in (self.slotA, self.slotB):
            slot.blockSignals(False)
        self.role_group.blockSignals(True)
        if checked == 0:
            self.optB.setChecked(True)
        elif checked == 1:
            self.optA.setChecked(True)
        self.role_group.blockSignals(False)
        self._files_changed()

    def _default_out(self, path4k: str) -> str:
        vs, ss = self.video_slot(), self.src_slot()
        ext = self._out_ext()
        if vs and ss:
            name = E.suggest_output_name(vs.info, ss.info, self.lang.currentData(), ext)
            return os.path.join(os.path.dirname(vs.info.path), name)
        stem, _ = os.path.splitext(path4k)
        return stem + "_PitchSync" + ext

    def _out_ext(self) -> str:
        return ".mka" if self.mode.currentData() == "audio" else self.container.currentData()

    def _refresh_out(self, force=False):
        vs = self.video_slot()
        if not vs:
            return
        cur = self.out_path.text().strip()
        if force or not cur or cur == getattr(self, "_auto_out", ""):
            self._auto_out = self._default_out(vs.info.path)
            self.out_path.setText(self._auto_out)
        else:
            stem, _ = os.path.splitext(cur)
            self.out_path.setText(stem + self._out_ext())

    def _auto_track_name(self) -> str:
        ss = self.src_slot()
        name = E.language_name(self.lang.currentData())
        if ss and ss.info.broadcaster:
            name += f" – {ss.info.broadcaster.name}"
        return name

    def _lang_changed(self):
        cur = self.track_name.text().strip()
        if not cur or cur == getattr(self, "_auto_tname", ""):
            self._auto_tname = self._auto_track_name()
            self.track_name.setText(self._auto_tname)
        self._refresh_out()

    def _mode_changed(self):
        audio = self.mode.currentData() == "audio"
        for w in (self.container, self.container_label, self.keep_orig):
            w.setVisible(not audio)
        self._update_export_note()
        self._refresh_out()

    def _update_export_note(self):
        if self.mode.currentData() == "audio":
            self.export_note.setText("Saves only the synced audio track (.mka) — takes seconds. Keep it next to the "
                                     "4K video with the same name and your player loads it automatically.")
            self.export_btn.setText("💾  Export synced audio track")
        else:
            mkv = self.container.currentData() == ".mkv"
            how = ("merged with MKVToolNix" if (mkv and E.find_mkvmerge()) else "merged with FFmpeg")
            self.export_note.setText(f"The audio track is built first, then {how}. The 4K picture is copied "
                                     "bit-for-bit — no quality loss.")
            self.export_btn.setText("💾  Export synced 4K video")

    def _title(self, f: Optional[float]):
        base = f"{E.APP_NAME} — by {E.AUTHOR}"
        self.setWindowTitle(base if f is None else f"{f * 100:.0f}%  ·  {base}")

    def _notify(self):
        QApplication.alert(self, 0)
        if os.name == "nt":
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        else:
            QApplication.beep()

    def _load_settings(self):
        st = settings()

        def pick(combo, key):
            v = st.value(key)
            if v is not None:
                i = combo.findData(v)
                if i >= 0:
                    combo.setCurrentIndex(i)

        def as_bool(key, default):
            v = st.value(key, default)
            return v if isinstance(v, bool) else str(v).lower() in ("true", "1")

        try:
            self.max_off.setValue(int(st.value("max_off", 30)))
        except (TypeError, ValueError):
            pass
        self.smart.setChecked(as_bool("smart", True))
        pick(self.fill, "fill")
        pick(self.mode, "mode")
        pick(self.container, "container")
        pick(self.codec, "codec")
        pick(self.lang, "lang")
        self.chapters.setChecked(as_bool("chapters", True))
        self.loud.setChecked(as_bool("loudness", False))
        self.keep_orig.setChecked(as_bool("keep_orig", False))

    def _save_settings(self):
        st = settings()
        st.setValue("max_off", self.max_off.value())
        st.setValue("smart", self.smart.isChecked())
        st.setValue("fill", self.fill.currentData())
        st.setValue("mode", self.mode.currentData())
        st.setValue("container", self.container.currentData())
        st.setValue("codec", self.codec.currentData())
        st.setValue("lang", self.lang.currentData())
        st.setValue("chapters", self.chapters.isChecked())
        st.setValue("loudness", self.loud.isChecked())
        st.setValue("keep_orig", self.keep_orig.isChecked())

    def _container_changed(self):
        ext = self.container.currentData()
        p = self.out_path.text().strip()
        if p and self.mode.currentData() != "audio":
            stem, _ = os.path.splitext(p)
            self.out_path.setText(stem + ext)
            if getattr(self, "_auto_out", None) and os.path.splitext(self._auto_out)[0] == stem:
                self._auto_out = stem + ext
        self._update_export_note()
        mp4 = ext == ".mp4"
        idx = self.codec.findData("flac")
        item = self.codec.model().item(idx)
        if item is not None:
            item.setEnabled(not mp4)
        if mp4 and self.codec.currentData() == "flac":
            self.codec.setCurrentIndex(self.codec.findData("aac"))

    def _browse_out(self):
        ext = self._out_ext()
        flt = {".mkv": "Matroska video (*.mkv)", ".mp4": "MP4 video (*.mp4)", ".mka": "Matroska audio (*.mka)"}[ext]
        path, _ = QFileDialog.getSaveFileName(self, "Save as", self.out_path.text(), flt)
        if path:
            if not path.lower().endswith(ext):
                path += ext
            self.out_path.setText(path)

    def _busy(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def _refresh_state(self):
        busy = self._busy()
        ready = self.video_slot() is not None
        has = self.result is not None
        for w in (self.slotA, self.slotB, self.max_off, self.smart):
            w.setEnabled(not busy)
        self.swap_btn.setEnabled(not busy and bool(self.slotA.info and self.slotB.info))
        self.optA.setEnabled(not busy and bool(self.slotA.info and self.slotB.info))
        self.optB.setEnabled(not busy and bool(self.slotA.info and self.slotB.info))
        self.analyze_btn.setEnabled(ready and not busy and self.tools is not None)
        self.export_btn.setEnabled(has and not busy)
        for w in (self.mode, self.container, self.codec, self.keep_orig, self.out_path, self.lang, self.track_name,
                  self.chapters, self.loud):
            w.setEnabled(not busy)
        self.lb_synced.setEnabled(has)
        self.lb_both.setEnabled(has)
        for b in self.nudge_btns + [self.nudge_reset]:
            b.setEnabled(has)
        self.clip_btn.setEnabled(ready and not (self.clip_worker and self.clip_worker.isRunning()))
        if not has and self.listen_mode != "original":
            self.lb_orig.setChecked(True)
            self.listen_mode = "original"

    # ---------------- analysis -----------------
    def _analyze(self):
        vs, ss = self.video_slot(), self.src_slot()
        if not vs or self._busy():
            return
        vinfo, vt, sinfo, st = vs.info, vs.track(), ss.info, ss.track()
        max_off = self.max_off.value() * 60.0
        smart = self.smart.isChecked()
        fill = self.fill.currentData()
        tools = self.tools

        def job(progress, cancel):
            return E.Analyzer(tools, vinfo, vt, sinfo, st, max_off, smart, fill).run(progress, cancel)

        self.vplayer.pause()
        self._set_result(None)
        self.worker = Worker(job, self)
        self.worker.progress.connect(self.ana_prog.update_progress)
        self.worker.done.connect(self._analysis_done)
        self.worker.failed.connect(lambda m: self._worker_failed(self.ana_prog, "Analysis failed", m))
        self.worker.cancelled.connect(lambda: self._worker_cancelled(self.ana_prog))
        self.worker.finished.connect(self._refresh_state)
        self.worker.progress.connect(lambda f, _m: self._title(f))
        self.ana_prog.start("Starting…")
        self.worker.start()
        self._refresh_state()

    def _analysis_done(self, res: E.SyncResult):
        self.ana_prog.finish(f"Synced in {res.elapsed:.0f} s")
        self._title(None)
        self._notify()
        self._set_result(res)
        self.lb_synced.setChecked(True)
        self.listen_mode = "synced"
        self._refresh_state()
        first = min(res.segments, key=lambda s: s.v0)
        self._seek_ref(first.v0 + min(15.0, (first.v1 - first.v0) / 3))
        self.prev_status.setText("Synced!  Press play — you're hearing the 1080p audio on the 4K picture "
                                 "(live preview is approximate).  For a sample-exact check, pick “Both mixed” and "
                                 "click “Render 20 s clip”: one clean sound with no echo = perfect sync.")

    def _set_result(self, res: Optional[E.SyncResult]):
        self.result = res
        self.map.set_result(res)
        self.table.setRowCount(0)
        if res is None:
            self.big.setText("—")
            self.summary.setText("Run the analysis to see how the two recordings line up.")
            self.quality.hide()
            self.nudge_label.setText("0 ms")
            return
        res.fill_mode = self.fill.currentData()
        self._render_result()

    def _render_result(self):
        res = self.result
        if not res:
            return
        self.big.setText(res.headline())
        vs, ss = self.video_slot(), self.src_slot()
        extra = ""
        if vs and ss and (vs.info.broadcaster or ss.info.broadcaster):
            bv = vs.info.broadcaster.name if vs.info.broadcaster else "unknown"
            bs = ss.info.broadcaster.name if ss.info.broadcaster else "unknown"
            extra = f"4K from {bv}  ·  1080p from {bs}.\n"
        if abs(res.loudness_gain_db) >= 1:
            extra_l = (f"\nThe 1080p audio is {abs(res.loudness_gain_db):.1f} dB "
                       f"{'quieter' if res.loudness_gain_db > 0 else 'louder'} than the 4K audio "
                       f"(tick “Match loudness” when exporting to even it out).")
        else:
            extra_l = ""
        self.summary.setText(extra + res.summary() + extra_l)
        q = [s.quality() for s in res.segments]
        worst = "Excellent" if all(x == "Excellent" for x in q) else ("Good" if "Fair" not in q else "Fair")
        self.quality.setText(f"{worst} match")
        self.quality.setObjectName("badge4k" if worst != "Fair" else "badgeHD")
        self.quality.style().unpolish(self.quality)
        self.quality.style().polish(self.quality)
        self.quality.show()
        self.map.update()
        pieces = res.pieces()
        segs = sorted(res.segments, key=lambda s: s.v0)
        self.table.setRowCount(len(pieces))
        names = {"src": "1080p audio", "orig": "Original 4K audio", "silence": "Silence"}
        for i, p in enumerate(pieces):
            seg = min(segs, key=lambda s: abs((s.v0 + s.v1) / 2 - (p.v0 + p.v1) / 2)) if p.kind == "src" else None
            if p.kind == "src":
                off = E.fmt_offset(p.a0 - p.v0)
                prec = (f"±{seg.accuracy_ms:.2f} ms" if seg and seg.accuracy_ms is not None else "~10 ms")
                if seg and seg.drift:
                    prec += f"  ·  drift {seg.drift * 1e6:+.0f} ppm fixed"
            else:
                off, prec = "—", "—"
            vals = [E.fmt_time(p.v0), E.fmt_time(p.v1), names[p.kind], off, prec]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                it.setData(Qt.ItemDataRole.UserRole, p.v0)
                if c == 2:
                    it.setForeground(QBrush(QColor(GREEN if p.kind == "src" else (AMBER if p.kind == "orig" else MUTED))))
                self.table.setItem(i, c, it)
        n = res.nudge * 1000
        self.nudge_label.setText(f"{n:+.0f} ms" if n else "0 ms")

    def _fill_changed(self):
        if self.result:
            self.result.fill_mode = self.fill.currentData()
            self._render_result()

    def _table_jump(self, row, _col):
        it = self.table.item(row, 0)
        if it is not None:
            self._seek_ref(float(it.data(Qt.ItemDataRole.UserRole)) + 1.0)

    def _nudge(self, ms):
        if not self.result:
            return
        self.result.nudge = 0.0 if ms is None else self.result.nudge + ms / 1000.0
        self._render_result()
        self._last_aseek = 0
        self._sync_tick(force=True)

    # ---------------- export -----------------
    def _export(self):
        vs, ss = self.video_slot(), self.src_slot()
        if not (vs and self.result) or self._busy():
            return
        out = self.out_path.text().strip()
        if not out:
            self._browse_out()
            out = self.out_path.text().strip()
            if not out:
                return
        ext = self._out_ext()
        if not out.lower().endswith(ext):
            out = os.path.splitext(out)[0] + ext
            self.out_path.setText(out)
        ap = os.path.abspath(out).lower()
        if ap in (os.path.abspath(vs.info.path).lower(), os.path.abspath(ss.info.path).lower()):
            QMessageBox.warning(self, "Choose another name", "The output can't overwrite one of the input videos.")
            return
        if os.path.exists(out):
            if QMessageBox.question(self, "Overwrite?", f"{os.path.basename(out)} already exists. Replace it?") != \
                    QMessageBox.StandardButton.Yes:
                return
        d = os.path.dirname(os.path.abspath(out))
        if not os.path.isdir(d):
            QMessageBox.warning(self, "Folder not found", d)
            return
        self.vplayer.pause()
        tools, res = self.tools, self.result
        res.fill_mode = self.fill.currentData()
        vinfo, vt, sinfo, st = vs.info, vs.track(), ss.info, ss.track()
        opts = E.ExportOptions(mode=self.mode.currentData(), codec=self.codec.currentData(),
                               keep_original=self.keep_orig.isChecked() and self.mode.currentData() == "video",
                               language=self.lang.currentData(),
                               track_name=self.track_name.text().strip() or self._auto_track_name(),
                               chapters=self.chapters.isChecked(), match_loudness=self.loud.isChecked())
        self._save_settings()

        def job(progress, cancel):
            E.export(tools, vinfo, vt, sinfo, st, res, out, opts, progress, cancel)
            return out

        self.worker = Worker(job, self)
        self.worker.progress.connect(self.exp_prog.update_progress)
        self.worker.done.connect(self._export_done)
        self.worker.failed.connect(lambda m: self._worker_failed(self.exp_prog, "Export failed", m))
        self.worker.cancelled.connect(lambda: self._worker_cancelled(self.exp_prog))
        self.worker.finished.connect(self._refresh_state)
        self.worker.progress.connect(lambda f, _m: self._title(f))
        self.exp_prog.start("Starting export…")
        self.worker.start()
        self._refresh_state()

    def _export_done(self, out):
        self.exp_prog.finish("Export complete ✔")
        self._title(None)
        self._notify()
        box = QMessageBox(self)
        box.setWindowTitle("Done — PitchSync by KLDY")
        box.setIcon(QMessageBox.Icon.Information)
        what = "synced audio track" if out.lower().endswith(".mka") else "synced 4K video"
        box.setText(f"<b>Your {what} is ready.</b><br><br>{out}")
        open_btn = box.addButton("Show in folder", QMessageBox.ButtonRole.ActionRole)
        play_btn = box.addButton("Play it", QMessageBox.ButtonRole.ActionRole)
        box.addButton("Close", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is open_btn:
            self._reveal(out)
        elif box.clickedButton() is play_btn:
            self._open_file(out)

    @staticmethod
    def _reveal(path):
        try:
            if os.name == "nt":
                import subprocess
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", os.path.dirname(path)])
        except Exception:
            pass

    @staticmethod
    def _open_file(path):
        try:
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                import subprocess
                subprocess.Popen(["xdg-open", path])
        except Exception:
            pass

    # ---------------- workers -----------------
    def _cancel_worker(self):
        if self.worker and self.worker.isRunning():
            self.worker.cancel()

    def _worker_failed(self, panel: ProgressPanel, title: str, msg: str):
        panel.hide()
        self._title(None)
        QMessageBox.critical(self, title, msg)

    def _worker_cancelled(self, panel: ProgressPanel):
        panel.cancelled()
        self._title(None)

    # ---------------- accurate clip -----------------
    def _render_clip(self):
        vs, ss = self.video_slot(), self.src_slot()
        if not vs or (self.clip_worker and self.clip_worker.isRunning()):
            return
        if self.preview_mode != "live":
            self._back_to_live()
        self.vplayer.pause()
        t_ref = max(0.0, self.vplayer.position() / 1000 - self.d0)
        mode = self.clip_mode.currentData() if self.result else "original"
        tools, res = self.tools, self.result
        vinfo, vt, sinfo, st = vs.info, vs.track(), ss.info, ss.track()
        fd, out = tempfile.mkstemp(prefix="pitchsync_clip_", suffix=".mp4")
        os.close(fd)
        self._clip_files.append(out)
        self._live_pos_before_clip = self.vplayer.position()

        def job(progress, cancel):
            note = E.render_preview(tools, vinfo, vt, sinfo, st, res, t_ref, 20.0, mode, out,
                                    lambda f: progress(f, "Rendering clip…"), cancel)
            return out, note

        self.clip_worker = Worker(job, self)
        self.clip_worker.progress.connect(lambda f, m: self.prev_status.setText(f"🎯 Rendering an exact 20 s clip… {f * 100:.0f}%"))
        self.clip_worker.done.connect(self._clip_done)
        self.clip_worker.failed.connect(lambda m: (self.prev_status.setText("Clip failed."),
                                                    QMessageBox.critical(self, "Clip failed", m)))
        self.clip_worker.finished.connect(self._refresh_state)
        self.clip_worker.start()
        self._refresh_state()

    def _clip_done(self, payload):
        out, note = payload
        self.aplayer.pause()
        self.preview_mode = "clip"
        self.mode_badge.setText("ACCURATE CLIP")
        self.live_btn.show()
        self.vaudio.setMuted(False)
        self.vaudio.setVolume(1.0)
        self.vplayer.setSource(QUrl.fromLocalFile(out))
        self.vplayer.play()
        label = self.clip_mode.currentText() if self.result else "Original 4K audio"
        self.prev_status.setText(f"Playing the sample-accurate clip ({label}). {note}  "
                                 "This is exactly how the export will sound.")

    def _back_to_live(self):
        vs = self.video_slot()
        if not vs:
            return
        self.vplayer.stop()
        self.preview_mode = "live"
        self.mode_badge.setText("LIVE")
        self.live_btn.hide()
        self._pending_seek = self._live_pos_before_clip
        self.vplayer.setSource(QUrl.fromLocalFile(vs.info.path))
        self.prev_status.setText("Back to the live preview.")

    # ---------------- window-level drag & drop -----------------
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        files = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if len(files) >= 2:
            self.slotA.load(files[0])
            self.slotB.load(files[1])
        elif files:
            (self.slotA if not self.slotA.info else self.slotB).load(files[0])

    def closeEvent(self, e):
        self._save_settings()
        for w in (self.worker, self.clip_worker):
            if w and w.isRunning():
                w.cancel()
                w.wait(5000)
        self.vplayer.stop()
        self.aplayer.stop()
        for f in self._clip_files:
            try:
                os.remove(f)
            except OSError:
                pass
        super().closeEvent(e)


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("KLDY.PitchSync")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(E.APP_NAME)
    app.setOrganizationName(E.AUTHOR)
    app.setStyle("Fusion")
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(BG))
    pal.setColor(QPalette.ColorRole.WindowText, QColor("#e8f1ec"))
    pal.setColor(QPalette.ColorRole.Base, QColor("#0b120f"))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor("#0f1814"))
    pal.setColor(QPalette.ColorRole.Text, QColor("#e8f1ec"))
    pal.setColor(QPalette.ColorRole.Button, QColor("#1c2a23"))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor("#e8f1ec"))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(GREEN_D))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#0b120f"))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#e8f1ec"))
    app.setPalette(pal)
    app.setStyleSheet(QSS)
    ico = resource("pitchsync.ico")
    if os.path.exists(ico):
        app.setWindowIcon(QIcon(ico))
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
