"""Guided stereo setup. Source order is always the calibration order."""

from pathlib import Path
import math
import re
import tempfile

import cv2
import numpy as np
from PySide6.QtCore import Qt, Signal, QSignalBlocker
from PySide6.QtWidgets import (
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from dic_matlab import ROOT
from dic_rig import RigView
from dic_views import ImageView, preview_image


def row(*things, margin=0):
    layout = QHBoxLayout()
    layout.setContentsMargins(margin, margin, margin, margin)
    layout.setSpacing(6)
    for item in things:
        if item is None:
            layout.addStretch()
        elif isinstance(item, tuple):
            layout.addWidget(*item)
        else:
            layout.addWidget(item)
    return layout


def text(s, role=""):
    widget = QLabel(s)
    widget.setTextFormat(Qt.PlainText)
    if role:
        widget.setObjectName("dic" + role)
    return widget


def button(s, fn, hint="", primary=False):
    widget = QPushButton(s)
    widget.setAutoDefault(False)
    widget.setToolTip(hint or s)
    widget.clicked.connect(fn)
    if primary:
        widget.setProperty("primaryAction", True)
    return widget


def card():
    w = QFrame()
    w.setObjectName("dicPane")
    l = QVBoxLayout(w)
    l.setContentsMargins(8, 8, 8, 8)
    l.setSpacing(7)
    return w, l


def spin(low, high, value, suffix="", tip=""):
    widget = QSpinBox()
    widget.setRange(low, high)
    widget.setValue(value)
    widget.setKeyboardTracking(False)
    widget.setSuffix(suffix)
    widget.setToolTip(tip)
    return widget


def board_images(folder):
    if folder is None or not folder.is_dir():
        return []

    def ordered(cam):
        files = [
            p
            for p in (folder / f"Camera_{cam}").iterdir()
            if not p.name.startswith(".") and p.suffix.lower() in (".tiff", ".tif")
        ]
        if all(re.search(r"[0-9]+$", p.stem) for p in files):
            return sorted(files, key=lambda p: int(re.search(r"[0-9]+$", p.stem)[0]))
        return sorted(files, key=lambda p: p.name.lower())

    if not all((folder / f"Camera_{i}").is_dir() for i in (1, 2)):
        return []
    return list(zip(ordered(1), ordered(2)))


def info(data):
    return (
        f"{float(data['baseline'].item()):.1f} mm baseline    /    "
        f"{float(data['calibrationError'].item()):.3f} px mean reprojection error"
    )


def show_geometry(parent, data, folder=None):
    dialog = QDialog(parent)
    dialog.setObjectName("dicRig")
    dialog.setWindowTitle("Stereo calibration   /   Cameras & boards")
    dialog.setAttribute(Qt.WA_DeleteOnClose)
    dialog.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
    dialog.resize(1100, 675)
    l = QVBoxLayout(dialog)
    l.addLayout(row(text("STEREO GEOMETRY", "Tag"), None, text(info(data), "Mono")))
    rig = RigView()
    h = row((rig, 1))
    l.addLayout(h, 1)
    pairs = board_images(folder)
    if pairs and len(pairs) == data.get("boards", np.empty((4, 3, 0))).shape[-1]:
        group, side = card()
        h.addWidget(group)
        group.setFixedWidth(256)
        shots = [ImageView(), ImageView()]
        for i, w in enumerate(shots):
            side.addWidget(text(f"CAMERA   0{i + 1}", "Tag"))
            side.addWidget(w, 1)

        def change(i):
            for w, path in zip(shots, pairs[i]):
                w.set_image(preview_image(cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)))

        rig.poseChanged.connect(change)
    try:
        rig.set_geometry(data)
    except (KeyError, ValueError, IndexError, TypeError) as ex:
        dialog.deleteLater()
        raise ValueError("Camera geometry is unavailable for this result.") from ex
    help_text = (
        "Level bar and estimated tee position. Reset restores the tee view."
        if "tee" in data
        else "Shown in camera 1 coordinates. Ground orientation is unknown."
    )
    l.addLayout(row(text(help_text, "Dim"), None, button("Done", dialog.accept)))
    dialog.open()
    return dialog


