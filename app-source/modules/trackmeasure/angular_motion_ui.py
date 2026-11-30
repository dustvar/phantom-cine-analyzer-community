"""Set an image annulus, inspect its angular brightness over time and measure streaks."""

from concurrent.futures import CancelledError
from copy import deepcopy
from dataclasses import dataclass
from math import hypot, isfinite
from pathlib import Path
import csv
import os
import tempfile
import threading
from time import monotonic

import numpy as np
from PySide6.QtCore import QPointF, QSignalBlocker, QThread, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSlider,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from angular_motion import Annulus, MAX_SAMPLES, measure_rotation, overview_step, scan_annulus
from angular_motion_chart import ACCENTS, AngularChart, duration_text
from angular_motion_timeline import AngularTimeline
from camera_comparator_ui import ImageView
from event_cine_source import EventCineSource
from event_finder_ui_worker import RecordingWorker


def default_angular_settings():
    return dict(
        path="",
        position=0,
        first=0,
        last=None,
        ring=None,
        sampling="overview",
        measurements=[],
        analyzed=False,
        repeat=False,
        stretch=True,
    )


def validate_angular_settings(state):
    if not isinstance(state, dict):
        raise ValueError("Invalid Angular Motion settings.")
    v = {k: deepcopy(state.get(k, default)) for k, default in default_angular_settings().items()}

    def index(n):
        return type(n) is int and 0 <= n < 2**31

    def number(n):
        return type(n) in (int, float) and isfinite(n)

    if not isinstance(v["path"], str) or not index(v["position"]) or not index(v["first"]):
        raise ValueError("Invalid Angular Motion source or frame.")
    if v["last"] is not None and (not index(v["last"]) or v["last"] < v["first"]):
        raise ValueError("Invalid Angular Motion frame range.")
    if v["sampling"] not in ("overview", "all") or type(v["analyzed"]) is not bool:
        raise ValueError("Invalid Angular Motion sampling setting.")
    if type(v["stretch"]) is not bool:
        raise ValueError("Invalid preview contrast setting.")
    if type(v["repeat"]) is not bool:
        raise ValueError("Invalid angular repetition setting.")
    ring = v["ring"]
    if ring is not None:
        if (
            not isinstance(ring, (list, tuple))
            or len(ring) != 4
            or not all(number(n) for n in ring)
            or min(ring) < 0
            or ring[2] >= ring[3]
        ):
            raise ValueError("Invalid Angular Motion ring.")
        v["ring"] = list(ring)
    if not isinstance(v["measurements"], list):
        raise ValueError("Invalid angular measurements.")
    for pair in v["measurements"]:
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or not all(
                isinstance(p, (list, tuple))
                and len(p) == 2
                and index(p[0])
                and number(p[1])
                and 0 <= p[1] <= 720
                for p in pair
            )
            or pair[0][0] == pair[1][0]
        ):
            raise ValueError("Invalid angular measurement endpoints.")
    return v


def _stretch_preview(raw, black, white):
    # Estimate the visible range on high-bit-depth samples before quantizing the
    # display. A gain cap avoids blowing up read noise in nearly dark frames.
    stride = max(1, int(np.ceil(np.sqrt(raw.size / 65536))))
    sample = raw[::stride, ::stride]
    low, high = np.percentile(sample, (0.5, 99.7))
    dynamic = max(white - black, 1.0e-6)
    if high - low <= dynamic * 0.002:
        low, high = black, white
    else:
        low = max(black, low)
        high = max(high, low + dynamic / 12)
    return np.ascontiguousarray(
        np.clip((raw.astype(np.float32) - low) * (255 / max(high - low, 1.0e-6)), 0, 255).astype(np.uint8)
    )


class RingPreviewSource(EventCineSource):
    def preview(self, index):
        self._check_index(index)
        raw = self._gray(index)
        md = self.reader.metadata
        black = float(md.BlackLevel or 0) if self._mono else 0.0
        white = float(md.WhiteLevel or (2**md.RealBPP - 1)) if self._mono else 1.0
        return _stretch_preview(raw, black, white)


@dataclass(frozen=True)
class PreviewRequest:
    path: str

    def open(self):
        return RingPreviewSource(self.path)


