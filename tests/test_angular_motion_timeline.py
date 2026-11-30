import os
import sys
import unittest
from pathlib import Path

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app-source/modules/trackmeasure"))
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from angular_motion import AngularMap
from angular_motion_chart import AngularChart
from angular_motion_timeline import AngularTimeline


class AngularTimelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_long_map_opens_near_cursor_and_full_range_stays_navigable(self):
        frames = np.arange(2000)
        times = frames * .0001
        angles = np.arange(360) + .5
        brightness = np.cos(np.radians(angles[None, :] - frames[:, None])).astype(np.float32)
        data = AngularMap(brightness, frames, times, angles, 0, 'Recorded timestamps', 0, '')
        chart = AngularChart()
        timeline = AngularTimeline(chart)
        self.addCleanup(timeline.close)
        chart.resize(620, 290)
        timeline.resize(620, 32)
        chart.position = 1000
        chart.set_map(data)
        self.assertTrue(timeline.isVisible())
        start, end = chart._domain()
        self.assertAlmostEqual((start+end)/2, times[1000])
        self.assertAlmostEqual(end-start, .016)
        self.assertFalse(timeline.grab().isNull())
        chart.reset_zoom()
        self.assertEqual(chart._domain(), (times[0], times[-1]))
        selected = []
        chart.seekFrame.connect(selected.append)
        QTest.mouseClick(timeline, Qt.LeftButton, pos=QPoint(520, 16))
        self.assertGreater(selected[-1], 1500)
        self.assertLess(chart._domain()[1]-chart._domain()[0], .017)
        self.assertIs(chart.result, data)
        chart.set_map(None)
        self.assertTrue(timeline.isHidden())
