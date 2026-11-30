"""Exercise real pixel selection, source changes, job recall and streaming export."""
import hashlib
import os
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import cv2
import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app-source/modules/trackmeasure'))
from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QColorDialog, QDialogButtonBox, QPushButton

from colorize_frames import validate_colorize_settings
from colorize_ui import ColorizePanel
from test_cine_metadata import write_cine


class ColorizeUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.src = Path(self.temp.name) / 'source.cine'
        write_cine(self.src, width=80, height=48)
        self.panel = ColorizePanel()
        self.panel.resize(880, 560)
        self.panel.show()
        self.panel.set_sources([self.src], self.src, 1)
        self.wait(lambda: self.ready(1))

    def tearDown(self):
        self.panel.shutdown()
        self.wait(lambda: not self.panel.busy())
        self.panel.close()
        self.panel.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def wait(self, test, timeout=10):
        start = time.monotonic()
        while not test() and time.monotonic() - start < timeout:
            self.app.processEvents()
            time.sleep(.002)
        self.assertTrue(test(), self.panel.status.text())

    def ready(self, index):
        p = self.panel
        return (not p.busy() and p.last_result is not None and p.last_result[0] == index
                and p.last_result[4] == p.generation)

    def click_point(self, x=24, y=27, color='#e26a33'):
        view = self.panel.view
        rect = view.image_rect()
        point = QPoint(round(rect.x() + (x+.5)*rect.width()/view.image.width()),
                       round(rect.y() + (y+.5)*rect.height()/view.image.height()))
        with patch('colorize_ui.choose_reference_color', return_value=QColor(color)):
            QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point)
        self.wait(lambda: self.ready(self.panel.state['position']))

    def test_eyedropper_compare_edit_remove_and_restore(self):
        p = self.panel
        self.assertEqual(p.frame.value(), -9)
        self.click_point()
        hint = p.state['hints'][0]
        self.assertEqual(hint, dict(frame=1, x=24, y=27, rgb=[226, 106, 51]))
        original, colored = p.last_result[1:3]
        self.assertTrue(np.any(original != colored))
        self.assertEqual(p.references.count(), 1)
        p.compare.click()
        self.assertEqual(p.view.image.pixelColor(24, 27).getRgb()[:3], tuple(original[27, 24]))
        p.compare.click()
        self.assertEqual(p.view.image.pixelColor(24, 27).getRgb()[:3], tuple(colored[27, 24]))
        with patch('colorize_ui.choose_reference_color', return_value=QColor('#4488cc')):
            p.edit.click()
        self.wait(lambda: self.ready(1))
        state = p.settings()
        self.assertEqual(state['hints'][0]['rgb'], [68, 136, 204])
        p.remove.click()
        self.wait(lambda: self.ready(1))
        self.assertEqual(p.references.count(), 0)
        p.apply_settings(state)
        p.set_sources([self.src], self.src, 0)
        self.wait(lambda: self.ready(1))
        self.assertEqual(p.settings(), state)

    def test_loupe_picks_adjacent_source_pixels_on_a_downscaled_frame(self):
        p = self.panel
        large = self.src.with_name('large.cine')
        write_cine(large, frames=2, width=3840, height=2160)
        p.set_sources([large], large)
        self.wait(lambda: self.ready(0))
        view = p.view
        rect = view.image_rect()
        pointer = rect.center().toPoint()
        QTest.mouseMove(view, pointer)
        expected_x = int((pointer.x()-rect.x()) * 3840 / rect.width())
        expected_y = int((pointer.y()-rect.y()) * 2160 / rect.height())
        self.assertEqual(view.candidate, (expected_x, expected_y))
        QTest.keyClick(view, Qt.Key.Key_Right)
        QTest.keyClick(view, Qt.Key.Key_Up)
        with patch('colorize_ui.choose_reference_color', return_value=QColor('#528fdb')):
            QTest.keyClick(view, Qt.Key.Key_Return)
        self.wait(lambda: self.ready(0))
        target = p.state['hints'][0]
        self.assertEqual((target['x'], target['y']), (expected_x+1, expected_y-1))
        self.assertEqual(view.image.pixelColor(expected_x+1, expected_y-1),
                         QColor(*p.last_result[2][expected_y-1, expected_x+1]))
        with patch('colorize_ui.choose_reference_color') as dialog:
            QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=QPoint(1, 1))
            dialog.assert_not_called()

    def test_picker_black_white_custom_and_cancel_through_create_and_edit(self):
        p = self.panel
        failures = []

        def pick(action, launch):
            def use_dialog():
                dialog = QApplication.activeModalWidget()
                try:
                    self.assertIsInstance(dialog, QColorDialog)
                    self.assertTrue(dialog.testOption(QColorDialog.ColorDialogOption.DontUseNativeDialog))
                    if action in ('Black', 'White'):
                        button = dialog.findChild(QPushButton, f'colorize_{action.lower()}')
                        self.assertTrue(button.isVisible())
                        self.assertEqual(button.text(), action)
                        self.assertIn('highlights and shadows', button.toolTip())
                        button.click()
                    elif action == 'Cancel':
                        QTest.keyClick(dialog, Qt.Key.Key_Escape)
                    else:
                        dialog.setCurrentColor(QColor(action))
                        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()
                except Exception as error:
                    failures.append(error)
                    if dialog:
                        dialog.reject()

            QTimer.singleShot(0, use_dialog)
            launch()
            if failures:
                raise failures.pop()
            self.wait(lambda: self.ready(1))

        view = p.view
        center = view.image_rect().center().toPoint()
        click = lambda: QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=center)
        pick('Cancel', click)
        self.assertEqual(p.state['hints'], [])
        pick('Black', click)
        self.assertEqual(p.state['hints'][0]['rgb'], [0, 0, 0])
        pick('White', p.edit.click)
        self.assertEqual(p.state['hints'][0]['rgb'], [255, 255, 255])
        np.testing.assert_array_equal(p.last_result[2], p.last_result[1])
        pick('Cancel', p.edit.click)
        self.assertEqual(p.state['hints'][0]['rgb'], [255, 255, 255])
        pick('#cf3317', p.edit.click)
        self.assertEqual(p.state['hints'][0]['rgb'], [207, 51, 23])

    def test_sources_playback_and_stale_work(self):
        p = self.panel
        self.click_point()
        other = self.src.with_name('second.cine')
        write_cine(other, frames=4)
        p.seek(5)
        p.set_sources([self.src, other], other)
        self.wait(lambda: self.ready(0))
        self.assertEqual(p.state['hints'], [])
        p.set_sources([self.src, other], self.src)
        self.wait(lambda: self.ready(5))
        self.assertEqual(len(p.state['hints']), 1)
        p.play.click()
        self.wait(lambda: not p.play.isChecked() and self.ready(7))
        p.hide()
        self.wait(lambda: not p.busy())
        p.show()
        self.wait(lambda: self.ready(7))

    def test_coverage_controls_preview_job_and_export_on_a_shaded_surface(self):
        p = self.panel
        src = self.src.with_name('shaded.cine')
        write_cine(src, frames=1, width=96, height=64)
        yy, xx = np.ogrid[:64, :96]
        surface = ((xx-47)/36)**2 + ((yy-32)/24)**2 < 1
        ramp = np.tile(np.linspace(45, 210, 96, dtype=np.uint8), (64, 1))
        gradient = np.where(surface, ramp, 22).astype(np.uint8)
        with src.open('r+b') as stream:
            stream.seek(32)
            table = struct.unpack('<I', stream.read(4))[0]
            stream.seek(table)
            address = struct.unpack('<Q', stream.read(8))[0]
            stream.seek(address + 8)
            stream.write(gradient[::-1].tobytes())
        digest = hashlib.sha256(src.read_bytes()).digest()
        p.apply_settings(dict(path=str(src), hints=[dict(frame=0, x=32, y=32, rgb=[237, 31, 13])]))
        self.wait(lambda: self.ready(0))
        self.assertEqual(p.coverage.value(), 50)  # Older color jobs have no coverage setting.
        self.assertEqual(p.coverage_value.text(), '50%')
        p.coverage.setValue(0)
        self.wait(lambda: self.ready(0))
        conservative = p.last_result[2].astype(float)
        p.coverage.setFocus()
        QTest.keyClick(p.coverage, Qt.Key.Key_End)
        self.wait(lambda: self.ready(0))
        broad = p.last_result[2].astype(float)
        self.assertEqual(p.coverage_value.text(), '100%')
        self.assertEqual(p.settings()['strength'], 1.)
        self.assertEqual(p.settings()['coverage'], 1.)
        # Compare the parts of the luminance ramp away from the reference.
        def excess(image):
            return (image[:, :, 0] - image[:, :, 1])[25:40, 52:74].mean()
        self.assertGreater(excess(broad), excess(conservative) + 5.)
        saved = p.settings()
        p.apply_settings(saved)
        self.wait(lambda: self.ready(0))
        self.assertEqual(p.coverage.value(), 100)
        path = src.with_suffix('.mp4')
        p.start_export(str(path))
        self.wait(lambda: not p.busy())
        cap = cv2.VideoCapture(str(path))
        try:
            ok, frame = cap.read()
            self.assertTrue(ok, p.status.text())
            recorded = excess(frame[:, :, ::-1].astype(float))
            self.assertAlmostEqual(recorded, excess(broad), delta=5.)
        finally:
            cap.release()
        self.assertEqual(digest, hashlib.sha256(src.read_bytes()).digest())
        for bad in (-1, 1.1, float('nan'), True):
            with self.assertRaises(ValueError):
                validate_colorize_settings(dict(coverage=bad))

    def test_export_inclusive_range_and_protect_source(self):
        p = self.panel
        digest = hashlib.sha256(self.src.read_bytes()).digest()
        self.click_point()
        p.mark_in.setValue(-9)
        p.mark_out.setValue(-7)
        p.fps.setValue(24)
        path = self.src.with_name('colorized.mp4')
        p.start_export(str(path))
        self.wait(lambda: not p.busy())
        self.assertIn('Saved', p.status.text())
        cap = cv2.VideoCapture(str(path))
        try:
            self.assertTrue(cap.isOpened())
            self.assertEqual(cap.get(cv2.CAP_PROP_FRAME_COUNT), 3)
            self.assertAlmostEqual(cap.get(cv2.CAP_PROP_FPS), 24, places=2)
            ok, first = cap.read()
            self.assertTrue(ok)
            self.assertGreater(np.mean(first[:, :, 2]), np.mean(first[:, :, 0]) + 5)
        finally:
            cap.release()
        self.assertEqual(hashlib.sha256(self.src.read_bytes()).digest(), digest)
