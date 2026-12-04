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

from angular_motion_ui import AngularMotionPanel, _stretch_preview, validate_angular_settings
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
        self.panel._set_region({"shape": "annulus", "geometry": list(self.ring)})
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

    def test_xy_maps_shared_navigation_measurements_and_export(self):
        p = self.panel
        p.shape.setCurrentIndex(p.shape.findData("rectangle"))
        p.projection.setCurrentIndex(p.projection.findData("xy"))
        QTest.mouseClick(p.analyze, Qt.LeftButton)
        self._wait(lambda: bool(p.maps))
        self.assertEqual(tuple(p.chart.maps), ("x", "y"))
        self.assertEqual(tuple(p.direction_chart.maps), ("x", "y"))
        self.assertTrue(p.timeline.isVisible() and p.direction_timeline.isVisible())
        self.assertFalse(p.wrap.isVisible())
        p.direction_chart.zoom_at(.2, .35)
        lower_domain = p.direction_chart._domain()
        self.assertEqual(p.chart._domain(), lower_domain)
        p.chart.zoom_at(.9, .5)
        upper_domain = p.chart._domain()
        self.assertNotEqual(upper_domain, lower_domain)
        self.assertEqual(p.direction_chart._domain(), upper_domain)
        p.chart.seekFrame.emit(8)
        self._wait(lambda: not p.preview_pending)
        self.assertEqual(p.direction_chart._domain(), upper_domain)
        self.assertEqual(p.direction_chart.position, 8)
        p.direction_chart.seekFrame.emit(2)
        self._wait(lambda: not p.preview_pending)
        self.assertEqual(p.chart._domain(), upper_domain)
        self.assertEqual(p.frame.value(), p.info.first + 2)
        self.assertEqual(p.chart.position, p.direction_chart.position)
        p.chart.reset_zoom()
        p.mode.setCurrentIndex(p.mode.findData("measure"))
        for axis in ("y", "x"):
            for frame, pixel in ((1, 50), (7, 55)):
                pt = p.chart.screen_point(frame, pixel, axis).toPoint()
                QTest.mouseClick(p.chart, Qt.LeftButton, pos=pt)
        self.assertEqual(p.rates.rowCount(), 2)
        self.assertIn("px/s", p.rates.item(0,3).text())
        self.assertEqual(p.rates.item(0, 1).text(), "Right")
        self.assertEqual(p.rates.item(1, 1).text(), "Down")
        saved = p.settings()
        for kind, suffix in (("direction", "png"), ("map", "csv")):
            dest = self.folder / f"xy-{kind}.{suffix}"
            with patch.object(QFileDialog, "getSaveFileName", return_value=(str(dest), "")):
                p._export(kind)
            self._wait(lambda: not p.busy())
            if kind == "direction":
                self.assertTrue(dest.read_bytes().startswith(b"\x89PNG"))
            else:
                headings = dest.read_text().splitlines()[0]
                self.assertIn("_x_px", headings)
                self.assertIn("_y_px", headings)
        p.apply_settings(saved)
        self._wait(lambda: bool(p.maps))
        self.assertEqual(p.settings(), saved)
        p.shape.setCurrentIndex(p.shape.findData("freehand"))
        self.assertFalse(p.analyze.isEnabled())
        self.assertFalse(p.maps)

    def test_annulus_follow_pins_displayed_frame_and_only_draws_measured_centers(self):
        p = self.panel
        self._analyze()
        original = p.chart.result
        center = np.array(self.ring[:2])
        indices = np.array([2, 4, 6])
        centers = np.array([center, center + [5, -3], [np.nan, np.nan]])
        tracked = replace(original, indices=indices, times=original.times[indices],
                          intensity=original.intensity[indices].copy(), centers=centers)
        tracked.intensity[-1] = np.nan
        p.seek(2)
        self._wait(lambda: not p.preview_pending)
        p.follow.click()
        self.assertEqual(p.settings()["follow_reference"], 2)
        self.assertFalse(p.maps)
        self.assertIn("-8", p.reference_button.text())
        p.seek(4)
        self._wait(lambda: not p.preview_pending)
        self.assertIsNone(p.view.region)
        self.assertIn("Analyze", p.view.lock_label.text())
        with patch("angular_motion_ui.scan_region", return_value={"rotation": tracked}) as scan:
            p.analyze.click()
            self._wait(lambda: bool(p.maps))
        self.assertEqual(scan.call_args.kwargs["follow_reference"], 2)
        self.assertIs(scan.call_args.kwargs["follow_denoise"], True)
        np.testing.assert_allclose(p.view.region["geometry"][:2], centers[1])
        self.assertFalse(p.view.editable)
        self.assertEqual(p.state["ring"], self.ring)
        for index, label in ((3, "Unsampled frame"), (6, "Lock lost"), (10, "Outside analyzed range")):
            p.seek(index)
            self._wait(lambda: not p.preview_pending)
            self.assertIsNone(p.view.region)
            self.assertEqual(p.view.lock_label.text(), label)
        p.mode.setCurrentIndex(p.mode.findData("measure"))
        self._click(6, 200)
        self.assertIsNone(p.chart.first_point)
        self._click(4, 200)
        self.assertIsNotNone(p.chart.first_point)
        p.mode.setCurrentIndex(0)
        saved = p.settings()
        self.assertEqual(validate_angular_settings(saved), saved)
        old = dict(saved)
        del old["follow_reference"]
        self.assertIsNone(validate_angular_settings(old)["follow_reference"])
        dest = self.folder / "follow.csv"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(dest), "")):
            p._export("map")
        self._wait(lambda: not p.busy())
        np.testing.assert_allclose(np.loadtxt(dest, delimiter=",", skiprows=1)[:, 2:4], centers)
        self.assertIn("annulus_center_x_px,annulus_center_y_px", dest.read_text().splitlines()[0])

        p.reference_button.click()
        self._wait(lambda: not p.preview_pending)
        self.assertEqual(p.state["position"], 2)
        self.assertTrue(p.view.editable)
        self.assertEqual(p.view.lock_label.text(), "Reference frame")
        p.seek(4)
        self._wait(lambda: not p.preview_pending)
        p.repin_action.trigger()
        self.assertEqual(p.state["follow_reference"], 4)
        np.testing.assert_allclose(p.state["ring"][:2], centers[1])
        self.assertEqual(validate_angular_settings(p.settings()), p.settings())
        self.assertFalse(p.maps)
        p.denoise_action.trigger()
        self.assertFalse(p.settings()["follow_denoise"])
        with patch("angular_motion_ui.scan_region", return_value={"rotation": tracked}) as scan:
            p.analyze.click()
            self._wait(lambda: bool(p.maps))
        self.assertIs(scan.call_args.kwargs["follow_denoise"], False)
        p.denoise_action.trigger()
        self.assertFalse(p.maps)
        p.shape.setCurrentIndex(p.shape.findData("circle"))
        self.assertIsNone(p.state["follow_reference"])
        self.assertFalse(p.follow.isVisible())

    def test_keyboard_can_toggle_follow_after_reopening_a_job(self):
        p = self.panel
        p.apply_settings(p.settings())
        self._wait(lambda: p.info is not None and not p.preview_pending)
        p.follow.setFocus()
        QTest.keyClick(p.follow, Qt.Key_Space)
        self.assertTrue(p.follow.isChecked())
        self.assertEqual(p.state["follow_reference"], p._displayed_index)
        self.assertEqual(p.transport.speed, 0)
        QTest.keyClick(p.follow, Qt.Key_Space)
        self.assertFalse(p.follow.isChecked())
        self.assertIsNone(p.state["follow_reference"])
        self.assertEqual(p.transport.speed, 0)

    def test_saved_linear_follow_measurement_can_use_source_relative_negative_coordinate(self):
        from workspace_job import validate_angular_sources
        state = dict(self.panel.settings(), ring=[1., 40., 12., 22.], follow_reference=0,
                     projection="xy", linear_measurements={"x": [[[2, -5.], [4, 11.]]], "y": []})
        validate_angular_sources({"angular_motion": state})
        with self.assertRaises(ValueError):
            validate_angular_sources({"angular_motion": dict(state, follow_reference=None)})
        state["linear_measurements"]["x"][0][0][1] = -1000.
        with self.assertRaises(ValueError):
            validate_angular_sources({"angular_motion": state})

    def test_full_width_navigators_separate_preview_from_transport(self):
        self._analyze()
        p = self.panel
        for width, height in ((1360, 810), (810, 585)):
            p.resize(width, height)
            self.app.processEvents()
            self.app.processEvents()

            def origin(widget):
                return widget.mapTo(p, QPoint(0, 0))

            upper, lower = origin(p.timeline), origin(p.direction_timeline)
            self.assertEqual(upper.y()+p.timeline.height(), lower.y())
            self.assertEqual(upper.x(), lower.x())
            self.assertEqual(p.timeline.width(), p.direction_timeline.width())
            self.assertLessEqual(upper.x(), origin(p.view).x())
            self.assertGreaterEqual(upper.x()+p.timeline.width(), origin(p.chart).x()+p.chart.width())
            self.assertLessEqual(origin(p.view).y()+p.view.height(), upper.y())
            self.assertGreaterEqual(origin(p.transport).y(), lower.y()+p.direction_timeline.height())
            self.assertEqual(origin(p.chart).x(), origin(p.direction_chart).x())
            self.assertEqual(p.chart.width(), p.direction_chart.width())
            self.assertGreater(p.timeline._strip().width(), p.chart.plot_rect().width()+p.view.width()-12)
        p.panes.lower.moveSplitter(285, 1)
        self.app.processEvents()
        self.assertEqual(p.panes.upper.sizes(), p.panes.lower.sizes())
        self.assertEqual(origin(p.chart).x(), origin(p.direction_chart).x())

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
