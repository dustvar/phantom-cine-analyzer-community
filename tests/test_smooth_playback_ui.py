"""The local preview has its own inclusive range and lifetime."""
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import test_guided_workspace as workspace
from smooth_playback_ui import SmoothPlaybackDialog


class RangeDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_native_range_handles_precise_fields_and_entire_default(self):
        metadata = SimpleNamespace(FirstImageNo=-120000, ImageCount=200001, ImWidth=160,
                                   ImHeight=128, CFA='Mono')
        dialog = SmoothPlaybackDialog(None, 'fast.cine', metadata)
        dialog.show()
        QTest.qWait(5)
        self.assertEqual(dialog.local_range(), (0, 200000))
        bar = dialog.range
        def drag(frame, delta, direction):
            point = QPoint(round(bar._x(frame)) + direction, bar._rail_y()+5)
            QTest.mousePress(bar, Qt.LeftButton, pos=point)
            QTest.mouseMove(bar, point + QPoint(delta, 0))
            QTest.mouseRelease(bar, Qt.LeftButton, pos=point + QPoint(delta, 0))
        drag(-120000, 80, -3)
        drag(80000, -80, 3)
        self.assertGreater(dialog.first.value(), -120000)
        self.assertLess(dialog.last.value(), 80000)
        dialog.first.setValue(-391)
        dialog.last.setValue(-391)
        drag(-391, 0, -3)
        self.assertEqual(bar._marks(), (-391, -391))
        completed = []
        dialog.prepareRequested.connect(lambda a, b: completed.append((a,b)))
        dialog.prepare.click()
        self.assertEqual(completed, [(119609,119609)])
        dialog.close()

    def test_insufficient_space_leaves_range_editable(self):
        metadata = SimpleNamespace(FirstImageNo=-12, ImageCount=15)
        with patch('smooth_playback_ui.plan_preview', side_effect=OSError('Choose a shorter range')):
            dialog = SmoothPlaybackDialog(None, 'camera.cine', metadata)
            self.assertFalse(dialog.prepare.isEnabled())
            self.assertTrue(dialog.range.isEnabled())
            self.assertIn('shorter range', dialog.status.text())
            dialog.close()


class PrepareDialogWorkflow(unittest.TestCase):
    setUpClass = classmethod(workspace.GuidedWorkspaceTests.setUpClass.__func__)
    tearDownClass = classmethod(workspace.GuidedWorkspaceTests.tearDownClass.__func__)
    setUp = workspace.GuidedWorkspaceTests.setUp
    tearDown = workspace.GuidedWorkspaceTests.tearDown

    def wait(self, condition):
        end = time.monotonic()+5
        while not condition() and time.monotonic()<end:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(condition())

    def test_prepare_and_discard_preserve_selected_export_range(self):
        w=self.w
        if w.current_tool is not w.viewer_tool:
            w.viewer_tool.click()
        w.frame_slider.setValue(8)
        w.mark_in_button.click()
        clip=(w.clip_range.lowerValue(), w.clip_range.upperValue())
        prep=w.smooth_playback
        self.assertTrue(prep.button.isVisible())
        QTest.mouseClick(prep.button, Qt.LeftButton)
        dialog=prep.dialog
        self.assertEqual(dialog.local_range(), (0,29))
        dialog.first.setValue(dialog.origin+11)
        dialog.last.setValue(dialog.origin+20)
        with patch.object(w,'_smooth_playback_changed', create=True) as changed:
            QTest.mouseClick(dialog.prepare,Qt.LeftButton)
            self.wait(lambda: prep.dialog is None)
            changed.assert_called_once_with(w.vm.cine_path,11,20)
            self.assertIsNotNone(prep.lookup(w.vm.cine_path,13,w.vm.image_settings_snapshot()))
            self.assertIsNone(prep.lookup(w.vm.cine_path,10,w.vm.image_settings_snapshot()))
            prep.button.click()
            self.assertEqual(prep.dialog.local_range(), (11,20))
            self.assertTrue(prep.dialog.clear.isVisible())
            prep.dialog.clear.click()
            self.assertIsNone(prep.cache)
        self.assertEqual((w.clip_range.lowerValue(),w.clip_range.upperValue()),clip)
        self.assertEqual(self.errors,[])

    def test_close_during_prepare_cancels_without_publishing(self):
        from smooth_playback_cache import PreparationCancelled
        def slow(path,first,last,settings,*,index_snapshot,cancel,progress):
            cancel.wait(2.)
            raise PreparationCancelled
        w=self.w
        if w.current_tool is not w.viewer_tool:
            w.viewer_tool.click()
        prep=w.smooth_playback
        with patch('smooth_playback_ui.prepare_playback', side_effect=slow):
            prep.button.click()
            prep.dialog.prepare.click()
            self.assertFalse(prep.close())
            self.wait(lambda: prep.worker is None)
        self.assertTrue(prep.close())
        self.assertIsNone(prep.cache)
        self.assertEqual(self.errors,[])