class RingView(ImageView):
    ringEdited = Signal(object)

    def __init__(self):
        super().__init__()
        self.setAccessibleName("Angular Motion source and ring")
        self.message = "Open a Cine to place the sampling ring."
        self.ring = self.handle = None
        self.setMouseTracking(True)
        self.setToolTip(
            "Click the center of the circular path. Drag a ring boundary to change its radius."
        )

    def set_gray(self, array):
        self.image = QImage(
            array.data, array.shape[1], array.shape[0], array.strides[0], QImage.Format_Grayscale8
        ).copy()
        self.update()

    def _source_xy(self, pos):
        r = self.image_rect()
        return (
            (pos.x() - r.x()) * self.image.width() / r.width() - 0.5,
            (pos.y() - r.y()) * self.image.height() / r.height() - 0.5,
        )

    def _target(self, pos):
        if not self.ring or not self.image or not self.image_rect().contains(pos):
            return None
        x, y = self._source_xy(pos)
        cx, cy, inner, outer = self.ring
        d = hypot(x - cx, y - cy)
        edge = 8 * self.image.width() / self.image_rect().width()
        if min(abs(d - inner), abs(d - outer)) <= edge and d > edge:
            return 2 if abs(d - inner) < abs(d - outer) else 3
        return 0

    def _place(self, pos):
        x, y = self._source_xy(pos)
        w, h = self.image.width(), self.image.height()
        cx, cy, ri, ro = self.ring
        if self.handle == 0:
            cx, cy = round(min(w - 1, max(0, x)), 1), round(min(h - 1, max(0, y)), 1)
        else:
            radius = round(hypot(x - cx, y - cy), 1)
            if self.handle == 2:
                ri = min(ro - 0.1, max(0, radius))
            else:
                ro = min(hypot(w, h), max(ri + 0.1, radius))
        return [cx, cy, ri, ro]

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.handle = self._target(event.position())
            if self.handle is not None:
                self.ring = self._place(event.position())
                self.update()

    def mouseMoveEvent(self, event):
        if self.handle is not None:
            self.ring = self._place(event.position())
            self.update()
        else:
            which = self._target(event.position())
            self.setCursor(Qt.SizeAllCursor if which in (2, 3) else Qt.CrossCursor)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.handle is not None:
            self.ring = self._place(event.position())
            self.handle = None
            self.ringEdited.emit(self.ring[:])
            self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.image is None or self.ring is None:
            return
        r = self.image_rect()
        scale = r.width() / self.image.width()
        cx, cy, inner, outer = self.ring
        center = QPointF(r.x() + (cx + 0.5) * scale, r.y() + (cy + 0.5) * scale)
        inner, outer = inner * scale, outer * scale
        p = QPainter(self)
        p.setClipRect(r)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.setFillRule(Qt.OddEvenFill)
        for radius in (outer, inner):
            path.addEllipse(center, radius, radius)
        p.fillPath(path, QBrush(QColor(135, 213, 185, 24)))
        for color, width in ((QColor("#172324"), 3.2), (QColor("#94e4c2"), 1.4)):
            p.setPen(QPen(color, width))
            for radius in (inner, outer):
                p.drawEllipse(center, radius, radius)
            p.drawLine(center + QPointF(-5, 0), center + QPointF(5, 0))
            p.drawLine(center + QPointF(0, -5), center + QPointF(0, 5))
        p.setBrush(QColor("#99edcd"))
        p.drawEllipse(center + QPointF(outer, 0), 3.0, 3.0)
        p.drawEllipse(center - QPointF(inner, 0), 3.0, 3.0)


class ScanJob(QThread):
    progress = Signal(int, int)

    def __init__(self, parent, state, last, step):
        super().__init__(parent)
        self.state, self.last, self.step = state, last, step
        self.cancel = threading.Event()
        self.result = self.error = None

    def run(self):
        tick = 0.0

        def report(n, total):
            nonlocal tick
            now = monotonic()
            if now - tick > 0.12 or n == total:
                self.progress.emit(n, total)
                tick = now

        try:
            s = self.state
            self.result = scan_annulus(
                s["path"],
                Annulus(*s["ring"]),
                s["first"],
                self.last,
                self.step,
                cancel=self.cancel,
                progress=report,
            )
        except CancelledError:
            pass
        except Exception as exc:
            self.error = str(exc)


