import os
import sys
import unittest
from pathlib import Path

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app-source/modules/trackmeasure"))
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from angular_motion import AngularMap
from angular_motion_chart import AngularChart, DirectionChart, PLAYHEAD
from angular_motion_timeline import AngularTimeline


class AngularTimelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_long_map_opens_near_cursor_and_full_range_stays_navigable(self):
        frames = np.arange(2000)
        times = frames * 0.0001
        angles = np.arange(360) + 0.5
        brightness = np.cos(np.radians(angles[None, :] - frames[:, None])).astype(np.float32)
        data = AngularMap(brightness, frames, times, angles, 0, "Recorded timestamps", 0, "")
        chart = AngularChart()
        timeline = AngularTimeline(chart)
        self.addCleanup(timeline.close)
        chart.resize(620, 290)
        timeline.resize(620, 32)
        chart.position = 1000
        chart.set_map(data)
        self.assertTrue(timeline.isVisible())
        start, end = chart._domain()
        self.assertAlmostEqual((start + end) / 2, times[1000])
        self.assertAlmostEqual(end - start, 0.016)
        self.assertFalse(timeline.grab().isNull())
        chart.reset_zoom()
        self.assertEqual(chart._domain(), (times[0], times[-1]))
        selected = []
        chart.seekFrame.connect(selected.append)
        QTest.mouseClick(timeline, Qt.LeftButton, pos=QPoint(520, 16))
        self.assertGreater(selected[-1], 1500)
        self.assertLess(chart._domain()[1] - chart._domain()[0], 0.017)
        self.assertIs(chart.result, data)
        chart.set_map(None)
        self.assertTrue(timeline.isHidden())

    def test_shared_time_across_wheel_pan_playhead_and_joined_wide_bars(self):
        frames = np.arange(2048)
        times = frames * 0.0001
        angles = np.arange(36) * 10 + 5
        brightness = np.cos(np.radians(angles[None, :] - frames[:, None])).astype(np.float32)
        data = AngularMap(brightness, frames, times, angles, -500, "Recorded timestamps", 0, "")
        upper = AngularChart()
        lower = DirectionChart(time_view=upper.time_view)
        bars = (
            AngularTimeline(upper, "Brightness", joined="below"),
            AngularTimeline(lower, "Direction", joined="above"),
        )
        for widget in (upper, lower, *bars):
            widget.resize(840, 32) if widget in bars else widget.resize(540, 240)
            self.addCleanup(widget.close)
        upper.position = 800
        upper.set_map(data)
        lower.set_maps({"rotation": data})
        self.assertEqual(lower.position, 800)
        self.assertEqual(lower._domain(), upper._domain())
        self.assertAlmostEqual(sum(upper._domain()) / 2, times[800])
        first_domain = upper._domain()
        plot = lower.plot_rect()
        pos = QPointF(plot.x() + 0.75 * plot.width(), plot.center().y())
        wheel = QWheelEvent(
            pos, pos, QPoint(), QPoint(0, 120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False
        )
        self.app.sendEvent(lower, wheel)
        lo, hi = upper._domain()
        self.assertEqual((lo, hi), lower._domain())
        self.assertAlmostEqual(hi - lo, 0.8 * (first_domain[1] - first_domain[0]))
        self.assertAlmostEqual(
            lo + 0.75 * (hi - lo), first_domain[0] + 0.75 * (first_domain[1] - first_domain[0])
        )
        seeks = []
        upper.seekFrame.connect(seeks.append)
        start = upper.plot_rect().center().toPoint()
        end = start + QPoint(57, 2)
        QTest.mousePress(upper, Qt.LeftButton, pos=start)
        QTest.mouseMove(upper, end)
        QTest.mouseRelease(upper, Qt.LeftButton, pos=end)
        self.assertFalse(seeks, "A pan should leave the selected source frame alone.")
        self.assertLess(lower._domain()[0], lo)
        self.assertEqual(lower._domain(), upper._domain())
        QTest.mouseClick(upper, Qt.LeftButton, pos=end)
        self.assertEqual(len(seeks), 1)
        lower.reset_zoom()
        self.assertIsNone(upper.view_domain)
        self.assertEqual(bars[0]._strip().bottom(), bars[0].height())
        self.assertEqual(bars[1]._strip().top(), 0)
        self.assertGreater(bars[1]._strip().width(), upper.width())
        bar = bars[1]
        bar.chart.seekFrame.connect(lambda f: setattr(upper, "position", f))
        rect = bar._strip()
        QTest.mouseClick(bar, Qt.LeftButton, pos=QPoint(round(rect.left() + 0.81 * rect.width()), 16))
        self.assertEqual(upper.position, lower.position)
        self.assertAlmostEqual(upper.position / len(frames), 0.81, delta=0.002)
        self.assertEqual(upper._domain(), lower._domain())
        self.assertLess(upper._domain()[1] - upper._domain()[0], 0.017)

        # A single frame coordinate drives all four columns. The overview strips
        # span the whole panel while the data plots share a smaller time window.
        for widget in (upper, lower, *bars):
            frame_time = times[upper.position]
            if widget in bars:
                r = widget._strip()
                x = r.left() + frame_time / times[-1] * r.width()
            else:
                r = widget.plot_rect()
                x = widget.screen_point(upper.position, 0).x()
            image = widget.grab().toImage()
            dpr = image.devicePixelRatio()
            color = image.pixelColor(round(round(x) * dpr), round((r.top() + r.height() * 0.18) * dpr))
            self.assertEqual(color.name(), PLAYHEAD.name())
