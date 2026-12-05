"""The same framing gestures must preserve pixel coordinates in both viewing workflows."""
import os
from pathlib import Path
import unittest

import numpy as np
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QNativeGestureEvent, QPointingDevice, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from camera_control_ui import _Preview
from view_inspection import PURPLE, YELLOW


class InspectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = _Preview()
        self.view.set_mode('linear')
        self.view.resize(600, 400)
        self.view.show()
        self.view.set_frame(np.full((400, 600), 64, dtype=np.uint8))
        self.app.processEvents()
        self.addCleanup(self.view.close)

    def test_pinch_wheel_pan_and_fit(self):
        v = self.view
        vp = v.viewport()
        pos = QPoint(390, 230)
        world = v.mapToScene(pos)
        global_pos = QPointF(vp.mapToGlobal(pos))
        native = QNativeGestureEvent(Qt.ZoomNativeGesture, QPointingDevice.primaryPointingDevice(), 2,
                                     QPointF(pos), QPointF(pos), global_pos, .5, QPointF())
        QApplication.sendEvent(vp, native)
        self.assertAlmostEqual(v._view_zoom, 1.5)
        QApplication.sendEvent(vp, QWheelEvent(QPointF(pos), global_pos, QPoint(), QPoint(0,120),
                                                Qt.NoButton, Qt.NoModifier, Qt.ScrollUpdate, False))
        self.assertAlmostEqual(v._view_zoom, 1.8)
        self.assertLess((world - v.mapToScene(pos)).manhattanLength(), 2)
        before = v.navigator_geometry()[1]
        QTest.mousePress(vp, Qt.LeftButton, pos=pos)
        QTest.mouseMove(vp, pos+QPoint(50, 30))
        QTest.mouseRelease(vp, Qt.LeftButton, pos=pos+QPoint(50, 30))
        area, visible = v.navigator_geometry()
        self.assertLess(visible.x(), before.x())
        self.assertLess(visible.y(), before.y())
        self.assertTrue(area.contains(visible))
        self.assertLess(visible.width(), area.width())
        qimage = vp.grab().toImage()
        self.assertEqual(qimage.pixelColor(visible.center().toPoint()).red(), 64)
        self.assertTrue(any(qimage.pixelColor(round(visible.left())+offset, int(visible.center().y())) == YELLOW
                            for offset in range(-1, 2)))
        v.set_frame(np.full((400, 600), 120, dtype=np.uint8))
        self.assertEqual(v.navigator_geometry()[1], visible)
        self.assertEqual(vp.grab().toImage().pixelColor(visible.center().toPoint()).red(),120)
        QTest.mouseClick(v.bar.fit, Qt.LeftButton)
        self.assertEqual(v._view_zoom, 1)
        self.assertTrue(v.navigator_geometry()[0].isEmpty())

    def test_resize_keeps_zoom_relative_to_fit(self):
        v = self.view
        v.resize(350, 250)
        self.app.processEvents()
        v.bar.plus.click()
        v.resize(850, 600)
        self.app.processEvents()
        scale = v.transform().m11()
        relative_zoom = v._view_zoom
        v.reset_view_zoom()
        self.assertAlmostEqual(scale / v.transform().m11(), relative_zoom, places=3)

    def test_live_orientation_matches_screen_axes_and_zoomed_navigator(self):
        v = self.view
        markers = np.array([[31, 81], [153, 222]], dtype=np.uint8)
        pixels = markers.repeat(120, axis=0).repeat(200, axis=1)
        original = pixels.copy()
        v.set_frame(pixels)

        def displayed_quadrants(rect):
            image = v.viewport().grab().toImage()
            dpr = image.devicePixelRatio()
            return [[image.pixelColor(round((rect.left() + x * rect.width()) * dpr),
                                      round((rect.top() + y * rect.height()) * dpr)).red()
                     for x in (.22, .78)] for y in (.22, .78)]

        def fitted(expected, portrait):
            bounds = v.viewportTransform().mapRect(v.sceneRect())
            self.assertEqual(bounds.width() < bounds.height(), portrait)
            self.assertLessEqual(bounds.width(), v.viewport().width() + 1)
            self.assertLessEqual(bounds.height(), v.viewport().height() + 1)
            np.testing.assert_array_equal(displayed_quadrants(bounds), expected)

        # After a turn, "horizontal" still mirrors what the user sees left to right.
        v.rotate_right_action.trigger()
        expected = np.rot90(markers, -1)
        fitted(expected, True)
        v.flip_horizontal_action.trigger()
        expected = np.fliplr(expected)
        fitted(expected, True)
        v.rotate_180_action.trigger()
        expected = np.rot90(expected, 2)
        fitted(expected, True)
        v.rotate_left_action.trigger()
        expected = np.rot90(expected)
        fitted(expected, False)
        v.flip_vertical_action.trigger()
        expected = np.flipud(expected)
        fitted(expected, False)
        v.rotate_left_action.trigger()
        fitted(np.rot90(expected), True)
        v.reset_orientation_action.trigger()
        fitted(markers, False)

        # Keep inspecting the same sensor location when an already-zoomed preview turns.
        v.zoom_at(v.viewport().rect().center(), 9)
        v.centerOn(220., 128.)
        center = v.viewport().rect().center()
        before = v.mapToScene(center)
        v.rotate_right_action.trigger()
        v.flip_vertical_action.trigger()
        self.assertLess((v.mapToScene(center) - before).manhattanLength(), 3)
        QTest.mousePress(v.viewport(), Qt.LeftButton, pos=center)
        QTest.mouseMove(v.viewport(), center + QPoint(32, 24))
        QTest.mouseRelease(v.viewport(), Qt.LeftButton, pos=center + QPoint(32, 24))
        current = v.mapToScene(center)
        self.assertGreater((current - before).manhattanLength(), 5)
        area, window = v.navigator_geometry()
        self.assertTrue(area.contains(window))
        self.assertGreater(area.height(), area.width())
        self.assertLess(window.height(), area.height())
        x = (window.center().x() - area.left()) / area.width()
        y = (window.center().y() - area.top()) / area.height()
        self.assertAlmostEqual(x, 1 - current.y() / pixels.shape[0], delta=.01)
        self.assertAlmostEqual(y, 1 - current.x() / pixels.shape[1], delta=.01)
        np.testing.assert_array_equal(displayed_quadrants(area), np.flipud(np.rot90(markers, -1)))
        v.bar.guides.click()
        self.assertEqual(v.guide_mode, 1)
        self.assertEqual(v.image.size(), v.sceneRect().size().toSize())
        np.testing.assert_array_equal(pixels, original)

    def test_orientation_toolbar_fits_narrow_preview(self):
        v = self.view
        theme = Path(__file__).resolve().parents[1] / 'app-source/modules/trackmeasure/styles.css'
        v.setStyleSheet(theme.read_text(encoding='utf-8'))
        for width in (160, 180, 220, 240, 248, 256, 380):
            with self.subTest(width=width):
                v.resize(width, 210)
                self.app.processEvents()
                self.assertTrue(v.viewport().rect().contains(v.bar.geometry()))
                self.assertTrue(v.bar.rect().contains(v.orientation_button.geometry()))
                self.assertGreater(v.orientation_button.x(), v.bar.guides.geometry().right())

    def test_guide_cycle_resize_restart(self):
        v = self.view
        v.bar.guides.click()
        self.assertEqual(v.guide_mode, 1)
        img = v.viewport().grab().toImage()
        pt = v.mapFromScene(QPointF(300, 70))
        self.assertTrue(any(img.pixelColor(pt.x()+dx,pt.y()) == PURPLE for dx in (-1,0,1)))
        self.assertEqual(v.image.pixelColor(300,70).red(), 64)
        v.bar.guides.click()
        self.assertEqual(v.guide_mode, 2)
        v.bar.guides.click()
        self.assertEqual(v.guide_mode, 0)
        v.bar.plus.click()
        v.set_frame(np.zeros((100,100),dtype=np.uint8))
        self.assertEqual(v._view_zoom,1)
        self.assertEqual(v.sceneRect().width(),100)
        v.clear('Waiting for camera')
        self.assertTrue(v.bar.isHidden())
        self.assertTrue(v.navigator_geometry()[0].isEmpty())
