"""Project brightness in a selected image region and compare motion over time."""

from concurrent.futures import CancelledError
from copy import deepcopy
from dataclasses import dataclass
from math import ceil, floor, isfinite
from pathlib import Path
import csv
import os
import tempfile
import threading
from time import monotonic

import numpy as np
from PySide6.QtCore import QSignalBlocker, QThread, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from angular_motion import (
    MAX_SAMPLES,
    default_region,
    measure_rotation,
    overview_step,
    scan_region,
    validate_region,
)
from angular_motion_chart import ACCENTS, AngularChart, DirectionChart, duration_text
from angular_motion_layout import MotionPanes
from angular_motion_regions import HINTS, RegionView
from angular_motion_timeline import AngularTimeline
from angular_motion_transport import AngularTransport
from motion_streaks import extract_streaks
from event_cine_source import EventCineSource
from event_finder_ui_worker import RecordingWorker


def default_angular_settings():
    return dict(
        path="",
        position=0,
        first=0,
        last=None,
        ring=None,
        region=None,
        follow_reference=None,
        follow_denoise=True,
        projection="rotation",
        sampling="overview",
        measurements=[],
        linear_measurements={"x": [], "y": []},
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
    if v["projection"] not in ("rotation", "x", "y", "xy"):
        raise ValueError("Invalid brightness projection.")
    if v["region"] is not None:
        region = validate_region(v["region"])
        if region["shape"] == "annulus":
            v["ring"], v["region"] = region["geometry"], None
        else:
            v["ring"], v["region"] = None, region
    if v["follow_reference"] is not None and (
        not index(v["follow_reference"]) or not v["path"] or v["ring"] is None
    ):
        raise ValueError("An annulus lock needs a reference frame and a ring.")
    if type(v["follow_denoise"]) is not bool:
        raise ValueError("Invalid annulus averaging setting.")
    if not isinstance(v["linear_measurements"], dict) or set(v["linear_measurements"]) != {"x", "y"}:
        raise ValueError("Invalid X/Y measurements.")
    for axis, pairs in dict(rotation=v["measurements"], **v["linear_measurements"]).items():
        low, high = 0, 720 if axis == "rotation" else float("inf")
        if axis != "rotation" and v["follow_reference"] is not None:
            center = v["ring"][0 if axis == "x" else 1]
            outer = v["ring"][3]
            low, high = ceil(center - outer) - 0.5, floor(center + outer) + 0.5
        if not isinstance(pairs, list):
            raise ValueError("Invalid streak measurements.")
        for pair in pairs:
            if (
                not isinstance(pair, (list, tuple))
                or len(pair) != 2
                or not all(
                    isinstance(p, (list, tuple))
                    and len(p) == 2
                    and index(p[0])
                    and number(p[1])
                    and low <= p[1] <= high
                    for p in pair
                )
                or pair[0][0] == pair[1][0]
            ):
                raise ValueError("Invalid streak measurement endpoints.")
    return v


def selected_region(state):
    if state["region"] is not None:
        return state["region"]
    if state["ring"] is not None:
        return {"shape": "annulus", "geometry": state["ring"]}
    return None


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


class ScanJob(QThread):
    progress = Signal(int, int)
    building_lines = Signal()

    def __init__(self, parent, state, last, step):
        super().__init__(parent)
        self.state, self.last, self.step = state, last, step
        self.cancel = threading.Event()
        self.result = self.streaks = self.error = None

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
            maps = scan_region(
                s["path"],
                selected_region(s),
                s["projection"],
                s["first"],
                self.last,
                self.step,
                follow_reference=s["follow_reference"],
                follow_denoise=s["follow_denoise"],
                cancel=self.cancel,
                progress=report,
            )
            self.building_lines.emit()
            self.streaks = {axis: extract_streaks(m, cancel=self.cancel) for axis, m in maps.items()}
            self.result = maps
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
            maps = self.result
            first_map = next(iter(maps.values()))
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                dir=self.path.parent,
                delete=False,
                prefix=".pca-angular-",
                suffix=".tmp",
            ) as f:
                headings = ["native_frame", "capture_time_s"]
                if first_map.centers is not None:
                    headings.extend(("annulus_center_x_px", "annulus_center_y_px"))
                for axis, m in maps.items():
                    suffix = "deg_CW" if axis == "rotation" else axis + "_px"
                    headings.extend(f"{coord:g}_{suffix}" for coord in m.coordinates)
                tmp = Path(f.name)
                csv.writer(f).writerow(headings)
                for start in range(0, len(first_map.indices), 128):
                    if self.cancel.is_set():
                        return
                    stop = min(start + 128, len(first_map.indices))
                    block = slice(start, stop)
                    board = np.column_stack(
                        [
                            first_map.indices[block] + first_map.first_native,
                            first_map.times[block],
                            *([first_map.centers[block]] if first_map.centers is not None else []),
                            *(m.intensity[block] for m in maps.values()),
                        ]
                    )
                    np.savetxt(f, board, delimiter=",", fmt=["%d", "%.15g"] + ["%.7g"] * (board.shape[1] - 2))
                    self.progress.emit(stop, len(first_map.indices))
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
        self.maps = {}
        self._displayed_index = None
        self._follow_cursor = True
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

        self.panes = MotionPanes()
        root.addWidget(self.panes, 1)
        preview = self.panes.preview
        playback = self.panes.playback
        selectors = QGridLayout()
        selectors.setSpacing(4)
        self.shape = QComboBox()
        self.shape.setAccessibleName("Sampling shape")
        for name in ("Annulus", "Circle", "Square", "Rectangle", "Freehand"):
            self.shape.addItem(name, name.lower())
        self.shape.currentIndexChanged.connect(self._shape_changed)
        self.projection = QComboBox()
        self.projection.setAccessibleName("Brightness projection")
        for label, key in (
            ("Rotation", "rotation"),
            ("Horizontal (X)", "x"),
            ("Vertical (Y)", "y"),
            ("X and Y", "xy"),
        ):
            self.projection.addItem(label, key)
        self.projection.setToolTip(
            "Average brightness by angle, by pixel column, or by pixel row inside the selected region."
        )
        self.projection.currentIndexChanged.connect(self._projection_changed)
        for row, (label, field) in enumerate((("Shape", self.shape), ("Measure", self.projection))):
            caption = QLabel(label)
            caption.setBuddy(field)
            selectors.addWidget(caption, row, 0)
            selectors.addWidget(field, row, 1)
        selectors.setColumnStretch(1, 1)
        preview.addLayout(selectors)

        follow_row = QHBoxLayout()
        self.follow = QCheckBox("Follow annulus")
        self.follow.setToolTip(
            "Pin the ring to this frame and follow the surrounding hardware during analysis. "
            "The radii stay fixed. X and Y are measured in reference-frame coordinates."
        )
        self.follow.toggled.connect(self._follow_changed)
        follow_row.addWidget(self.follow)
        follow_row.addStretch()
        self.reference_button = QToolButton()
        self.reference_button.setAccessibleName("Annulus reference frame")
        self.reference_button.setToolTip("Return to the reference frame to edit the ring.")
        self.reference_button.setPopupMode(QToolButton.MenuButtonPopup)
        self.reference_button.clicked.connect(self._go_to_reference)
        reference_menu = QMenu(self.reference_button)
        self.repin_action = reference_menu.addAction("Use displayed frame as reference", self._repin)
        self.denoise_action = reference_menu.addAction("Average nearby frames")
        self.denoise_action.setCheckable(True)
        self.denoise_action.setChecked(True)
        self.denoise_action.setToolTip(
            "Locate the ring using a centered average of up to 25 source frames. Brightness is "
            "measured on each original frame. Turn this off when the housing moves rapidly."
        )
        reference_menu.setToolTipsVisible(True)
        self.denoise_action.toggled.connect(self._denoise_changed)
        self.reference_button.setMenu(reference_menu)
        follow_row.addWidget(self.reference_button)
        preview.addLayout(follow_row)

        self.view = RegionView()
        self.view.setMinimumSize(120, 100)
        self.view.regionEdited.connect(self._set_region)
        self.contrast = QComboBox()
        self.contrast.setAccessibleName("Source preview contrast")
        self.contrast.addItem("Stretch preview", True)
        self.contrast.addItem("Linear preview", False)
        self.contrast.setToolTip(
            "Change the source preview brightness. The maps use the recorded pixel values."
        )
        self.contrast.currentIndexChanged.connect(self._contrast_changed)
        self.region_help = QToolButton()
        self.region_help.setText("?")
        self.region_help.setAccessibleName("How to edit the region")
        self.region_help.clicked.connect(
            lambda: QToolTip.showText(
                self.region_help.mapToGlobal(self.region_help.rect().bottomLeft()),
                self.region_help.toolTip(),
                self.region_help,
            )
        )
        preview_row = QHBoxLayout()
        preview_row.addWidget(self.contrast, 1)
        preview_row.addWidget(self.region_help)
        preview.addWidget(self.view, 1)
        self.transport = AngularTransport(preview_busy=lambda: self.preview_pending)
        self.transport.seekRequested.connect(self.seek)
        self.slider, self.frame = self.transport.slider, self.transport.frame
        playback.addWidget(self.transport)
        playback.addLayout(preview_row)
        self.range_button = QToolButton()
        self.range_button.setText("Frame range")
        self.range_button.setCheckable(True)
        self.range_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.range_button.setArrowType(Qt.RightArrow)
        self.analyze = QPushButton("Analyze")
        self.analyze.setToolTip("Analyze the selected frame range using this shape and projection.")
        self.analyze.setProperty("primaryAction", True)
        self.analyze.clicked.connect(self._run)
        actions = QHBoxLayout()
        actions.addWidget(self.range_button)
        actions.addStretch()
        actions.addWidget(self.analyze)
        playback.addLayout(actions)
        self.range_fields = QWidget()
        fields = QGridLayout(self.range_fields)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(3)
        self.first, self.last = QSpinBox(), QSpinBox()
        for row, (label, sb) in enumerate((("First frame", self.first), ("Last frame", self.last))):
            sb.setKeyboardTracking(False)
            sb.setAccessibleName(label)
            caption = QLabel(label)
            caption.setBuddy(sb)
            fields.addWidget(caption, row, 0)
            fields.addWidget(sb, row, 1)
            sb.valueChanged.connect(self._range_changed)
        self.sampling = QComboBox()
        self.sampling.setAccessibleName("Frame sampling")
        self.sampling.addItem("Auto overview", "overview")
        self.sampling.addItem("Every frame", "all")
        self.sampling.setToolTip(
            "Auto bounds the scan on large files. Every frame preserves the selected interval's full temporal detail."
        )
        self.sampling.currentIndexChanged.connect(self._sampling_changed)
        self.full = QPushButton("Full range")
        self.full.clicked.connect(self._full_range)
        fields.addWidget(self.full, 2, 0)
        fields.addWidget(self.sampling, 2, 1)
        playback.addWidget(self.range_fields)
        self.range_fields.hide()
        self.range_button.toggled.connect(self._show_range)

        v = self.panes.brightness
        tools = QHBoxLayout()
        tools.setSpacing(4)
        tools.addWidget(QLabel("Brightness"))
        tools.addStretch()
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
        self.wrap = QToolButton()
        self.wrap.setText("Repeat 360°")
        self.wrap.setCheckable(True)
        self.wrap.setToolTip("Repeat the same angular data above 360° to follow a streak across the seam.")
        self.wrap.toggled.connect(self._wrap_changed)
        tools.addWidget(self.wrap)
        self.fit = QToolButton()
        self.fit.setText("Fit")
        self.fit.setToolTip("Show the entire analyzed time range in both charts.")
        self.fit.clicked.connect(lambda: self.chart.reset_zoom())
        tools.addWidget(self.fit)
        self.export = QToolButton()
        self.export.setText("Export")
        self.export.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.export)
        self.export.setMenu(menu)
        menu.addAction("Brightness chart (PNG)…", lambda: self._export("png"))
        menu.addAction("Direction chart (PNG)…", lambda: self._export("direction"))
        menu.addAction("Brightness map (CSV)…", lambda: self._export("map"))
        self.measure_export = menu.addAction("Measurements (CSV)…", lambda: self._export("rates"))
        header.addWidget(self.export)
        v.addLayout(tools)
        self.chart = AngularChart()
        v.addWidget(self.chart, 1)
        self.chart.seekFrame.connect(self._inspect_frame)
        self.chart.measuredAxis.connect(self._measured)
        self.chart.detailRequested.connect(self._detail)
        self.guide = QLabel()
        self.guide.setWordWrap(True)
        playback.addWidget(self.guide)
        playback.addStretch(1)

        lower = self.panes.direction
        lower_tools = QHBoxLayout()
        lower_tools.addWidget(QLabel("Streak direction"))
        lower_tools.addStretch()
        self.direction_fit = QToolButton()
        self.direction_fit.setText("Fit")
        self.direction_fit.setToolTip("Show the entire analyzed time range in both charts.")
        self.direction_fit.clicked.connect(lambda: self.direction_chart.reset_zoom())
        lower_tools.addWidget(self.direction_fit)
        lower.addLayout(lower_tools)
        self.direction_chart = DirectionChart(time_view=self.chart.time_view)
        lower.addWidget(self.direction_chart, 1)
        self.timeline = AngularTimeline(self.chart, "Brightness", joined="below")
        self.direction_timeline = AngularTimeline(self.direction_chart, "Direction", joined="above")
        self.panes.set_navigators(self.timeline, self.direction_timeline)
        self.direction_chart.seekFrame.connect(self._inspect_frame)
        self.rate_button = QToolButton()
        self.rate_button.clicked.connect(self._show_rates)
        header.insertWidget(header.indexOf(self.export), self.rate_button)
        self.rate_box = QDialog(self)
        self.rate_box.setWindowTitle("Streak measurements")
        self.rate_box.resize(480, 250)
        rl = QVBoxLayout(self.rate_box)
        self.rates = QTableWidget(0, 4)
        self.rates.setHorizontalHeaderLabels(["Streak", "Direction", "Δ time", "Apparent rate"])
        self.rates.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.rates.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.rates.setSelectionMode(QAbstractItemView.SingleSelection)
        self.rates.verticalHeader().hide()
        self.rates.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.rates.setAccessibleName("Measured streak speeds")
        rl.addWidget(self.rates, 1)
        remove = QPushButton("Remove selected")
        remove.clicked.connect(self._remove_measurement)
        rr = QHBoxLayout()
        rr.addStretch()
        rr.addWidget(remove)
        rl.addLayout(rr)
        self.coverage = QLabel()
        self.coverage.setWordWrap(True)
        fields.addWidget(self.coverage, 3, 0, 1, 2)
        self.progress = QProgressBar()
        self.progress.setMaximumHeight(12)
        self.progress.setTextVisible(False)
        self.cancel = QToolButton()
        self.cancel.setText("Cancel")
        self.cancel.clicked.connect(self._cancel)
        self.status = QLabel()
        self.status.setWordWrap(True)
        footer = QHBoxLayout()
        footer.addWidget(self.status, 1)
        footer.addWidget(self.progress)
        footer.addWidget(self.cancel)
        root.addLayout(footer)
        self._mode_changed()
        self.status.setAccessibleName("Angular analysis status")

    def _show_range(self, expanded):
        self.range_button.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.range_fields.setVisible(expanded)

    def _show_rates(self):
        self.rate_box.show()
        self.rate_box.raise_()
        self.rate_box.activateWindow()

    def _mode_changed(self, *_):
        mode = self.mode.currentData()
        self.chart.set_mode(mode)
        rotation = self.state["projection"] == "rotation"
        hints = {
            "seek": "Click a chart to inspect a frame. Drag to pan or scroll to zoom both charts.",
            "measure": "Click two points on one streak."
            + (" Repeat 360° to follow it across the seam." if rotation else ""),
            "detail": "Drag across the brightness chart to analyze every frame in that interval.",
        }
        self.guide.setText(hints[mode])
        self.guide.setToolTip(
            "The shaded gaps have no measured data. Sparse frame sampling can make fast motion look slower or reverse its apparent direction."
        )

    def _wrap_changed(self, wrapped):
        self.state["repeat"] = wrapped
        self.chart.set_wrap(wrapped)
        self.direction_chart.set_wrap(wrapped)
        self._mode_changed()

    def _shape_changed(self):
        if self.info:
            self._set_region(default_region(self.shape.currentData(), self.info.width, self.info.height))

    def _projection_changed(self):
        self.state["projection"] = self.projection.currentData()
        self._mode_changed()
        self._invalidate()

    def _follow_changed(self, checked):
        self.transport.pause()
        self.state["follow_reference"] = self._displayed_index if checked else None
        if checked and self._displayed_index is not None and self._displayed_index != self.state["position"]:
            self.seek(self._displayed_index)
        self._invalidate_region()

    def _denoise_changed(self, checked):
        self.state["follow_denoise"] = checked
        self._invalidate_region()

    def _invalidate_region(self):
        self.state["measurements"] = []
        self.state["linear_measurements"] = {"x": [], "y": []}
        self._invalidate()

    def _go_to_reference(self):
        reference = self.state["follow_reference"]
        if reference is not None:
            self.transport.pause()
            self.seek(reference)

    def _repin(self):
        if self._displayed_index is None or self._displayed_index == self.state["follow_reference"]:
            return
        self.transport.pause()
        if self.view.region is not None:
            x, y = self.view.region["geometry"][:2]
            if not (0 <= x <= self.info.width - 1 and 0 <= y <= self.info.height - 1):
                self.status.setText("Choose a reference frame with the center inside the image.")
                return
            self.state["ring"] = list(self.view.region["geometry"])
        self._follow_changed(True)

    def _set_region(self, region):
        if region == selected_region(self.state):
            return
        if region["shape"] == "annulus":
            self.state["ring"], self.state["region"] = region["geometry"], None
        else:
            self.state["ring"], self.state["region"] = None, region
            self.state["follow_reference"] = None
        self._invalidate_region()
        if not region["geometry"]:
            self.status.setText(HINTS[region["shape"]])

    def _sync_region(self):
        region = selected_region(self.state)
        shape = region["shape"] if region else "annulus"
        with QSignalBlocker(self.shape):
            self.shape.setCurrentIndex(self.shape.findData(shape))
        self.region_help.setToolTip(HINTS[shape])
        reference = self.state["follow_reference"]
        with QSignalBlocker(self.follow):
            self.follow.setChecked(reference is not None)
        with QSignalBlocker(self.denoise_action):
            self.denoise_action.setChecked(self.state["follow_denoise"])
        self.follow.setVisible(shape == "annulus")
        self.reference_button.setVisible(reference is not None and self.info is not None)
        if reference is None or self._displayed_index is None:
            self.view.show_region(region)
            return
        index = self._displayed_index
        self.reference_button.setText(f"Ref {reference + self.info.first:,}")
        self.repin_action.setEnabled(index != reference)
        if index == reference:
            self.view.show_region(region, label="Reference frame")
            return
        self.region_help.setToolTip(
            "Return to the reference frame with Ref to edit the annulus. "
            "Use the arrow beside Ref to pin it to the displayed frame."
        )
        motion = next(iter(self.maps.values()), None)
        if motion is None:
            self.view.show_region(None, label="Analyze to follow")
        elif index < motion.indices[0] or index > motion.indices[-1]:
            self.view.show_region(None, label="Outside analyzed range")
        else:
            row = int(np.searchsorted(motion.indices, index))
            if motion.indices[row] != index:
                self.view.show_region(None, label="Unsampled frame")
            elif motion.centers is None or not np.all(np.isfinite(motion.centers[row])):
                self.view.show_region(None, label="Lock lost")
            else:
                x, y = motion.centers[row]
                ring = [float(x), float(y), *region["geometry"][2:]]
                self.view.show_region({"shape": "annulus", "geometry": ring}, label="Following", editable=False)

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
        self.transport.pause()
        self.rate_box.hide()
        self.version += 1
        if self.scan:
            self.scan.cancel.set()
        self.state = state
        self.auto_restore = state["analyzed"]
        self.mode.setCurrentIndex(0)
        with QSignalBlocker(self.projection):
            self.projection.setCurrentIndex(self.projection.findData(state["projection"]))
        self.wrap.setChecked(state["repeat"])
        with QSignalBlocker(self.contrast):
            self.contrast.setCurrentIndex(0 if state["stretch"] else 1)
        self.info = None
        self._displayed_index = None
        self.ticket += 1
        self.preview_pending = False
        if self.worker:
            self.worker.submit(self.ticket, None, 0)
        self.view.image = None
        self.view.message = "Opening Cine…" if state["path"] else "Open a Cine to select a region."
        self.view.update()
        self._clear_maps()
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
        self._displayed_index = index
        self.state["position"] = index
        self.view.set_gray(pixels)
        if first_load:
            if selected_region(self.state) is None:
                self.state["ring"] = default_region("annulus", info.width, info.height)["geometry"]
            self._sync_bounds()
        if first_load or self.state["follow_reference"] is not None:
            self._sync_region()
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
            self._displayed_index = None
            self._sync_region()
            self.transport.pause()
            self.view.image = None
            self.view.message = message
            self.view.update()
            self.status.setText(message)
            self._controls()

    def _inspect_frame(self, index):
        self.transport.pause()
        self._seek(index, follow=False)

    def seek(self, index):
        self._seek(index, follow=True)

    def _seek(self, index, *, follow):
        if self.info is None or self.closing:
            return
        self._follow_cursor = follow
        self.state["position"] = min(self.info.count - 1, max(0, int(index)))
        self._sync_frame()
        self._preview()

    def _sync_frame(self):
        index = self.state["position"]
        self.transport.sync(index, self.info.count, self.info.first)
        self.chart.position = index
        if self._follow_cursor and self.chart.result is not None and self.chart.view_domain is not None:
            seconds = self.chart.sample_time(index)
            left, right = self.chart.view_domain
            if seconds is not None and not left <= seconds <= right:
                self.chart.center_view(seconds, right - left)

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

    def _clear_maps(self):
        self.maps = {}
        self._sync_region()
        self.chart.set_map(None)
        self.direction_chart.set_map(None)

    def _invalidate(self):
        if self.scan:
            self.scan.cancel.set()
        self.version += 1
        self.state["analyzed"] = False
        self.auto_restore = False
        self._clear_maps()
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
        region = selected_region(self.state)
        if region is None or not region["geometry"]:
            return
        self.transport.pause()
        self.scan = ScanJob(self, self.settings(), self._last(), step)
        self.scan.version = self.version
        self.scan.progress.connect(self._progress)
        self.scan.building_lines.connect(self._building_lines)
        self.scan.finished.connect(self._scanned)
        self.status.setText("Reading the selected region…")
        self.progress.setRange(0, count)
        self.progress.setValue(0)
        self._controls()
        self.scan.start()

    def _progress(self, n, total):
        if self.sender() in (self.scan, self.export_job):
            self.progress.setRange(0, total)
            self.progress.setValue(n)

    def _building_lines(self):
        if self.sender() is self.scan and not self.scan.cancel.is_set():
            self.status.setText("Finding streak directions…")
            self.progress.setRange(0, 0)

    def _scanned(self):
        job = self.scan
        self.scan = None
        if not self.closing and job.version == self.version:
            if job.result is not None and not job.cancel.is_set():
                self.state["analyzed"] = True
                self.maps = job.result
                self._sync_region()
                self.chart.position = self.state["position"]
                self.chart.set_maps(self.maps, lines=self._lines())
                self.direction_chart.set_maps(self.maps, streaks=job.streaks)
                first_map = next(iter(self.maps.values()))
                self.status.setText(
                    f"Analyzed {len(first_map.indices):,} frames · {first_map.time_source}. {first_map.warning}".strip()
                )
            else:
                self.status.setText(job.error or "Analysis canceled.")
            self._refresh_measurements()
        job.deleteLater()
        self._controls()
        if self.auto_restore and self.info and self.isVisible():
            self._preview()

    def _lines(self):
        return {"rotation": self.state["measurements"], **self.state["linear_measurements"]}

    def _measured(self, axis, pair):
        lines = self._lines()[axis]
        lines.append(pair)
        self._refresh_measurements()
        for row in range(self.rates.rowCount()):
            if self.rates.item(row, 0).data(Qt.UserRole) == (axis, len(lines) - 1):
                self.rates.selectRow(row)
                self.status.setText("Streak measured · " + self.rates.item(row, 3).text())
                break

    def _remove_measurement(self):
        row = self.rates.currentRow()
        if row >= 0:
            axis, index = self.rates.item(row, 0).data(Qt.UserRole)
            del self._lines()[axis][index]
            self._refresh_measurements()

    def _rate_rows(self):
        for axis in self.maps:
            for index, (a, b) in enumerate(self._lines()[axis]):
                ta, tb = self.chart.sample_time(a[0]), self.chart.sample_time(b[0])
                if ta is None or tb is None or ta == tb:
                    continue
                if axis == "rotation":
                    rate = measure_rotation(ta, a[1], tb, b[1])
                    signs = ("CCW", "CW")
                else:
                    rate = (b[1] - a[1]) / (tb - ta)
                    signs = ("Left", "Right") if axis == "x" else ("Up", "Down")
                direction = "Still" if rate == 0 else signs[int(rate > 0)]
                yield axis, index, a, b, ta, tb, rate, direction

    def _refresh_measurements(self):
        lines = self._lines()
        self.chart.set_lines({a: lines[a] for a in self.maps})
        self.rates.setRowCount(0)
        for axis, index, _a, _b, ta, tb, rate, direction in self._rate_rows():
            row = self.rates.rowCount()
            self.rates.insertRow(row)
            label = str(index + 1) if axis == "rotation" else f"{axis.upper()} {index + 1}"
            unit = "rev/s" if axis == "rotation" else "px/s"
            for col, value in enumerate(
                (label, direction, duration_text(abs(tb - ta)), f"{rate:+.4g} {unit}")
            ):
                item = QTableWidgetItem(value)
                item.setData(Qt.UserRole, (axis, index))
                item.setForeground(QColor(ACCENTS[index % len(ACCENTS)]))
                self.rates.setItem(row, col, item)
        count = self.rates.rowCount()
        self.rate_button.setText(f"Measurements ({count})")
        self.rate_button.setVisible(count > 0)
        self.measure_export.setEnabled(count > 0)
        if not count:
            self.rate_box.hide()

    def _controls(self):
        ready = self.info is not None
        running = self.scan is not None or self.export_job is not None
        for w in (
            self.shape,
            self.projection,
            self.view,
            self.first,
            self.last,
            self.range_button,
            self.full,
            self.sampling,
            self.follow,
            self.reference_button,
        ):
            w.setEnabled(ready and not running)
        self.source.setEnabled(not running and self.source.count() > 0)
        self.open_button.setEnabled(not running)
        self.contrast.setEnabled(ready)
        self.transport.setEnabled(ready)
        mapped = bool(self.maps) and not running
        self.panes.band.setVisible(bool(self.maps))
        rotation = self.state["projection"] == "rotation"
        self.wrap.setVisible(rotation)
        for w in (
            self.mode,
            self.wrap,
            self.fit,
            self.direction_fit,
            self.export,
            self.chart,
            self.direction_chart,
        ):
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
        region = selected_region(self.state)
        self.analyze.setEnabled(
            ready and not running and bool(region and region["geometry"]) and 2 <= count <= MAX_SAMPLES
        )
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
        png = kind in ("png", "direction")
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
                self.status.setText("Choose the existing filename with its extension to confirm replacement.")
                return
        if dest.resolve() == base.resolve():
            self.status.setText("Choose a separate destination for the export.")
            return
        if kind == "map":
            self.export_job = MapCSVJob(self, dest, self.maps)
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
                    rotation = self.state["projection"] == "rotation"
                    if rotation:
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
                    else:
                        writer.writerow(
                            [
                                "axis",
                                "streak",
                                "first_native_frame",
                                "first_pixel",
                                "second_native_frame",
                                "second_pixel",
                                "delta_time_s",
                                "signed_px_per_s",
                            ]
                        )
                    for axis, index, a, b, ta, tb, rate, _ in self._rate_rows():
                        values = [
                            index + 1,
                            a[0] + self.info.first,
                            a[1],
                            b[0] + self.info.first,
                            b[1],
                            tb - ta,
                            rate,
                        ]
                        writer.writerow(values if rotation else [axis, *values])
            chart = self.direction_chart if kind == "direction" else self.chart
            if png and not chart.grab().save(str(tmp), "PNG"):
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
        self.transport.pause()

    def shutdown(self):
        self.transport.pause()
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
