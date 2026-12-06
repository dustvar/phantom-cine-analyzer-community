import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app-source/modules/trackmeasure'))
from smooth_playback_cache import plan_preview, prepare_playback, PreparationCancelled
from test_cine_metadata import write_cine
from viewer_effects import default_image_settings
from viewer_media import VideoReader, open_media


class SmoothPlaybackCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.source = self.directory / 'source.cine'
        self.pixels = write_cine(self.source)

    def build(self, first=0, last=7, **options):
        result = prepare_playback(self.source, first, last, None, root=self.directory, **options)
        self.addCleanup(result.close)
        return result

    def test_random_access_after_eject_uses_local_frames_and_leaves_source_intact(self):
        original_file = self.source.read_bytes()
        progress = []
        result = self.build(2, 5, progress=lambda done, total: progress.append((done, total)))
        self.assertEqual(original_file, self.source.read_bytes())
        self.source.unlink()
        self.assertTrue(result.matches(self.source, default_image_settings(result.metadata)))
        self.assertFalse(result.matches(self.source, dict(default_image_settings(result.metadata), image_contrast=2)))
        self.assertFalse(result.matches(self.source.with_name('other.cine'), None))
        self.assertEqual(progress[0], (0, 4))
        self.assertEqual(progress[-1], (4, 4))
        for index in [5, 2, 4, 3, 5]:
            frame = result.get(index, native_size=False)
            np.testing.assert_allclose(frame, self.pixels[index], atol=1)
            self.assertEqual(frame.dtype, np.uint8)
            self.assertAlmostEqual(result.time_from_trigger(index), index / 2000, places=8)
        with self.assertRaises(IndexError):
            result.get(6)
        result.close()
        result.close()
        self.assertFalse(result.matches(self.source, None))
        with self.assertRaises(ValueError):
            result.get(2)
        np.testing.assert_allclose(frame, self.pixels[5], atol=1)
        self.assertFalse(list(self.directory.iterdir()))

    def test_missing_timing_tag_never_invents_a_trigger_time(self):
        data = self.source.read_bytes()
        tag = struct.pack('<IHH', 8 + len(self.pixels)*8, 1002, 0)
        self.assertEqual(data.count(tag), 1)
        self.source.write_bytes(data.replace(tag, struct.pack('<IHH', 8 + len(self.pixels)*8, 7777, 0)))
        result = self.build(1, 4)
        self.assertIsNone(result.time_from_trigger(3))
        with self.assertRaises(IndexError):
            result.time_from_trigger(0)

    def test_replaced_source_rejects_old_selection_before_preparing(self):
        reader = open_media(self.source)
        snapshot = reader.playback_index()
        reader.close()
        write_cine(self.source, frames=4)
        with self.assertRaisesRegex(OSError, 'changed on disk'):
            self.build(1, 3, index_snapshot=snapshot)
        self.assertEqual(list(self.directory.iterdir()), [self.source])

    def test_preparation_cancels_and_removes_partial_data(self):
        stop = threading.Event()
        with self.assertRaises(PreparationCancelled):
            self.build(cancel=stop, progress=lambda done, _: stop.set() if done == 1 else None)
        self.assertEqual(list(self.directory.iterdir()), [self.source])
        self.assertEqual(self.build(1, 1).get(1).shape, self.pixels[1].shape)

    def test_low_space_selects_smaller_dimensions_and_rejects_oversized_range(self):
        info = SimpleNamespace(ImWidth=2560, ImHeight=1680, ImageCount=10_000, CFA='Mono')
        with patch('smooth_playback_cache.shutil.disk_usage', return_value=SimpleNamespace(free=2*1024**3)):
            short = plan_preview(info, 2, 100)
            long = plan_preview(info, 0, 9999)
            self.assertEqual((short.width, short.height), (1280, 840))
            self.assertGreaterEqual(long.width, 160)
            self.assertLess(long.width, short.width)
            self.assertLessEqual(long.width * long.height * 10_000, long.available_bytes)
        with patch('smooth_playback_cache.shutil.disk_usage', return_value=SimpleNamespace(free=1)):
            with self.assertRaisesRegex(OSError, 'shorter range'):
                plan_preview(info, 0, 9999)
        with self.assertRaises(ValueError):
            plan_preview(info, 20, 10)

    def test_full_disk_during_preparation_discards_incomplete_result(self):
        space = [SimpleNamespace(free=10*1024**3), SimpleNamespace(free=1)]
        with patch('smooth_playback_cache.shutil.disk_usage', side_effect=space):
            with self.assertRaisesRegex(OSError, 'local storage'):
                self.build()
        self.assertEqual(list(self.directory.iterdir()), [self.source])

    def test_color_proxy_retains_channel_order_and_can_restore_source_dimensions(self):
        class ColorReader(VideoReader):
            def __init__(self):
                self.metadata = SimpleNamespace(ImWidth=1920, ImHeight=720, ImageCount=4, CFA='RGB')
                self.closed = False
            def get_img(self, index):
                color = np.zeros((720, 1920, 3), np.uint8)
                color[:, :960, 0] = 220
                color[:, 960:, 2] = 130 + index
                return color
            def close(self):
                self.closed = True
        reader = ColorReader()
        with patch('smooth_playback_cache.open_media', return_value=reader):
            result = self.build(3, 3)
        self.assertTrue(reader.closed)
        small = result.get(3, native_size=False)
        self.assertEqual(small.shape, (480, 1280, 3))
        np.testing.assert_allclose(small[100, 100].astype(int), (220, 0, 0), atol=3)
        np.testing.assert_allclose(small[100, 800].astype(int), (0, 0, 133), atol=3)
        self.assertEqual(result.get(3).shape, (720, 1920, 3))
