"""Known optical motion, capture timing and file-error checks through a real synthetic Cine."""
from concurrent.futures import CancelledError
from pathlib import Path
import struct
import tempfile
import threading
import unittest

import numpy as np

from angular_motion import Annulus, MAX_SAMPLES, measure_rotation, overview_step, sample_indices, scan_annulus
from cine_metadata import CineHandler
from test_cine_metadata import write_cine


class AngularMotionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)/'rotating-lights.cine'
        self.count, self.width, self.height = 12, 128, 112
        self.ring = Annulus(62., 53., 35., 44.)
        write_cine(self.path, frames=self.count, width=self.width, height=self.height)
        self.data = bytearray(self.path.read_bytes())
        self.table = struct.unpack_from('<I', self.data, 32)[0]
        self.offsets = struct.unpack_from('<'+'Q'*self.count, self.data, self.table)

    def fill_wheel(self):
        y, x = np.ogrid[:self.height,:self.width]
        angle = np.degrees(np.arctan2(y-self.ring.cy, x-self.ring.cx))
        radius = np.hypot(y-self.ring.cy, x-self.ring.cx)
        for i, offset in enumerate(self.offsets):
            # Two diffuse LEDs travel clockwise and counterclockwise; one crosses zero.
            d1 = (angle - (350+4*i) + 180) % 360 - 180
            d2 = (angle - (200-3*i) + 180) % 360 - 180
            lights = 190*np.exp(-.5*(d1/6)**2) + 150*np.exp(-.5*(d2/6)**2)
            frame = np.where((radius >= 34) & (radius <= 45), 15+lights, 245).astype(np.uint8)
            start = offset+8
            self.data[start:start+frame.size] = frame[::-1].tobytes()
        self.path.write_bytes(self.data)

    def test_two_diffuse_lights_on_uniform_ring_signed_speed_and_seam(self):
        self.fill_wheel()
        m = scan_annulus(self.path, self.ring, 0, self.count-1)
        self.assertEqual((m.intensity.shape, m.first_native, m.missing_count), ((12,360),-10,0))
        self.assertEqual(m.time_source, 'Recorded timestamps')
        self.assertEqual(m.warning, '')
        cw = m.angle_degrees[np.argmax(m.intensity, axis=1)]
        ccw = m.angle_degrees[145+np.argmax(m.intensity[:,145:220], axis=1)]
        continuous = np.degrees(np.unwrap(np.radians(cw)))
        np.testing.assert_allclose(continuous, 350+4*np.arange(self.count), atol=1.6)
        np.testing.assert_allclose(ccw, 200-3*np.arange(self.count), atol=1.6)
        self.assertAlmostEqual(measure_rotation(m.times[0],continuous[0],m.times[-1],continuous[-1]), 4*2000/360, delta=.8)
        self.assertAlmostEqual(measure_rotation(m.times[0],ccw[0],m.times[-1],ccw[-1]), -3*2000/360, delta=.8)
        # No shortest-arc rule silently converts a deliberately long selected trail.
        self.assertAlmostEqual(measure_rotation(0,20,1,300), 280/360)
        with self.assertRaises(ValueError):
            measure_rotation(.5,340,.5,380)

    def test_constant_brightness_and_partial_ring(self):
        center = Annulus(1., 40., 12., 23.)
        m = scan_annulus(self.path, center, 0, 11, step=4)
        np.testing.assert_array_equal(m.indices, [0,4,8,11])
        # The off-screen left sector is excluded rather than measured as black.
        self.assertTrue(np.isnan(m.intensity[:,170:190]).all())
        np.testing.assert_allclose(m.intensity[:,0],[20,100,180,240], atol=1)
        self.assertIn('outside', m.warning)

    def test_timestamp_origin_precision_nominal_decimation_and_gaps(self):
        # The last tagged block before the image offset table is the timestamp tag.
        start = self.table - self.count*8
        stamp = (1_700_000_000 << 32) + 1234567
        for i in range(self.count):
            struct.pack_into('<Q', self.data, start+i*8, stamp + i*128)
        self.path.write_bytes(self.data)
        m = scan_annulus(self.path,self.ring,2,9,3)
        np.testing.assert_array_equal(m.times, np.array([2,5,8,9])*128 / 2**32)
        with self.subTest('subsampled reader equals full timeline'):
            handler = CineHandler()
            try:
                handler.load_cine(self.path)
                all_times = handler.relative_capture_timestamps()
                np.testing.assert_array_equal(handler.relative_capture_timestamps(m.indices), all_times[m.indices])
            finally:
                handler.close()
        # Preserve a real interval change and identify the stretched time axis.
        for i in range(6, self.count):
            struct.pack_into('<Q', self.data, start+i*8, stamp + (i+8)*128)
        self.path.write_bytes(self.data)
        irregular = scan_annulus(self.path,self.ring,2,9,3)
        self.assertEqual(irregular.time_source, 'Recorded timestamps')
        self.assertIn('spacing varies', irregular.warning)
        np.testing.assert_array_equal(irregular.times, np.array([2,5,16,17])*128 / 2**32)
        # Duplicate selected times invalidate the time axis; the saved-frame rate
        # must account for decimation when nominal timing is used.
        struct.pack_into('<Q', self.data, start+5*8, stamp+2*128)
        struct.pack_into('<I', self.data, 84+1556, 4)
        self.path.write_bytes(self.data)
        m = scan_annulus(self.path,self.ring,2,9,3)
        self.assertEqual(m.time_source, 'Nominal frame rate')
        self.assertIn('inconsistent', m.warning)
        np.testing.assert_array_equal(m.times, m.indices/500.)
        struct.pack_into('<H', self.data, start-4, 4555)
        self.path.write_bytes(self.data)
        m = scan_annulus(self.path,self.ring,2,9,3)
        self.assertIn('absent', m.warning)

    def test_unreadable_frame_yields_gap_without_fabricating_brightness(self):
        struct.pack_into('<I', self.data, self.offsets[5], 0)
        self.path.write_bytes(self.data)
        m = scan_annulus(self.path,self.ring,4,8)
        self.assertEqual(m.missing_count, 1)
        self.assertTrue(np.isnan(m.intensity[1]).all())
        self.assertTrue(np.isfinite(m.intensity[[0,2,3,4]]).all())
        self.assertIn('unreadable', m.warning)
        with self.assertRaisesRegex(ValueError, 'any frame'):
            scan_annulus(self.path,self.ring,5,5)

    def test_cancel_during_scan_and_size_limits(self):
        cancel = threading.Event()
        calls = []
        def progress(i, total):
            calls.append((i,total))
            if i == 3:
                cancel.set()
        with self.assertRaises(CancelledError):
            scan_annulus(self.path, self.ring, 0, 11, cancel=cancel, progress=progress)
        self.assertEqual(calls, [(1,12),(2,12),(3,12)])
        self.assertEqual(overview_step(0,6512,width=256,height=256),1)
        step = overview_step(50,500_050,width=2048,height=1024)
        indices = sample_indices(50,500_050,step)
        self.assertEqual((indices[0],indices[-1]),(50,500_050))
        self.assertLessEqual(len(indices)*2048*1024*2,1024**3)
        with self.assertRaisesRegex(ValueError, 'shorter'):
            sample_indices(0,MAX_SAMPLES)
        with self.assertRaisesRegex(ValueError, 'recording'):
            scan_annulus(self.path,self.ring,0,self.count)
        with self.assertRaisesRegex(ValueError, 'radius'):
            scan_annulus(self.path,Annulus(40,40,22,19),0,1)
