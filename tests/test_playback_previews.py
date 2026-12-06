"""Frame publication, cancellation, and timing at the Qt transport boundary."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import test_workspace_interactions as fixtures


class ControlledBuffer:
    def __init__(self, metadata):
        self.md = metadata
        self.ready = False
        self.error = None
        self.requests = []
        self.generation = 0

    def prime(self, handler):
        self.md = handler.metadata

    def request(self, path, indices, settings):
        self.requests.append((path, indices))

    def get(self, path, index, settings):
        if self.error:
            raise self.error
        if self.ready:
            pixels = np.full((240, 320), index, dtype=np.uint16)
            return pixels, pixels

    def metadata(self, path, settings):
        return self.md

    def clear(self):
        self.generation += 1


class PlaybackPreviewsTest(TestCase):
    setUpClass = classmethod(fixtures.WorkspaceInteractionsTest.setUpClass.__func__)
    tearDown = fixtures.WorkspaceInteractionsTest.tearDown

    def setUp(self):
        fixtures.WorkspaceInteractionsTest.setUp(self)
        self.buffer = ControlledBuffer(self.vm.cine_handler.metadata)
        self.window._preview_buffer = self.buffer
        reader_type = patch('playback_preview.CineHandler', fixtures.ImageCineHandler)
        reader_type.start()
        self.addCleanup(reader_type.stop)

    def at(self, milliseconds):
        self.window._viewer_clock = SimpleNamespace(elapsed=lambda: milliseconds)
        self.window._advance_playback()

    def test_fast_forward_pins_missing_frame_then_pause_discards_late_work(self):
        self.window.forward_faster_button.click()
        self.at(34)
        self.assertEqual(self.window.frame_slider.value(), 0)
        self.assertEqual(self.buffer.requests[-1][1][0], 4)
        self.assertNotIn('Buffering', self.window.active_frame_label.text())
        self.window._stall_clock = SimpleNamespace(elapsed=lambda: 200)
        self.at(5000)
        self.assertEqual(self.window.active_frame_label.text(), 'Buffering…')
        self.assertEqual(self.buffer.requests[-1][1][0], 4)
        generation = self.buffer.generation
        self.window.pause_button.click()
        self.assertGreater(self.buffer.generation, generation)
        self.assertIn('Frame', self.window.active_frame_label.text())
        self.buffer.ready = True
        self.at(10000)
        self.assertEqual(self.window.frame_slider.value(), 0)
        self.assertFalse(self.window.playback_timer.isActive())

    def test_reverse_starts_from_displayed_frame_after_direction_change(self):
        self.window._timeline_seek(10)
        self.window.forward_faster_button.click()
        self.at(34)
        self.assertEqual(self.buffer.requests[-1][1][0], 14)
        self.window.reverse_play_button.click()
        self.buffer.ready = True
        with patch.object(self.vm.cine_handler, 'get_img', side_effect=AssertionError('GUI path decoded pixels')):
            self.at(34)
            self.assertEqual(self.vm.active_frame, 9)
            self.assertEqual(int(self.vm.transformed_img[0, 0]), 9)
            self.vm.update_mouse_pos_cb((10, 20))
            self.assertIn('RAW: 9', self.vm.pixel_val)
            self.window.pause_button.click()
            self.vm.update_mouse_pos_cb((10, 20))
            self.assertIn('RAW: 9', self.vm.pixel_val)

    def test_smooth_range_uses_local_pixels_and_keeps_export_trim_and_raw_inspection(self):
        w = self.window
        w.clip_range.setValues(11, 18)
        source = self.vm.cine_handler
        settings = self.vm.image_settings_snapshot()
        reads = []
        def read(index, *, native_size):
            reads.append(index)
            self.assertFalse(native_size)
            return np.full((60, 80), 17 + index, dtype=np.uint8)
        cache = SimpleNamespace(first=4, last=9, metadata=source.metadata, get=read,
                                time_from_trigger=lambda index: (.003 * index) - .200,
                                matches=lambda path, opts: path == self.vm.cine_path and opts == settings)
        controller = w.smooth_playback
        controller.cache, controller.handler, controller.base_metadata = cache, source, source.metadata
        self.addCleanup(setattr, controller, 'cache', None)
        w._smooth_playback_changed(self.vm.cine_path, 4, 9)
        self.assertEqual(w.frame_slider.value(), 4)
        with patch.object(source, 'get_img', side_effect=AssertionError('Decoded source pixels during prepared playback')):
            w.forward_play_button.click()
            self.at(34)
            self.assertEqual(reads[-1], 5)
            self.assertEqual(w.frame_slider.value(), 5)
            self.assertTrue(self.vm.showing_smooth_preview)
            self.assertEqual(self.vm.time_from_trigger, '-185000.0 μs')
            self.assertEqual(w.graph._image_item.pixmap().width(), 80)
            self.assertEqual((w.graph.xMax, w.graph.yMax), (320, 240))
            self.assertEqual(w.graph.sceneRect().width(), 320)
            self.vm.update_mouse_pos_cb((275, 165))
            self.vm.graph_mouse_motion_cb((275, 165))
            self.assertIn('Pause', self.vm.pixel_val)
            w.reverse_faster_button.click()
            self.at(1000)
            self.assertEqual(w.frame_slider.value(), 4)
            self.assertFalse(w._playback_active)
        self.app.processEvents()
        self.assertFalse(self.vm.showing_smooth_preview)
        self.assertEqual(self.vm.transformed_img.shape, (240, 320))
        self.vm.update_mouse_pos_cb((275, 165))
        self.assertIn('RAW: 55000', self.vm.pixel_val)
        self.assertEqual((w.clip_range.lowerValue(), w.clip_range.upperValue()), (11, 18))
        self.assertEqual(self.vm.viewer_edit['selection'], [11, 18])
        self.assertEqual(w._viewer_timeline().sample(0)[0], 11)
        self.assertEqual(self.buffer.requests, [])

    def test_prepared_display_uses_screen_refresh_independently_of_export(self):
        w = self.window
        handler = self.vm.cine_handler
        edit = self.vm.viewer_edit
        edit['sections'][0]['fps'] = 60.0
        export_fps = edit['output_fps']
        cache = SimpleNamespace(first=0, last=19, metadata=handler.metadata,
                                get=lambda index, **kwargs: np.full((60, 80), index, dtype=np.uint8),
                                time_from_trigger=lambda index: None)
        screen = SimpleNamespace(refreshRate=lambda: 120.0)
        with patch.object(w.smooth_playback, 'lookup', return_value=cache), patch.object(w, 'screen', return_value=screen):
            w.forward_play_button.click()
            self.assertEqual(w._active_smooth_plan.output_fps, 60.0)
            self.at(17)
            self.assertEqual(w.frame_slider.value(), 1)
            self.at(34)
            self.assertEqual(w.frame_slider.value(), 2)
            w.forward_faster_button.click()
            self.assertEqual(w._active_smooth_plan.output_fps, 120.0)
            w.pause_button.click()
            with patch.object(w, 'screen', return_value=None):
                self.assertEqual(w._smooth_transport_plan(-4).output_fps, 60.0)
        self.assertEqual(edit['output_fps'], export_fps)
        self.assertEqual(w._viewer_timeline().output_fps, 30.0)

    def test_read_failure_does_not_move_playhead_or_repeat(self):
        self.window.forward_play_button.click()
        self.buffer.error = OSError('External volume disconnected')
        self.at(34)
        self.assertFalse(self.window._playback_active)
        self.assertEqual(self.window.frame_slider.value(), 0)
        self.assertFalse(self.window.playback_timer.isActive())
        self.assertIn('External volume disconnected', self.window.status_bar.text())

    def test_display_rate_is_reported_separately_from_requested_fps(self):
        self.window.status_bar.setText('Ready for tracking')
        requested = self.window.playback_fps.value()
        self.window.forward_play_button.click()
        self.window._throughput_clock = SimpleNamespace(elapsed=lambda: 2000, restart=lambda: None)
        self.window._throughput_count = 6
        self.window._update_playback_status()
        self.assertIn('Display 3.0 fps', self.window.status_bar.text())
        self.assertEqual(self.window.playback_fps.value(), requested)
        self.window.pause_button.click()
        self.assertEqual(self.window.status_bar.text(), 'Ready for tracking')


    def test_play_uses_forward_frames_warmed_at_a_settled_seek(self):
        self.window._timeline_seek(5)
        self.window._warm_paused_preview()
        path, indices = self.buffer.requests[-1]
        self.assertEqual((path, indices[0]), (self.vm.cine_path, 6))
        generation = self.buffer.generation
        self.buffer.ready = True
        self.window.forward_play_button.click()
        self.assertEqual(generation, self.buffer.generation)
        self.at(34)
        self.assertEqual(self.vm.active_frame, 6)
