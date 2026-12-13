"""DIC camera conventions and headless viewport interaction."""

import os
import unittest

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from dic_mesh import MeshView, _basis, colors, warm_renderer


class MeshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        warm_renderer()

    def setUp(self):
        self.view = v = MeshView()
        self.addCleanup(v.close)
        self.vertices = np.array([[-1.0, -1.0, 3.0], [1.0, -1.0, 3.0], [1.0, 1.0, 3.0], [-1.0, 1.0, 3.0]])
        self.faces = np.array([[0, 1, 2], [2, 3, 0]])
        v.resize(470, 390)
        v.set_surface(self.vertices, self.faces, np.arange(4), 3)
        v.show()
        self.app.processEvents()

    def test_field_palette_matches_legend_range(self):
        c = colors(np.array([-0.5, 0, 0.4, 0.8, 0.9, np.nan]), 0.8)
        self.assertEqual(c.dtype, np.uint8)
        self.assertEqual(c.shape, (6, 3))
        np.testing.assert_equal(c[0], c[1])
        np.testing.assert_equal(c[3], c[4])
        self.assertGreater(c[2, 1], c[2, 0])
        self.assertGreater(c[3, 0], c[3, 1])
        self.assertFalse(c[-1].any())

    def test_probe_uses_front_surface_and_ignores_hidden_data(self):
        v = self.view
        vertices = np.vstack([self.vertices, self.vertices + [0, 0, 1]])
        # The frontmost measured point wins regardless of face order.
        for faces in (np.vstack([self.faces, self.faces + 4]), np.vstack([self.faces + 4, self.faces])):
            v.set_surface(vertices, faces, np.arange(8), 7)
            for view, near in (("front", True), ("back", False)):
                v.reset_view(view)
                self.app.processEvents()
                QTest.mouseMove(v, QPoint(176, 165 if near else 169))
                self.app.processEvents()
                self.assertGreaterEqual(v._probe, 0)
                self.assertEqual(v._probe < 4, near)

    def test_reject_invalid_faces_and_keep_missing_regions_open(self):
        v = self.view
        with self.assertRaises(ValueError):
            v.set_surface(self.vertices, [[-1, 1, 2]], np.arange(4), 3)
        v.reset_view("front")
        p = self.vertices.copy()
        p[1] = np.nan
        v.set_surface(p, self.faces, np.arange(4), 3, reference=(self.vertices, self.faces))
        self.app.processEvents()
        np.testing.assert_equal(v._surface[1], self.faces[1:])
        QTest.mouseMove(v, QPoint(275, 138))
        self.assertEqual(v._probe, -1)
        v.set_surface(p, [], np.arange(4), 3)
        self.app.processEvents()
        self.assertTrue((v._nodes == -1).all())
        v.clear()
        self.assertIsNone(v._surface)
        self.assertFalse(v.grab().isNull())

    def test_cube_clicks_select_faces_opposites_and_isometric(self):
        v = self.view
        for i in range(3):
            v.reset_view()
            self.app.processEvents()
            poly, target = v._targets[i]
            QTest.mouseClick(v, Qt.LeftButton, pos=poly.boundingRect().center().toPoint())
            self.app.processEvents()
            np.testing.assert_allclose(-_basis(v._yaw, v._pitch)[2], target, atol=1.0e-9)
            face = v._targets[0][0]
            QTest.mouseClick(v, Qt.LeftButton, pos=face.boundingRect().center().toPoint())
            self.app.processEvents()
            np.testing.assert_allclose(_basis(v._yaw, v._pitch)[2], target, atol=1.0e-9)
            corner, _ = v._targets[-1]
            QTest.mouseClick(v, Qt.LeftButton, pos=corner.center().toPoint())
            np.testing.assert_allclose(np.abs(_basis(v._yaw, v._pitch)[2]), np.full(3, 1 / np.sqrt(3)))

    def test_controls_and_frame_changes_preserve_the_camera(self):
        v = self.view
        QTest.keyClick(v, Qt.Key_1)
        np.testing.assert_allclose(_basis(v._yaw, v._pitch), np.eye(3))
        QTest.keyClick(v, Qt.Key_Plus)
        self.assertGreater(v._zoom, 1)
        for mod in (Qt.ShiftModifier, Qt.NoModifier):
            QTest.mousePress(v, Qt.LeftButton, mod, QPoint(130, 190))
            QTest.mouseMove(v, QPoint(190, 200))
            QTest.mouseRelease(v, Qt.LeftButton, mod, QPoint(190, 200))
        self.assertNotEqual(v._yaw, 0)
        np.testing.assert_equal(v._offset, [60.0, 10.0])
        center, yaw = v._center.copy(), v._yaw
        v.set_surface(self.vertices + 1.0, self.faces, np.arange(4), 4, edges=False)
        np.testing.assert_equal(v._center, center)
        self.assertEqual(v._yaw, yaw)
        QTest.keyClick(v, Qt.Key_F)
        self.assertEqual(v._zoom, 1)
        self.assertEqual(v._yaw, yaw)
        v._magnify(QPointF(150, 210), 0.5)
        QTest.mouseDClick(v, Qt.LeftButton, pos=QPoint(170, 160))
        self.assertEqual(v._zoom, 1)
        np.testing.assert_equal(v._offset, [0.0, 0.0])
