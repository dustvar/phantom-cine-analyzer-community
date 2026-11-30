import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "app-source/modules/trackmeasure")
)

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from angular_motion_transport import AngularTransport


class AngularTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.pending = False
        self.requests = []
        self.widget = AngularTransport(preview_busy=lambda: self.pending)
        self.widget.seekRequested.connect(self.request)
        self.widget.sync(2, 11, -6)
        self.widget.setEnabled(True)
        self.widget.show()
        self.app.processEvents()
        self.addCleanup(self.widget.close)

    def request(self, index):
        self.requests.append(index)
        self.widget.sync(index, 11, -6)

    def test_native_frame_manual_controls_and_reverse_restart(self):
        w = self.widget
        self.assertEqual(w.frame.value(), -4)
        w.buttons["next_frame"].click()
        self.assertEqual(self.requests[-1], 3)
        w.frame.setValue(-1)
        self.assertEqual(self.requests[-1], 5)
        w.buttons["first"].click()
        self.assertEqual(self.requests[-1], 0)
        w.buttons["reverse"].click()
        self.assertEqual((w.position, w.speed), (10, -1))
        w.buttons["previous_frame"].click()
        self.assertEqual((w.position, w.speed), (9, 0))
        w.buttons["last"].click()
        self.assertEqual(w.position, 10)
        w.slider.setValue(4)
        self.assertEqual(w.frame.value(), -2)

    def test_slow_decode_does_not_starve_or_accumulate_requests(self):
        w = self.widget
        with patch("angular_motion_transport.monotonic") as clock:
            clock.return_value = 10.0
            w.fps.setValue(10.0)
            w.play(4)
            self.pending = True
            for elapsed in (0.03, 0.08):
                clock.return_value = 10.0 + elapsed
                w._tick()
            self.assertEqual(self.requests, [])
            self.pending = False
            clock.return_value = 10.1
            w._tick()
            self.assertEqual(self.requests, [6])
            clock.return_value = 10.5
            w._tick()
            self.assertEqual(self.requests, [6, 10])
            self.assertFalse(w.timer.isActive())
            w.play(-4)
            clock.return_value = 10.6
            w._tick()
            self.assertEqual(self.requests[-1], 6)
            QTest.keyClick(w, Qt.Key_Space)
            self.assertEqual(w.speed, 0)
            clock.return_value = 15.0
            w._tick()
            self.assertEqual(self.requests[-1], 6)

    def test_seek_while_playing_reanchors_and_hiding_pauses(self):
        w = self.widget
        with patch("angular_motion_transport.monotonic") as clock:
            clock.return_value = 0.0
            QTest.keyClick(w, Qt.Key_L)
            self.assertEqual(w.speed, 1)
            clock.return_value = 2.0
            w.sync(8, 11, -6)
            self.assertEqual(w.anchor, 8)
            clock.return_value = 2.04
            w._tick()
            self.assertEqual(self.requests, [9])
            w.hide()
            self.assertEqual(w.speed, 0)
