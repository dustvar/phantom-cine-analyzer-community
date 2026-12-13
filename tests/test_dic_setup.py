"""Exercise setup using synthetic stereo TIFFs. No external media or MATLAB required."""

import csv
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image
from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from dic_setup import StereoSetup
from dic_sources import open_source
from dic_ui import DICPanel


class SetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        for cam in ("Camera_1", "Camera_2"):
            (self.folder / cam).mkdir()
        with (self.folder / "frame_map.csv").open("w", newline="") as stream:
            csvfile = csv.writer(stream)
            csvfile.writerow(["filename", "cine_frame", "capture_fps"])
            for i in range(4):
                name = f"frame_{i + 1:04d}.tif"
                for cam in ("Camera_1", "Camera_2"):
                    image = Image.fromarray(np.full((240, 320), 64 + i, np.uint8))
                    image.save(self.folder / cam / name)
                csvfile.writerow([name, i - 3, 38000])
        self.setup = StereoSetup()
        self.addCleanup(self.setup.close)
        self.addCleanup(self.setup.close_source)
        self.setup.resize(1040, 648)
        self.setup.show()
        self.requests = []
        self.setup.request.connect(self.requests.append)
        self.app.processEvents()

    def click(self, w, **kwargs):
        self.assertTrue(w.isVisible() and w.isEnabled())
        QTest.mouseClick(w, Qt.LeftButton, **kwargs)
        self.app.processEvents()

    def calibrate(self):
        s = self.setup
        self.assertFalse(s.next.isEnabled())
        s.accept_source(open_source(self.folder), [self.folder])
        self.assertEqual((s.first.value(), s.last.value(), s.rate.value()), (-3, 0, 38000))
        self.assertFalse(s.rate.isEnabled())
        s.slider.setValue(1)
        self.click(s.set_in)
        self.assertEqual(s.first.value(), -2)
        self.assertEqual(s.pair_count(), 3)
        self.click(s.next)
        self.assertFalse(s.next.isEnabled())
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.folder)):
            s._calibrate(True)
        self.click(s.cal_button)
        self.assertEqual(
            self.requests.pop(),
            dict(mode="calibrate", width=320, height=240, calibration=str(self.folder), square=15),
        )
        s.accept_calibration(
            ({"baseline": np.array([[420.0]]), "calibrationError": np.array([[0.25]])}, b"checked")
        )
        self.assertEqual(s.checked.read_bytes(), b"checked")
        self.click(s.next)

    def test_complete_click_workflow_and_reference_change(self):
        self.calibrate()
        s = self.setup
        self.assertFalse(s.next.isEnabled())
        self.click(s.left, pos=s.left.rect().center())
        self.assertEqual(s.radius.value(), 60)
        self.assertFalse(s.next.isEnabled())
        self.click(s.right, pos=s.right.rect().center())
        self.click(s.next)
        self.assertEqual(s.step, 3)
        self.click(s.next)
        cfg = self.requests.pop()
        self.assertEqual(cfg["mode"], "analyze")
        self.assertEqual(cfg["span"], [1, 3])
        self.assertEqual((cfg["radius"], cfg["pitch"], cfg["subset"]), (60, 2, 13))
        np.testing.assert_allclose(cfg["center"], [160, 120], atol=2)
        np.testing.assert_allclose(cfg["seed2"], [160, 120], atol=2)
        self.click(s.steps[0])
        s.first.setValue(-3)
        self.assertIsNone(s.left.center)
        self.assertIsNone(s.right.center)
        self.assertFalse(s.steps[3].isEnabled())

    def test_limits_and_invalidated_calibration(self):
        self.calibrate()
        s = self.setup
        self.click(s.left, pos=(s.left.rect_image().topLeft() + QPointF(5, 5)).toPoint())
        self.click(s.right, pos=s.right.rect().center())
        self.assertFalse(s.next.isEnabled())
        self.assertIn("inside", s.detail.text())
        self.click(s.left, pos=s.left.rect().center())
        self.assertIsNone(s.right.center)
        self.click(s.right, pos=s.right.rect().center())
        self.assertTrue(s.next.isEnabled())
        self.click(s.steps[1])
        s.square.setValue(10)
        self.assertIsNone(s.checked)
        self.assertFalse(s.steps[2].isEnabled())
        self.assertFalse(s.rig.isEnabled())

    def test_live_panel_paints_and_returns_from_setup(self):
        panel = DICPanel()
        self.addCleanup(panel.close)
        self.addCleanup(panel.shutdown)
        panel.resize(1040, 640)
        panel.show()
        self.app.processEvents()
        self.assertFalse(panel.grab().isNull())
        self.click(panel.new)
        self.assertEqual(panel.stack.currentWidget(), panel.setup)
        self.click(panel.setup.prev)
        self.assertEqual(panel.stack.currentWidget(), panel.start)
