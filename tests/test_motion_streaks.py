"""Cart and light fixtures with known image directions, jitter, and missing samples."""

from dataclasses import replace
import os
import threading
import unittest
from concurrent.futures import CancelledError

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from angular_motion import AngularMap
from angular_motion_chart import AngularChart, DirectionChart
from angular_motion_timeline import AngularTimeline
from motion_streaks import extract_streaks, streak_raster, StreakLines, BACKGROUND


def light_map(axis="rotation", n=280):
    t = np.arange(n)
    width = 180
    x = np.arange(width)
    if axis == "rotation":
        centers = [(20 + 3.0 * t, 4.0), (97 - 2.0 * t, 3.0)]
    else:
        centers = [(30 + 0.4 * t, 3.0)] if axis == "x" else [(144 - 0.35 * t, 3.0)]
    film = np.zeros((n, width))
    for pos, blur in centers:
        distance = x[None, :] - pos[:, None]
        if axis == "rotation":
            distance = (distance + width / 2) % width - width / 2
        film += 40 * np.exp(-((distance / blur) ** 2) * 0.5)
    film += np.random.default_rng(22).normal(0, 0.08, film.shape)
    coords = x * 2 + 1 if axis == "rotation" else x + 20.5
    return AngularMap(film.astype(np.float32), t, t * 0.001, coords, -100, "Recorded", 0, "", axis)


class OpticalSlopeTests(unittest.TestCase):
    def test_opposite_circular_slopes_and_shared_seam(self):
        m = light_map()
        l = extract_streaks(m)
        positive = l.rates[l.rates > 0]
        negative = l.rates[l.rates < 0]
        self.assertGreater(len(positive), 210)
        self.assertGreater(len(negative), 210)
        self.assertAlmostEqual(np.median(positive), 3 * 1000 / 180, delta=0.15)
        self.assertAlmostEqual(np.median(negative), -2 * 1000 / 180, delta=0.15)
        self.assertTrue(np.any(l.starts + l.deltas > 179.5))
        # At full range and with zoom, both directions retain the same colors.
        for lo, hi in [(0, 0.279), (0.122, 0.17)]:
            rgb = streak_raster(m, l, 560, 200, lo, hi, l.scale)
            self.assertTrue(np.any(rgb[:, :, 0] > rgb[:, :, 2].astype(float) + 45))
            self.assertTrue(np.any(rgb[:, :, 2] > rgb[:, :, 0].astype(float) + 45))

    def test_linear_rates_do_not_depend_on_pixel_axis_offset(self):
        for axis, speed in (("x", 400), ("y", -350)):
            m = light_map(axis)
            l = extract_streaks(m)
            self.assertGreater(len(l.rows), 240)
            self.assertAlmostEqual(np.median(l.rates), speed, delta=2.0)

    def test_noise_flash_still_and_unreadable_sectors(self):
        m = light_map(n=200)
        n = len(m.times)
        w = len(m.coordinates)
        rng = np.random.default_rng(13)
        noise = rng.normal(10, 1, (n, w))
        noise[75:85] += 200.0
        self.assertEqual(len(extract_streaks(replace(m, intensity=noise)).rows), 0)
        static = 10 + 50 * np.exp(-0.5 * ((np.arange(w) - 52) / 4.0) ** 2) + rng.normal(0, 0.05, (n, w))
        still = extract_streaks(replace(m, intensity=static))
        self.assertGreater(len(still.rows), 190)
        self.assertTrue(np.all(still.rates == 0))
        data = m.intensity.copy()
        data[109:113] = np.nan
        data[:, 23:28] = np.nan
        times = m.times.copy()
        times[150:] += 0.009
        l = extract_streaks(replace(m, intensity=data, times=times))
        self.assertFalse(np.any(np.isin(l.rows, [108, 109, 110, 111, 112, 149])))
        samples = (l.starts[:, None] + l.deltas[:, None] * np.linspace(0, 1, 20)) % w
        self.assertFalse(np.any((samples >= 23) & (samples <= 27)))
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(CancelledError):
            extract_streaks(m, cancel)
        one = replace(m, intensity=data[:, :1], angle_degrees=m.coordinates[:1])
        self.assertEqual(len(extract_streaks(one).rows), 0)


class DirectionWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_hover_follows_the_rendered_stroke_between_samples_and_across_seam(self):
        m = light_map(n=4)
        direction = DirectionChart()
        self.addCleanup(direction.close)
        direction.resize(640, 360)
        direction.show()
        lines = StreakLines(
            rows=np.array([0]), starts=np.array([175.0]), deltas=np.array([16.0]),
            rates=np.array([88.9]), scale=90, confidence=np.array([1.0]),
        )
        direction.set_maps({"rotation": m}, {"rotation": lines})
        self.app.processEvents()
        # At 3/8 of the interval the center has wrapped from 351° to 3°.
        point = direction.screen_point(0.375, 3.0).toPoint()
        QTest.mouseMove(direction, point)
        self.assertIn("CW · apparent slope", direction.toolTip())
        self.assertIn("No clear streak", direction.reading("rotation", 1, 31.0, seconds=0.00125))

    def test_xy_measurements_and_linked_navigators(self):
        data = {k: light_map(k) for k in ("x", "y")}
        brightness = AngularChart()
        direction = DirectionChart(time_view=brightness.time_view)
        overview = AngularTimeline(direction, "Direction")
        for widget in (brightness, direction, overview):
            widget.resize(740, 270 if widget is not overview else 32)
            widget.show()
            self.addCleanup(widget.close)
        brightness.set_maps(data)
        direction.set_maps(data, {k: extract_streaks(m) for k, m in data.items()})
        self.app.processEvents()
        self.assertTrue(overview.isVisible())
        self.assertIs(brightness.result, data["x"])
        brightness.zoom_at(0.5, 0.32)
        self.assertEqual(direction._domain(), brightness._domain())
        QTest.mouseClick(overview, Qt.LeftButton, pos=overview.rect().center())
        self.assertEqual(brightness._domain(), direction._domain())
        brightness.reset_zoom()
        brightness.set_mode("measure")
        events = []
        brightness.measuredAxis.connect(lambda axis, pair: events.append((axis, pair)))

        def click(i, value, axis):
            QTest.mouseClick(
                brightness, Qt.LeftButton, pos=brightness.screen_point(i, value, axis).toPoint()
            )

        click(40, 151.5, "y")
        click(52, 65.5, "x")
        self.assertFalse(events)
        click(90, 134.5, "y")
        self.assertEqual(events[0][0], "y")
        self.assertAlmostEqual(events[0][1][0][1], 151.5, delta=1.5)
        self.assertIn("up", direction.reading("y", 90, 144 - 90 * 0.35 + 20.5))
        image = direction.raster_for_domain(160, *direction._domain(), height=98)
        self.assertFalse(image.isNull())
        self.assertEqual(image.height(), 98)
