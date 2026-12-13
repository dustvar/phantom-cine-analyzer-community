"""Offscreen checks for the calibrated camera and checkerboard inspector."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import Qt, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from dic_rig import RigView


def geometry(golf):
    corners = np.array(
        [[-75.0, -60.0, 800.0], [75.0, -60.0, 800.0], [75.0, 60.0, 800.0], [-75.0, 60.0, 800.0]]
    )
    d = dict(
        cameras=np.array([[0.0, 0.0, 0.0], [-385.0, -60.0, 72.0]]),
        rotation=np.stack([np.eye(3), np.eye(3)], axis=2),
        boards=np.stack([corners + [i, 0, i] for i in range(20)], axis=2),
        boardSquares=np.array([[10, 8]]),
        calibrationError=np.array([[0.23]]),
    )
    if golf:
        d.update(
            up=np.array([0.0, -0.78, -0.63]),
            tee=np.array([32.0, 23.0, 964.0]),
            groundZ=np.array([[-680.3]]),
            ballRadius=np.array([[21.2]]),
        )
    return d


class RigViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = RigView()
        self.view.resize(610, 360)
        self.view.show()
        self.addCleanup(self.view.close)

    def test_golf_level_transform_preserves_distances_and_source_data(self):
        data = geometry(True)
        original = {k: v.copy() for k, v in data.items()}
        self.view.set_geometry(data)
        scene = self.view.scene
        self.assertAlmostEqual(scene.cameras[0, 2], scene.cameras[1, 2])
        np.testing.assert_allclose(
            np.linalg.norm(scene.cameras - scene.tee, axis=1),
            np.linalg.norm(data["cameras"] - data["tee"], axis=1),
        )
        self.assertTrue(scene.aim_tee)
        self.assertAlmostEqual(np.linalg.norm(scene.boards[0, 0] - scene.boards[0, 1]), 150)
        for k, value in data.items():
            np.testing.assert_array_equal(value, original[k])

    def test_step_and_rotate(self):
        view = self.view
        seen = []
        view.poseChanged.connect(seen.append)
        view.set_geometry(geometry(True))
        self.assertEqual(seen, [10])
        QTest.mouseClick(view.next, Qt.LeftButton)
        self.assertFalse(view.scene.aim_tee)
        self.assertEqual(seen[-1], 11)
        view.slider.setValue(19)
        self.assertEqual(seen[-1], 19)
        self.assertFalse(view.next.isEnabled())
        QTest.mouseClick(view.focus, Qt.LeftButton)
        self.assertTrue(view.scene.focus)
        QTest.mouseClick(view.all_poses, Qt.LeftButton)
        self.assertFalse(view.grab().isNull())
        QTest.mouseClick(view.top, Qt.LeftButton)
        self.assertEqual(view.scene.pitch, 90)
        QTest.mousePress(view.scene, Qt.LeftButton, pos=QPoint(30, 100))
        QTest.mouseMove(view.scene, QPoint(140, 80))
        QTest.mouseRelease(view.scene, Qt.LeftButton, pos=QPoint(140, 80))
        self.assertNotEqual(view.scene.yaw, 0)
        QTest.mouseClick(view.home, Qt.LeftButton)
        self.assertEqual(view.scene.yaw, 0)
        self.assertTrue(view.scene.aim_tee)
        self.assertFalse(view.scene.show_all)

    def test_without_gravity_or_board(self):
        data = geometry(False)
        self.view.set_geometry(data)
        self.assertIsNone(self.view.scene.tee)
        self.assertEqual(self.view.pose, 0)
        self.assertFalse(self.view.grab().isNull())
        del data["boards"], data["boardSquares"]
        self.view.set_geometry(data)
        self.assertFalse(self.view.focus.isVisible())
        self.assertFalse(self.view.grab().isNull())
        data["cameras"][1] = data["cameras"][0]
        with self.assertRaises(ValueError):
            self.view.set_geometry(data)
