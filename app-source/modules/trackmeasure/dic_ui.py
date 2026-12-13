"""Stereo digital image correlation workspace for PCA."""

import logging
import os
from pathlib import Path
import shutil
import tempfile

import numpy as np
from PySide6.QtCore import Qt, QTimer, QSignalBlocker
from PySide6.QtGui import QKeySequence, QShortcut, QPainter, QPen, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from dic_matlab import AnalysisJob, PRACTICE, ROOT, destination, sample_path
from dic_mesh import MeshView
from dic_results import METRICS
from dic_setup import StereoSetup, button, card, text, row, spin, show_geometry
from dic_views import ImageView, MotionPlot, preview_image


class LayerToggle(QCheckBox):
    """Keep layer colors and draw a visible check when a layer is on."""

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(QColor("#17141e"), 1.8))
            mid = self.height() // 2
            painter.drawLine(4, mid, 7, mid + 3)
            painter.drawLine(7, mid + 3, 12, mid - 3)
            painter.end()


class DICPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("dicPanel")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.job = self.result = self.sample = self.board_dir = None
        self._shutting_down = self._activated = False
        self._frame_key = self._metric_key = None
        self.timer = QTimer(self, timerType=Qt.PreciseTimer)
        self.timer.timeout.connect(self._tick)
        self._build()
        self._actions()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)
        self.header = QWidget()
        self.title = text("Stereo DIC", "Title")
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.examples = button("Examples", self.pause, "Open a prepared local MATLAB result")
        self.examples_menu = QMenu(self)
        self.examples.setMenu(self.examples_menu)
        self.examples.setProperty("pcaMenu", True)
        self.examples_menu.aboutToShow.connect(self._examples)
        self.open_btn = button(
            "Open result…",
            self.open_result,
            "Open a .pcadic session or import a trusted DuoDIC step 3 MAT file",
        )
        self.new = button(
            "New analysis", self.start_setup, "Analyze two Cines or a folder of paired monochrome TIFFs", True
        )
        self.actions = button("Export", self.pause, "Save a portable session, CSV data or an image")
        menu = QMenu(self)
        self.actions.setProperty("pcaMenu", True)
        self.actions.setMenu(menu)
        for label, kind in [
            ("Save DIC result…", "pcadic"),
            ("Workspace image…", "view"),
            ("3D image…", "mesh"),
            ("Measured points · this pair…", "csv"),
            ("Measured points · all pairs…", "all"),
        ]:
            menu.addAction(label, lambda checked=False, k=kind: self.export(k))
        self.header.setLayout(row((self.title, 1), self.examples, self.open_btn, self.actions, self.new))
        outer.addWidget(self.header)
        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        outer.addWidget(self.stack, 1)
        self.start = QWidget()
        welcome = QVBoxLayout(self.start)
        welcome.setAlignment(Qt.AlignCenter)
        welcome.addWidget(text("STEREO   /   DIGITAL IMAGE CORRELATION", "Tag"))
        welcome.addWidget(text("Inspect a surface in 3D", "Title"))
        welcome.addWidget(
            text("Match speckles across two synchronized views to measure surface motion.", "Dim")
        )
        welcome.addSpacing(15)
        welcome.addLayout(
            row(
                button("New analysis", self.start_setup, primary=True),
                button("Open result…", self.open_result),
            )
        )
        welcome.addSpacing(10)
        welcome.addWidget(
            text("New calculations use local MATLAB and Ncorr. Saved PCA results open directly.", "Dim")
        )
        self.stack.addWidget(self.start)
        self.setup = StereoSetup()
        self.setup.request.connect(self.run)
        self.setup.problem.connect(self._error)
        self.setup.back.connect(self._return_from_setup)
        self.stack.addWidget(self.setup)
        self.results = QWidget()
        self._make_results()
        self.stack.addWidget(self.results)
        self.bottom = QWidget()
        self.progress = QProgressBar()
        self.progress.setFixedWidth(180)
        self.progress.setTextVisible(False)
        self.status = text("", "Dim")
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.cancel = button("Cancel", self._cancel)
        self.bottom.setLayout(row((self.status, 1), self.progress, self.cancel))
        outer.addWidget(self.bottom)
        self._ready()

    def _make_results(self):
        l = QVBoxLayout(self.results)
        l.setContentsMargins(0, 0, 0, 0)
        l.setSpacing(8)
        self.split = QSplitter(Qt.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(8)
        l.addWidget(self.split, 1)
        pane, box = card()
        self.camera_pane = pane
        self.split.addWidget(pane)
        self.cam = QComboBox()
        self.cam.addItems(["Camera 1", "Camera 2"])
        self.cam.setAccessibleName("Source camera")
        self.cam.currentIndexChanged.connect(self._camera)
        self.overlay = LayerToggle("Overlay")
        self.overlay.setChecked(True)
        self.overlay.setToolTip(
            "Map measured values onto this camera’s pixels. Only the display is brightened."
        )
        self.overlay.toggled.connect(self._display)
        self.focus = button("Fit patch", self._focus, "Zoom in on the matched surface")
        box.addLayout(row(self.cam, self.overlay, None, self.focus, button("Fit", lambda: self.video.fit())))
        self.video = ImageView()
        self.video.empty = "Source image unavailable   /   3D data retained"
        self.video.setToolTip(
            "Scroll to zoom. Drag to pan. Double-click to fit. Display contrast is enhanced."
        )
        box.addWidget(self.video, 1)
        self.time = text("", "Mono")
        self.time.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.geometry = button("Rig view", self._geometry, "Inspect camera placement and checkerboard poses")
        box.addLayout(row((self.time, 1), self.geometry))
        pane, box = card()
        self.split.addWidget(pane)
        self.split.setStretchFactor(0, 4)
        self.split.setStretchFactor(1, 6)
        self.split.setSizes([440, 610])
        self.metric_combo = QComboBox()
        self.metric_combo.setAccessibleName("Surface color field")
        for name, unit, hint in METRICS:
            self.metric_combo.addItem(name)
            self.metric_combo.setItemData(self.metric_combo.count() - 1, hint, Qt.ToolTipRole)
        self.metric_combo.currentIndexChanged.connect(self._mode)
        self.original = LayerToggle("Original")
        self.original.setChecked(True)
        self.original.setObjectName("dicOriginal")
        self.original.setToolTip(
            "Gold wireframe shows only the measured reference surface. A gold-only patch may indicate occlusion."
        )
        self.edges = LayerToggle("Edges")
        self.edges.setChecked(True)
        self.edges.setToolTip("Show triangulation edges")
        self.gain = QComboBox()
        self.gain.setAccessibleName("Displayed shape exaggeration")
        self.gain.addItems(["1×", "3×", "5×"])
        self.gain.setToolTip("Magnify the displayed shape change only. All readings remain at true scale.")
        for w in (self.original, self.edges):
            w.toggled.connect(self._display)
        self.gain.currentIndexChanged.connect(self._display)
        self.mesh = MeshView()
        self.mesh.probed.connect(self._probe)
        self.mesh.setMinimumSize(210, 175)
        self.mesh.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.fit = button(
            "Fit", lambda: self.mesh.reset_view(), "Fit the measured surface in the isometric view"
        )
        self.fit.setFixedWidth(45)
        box.addLayout(row(self.metric_combo, None, self.original, self.edges, self.gain, self.fit))
        box.addWidget(self.mesh, 1)
        self.stats = text("", "Mono")
        self.stats.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.expand = button("Expand", self._expand, "Maximize the 3D view while keeping playback controls")
        self.expand.setCheckable(True)
        box.addLayout(
            row(
                (self.stats, 1),
                self.expand,
                button("Side", lambda: self.mesh.reset_view("side")),
                button("Front", lambda: self.mesh.reset_view("front")),
            )
        )
        strip, trace = card()
        self.trace_pane = strip
        l.addWidget(strip)
        self.chart = MotionPlot()
        self.chart.seek.connect(self._seek)
        self.trace_caption = text("SHAPE CHANGE   /   P95", "Tag")
        self.reading = text("—", "Reading")
        self.reading.setMinimumWidth(106)
        self.axis = text("Time from first pair (ms)", "Dim")
        self.peak = button(
            "Peak P95",
            lambda: self._seek(self.result.peak),
            "Jump to the largest 95th percentile of motion after the rigid fit",
        )
        trace.addLayout(row(self.trace_caption, self.reading, None, self.axis, self.peak))
        trace.addWidget(self.chart)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setAccessibleName("Stereo pair")
        self.slider.valueChanged.connect(self._display)
        self.slider.sliderPressed.connect(self.pause)
        self.prev = button("‹", lambda: self._move(-1), "Previous pair   ←")
        self.play = button("Play", self._play, "Play or pause   Space")
        self.next = button("›", lambda: self._move(1), "Next pair   →")
        self.first = button("|‹", lambda: self._seek(0), "Reference pair   Home")
        self.last = button("›|", lambda: self._seek(self.result.count - 1), "Last pair   End")
        for b in (self.first, self.prev, self.next, self.last):
            b.setFixedWidth(35)
            b.setAccessibleName(b.toolTip())
        self.index = spin(1, 1, 1, tip="Go to pair number")
        self.index.setPrefix("Pair ")
        self.index.valueChanged.connect(lambda n: self._seek(n - 1))
        self.speed = spin(
            1, 120, 24, " fps", "Target preview speed. Playback slows if rendering takes longer."
        )
        self.speed.valueChanged.connect(lambda n: self.timer.setInterval(round(1000 / n)))
        l.addLayout(
            row(
                self.first,
                self.prev,
                self.play,
                self.next,
                (self.slider, 1),
                self.last,
                self.index,
                self.speed,
            )
        )

    def _actions(self):
        for key, fn in (
            ("Space", self._play),
            ("Left", lambda: self._move(-1)),
            ("Right", lambda: self._move(1)),
            ("Home", lambda: self._seek(0)),
            ("End", lambda: self._seek(self.result.count - 1)),
        ):
            shortcut = QShortcut(QKeySequence(key), self.results, context=Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(fn)

    def activate(self, paths):
        self.setup.workspace = tuple(paths)
        self.setup.workspace_btn.setEnabled(len(paths) >= 2)
        if not self._activated:
            self._activated = True
            if sample_path(2).is_file() and self.result is None and not self.busy():
                self.run(dict(mode="sample", test=2))

    def _examples(self):
        self.pause()
        self.examples_menu.clear()
        for test, (name, relative) in PRACTICE.items():
            a = self.examples_menu.addAction(
                name, lambda checked=False, t=test: self.run(dict(mode="sample", test=t))
            )
            a.setEnabled((ROOT / relative).is_file() or sample_path(test).is_file())
        self.examples_menu.addSeparator()
        for test in (2, 4):
            a = self.examples_menu.addAction(
                f"Rebuild Golf Test {test} in MATLAB",
                lambda checked=False, t=test: self.run(dict(mode="golf", test=t, title=PRACTICE[t][0])),
            )
            a.setEnabled((ROOT / PRACTICE[test][1]).is_file())
        if (ROOT / "Golf Test 2 - MATLAB walkthrough.pdf").is_file():
            self.examples_menu.addSeparator()
            self.examples_menu.addAction("MATLAB walkthrough…", self.guide)

    def guide(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(str(ROOT / "Golf Test 2 - MATLAB walkthrough.pdf")))

    def start_setup(self):
        self.pause()
        self.stack.setCurrentWidget(self.setup)
        self.setup.go(0)
        self._ready()

    def _return_from_setup(self):
        self.stack.setCurrentWidget(self.results if self.result else self.start)
        self._ready()

    def open_result(self):
        if self.busy():
            return
        self.pause()
        folder = destination() if destination().exists() else ROOT
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open DIC result or trusted DuoDIC stereo file",
            str(folder),
            "Stereo DIC (*.pcadic *.mat);;PCA DIC (*.pcadic);;Trusted DuoDIC step 3 (*.mat)",
        )
        if path:
            self.open_path(path)

    def open_path(self, path):
        self._activated = True
        if str(path).lower().endswith(".mat"):
            self.run(dict(mode="import", mat=str(path), title=Path(path).stem))
        else:
            self.run(dict(mode="load", path=str(path)))

    def run(self, config):
        if self.busy():
            return
        self.pause()
        self.job = AnalysisJob(config, self.setup.source if config["mode"] == "analyze" else None)
        self.job.progress.connect(self._progress)
        self.job.finished.connect(self._finished)
        self._ready()
        self._progress("Reading stereo data", 0, 0)
        self.job.start()

    def _progress(self, msg, n, total):
        if not self.job or self.job.stop.is_set():
            return
        self.progress.setRange(0, total)
        self.progress.setValue(n)
        self._status(msg + (f"   ·   {n:,} / {total:,}" if total > 1 else "") + "   ·   Local processing")

    def _cancel(self):
        if self.job:
            self.job.stop.set()
            self.cancel.setEnabled(False)
            self._status("Stopping the DIC calculation…")

    def _finished(self):
        job, self.job = self.job, None
        job.deleteLater()
        if self._shutting_down or job.stop.is_set():
            if job.config["mode"] == "source" and job.result is not None:
                job.result.close()
            self._ready()
            self._status("Canceled. Source recordings are unchanged.")
            return
        self._ready()
        if job.problem:
            self._error(job.problem)
            return
        mode = job.config["mode"]
        try:
            if mode == "source":
                self.setup.accept_source(job.result, job.config["paths"])
            elif mode == "calibrate":
                self.setup.accept_calibration(job.result)
            else:
                self.set_result(
                    job.result, job.config.get("test"), self.setup.board_dir if mode == "analyze" else None
                )
        except Exception as exc:
            logging.exception("Displaying DIC result")
            self._error(str(exc))

    def _ready(self):
        busy = self.busy()
        for widget in (self.header, self.stack):
            widget.setEnabled(not busy)
        for w in (self.progress, self.cancel):
            w.setVisible(busy)
        self.cancel.setEnabled(True)
        inspecting = self.stack.currentWidget() is self.results
        editing = self.stack.currentWidget() is self.setup
        self.title.setText(
            self.result.title if inspecting else ("New stereo analysis" if editing else "Stereo DIC")
        )
        self.title.setToolTip(self.title.text())
        self.actions.setVisible(inspecting)
        self.new.setVisible(not editing)
        if not inspecting:
            self._status(
                "MATLAB   /   DuoDIC + Ncorr     ·     Use original synchronized footage and trusted local MAT files."
            )
        else:
            self._hint()

    def _error(self, msg):
        self._status(msg)
        QMessageBox.warning(self, "Stereo DIC", msg)

    def _hint(self):
        mode = self.metric_combo.currentIndex()
        if mode == 4:
            s = "Exploratory strain magnitude · Local two-ring fit. Check spatial resolution and noise before reporting."
        elif self.gain.currentIndex() and mode == 0:
            s = f"{self.gain.currentText()} display only. The chart, point values and exports use measured millimeters."
        else:
            s = METRICS[mode][2]
        if mode:
            s += "   ·   Chart stays on shape change (mm)."
        if self.result and self.result.path.parent == destination():
            self.title.setToolTip("Auto-saved to " + str(self.result.path))
        self._status(s)

    def _status(self, msg):
        metrics = self.status.fontMetrics()
        self.status.setText(metrics.elidedText(msg, Qt.ElideRight, max(200, self.width() - 240)))
        self.status.setToolTip(msg)

    def set_result(self, r, sample=None, board_dir=None):
        self.pause()
        if sample is None:
            sample = next((t for t in PRACTICE if r.path.resolve() == sample_path(t).resolve()), None)
        self.result, self.sample = r, sample
        self.video.marker = None
        self.board_dir = (
            ROOT / ("Phone" if sample == 0 else "Golf") / "Calibration" if sample is not None else board_dir
        )
        self.stack.setCurrentWidget(self.results)
        self.chart.result = r
        self.chart.hover = None
        self._frame_key = self._metric_key = None
        if self.expand.isChecked():
            self.expand.click()
        self.mesh.clear()
        self.video.fit()
        self.geometry.setEnabled("rotation" in r.data)
        self.axis.setText("Time from first pair (ms)" if r.fps else "Pair number")
        self.trace_caption.setToolTip(
            "95% of visible nodes have residual motion at or below this value. This is not a diameter measurement."
        )
        with (
            QSignalBlocker(self.slider),
            QSignalBlocker(self.index),
            QSignalBlocker(self.cam),
            QSignalBlocker(self.metric_combo),
        ):
            self.slider.setRange(0, r.count - 1)
            self.slider.setValue(r.peak)
            self.index.setRange(1, r.count)
            self.index.setSuffix(f" / {r.count}")
            self.cam.setCurrentIndex(0)
            self.metric_combo.setCurrentIndex(0)
        self.gain.setCurrentIndex(0)
        self._ready()
        self._mode()
        self._focus()

    def _expand(self, on):
        self.expand.setText("Restore" if on else "Expand")
        self.camera_pane.setVisible(not on)
        self.trace_pane.setVisible(not on)

    def _probe(self, index):
        xy = None
        if index >= 0 and self.result:
            coords = self.result.data["rightXY" if self.cam.currentIndex() else "leftXY"]
            pt = coords[index, :, self.slider.value()]
            if np.isfinite(pt).all():
                xy = pt
        self.video.marker = xy
        self.video.update()

    def _focus(self):
        if self.result:
            x = self.result.data["leftXY" if not self.cam.currentIndex() else "rightXY"]
            self.video.focus_patch(x[:, :, self.slider.value()])

    def _camera(self):
        if self.result:
            self._display()
            self._focus()

    def _mode(self):
        if self.result is None:
            return
        m = self.metric_combo.currentIndex()
        self.metric_combo.setToolTip(METRICS[m][2])
        self.gain.setVisible(m == 0)
        self.trace_caption.setText(
            "SHAPE CHANGE   /   P95" if m == 0 else "SHAPE CHANGE   /   P95   ·   FIXED"
        )
        pts = self.result.data["points"]
        self.mesh.set_bounds(pts.transpose(0, 2, 1).reshape(-1, 3) if m == 1 else pts[:, :, 0])
        self._display()

    def _display(self):
        r = self.result
        if r is None:
            return
        i, m, cam = self.slider.value(), self.metric_combo.currentIndex(), self.cam.currentIndex()
        if self._metric_key != (m, i):
            self.field = r.metric(i, m)
            self._metric_key = (m, i)
        cap = r.limit(m)
        f = r.faces(i)
        key = (i, cam, m, self.overlay.isChecked())
        if key != self._frame_key:
            image = r.image(i, cam)
            xy = r.data["rightXY" if cam else "leftXY"][:, :, i] if self.overlay.isChecked() else None
            self.video.set_image(preview_image(image, xy, f, self.field, cap))
            self._frame_key = key
        ref = r.data["points"][:, :, 0]
        pts = r.data["points" if m == 1 else "aligned"][:, :, i]
        if m == 0:
            pts = ref + ([1, 3, 5][self.gain.currentIndex()]) * (pts - ref)
        self.mesh.set_surface(
            pts,
            f,
            self.field,
            cap,
            (ref, r.faces(0)) if self.original.isChecked() else None,
            self.edges.isChecked(),
            METRICS[m][1],
        )
        if m == 4:
            f = f[np.isfinite(self.field[f]).all(axis=1)]
        count = len(np.unique(f)) if m == 4 else r.nodes[:, i].sum()
        zoom = f"  ·  {self.gain.currentText()} shape" if m == 0 and self.gain.currentIndex() else ""
        self.stats.setText(f"{count:,} nodes  /  {len(f):,} triangles" + zoom)
        self.stats.setToolTip(self.stats.text() + " from common stereo measurements")
        self.chart.index = i
        self.chart.update()
        self.time.setText(f"Frame {r.frames[i]:,}" + (f"    +{i * 1000 / r.fps:.3f} ms" if r.fps else ""))
        self.time.setToolTip(self.time.text() + (f"   ·   {r.fps:,g} fps capture" if r.fps else ""))
        self.reading.setText(f"{r.p95[i]:.3f} mm" if np.isfinite(r.p95[i]) else "No data")
        with QSignalBlocker(self.index):
            self.index.setValue(i + 1)
        self.prev.setEnabled(i > 0)
        self.first.setEnabled(i > 0)
        self.next.setEnabled(i + 1 < r.count)
        self.last.setEnabled(i + 1 < r.count)
        self.play.setEnabled(r.count > 1)
        self._hint()

    def _geometry(self):
        self.pause()
        try:
            show_geometry(self, self.result.data, self.board_dir)
        except ValueError as exc:
            self._error(str(exc))

    def _tick(self):
        self._advance(1)

    def _move(self, n):
        self.pause()
        self._advance(n)

    def _advance(self, n):
        i = self.slider.value() + n
        self.slider.setValue(i)
        if i >= self.slider.maximum():
            self.pause()

    def _seek(self, i):
        self.pause()
        self.slider.setValue(i)

    def _play(self):
        if self.timer.isActive():
            self.pause()
        elif self.result and self.result.count > 1 and not self.busy():
            if self.slider.value() >= self.slider.maximum():
                self.slider.setValue(0)
            self.play.setText("Pause")
            self.timer.start(round(1000 / self.speed.value()))

    def pause(self):
        self.timer.stop()
        self.play.setText("Play")

    def busy(self):
        return self.job is not None

    def shutdown(self):
        self.pause()
        self._shutting_down = True
        if self.job:
            self._cancel()
            return False
        self.setup.close_source()
        return True

    def export(self, kind="pcadic"):
        self.pause()
        r = self.result
        if not r or self.busy():
            return
        ext = "csv" if kind in ("csv", "all") else "pcadic" if kind == "pcadic" else "png"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save stereo DIC " + kind,
            str(Path.home() / "Desktop" / (r.path.stem + "." + ext)),
            f"{ext.upper()} (*.{ext})",
        )
        if not path:
            return
        path = Path(path)
        if path.suffix.lower() != "." + ext:
            path = Path(str(path) + "." + ext)
            if path.exists():
                self._error("That filename already exists. Choose another name.")
                return
        try:
            if path.resolve() == r.path.resolve():
                return
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                tmp = Path(file.name)
            try:
                if kind == "pcadic":
                    shutil.copyfile(r.path, tmp)
                elif ext == "csv":
                    r.csv(tmp, self.slider.value() if kind == "csv" else None)
                elif not (self.mesh if kind == "mesh" else self.results).grab().save(str(tmp), "PNG"):
                    raise OSError("Could not save this image.")
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
            self._status("Saved   /   " + str(path))
        except (ValueError, OSError) as exc:
            self._error(str(exc))
