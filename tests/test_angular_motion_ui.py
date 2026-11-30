"""Exercise the analysis workspace using synthetic clockwise and counterclockwise lights."""

from dataclasses import replace
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import numpy as np
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from angular_motion_ui import AngularMotionPanel, _stretch_preview
import test_angular_motion as cine_fixtures


class AngularWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        # Reuse the same binary source as the independent numerical check.
        fixture = cine_fixtures.AngularMotionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.fill_wheel()
        self.path = fixture.path
        self.ring = list(vars(fixture.ring).values())
        self.panel = AngularMotionPanel()
        self.addCleanup(self._close, self.panel)
        self.panel.resize(1050, 650)
        self.panel.set_sources([self.path], self.path)
        self.panel.show()
        self._wait(lambda: self.panel.info is not None)

    def _wait(self, predicate):
        deadline = time.monotonic() + 8
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(predicate())
        self.app.processEvents()

    def _close(self, p):
        p.hide()
        p.shutdown()
        self._wait(lambda: not p.busy())
        self.assertTrue(p.shutdown())
        p.close()

    def _analyze(self):
        for spin, v in zip(self.panel.ring_inputs, self.ring):
            spin.setValue(v)
        QTest.mouseClick(self.panel.analyze, Qt.LeftButton)
        self._wait(lambda: self.panel.chart.result is not None)

    def _click(self, frame, angle):
        p = self.panel.chart.screen_point(frame, angle)
        QTest.mouseClick(self.panel.chart, Qt.LeftButton, pos=p.toPoint())

    def test_manual_rates_seek_zoom_exports_and_saved_job(self):
        p = self.panel
        self._analyze()
        self.assertEqual((p.first.value(), p.last.value()), (-10, 1))
        self._click(3, 180)
        self._wait(lambda: not p.preview_pending)
        self.assertEqual(p.frame.value(), -7)
        p.mode.setCurrentIndex(p.mode.findData("measure"))
        self._click(1, 197)
        self._click(10, 170)
        QTest.mouseClick(p.wrap, Qt.LeftButton)
        self._click(1, 354)
        self._click(10, 390)
        self.assertEqual(p.rates.rowCount(), 2)
        rate = lambda row: float(p.rates.item(row, 3).text().split()[0])
        self.assertAlmostEqual(rate(0), -3 * 2000 / 360, delta=2)
        self.assertAlmostEqual(rate(1), 4 * 2000 / 360, delta=2)

        p.chart.zoom_at(0.5, 0.5)
        self.assertGreater(p.chart._domain()[0], p.chart.result.times[0])
        original = p.chart._domain()
        p.slider.setValue(11)
        self._wait(lambda: not p.preview_pending)
        left, right = p.chart._domain()
        self.assertAlmostEqual(right - left, original[1] - original[0])
        self.assertAlmostEqual(right, p.chart.result.times[-1])
        p.slider.setValue(3)
        self._wait(lambda: not p.preview_pending)
        QTest.mouseClick(p.fit, Qt.LeftButton)
        self.assertEqual(p.chart._domain(), (p.chart.result.times[0], p.chart.result.times[-1]))
        for kind, suffix in [("png", "png"), ("rates", "csv"), ("map", "csv")]:
            output = self.folder / f"output-{kind}.{suffix}"
            with patch.object(QFileDialog, "getSaveFileName", return_value=(str(output), "")):
                p._export(kind)
            self._wait(lambda: not p.busy())
            if kind == "png":
                self.assertTrue(output.read_bytes().startswith(b"\x89PNG"))
            elif kind == "map":
                m = np.loadtxt(output, skiprows=1, delimiter=",")
                np.testing.assert_allclose(m[:, 0], p.chart.result.indices - 10)
                np.testing.assert_allclose(m[:, 2:], p.chart.result.intensity, rtol=1e-6)
            else:
                self.assertEqual(len(output.read_text().splitlines()), 3)

        state = p.settings()
        # Loading a different job with the workspace hidden must not run its scan yet.
        p.hide()
        p.apply_settings(state)
        self.assertIsNone(p.scan)
        p.set_sources([self.path], str(self.path), 0)
        p.show()
        self._wait(lambda: p.chart.result is not None)
        self.assertTrue(p.wrap.isChecked())
        self.assertEqual(p.rates.rowCount(), 2)
        self.assertEqual(p.frame.value(), -7)

        p.mode.setCurrentIndex(p.mode.findData("detail"))
        start = p.chart.screen_point(8, 90).toPoint()
        end = p.chart.screen_point(2, 90).toPoint()
        QTest.mousePress(p.chart, Qt.LeftButton, pos=start)
        QTest.mouseMove(p.chart, end)
        QTest.mouseRelease(p.chart, Qt.LeftButton, pos=end)
        self._wait(lambda: p.chart.result is not None and not p.busy())
        np.testing.assert_array_equal(p.chart.result.indices, np.arange(2, 9))
        self.assertEqual(p.sampling.currentData(), "all")
        self.assertEqual((p.first.value(), p.last.value()), (-8, -2))

    def test_image_edits_and_display_contrast_are_separate_from_measurements(self):
        p = self.panel
        self._analyze()
        data = p.chart.result.intensity.copy()
        p.contrast.setCurrentIndex(1)
        self._wait(lambda: not p.preview_pending)
        np.testing.assert_array_equal(p.chart.result.intensity, data)
        p.contrast.setCurrentIndex(0)
        self._wait(lambda: not p.preview_pending)
        np.testing.assert_array_equal(p.chart.result.intensity, data)
        low = np.linspace(23, 48, 256).reshape(16, 16).astype(np.uint16)
        self.assertGreater(
            np.ptp(_stretch_preview(low, 0, 4095)), np.ptp((low / 4095 * 255).astype(np.uint8))
        )
        flat = np.full((64, 64), 40, dtype=np.uint16)
        self.assertEqual(np.unique(_stretch_preview(flat, 0, 4095)).tolist(), [2])
        rect = p.view.image_rect()

        def viewport(x, y):
            return QPoint(
                round(rect.x() + (x + 0.5) * rect.width() / p.info.width),
                round(rect.y() + (y + 0.5) * rect.height() / p.info.height),
            )

        start = viewport(self.ring[0] + self.ring[3], self.ring[1])
        end = viewport(self.ring[0] + self.ring[3] + 5, self.ring[1])
        QTest.mousePress(p.view, Qt.LeftButton, pos=start)
        QTest.mouseMove(p.view, end)
        QTest.mouseRelease(p.view, Qt.LeftButton, pos=end)
        self.assertIsNone(p.chart.result)
        self.assertAlmostEqual(p.state["ring"][3], self.ring[3] + 5, delta=0.5)
        self.assertEqual(p.state["ring"][:3], self.ring[:3])
        QTest.mouseClick(p.view, Qt.LeftButton, pos=viewport(56, 47))
        np.testing.assert_allclose(p.state["ring"][:2], [56, 47], atol=0.5)

    def test_chart_gaps_are_neither_drawn_nor_clickable(self):
        self._analyze()
        chart = self.panel.chart
        times = chart.result.times.copy()
        times[5:] += 0.006
        chart.set_map(replace(chart.result, times=times))
        chart._raster(900)
        t = (times[4] + times[5]) / 2
        fraction = (t - times[0]) / (times[-1] - times[0])
        pixel = chart.image.pixelColor(round(fraction * 899), 180)
        self.assertEqual(pixel.getRgb()[:3], (47, 55, 68))
        rect = chart.plot_rect()
        self.assertIsNone(chart._point(rect.x() + fraction * rect.width(), rect.center().y()))