class StereoSetup(QWidget):
    request = Signal(dict)
    problem = Signal(str)
    back = Signal()

    def __init__(self):
        super().__init__()
        self.source = self.checked = self.geometry = self.board_dir = None
        self.files = self.workspace = ()
        self.cal_path = None
        self.temp = tempfile.TemporaryDirectory(prefix="pca-stereo-setup-")
        self.steps = []
        self.step = 0
        self.left, self.right = ImageView(), ImageView()
        self.left.empty = "Camera 1   /   reference"
        self.right.empty = "Camera 2   /   stereo partner"
        self.left.selected.connect(self._disk)
        self.right.selected.connect(lambda *args: self._validate())
        self.panes = QStackedWidget()
        self.mess = text("", "Dim")
        self.mess.setWordWrap(True)
        top = row()
        for n, label in enumerate(("Stereo pair", "Calibration", "Speckles", "Reconstruct")):
            b = button(f"0{n + 1}   {label}", lambda _, i=n: self.go(i))
            b.setCheckable(True)
            top.addWidget(b, 1)
            self.steps.append(b)
        self._make_inputs()
        self._make_calibration()
        self._make_matching()
        self.summary = text("", "Mono")
        self.summary.setWordWrap(True)
        self.panes.addWidget(self.summary)
        self.sides = []
        h = row()
        for n, view in enumerate([self.left, self.right]):
            pane, col = card()
            lbl = text(f"CAMERA   0{n + 1}", "Tag")
            self.sides.append(lbl)
            col.addLayout(row(lbl, None, button("Fit", view.fit, "Fit the full frame")))
            col.addWidget(view, 1)
            h.addWidget(pane, 1)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        root.addLayout(top)
        instructions, body = card()
        self.head = text("", "Heading")
        body.addWidget(self.head)
        body.addWidget(self.mess)
        body.addWidget(self.panes)
        root.addWidget(instructions)
        root.addLayout(h, 1)
        self.prev = button("Back", self._prev)
        self.next = button("Next", self._next, primary=True)
        self.detail = text("", "Mono")
        self.detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        root.addLayout(row(self.prev, (self.detail, 1), self.next))
        self._invalidate()
        self._sizes()
        self.go(0)

    def _make_inputs(self):
        self.workspace_btn = button(
            "Viewer pair",
            lambda: self._open(self.workspace[:2]),
            "Use the first two loaded Cines in camera order",
        )
        self.workspace_btn.setEnabled(False)
        self.swap = button("Swap", lambda: self._open(self.files[::-1]), "Reverse the two Cine files")
        self.swap.setEnabled(False)
        self.first, self.last = spin(1, 2, 1), spin(1, 2, 2)
        for s in (self.first, self.last):
            s.valueChanged.connect(self._range)
        self.rate = QDoubleSpinBox()
        self.rate.setDecimals(3)
        self.rate.setRange(0, 1e9)
        self.rate.setSpecialValueText("FPS unknown")
        self.rate.setSuffix(" fps")
        self.rate.setToolTip("Capture rate. Leave unknown to label the chart in pairs.")
        self.rate.setMinimumWidth(120)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setAccessibleName("Check stereo synchronization")
        self.slider.valueChanged.connect(self._preview)
        self.frame = text("", "Mono")
        stack = QWidget()
        controls = QVBoxLayout(stack)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addLayout(
            row(
                button("Choose Cines…", self._choose_cines, primary=True),
                button("TIFF folder…", self._choose_stack),
                self.workspace_btn,
                self.swap,
                None,
                self.rate,
            )
        )
        self.set_in = button("Set in", lambda: self.first.setValue(self._frame()))
        self.set_out = button("Set out", lambda: self.last.setValue(self._frame()))
        controls.addLayout(
            row(self.set_in, self.first, (self.slider, 1), self.frame, self.last, self.set_out)
        )
        self.panes.addWidget(stack)

    def _make_calibration(self):
        self.square = QDoubleSpinBox()
        self.square.setRange(0.001, 1000.0)
        self.square.setDecimals(3)
        self.square.setValue(15.0)
        self.square.setSuffix(" mm")
        self.square.setToolTip("Measured width of one checkerboard square")
        self.square.valueChanged.connect(self._invalidate)
        self.cal_button = button("Check calibration", self._check, primary=True)
        self.rig = button("Rig view", lambda: show_geometry(self, self.geometry, self.board_dir))
        self.cal_label = text("No calibration selected", "Mono")
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(
            row(
                button("Calibration MAT…", lambda: self._calibrate(False)),
                button("Checkerboards…", lambda: self._calibrate(True)),
                text("Square"),
                self.square,
                None,
                self.cal_button,
            )
        )
        layout.addLayout(row((self.cal_label, 1), self.rig))
        self.cal_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.panes.addWidget(page)

    def _make_matching(self):
        self.radius = spin(6, 5000, 60, " px", "Radius of the circular region in camera 1")
        self.subset = spin(5, 64, 13, " px", "Ncorr subset radius. Include several distinct speckles.")
        self.pitch = spin(
            1, 64, 2, " px", "Distance between grid centers. Ncorr spacing equals this value minus one."
        )
        for w in (self.radius, self.subset, self.pitch):
            w.valueChanged.connect(self._sizes)
        page = QWidget()
        page.setLayout(
            row(
                text("Region"),
                self.radius,
                text("Subset"),
                self.subset,
                text("Grid step"),
                self.pitch,
                None,
                button("Clear picks", self.clear_roi),
            )
        )
        self.panes.addWidget(page)

    def clear_roi(self):
        for w in (self.left, self.right):
            w.center = None
            w.update()
        self._validate()

    def _frame(self):
        return int(self.source.frames[self.slider.value()])

    def _choose_cines(self):
        paths = []
        for label in ("1   /   reference", "2   /   stereo partner"):
            name, _ = QFileDialog.getOpenFileName(
                self,
                "Camera " + label,
                str(Path(paths[0]).parent if paths else Path.home()),
                "Phantom Cine (*.cine *.CINE)",
            )
            if not name:
                return
            paths.append(name)
        self._open(paths)

    def _choose_stack(self):
        path = QFileDialog.getExistingDirectory(
            self, "Choose the folder containing Camera_1 and Camera_2", str(ROOT)
        )
        if path:
            self._open([path])

    def _open(self, paths):
        self.request.emit(dict(mode="source", paths=list(map(str, paths))))

    def accept_source(self, source, paths):
        if self.source:
            self.source.close()
        self.source = source
        self.files = tuple(paths)
        self.cal_path = self.board_dir = None
        self._invalidate()
        self.clear_roi()
        self.swap.setEnabled(len(paths) == 2)
        for n, (label, view) in enumerate(zip(self.sides, [self.left, self.right])):
            view.fit()
            serial = source.serials[n]
            label.setText(f"CAMERA   0{n + 1}" + (f"    /    {serial}" if serial else ""))
            label.setToolTip(str(paths[min(n, len(paths) - 1)]))
        with QSignalBlocker(self.slider), QSignalBlocker(self.first), QSignalBlocker(self.last):
            self.slider.setRange(0, source.count - 1)
            self.slider.setValue(0)
            for box, value in ((self.first, 0), (self.last, -1)):
                box.setRange(int(source.frames[0]), int(source.frames[-1]))
                box.setValue(int(source.frames[value]))
                box.setMinimumWidth(90)
        self.rate.setValue(source.fps)
        self.rate.setEnabled(not source.fps)
        self.go(0)

    def _range(self):
        if self.source is None:
            return
        if self.first.value() >= self.last.value():
            if self.sender() is self.first:
                self.first.setValue(min(self.first.value(), self.first.maximum() - 1))
                self.last.setValue(self.first.value() + 1)
            else:
                self.last.setValue(max(self.last.value(), self.last.minimum() + 1))
                self.first.setValue(self.last.value() - 1)
        if self.sender() is self.first:
            self.clear_roi()
        self.slider.setValue(int(self.sender().value() - self.source.frames[0]))
        self._validate()

    def _preview(self):
        if not self.source:
            return
        self.frame.setText(f"Frame {self._frame():,}")
        try:
            for view, image in zip((self.left, self.right), self.source.read(self.slider.value())):
                view.set_image(preview_image(image))
        except Exception as exc:
            self.problem.emit(str(exc))

    def _calibrate(self, folder):
        if folder:
            name = QFileDialog.getExistingDirectory(
                self, "Paired checkerboards · Camera_1 and Camera_2", str(ROOT)
            )
        else:
            name, _ = QFileDialog.getOpenFileName(
                self, "Trusted MATLAB stereo calibration", str(ROOT), "Stereo calibration (*.mat)"
            )
        if name:
            self.cal_path = Path(name)
            self.board_dir = self.cal_path if folder else None
            self._invalidate()

    def _invalidate(self):
        self.checked = self.geometry = None
        self.square.setEnabled(self.board_dir is not None)
        self.cal_label.setText(
            self.cal_path.name if self.cal_path else "Select the calibration from this camera setup."
        )
        self.cal_label.setToolTip(str(self.cal_path or ""))
        self._validate()

    def _check(self):
        self.request.emit(
            dict(
                mode="calibrate",
                calibration=str(self.cal_path),
                square=self.square.value(),
                width=self.source.width,
                height=self.source.height,
            )
        )

    def accept_calibration(self, result):
        self.geometry, raw = result
        self.checked = Path(self.temp.name) / "stereo.mat"
        self.checked.write_bytes(raw)
        self.cal_label.setText(info(self.geometry))
        self._validate()

    def _sizes(self):
        self.left.radius = self.radius.value()
        self.left.update()
        self.pitch.setMaximum(self.subset.value())
        self.radius.setMinimum(self.subset.value() + 1)
        self._validate()

    def _disk(self, pt, radius):
        self.radius.setValue(int(radius))
        self.left.radius = self.radius.value()
        self.right.center = None
        self.right.update()
        self._validate()

    def _picks(self):
        r = self.radius.value()
        if self.left.center is None:
            return "Drag from the center of the speckled patch on camera 1."
        if self.right.center is None:
            return "Click the same central speckle in camera 2."
        for view in (self.left, self.right):
            x, y = view.center
            margin = r if view is self.left else self.subset.value() + 1
            if min(x, y, self.source.width - 1 - x, self.source.height - 1 - y) < margin:
                return "Keep the region and matching patch inside the image."
        nodes = math.ceil(math.pi * (r / self.pitch.value() + 1) ** 2)
        if self.pair_count() * nodes > 12_000_000:
            return "Shorten the range, reduce the region or increase the grid step."
        return ""

    def pair_count(self):
        return self.last.value() - self.first.value() + 1

    def _validate(self):
        ready = self.source is not None
        calibrated = ready and self.checked is not None
        reason = self._picks() if calibrated else ""
        self.rig.setEnabled(calibrated)
        self.cal_button.setEnabled(self.cal_path is not None and not calibrated)
        for i, allowed in enumerate([True, ready, calibrated, calibrated and not reason]):
            self.steps[i].setEnabled(allowed)
            self.steps[i].setChecked(i == self.step)
        for w in (self.set_in, self.set_out, self.first, self.last, self.slider):
            w.setEnabled(ready)
        self.rate.setEnabled(ready and not self.source.fps)
        self.next.setEnabled(
            [ready, calibrated, calibrated and not reason, calibrated and not reason][self.step]
        )
        if not ready:
            detail = "Choose the reference camera first."
        elif self.step == 0:
            detail = f"{self.pair_count():,} pairs   ·   {self.source.width} × {self.source.height}   ·   {self.source.note}"
        elif self.step == 1:
            detail = (
                "Review the rig before continuing."
                if calibrated
                else "Use the same lens settings and camera order as the recording."
            )
        else:
            detail = (
                reason
                or f"{self.pair_count():,} pairs    /    {self.radius.value()} px region    /    {self.pitch.value()} px grid"
            )
        self.detail.setText(detail)
        self.detail.setToolTip(detail)

    def go(self, i):
        self.step = i
        self.panes.setCurrentIndex(i)
        self.head.setText(
            (
                "Select two synchronized views",
                "Check the stereo calibration",
                "Match the same speckle in both cameras",
                "Reconstruct the measured surface",
            )[i]
        )
        self.mess.setText(
            (
                "Choose two original monochrome Cines, or a folder with matching TIFFs in Camera_1 and Camera_2. The first pair in range is the reference.",
                "Use a trusted MATLAB calibration or select paired checkerboard folders and enter the measured square width. Check calibration runs MATLAB locally.",
                "Drag outward from a distinct speckle in camera 1. Click that same speckle in camera 2. Scroll to zoom and Shift-drag to pan.",
                "MATLAB runs Ncorr, triangulates the stereo matches and removes overall travel and rotation. PCA saves a separate result in Documents / PCA Jobs / Stereo DIC.",
            )[i]
        )
        self.prev.setText("Cancel setup" if not i else "Back")
        self.next.setText(("Calibration →", "Speckles →", "Review →", "Analyze in MATLAB")[i])
        self.left.drawing = self.right.drawing = i >= 2
        self.right.seed_only = True
        for w in (self.left, self.right):
            w.setEnabled(i != 3)
        if self.source:
            if i:
                self.slider.setValue(int(self.first.value() - self.source.frames[0]))
            self._preview()
        if i == 3:
            self.summary.setText(
                f"Frames {self.first.value():,} to {self.last.value():,}    /    "
                f"Subset radius {self.subset.value()} px    /    {info(self.geometry)}"
            )
        self._validate()

    def _prev(self):
        if self.step:
            self.go(self.step - 1)
        else:
            self.back.emit()

    def _next(self):
        if self.step < 3:
            self.go(self.step + 1)
            return
        self.request.emit(
            dict(
                mode="analyze",
                span=[int(v.value() - self.source.frames[0]) for v in (self.first, self.last)],
                title=Path(self.files[0]).stem,
                center=list(map(round, self.left.center)),
                seed2=list(map(round, self.right.center)),
                radius=self.radius.value(),
                subset=self.subset.value(),
                pitch=self.pitch.value(),
                fps=self.rate.value(),
                calibration=str(self.checked),
            )
        )

    def close_source(self):
        if self.source is not None:
            self.source.close()
            self.source = None
        self.temp.cleanup()