class MapCSVJob(QThread):
    progress = Signal(int, int)

    def __init__(self, parent, path, result):
        super().__init__(parent)
        self.path, self.result = Path(path), result
        self.cancel = threading.Event()
        self.error = None

    def run(self):
        tmp = None
        try:
            r = self.result
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                dir=self.path.parent,
                delete=False,
                prefix=".pca-angular-",
                suffix=".tmp",
            ) as f:
                tmp = Path(f.name)
                csv.writer(f).writerow(
                    ["native_frame", "capture_time_s"] + [f"{a:g}_deg_CW" for a in r.angle_degrees]
                )
                for start in range(0, len(r.indices), 128):
                    if self.cancel.is_set():
                        return
                    stop = min(start + 128, len(r.indices))
                    board = np.column_stack(
                        (
                            r.indices[start:stop] + r.first_native,
                            r.times[start:stop],
                            r.intensity[start:stop],
                        )
                    )
                    np.savetxt(
                        f, board, delimiter=",", fmt=["%d", "%.15g"] + ["%.7g"] * len(r.angle_degrees)
                    )
                    self.progress.emit(stop, len(r.indices))
            if not self.cancel.is_set():
                os.replace(tmp, self.path)
        except Exception as exc:
            self.error = str(exc)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


class AngularMotionPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("angular_motion_workspace")
        self.state = default_angular_settings()
        self.remembered = {}
        self.worker = self.scan = self.export_job = self.info = None
        self.ticket = self.version = 0
        self.preview_pending = self.closing = self.auto_restore = False
        self._build()
        self._refresh_measurements()
        self._controls()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(6)
        header = QHBoxLayout()
        title = QLabel("Angular Motion")
        title.setObjectName("source_heading")
        header.addWidget(title)
        header.addStretch()
        self.source = QComboBox()
        self.source.setAccessibleName("Angular Motion source")
        self.source.setMinimumContentsLength(12)
        self.source.setMaximumWidth(330)
        self.source.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.source.currentIndexChanged.connect(self._source_changed)
        header.addWidget(self.source)
        self.open_button = QPushButton("Open Cine…")
        self.open_button.clicked.connect(self._browse)
        header.addWidget(self.open_button)
        root.addLayout(header)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        root.addWidget(self.splitter, 1)
        left = QWidget()
        l = QVBoxLayout(left)
        l.setContentsMargins(0, 0, 3, 0)
        l.setSpacing(5)
        self.splitter.addWidget(left)
        ring_header = QHBoxLayout()
        ring_header.addWidget(QLabel("Sampling ring"))
        ring_header.addStretch()
        self.contrast = QComboBox()
        self.contrast.setAccessibleName("Source preview contrast")
        self.contrast.addItem("Stretch preview", True)
        self.contrast.addItem("Linear preview", False)
        self.contrast.setToolTip(
            "Stretch the preview to see faint details. Analysis always uses the original recorded brightness."
        )
        self.contrast.currentIndexChanged.connect(self._contrast_changed)
        ring_header.addWidget(self.contrast)
        l.addLayout(ring_header)
        self.view = RingView()
        self.view.ringEdited.connect(self._set_ring)
        l.addWidget(self.view, 1)
        ring_row = QGridLayout()
        ring_row.setHorizontalSpacing(5)
        ring_row.setVerticalSpacing(3)
        self.ring_inputs = []
        for i, label in enumerate(("Center X", "Center Y", "Inner radius", "Outer radius")):
            sb = QDoubleSpinBox()
            sb.setDecimals(1)
            sb.setSingleStep(1)
            sb.setKeyboardTracking(False)
            sb.setAccessibleName(label)
            sb.setToolTip(label + " in source pixels")
            caption = QLabel(label)
            caption.setBuddy(sb)
            row, col = divmod(i, 2)
            ring_row.addWidget(caption, row, col * 2)
            ring_row.addWidget(sb, row, col * 2 + 1)
            sb.valueChanged.connect(self._typed_ring)
            self.ring_inputs.append(sb)
        l.addLayout(ring_row)
        self.ring_note = QLabel("Click the center in the image. Drag either ring to fit the band.")
        self.ring_note.setWordWrap(True)
        l.addWidget(self.ring_note)
        frame_row = QHBoxLayout()
        frame_row.setSpacing(5)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setAccessibleName("Seek source frame")
        self.slider.valueChanged.connect(self.seek)
        frame_row.addWidget(self.slider, 1)
        self.frame = QSpinBox()
        self.frame.setPrefix("Frame ")
        self.frame.setKeyboardTracking(False)
        self.frame.setAccessibleName("Native source frame")
        self.frame.valueChanged.connect(self._native_seek)
        frame_row.addWidget(self.frame)
        l.addLayout(frame_row)

        right = QWidget()
        v = QVBoxLayout(right)
        v.setContentsMargins(3, 0, 0, 0)
        v.setSpacing(5)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([365, 675])
        tools = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.setAccessibleName("Chart interaction")
        for label, data in [
            ("Inspect frame", "seek"),
            ("Measure streak", "measure"),
            ("Select detail range", "detail"),
        ]:
            self.mode.addItem(label, data)
        self.mode.setToolTip(
            "Click to inspect a frame, click two points to measure one streak, or drag a time range for full detail."
        )
        self.mode.currentIndexChanged.connect(self._mode_changed)
        tools.addWidget(self.mode)
        self.wrap = QPushButton("Repeat 360°")
        self.wrap.setCheckable(True)
        self.wrap.setToolTip(
            "Repeat the same angular data above 360° to follow a streak across the seam."
        )
        self.wrap.toggled.connect(self._wrap_changed)
        tools.addWidget(self.wrap)
        self.fit = QToolButton()
        self.fit.setText("Fit")
        self.fit.setToolTip("Show the entire analyzed time range. Scroll over the chart to zoom.")
        self.fit.clicked.connect(lambda: self.chart.reset_zoom())
        tools.addWidget(self.fit)
        tools.addStretch(1)
        self.export = QToolButton()
        self.export.setText("Export")
        self.export.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.export)
        self.export.setMenu(menu)
        menu.addAction("Chart image (PNG)…", lambda: self._export("png"))
        menu.addAction("Brightness map (CSV)…", lambda: self._export("map"))
        self.measure_export = menu.addAction("Measurements (CSV)…", lambda: self._export("rates"))
        tools.addWidget(self.export)
        v.addLayout(tools)
        self.chart = AngularChart()
        v.addWidget(self.chart, 1)
        self.timeline = AngularTimeline(self.chart)
        v.addWidget(self.timeline)
        self.chart.seekFrame.connect(self.seek)
        self.chart.measured.connect(self._measured)
        self.chart.detailRequested.connect(self._detail)
        self.guide = QLabel()
        self.guide.setWordWrap(True)
        v.addWidget(self.guide)
        self.rate_box = QWidget()
        rl = QVBoxLayout(self.rate_box)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(2)
        self.rates = QTableWidget(0, 4)
        self.rates.setHorizontalHeaderLabels(["Streak", "Direction", "Δ time", "Apparent rate"])
        self.rates.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.rates.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.rates.setSelectionMode(QAbstractItemView.SingleSelection)
        self.rates.verticalHeader().hide()
        self.rates.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.rates.setMinimumHeight(52)
        self.rates.setMaximumHeight(102)
        self.rates.setAccessibleName("Measured angular speeds")
        rl.addWidget(self.rates)
        remove = QPushButton("Remove selected")
        remove.clicked.connect(self._remove_measurement)
        rr = QHBoxLayout()
        rr.addStretch()
        rr.addWidget(remove)
        rl.addLayout(rr)
        v.addWidget(self.rate_box)
        self._mode_changed()

        footer = QFrame()
        foot = QGridLayout(footer)
        foot.setContentsMargins(0, 2, 0, 0)
        foot.setHorizontalSpacing(6)
        foot.setVerticalSpacing(3)
        self.first = QSpinBox()
        self.last = QSpinBox()
        for col, (caption, sb) in enumerate((("First frame", self.first), ("Last frame", self.last))):
            sb.setKeyboardTracking(False)
            sb.setAccessibleName(caption)
            lab = QLabel(caption)
            lab.setBuddy(sb)
            foot.addWidget(lab, 0, col * 2)
            foot.addWidget(sb, 0, col * 2 + 1)
            sb.valueChanged.connect(self._range_changed)
        self.sampling = QComboBox()
        self.sampling.setAccessibleName("Frame sampling")
        self.sampling.addItem("Auto overview", "overview")
        self.sampling.addItem("Every frame", "all")
        self.sampling.setToolTip(
            "Auto limits the number of reads on large recordings. Every frame keeps the full temporal detail of your selected range."
        )
        self.sampling.currentIndexChanged.connect(self._sampling_changed)
        foot.addWidget(self.sampling, 0, 4)
        self.full = QPushButton("Full range")
        self.full.clicked.connect(self._full_range)
        foot.addWidget(self.full, 0, 5)
        foot.setColumnStretch(6, 1)
        self.analyze = QPushButton("Analyze range")
        self.analyze.setProperty("primaryAction", True)
        self.analyze.clicked.connect(self._run)
        foot.addWidget(self.analyze, 0, 7)
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self._cancel)
        foot.addWidget(self.cancel, 0, 8)
        self.coverage = QLabel()
        self.coverage.setWordWrap(True)
        foot.addWidget(self.coverage, 1, 0, 1, 9)
        root.addWidget(footer)
        self.progress = QProgressBar()
        self.progress.setMaximumHeight(13)
        self.progress.setTextVisible(False)
        root.addWidget(self.progress)
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.status.setAccessibleName("Angular analysis status")

    def _mode_changed(self, *_):
        mode = self.mode.currentData()
        self.chart.set_mode(mode)
        hints = {
            "seek": "Rising streaks move clockwise, falling streaks counterclockwise. Click to inspect a frame. Scroll to zoom.",
            "measure": "Click two points on one continuous streak. Repeat 360° to measure across the angle boundary.",
            "detail": "Drag across the time interval to analyze every frame there.",
        }
        self.guide.setText(
            hints[mode] + (" The upper turn repeats the same features." if self.wrap.isChecked() else "")
        )
        self.guide.setToolTip(
            "Parallel or crossing streaks show distinct visible brightness features. Sparse frame sampling can make their apparent direction ambiguous."
        )

    def _wrap_changed(self, wrapped):
        self.state["repeat"] = wrapped
        self.chart.set_wrap(wrapped)
        self._mode_changed()

    def settings(self):
        return deepcopy(self.state)

    def set_sources(self, paths, active_path=None, position=None):
        current = self.state["path"]
        choices = list(
            dict.fromkeys(
                str(Path(p).resolve())
                for p in [*paths, *self.remembered, current, active_path]
                if p and Path(p).suffix.lower() == ".cine"
            )
        )
        target = str(Path(active_path).resolve()) if active_path else current
        if target not in choices:
            target = current if current in choices else next(iter(choices), "")
        with QSignalBlocker(self.source):
            self.source.clear()
            for path in choices:
                self.source.addItem(Path(path).name, path)
            self.source.setCurrentIndex(self.source.findData(target))
        if target != current:
            self._switch(target, position)

    def _source_changed(self):
        self._switch(self.source.currentData() or "", None)

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Cine", self.state["path"], "Phantom Cine (*.cine *.CINE)"
        )
        if path:
            self.set_sources([self.source.itemData(k) for k in range(self.source.count())] + [path], path)

    def _switch(self, path, position):
        if self.state["path"]:
            self.remembered[self.state["path"]] = self.settings()
        state = self.remembered.pop(path, default_angular_settings())
        state["path"] = path
        if position is not None:
            state["position"] = max(0, int(position))
        self._replace(state)

    def apply_settings(self, settings):
        s = validate_angular_settings(settings)
        self.remembered.clear()
        with QSignalBlocker(self.source):
            self.source.clear()
            if s["path"]:
                s["path"] = str(Path(s["path"]).resolve())
                self.source.addItem(Path(s["path"]).name, s["path"])
        self._replace(s)

    def _replace(self, state):
        self.version += 1
        if self.scan:
            self.scan.cancel.set()
        self.state = state
        self.auto_restore = state["analyzed"]
        self.mode.setCurrentIndex(0)
        self.wrap.setChecked(state["repeat"])
        with QSignalBlocker(self.contrast):
            self.contrast.setCurrentIndex(0 if state["stretch"] else 1)
        self.info = None
        self.ticket += 1
        self.preview_pending = False
        if self.worker:
            self.worker.submit(self.ticket, None, 0)
        self.view.image = self.view.ring = None
        self.view.message = (
            "Opening Cine…" if state["path"] else "Open a Cine to place the sampling ring."
        )
        self.view.update()
        self.chart.set_map(None)
        self.chart.position = state["position"]
        self.status.clear()
        with QSignalBlocker(self.sampling):
            self.sampling.setCurrentIndex(self.sampling.findData(state["sampling"]))
        self._refresh_measurements()
        self._controls()
        if self.isVisible():
            self._preview()

    def _preview(self):
        if self.closing or not self.state["path"]:
            return
        if self.worker is None:
            self.worker = RecordingWorker(self)
            self.worker.previewReady.connect(self._preview_ready)
            self.worker.failed.connect(self._preview_failed)
            self.worker.start()
        self.ticket += 1
        self.preview_pending = True
        path = self.state["path"]
        source = PreviewRequest(path) if self.state["stretch"] else path
        self.worker.submit(self.ticket, source, self.state["position"])

    def _contrast_changed(self):
        self.state["stretch"] = self.contrast.currentData()
        self._preview()

    def _preview_ready(self, ticket, info, index, pixels):
        if self.closing or ticket != self.ticket:
            return
        first_load = self.info is None
        self.preview_pending = False
        self.info = info
        self.state["position"] = index
        self.view.set_gray(pixels)
        if first_load:
            if self.state["ring"] is None:
                dim = min(info.width, info.height)
                self.state["ring"] = [
                    (info.width - 1) / 2,
                    (info.height - 1) / 2,
                    round(dim * 0.23, 1),
                    round(dim * 0.4, 1),
                ]
            for i, sb in enumerate(self.ring_inputs):
                upper = [
                    info.width - 1,
                    info.height - 1,
                    hypot(info.width, info.height),
                    hypot(info.width, info.height),
                ][i]
                with QSignalBlocker(sb):
                    sb.setRange(0, upper)
            self._sync_ring()
            self._sync_bounds()
        self._sync_frame()
        self._controls()
        if self.auto_restore and not self.scan and self.isVisible():
            self.auto_restore = False
            step, count = self._sampling_info()
            if 2 <= count <= 8192 and count * info.width * info.height * 2 <= 1024**3:
                self._run()
            else:
                self.status.setText("Saved setup restored. Click Analyze range to rebuild the chart.")

    def _preview_failed(self, ticket, message, _invalidated):
        if ticket == self.ticket and not self.closing:
            self.preview_pending = False
            self.info = None
            self.view.image = None
            self.view.message = message
            self.view.update()
            self.status.setText(message)
            self._controls()

    def _sync_ring(self):
        self.view.ring = self.state["ring"][:]
        self.view.update()
        for sb, value in zip(self.ring_inputs, self.view.ring):
            with QSignalBlocker(sb):
                sb.setValue(value)

    def _typed_ring(self, *args):
        if self.info is None:
            return
        ring = [s.value() for s in self.ring_inputs]
        if ring[2] >= ring[3]:
            if self.sender() is self.ring_inputs[2]:
                ring[2] = max(0, ring[3] - 0.1)
            else:
                ring[3] = min(hypot(self.info.width, self.info.height), ring[2] + 0.1)
        self._set_ring(ring)

    def _set_ring(self, ring):
        if self.state["ring"] == ring:
            return
        self.state["ring"] = ring[:]
        self.state["measurements"] = []
        self._sync_ring()
        self._invalidate()

    def _native_seek(self, native):
        if self.info:
            self.seek(native - self.info.first)

    def seek(self, i):
        if self.info is None or self.closing:
            return
        self.state["position"] = min(self.info.count - 1, max(0, int(i)))
        self._sync_frame()
        self._preview()

    def _sync_frame(self):
        i = self.state["position"]
        info = self.info
        with QSignalBlocker(self.slider), QSignalBlocker(self.frame):
            self.slider.setRange(0, info.count - 1)
            self.slider.setValue(i)
            self.frame.setRange(info.first, info.first + info.count - 1)
            self.frame.setValue(info.first + i)
        self.chart.position = i
        if self.chart.result is not None and self.chart.view_domain is not None:
            seconds = self.chart.sample_time(i)
            left, right = self.chart.view_domain
            if seconds is not None and not left <= seconds <= right:
                self.chart.center_view(seconds, right - left)
        self.chart.update()

    def _sync_bounds(self):
        n = self.info.count - 1
        start = self.info.first
        self.state["first"] = min(n, self.state["first"])
        if self.state["last"] is not None:
            self.state["last"] = min(n, self.state["last"])
        for sb, index in ((self.first, self.state["first"]), (self.last, self._last())):
            with QSignalBlocker(sb):
                sb.setRange(start, start + n)
                sb.setValue(start + index)

    def _last(self):
        last = self.state["last"]
        return self.info.count - 1 if last is None else last

    def _range_changed(self):
        if self.info is None:
            return
        a = self.first.value() - self.info.first
        b = self.last.value() - self.info.first
        if a > b:
            if self.sender() is self.first:
                b = a
            else:
                a = b
        self.state.update(first=a, last=b)
        self._sync_bounds()
        self._invalidate()

    def _full_range(self):
        self.state.update(first=0, last=None, sampling="overview")
        with QSignalBlocker(self.sampling):
            self.sampling.setCurrentIndex(0)
        self._sync_bounds()
        self._invalidate()

    def _sampling_changed(self):
        self.state["sampling"] = self.sampling.currentData()
        self._invalidate()

    def _sampling_info(self):
        first = self.state["first"]
        last = self._last()
        step = (
            overview_step(first, last, width=self.info.width, height=self.info.height)
            if self.state["sampling"] == "overview"
            else 1
        )
        return step, 1 + (last - first + step - 1) // step

    def _invalidate(self):
        if self.scan:
            self.scan.cancel.set()
        self.version += 1
        self.state["analyzed"] = False
        self.auto_restore = False
        self.chart.set_map(None)
        self._refresh_measurements()
        self.status.clear()
        self._controls()

    def _detail(self, first, last):
        if last - first + 1 > MAX_SAMPLES:
            self.status.setText(
                f"Select a narrower range for every-frame detail (up to {MAX_SAMPLES:,} frames)."
            )
            return
        self.state.update(first=first, last=last, sampling="all")
        with QSignalBlocker(self.sampling):
            self.sampling.setCurrentIndex(self.sampling.findData("all"))
        self._sync_bounds()
        self.mode.setCurrentIndex(0)
        self._invalidate()
        self._run()

    def _run(self):
        if self.info is None or self.scan or self.export_job:
            return
        step, count = self._sampling_info()
        if not 2 <= count <= MAX_SAMPLES:
            return
        self.scan = ScanJob(self, self.settings(), self._last(), step)
        self.scan.version = self.version
        self.scan.progress.connect(self._progress)
        self.scan.finished.connect(self._scanned)
        self.status.setText("Reading the selected ring…")
        self.progress.setRange(0, count)
        self.progress.setValue(0)
        self._controls()
        self.scan.start()

    def _progress(self, n, total):
        if self.sender() in (self.scan, self.export_job):
            self.progress.setRange(0, total)
            self.progress.setValue(n)

    def _scanned(self):
        job = self.scan
        self.scan = None
        if not self.closing and job.version == self.version:
            if job.result is not None and not job.cancel.is_set():
                self.state["analyzed"] = True
                self.chart.set_map(job.result, self.state["measurements"])
                self.chart.position = self.state["position"]
                self.status.setText(
                    f"Analyzed {len(job.result.indices):,} frames · {job.result.time_source}. {job.result.warning}".strip()
                )
            else:
                self.status.setText(job.error or "Analysis canceled.")
            self._refresh_measurements()
        job.deleteLater()
        self._controls()
        if self.auto_restore and self.info and self.isVisible():
            self._preview()

    def _measured(self, pair):
        self.state["measurements"].append(pair)
        self._refresh_measurements()
        self.rates.selectRow(self.rates.rowCount() - 1)
        self.status.setText("Streak measured. Click two more points to measure another streak.")

    def _remove_measurement(self):
        row = self.rates.currentRow()
        if row >= 0:
            index = self.rates.item(row, 0).data(Qt.UserRole)
            del self.state["measurements"][index]
            self._refresh_measurements()

    def _rate_rows(self):
        if self.chart.result is None:
            return
        for n, (a, b) in enumerate(self.state["measurements"]):
            ta, tb = self.chart.sample_time(a[0]), self.chart.sample_time(b[0])
            if ta is None or tb is None or ta == tb:
                continue
            rate = measure_rotation(ta, a[1], tb, b[1])
            direction = "CW" if rate > 0 else "CCW" if rate < 0 else "Still"
            yield n, a, b, ta, tb, rate, direction

    def _refresh_measurements(self):
        self.chart.lines = self.state["measurements"][:]
        self.chart.update()
        self.rates.setRowCount(0)
        for n, _a, _b, ta, tb, rate, direction in self._rate_rows():
            row = self.rates.rowCount()
            self.rates.insertRow(row)
            for col, text in enumerate(
                (str(n + 1), direction, duration_text(abs(tb - ta)), f"{rate:+.4g} rev/s")
            ):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, n)
                item.setForeground(QColor(ACCENTS[n % len(ACCENTS)]))
                self.rates.setItem(row, col, item)
        self.rate_box.setVisible(self.rates.rowCount() > 0)
        self.measure_export.setEnabled(self.rates.rowCount() > 0)

    def _controls(self):
        ready = self.info is not None
        running = self.scan is not None or self.export_job is not None
        for w in (*self.ring_inputs, self.view, self.first, self.last, self.full, self.sampling):
            w.setEnabled(ready and not running)
        self.source.setEnabled(not running and self.source.count() > 0)
        self.open_button.setEnabled(not running)
        self.contrast.setEnabled(ready)
        self.slider.setEnabled(ready)
        self.frame.setEnabled(ready)
        mapped = self.chart.result is not None and not running
        for w in (self.mode, self.wrap, self.fit, self.export, self.chart):
            w.setEnabled(mapped)
        count = 0
        if ready:
            step, count = self._sampling_info()
            label = (
                f"Every frame · {count:,} frames"
                if step == 1
                else f"Every {step:,} frames · {count:,} samples · Select a detail range to resolve faster changes."
            )
            if count > MAX_SAMPLES:
                label = f"Every-frame detail supports {MAX_SAMPLES:,} frames per range. Narrow the range or choose Auto overview."
            self.coverage.setText(label)
        else:
            self.coverage.clear()
        self.analyze.setEnabled(ready and not running and 2 <= count <= MAX_SAMPLES)
        self.cancel.setVisible(running)
        self.progress.setVisible(running)

    def _cancel(self):
        for job in (self.scan, self.export_job):
            if job:
                job.cancel.set()
        self.status.setText("Canceling…")

    def _export(self, kind):
        if self.chart.result is None:
            return
        png = kind == "png"
        base = Path(self.state["path"])
        suffix = ".png" if png else ".csv"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save angular " + ("chart" if png else "data"),
            str(base.with_name(base.stem + "-angular-" + kind + suffix)),
            "PNG image (*.png)" if png else "CSV data (*.csv)",
        )
        if not path:
            return
        dest = Path(path)
        if dest.suffix.lower() != suffix:
            dest = Path(str(dest) + suffix)
            if dest.exists():
                self.status.setText(
                    "Choose the existing filename with its extension to confirm replacement."
                )
                return
        if dest.resolve() == base.resolve():
            self.status.setText("Choose a separate destination for the export.")
            return
        if kind == "map":
            self.export_job = MapCSVJob(self, dest, self.chart.result)
            self.export_job.progress.connect(self._progress)
            self.export_job.finished.connect(self._export_done)
            self.progress.setValue(0)
            self._controls()
            self.export_job.start()
            return
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=dest.parent,
                prefix=".pca-angular-",
                suffix=suffix,
                delete=False,
                mode="w",
                encoding="utf8",
                newline="",
            ) as f:
                tmp = Path(f.name)
                if not png:
                    writer = csv.writer(f)
                    writer.writerow(
                        [
                            "streak",
                            "first_native_frame",
                            "first_angle_deg",
                            "second_native_frame",
                            "second_angle_deg",
                            "delta_time_s",
                            "apparent_clockwise_rev_per_s",
                        ]
                    )
                    for n, a, b, ta, tb, rate, _ in self._rate_rows():
                        writer.writerow(
                            [
                                n + 1,
                                a[0] + self.info.first,
                                a[1],
                                b[0] + self.info.first,
                                b[1],
                                tb - ta,
                                rate,
                            ]
                        )
            if png and not self.chart.grab().save(str(tmp), "PNG"):
                raise OSError("Could not write the chart image.")
            os.replace(tmp, dest)
            self.status.setText(f"Saved {dest.name}")
        except OSError as exc:
            self.status.setText(str(exc))
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    def _export_done(self):
        job = self.export_job
        self.export_job = None
        if not self.closing:
            self.status.setText(
                job.error or ("Export canceled." if job.cancel.is_set() else f"Saved {job.path.name}")
            )
        job.deleteLater()
        self._controls()

    def busy(self):
        return (
            self.preview_pending
            or self.scan is not None
            or self.export_job is not None
            or (self.closing and self.worker is not None and self.worker.isRunning())
        )

    def pause(self):
        """The workspace shows still frames and has no playback timer."""

    def shutdown(self):
        self.closing = True
        self.version += 1
        self.preview_pending = False
        for job in (self.scan, self.export_job):
            if job:
                job.cancel.set()
        if self.worker is not None:
            self.worker.stop()
            if self.worker.isRunning():
                return False
            self.worker.deleteLater()
            self.worker = None
        return not self.busy()

    def showEvent(self, event):
        super().showEvent(event)
        self.closing = False
        if self.worker and self.worker.stopping and not self.worker.isRunning():
            self.worker.deleteLater()
            self.worker = None
        if self.info is None or self.auto_restore:
            self._preview()
