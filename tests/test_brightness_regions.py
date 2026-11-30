"""Brightness regions on synthetic Cines and source-coordinate pointer gestures."""

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app-source/modules/trackmeasure"))
import numpy as np
from angular_motion import (
    Annulus,
    default_region,
    scan_annulus,
    scan_region,
    validate_region,
)
from angular_motion_regions import RegionView
from event_cine_source import EventCineSource
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from test_cine_metadata import write_cine


class BrightnessProjectionTests(unittest.TestCase):
    width, height, count = 120, 96, 8

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "luminous-dots.cine"
        write_cine(self.path, frames=self.count, width=self.width, height=self.height)
        self.y, self.x = np.mgrid[: self.height, : self.width]

    def fill(self, make_frame):
        buf = bytearray(self.path.read_bytes())
        pos = struct.unpack_from("<I", buf, 32)[0]
        offsets = struct.unpack_from("<" + "Q" * self.count, buf, pos)
        for i, off in enumerate(offsets):
            frame = make_frame(i).astype(np.uint8)
            buf[off + 8 : off + 8 + frame.size] = frame[::-1].tobytes()
        self.path.write_bytes(buf)

    def test_xy_tracks_source_coordinates_with_one_decode_per_frame(self):
        self.fill(
            lambda i: 3 + 190 * np.exp(-((self.x - 45 - 2 * i) ** 2 + (self.y - 60 + i) ** 2) / 15.0)
        )
        region = {"shape": "rectangle", "geometry": [30, 30, 90, 80]}
        decode = EventCineSource.read_roi
        with patch.object(EventCineSource, "read_roi", autospec=True, side_effect=decode) as read:
            maps = scan_region(self.path, region, "xy", 0, 7)
        self.assertEqual(read.call_count, self.count)
        self.assertEqual(set(maps), {"x", "y"})
        for axis, expected in [("x", 45 + 2 * np.arange(8)), ("y", 60 - np.arange(8))]:
            m = maps[axis]
            self.assertEqual(m.axis, axis)
            peaks = m.coordinates[np.nanargmax(m.intensity, axis=1)]
            np.testing.assert_array_equal(peaks, expected)

    def test_freehand_excludes_bright_notch_and_averages_per_visible_pixel(self):
        x, y = self.x, self.y
        inside = (x >= 12) & (x <= 61) & (y >= 17) & (y <= 62) & ((x <= 37) | (y <= 35))
        self.fill(lambda i: np.where(inside, x + y, 252))
        region = {
            "shape": "freehand",
            "geometry": [[12, 17], [61, 17], [61, 35], [37, 35], [37, 62], [12, 62]],
        }
        maps = scan_region(self.path, region, "xy", 0, 7, bins=12)
        for axis, arr in [("x", x), ("y", y)]:
            m = maps[axis]
            centers = m.coordinates
            width = centers[1] - centers[0]
            for j, c in enumerate(centers):
                expected = np.mean(
                    (x + y)[
                        inside & (arr >= c - width / 2 - 1.0e-10) & (arr < c + width / 2 - 1.0e-10)
                    ]
                )
                self.assertAlmostEqual(float(m.intensity[0, j]), expected, places=4)

    def test_fractional_region_edges_exclude_bright_exterior_in_rotation_view(self):
        x, y = self.x, self.y
        inside = (x >= 41) & (x <= 81) & (y >= 32) & (y <= 70)
        self.fill(lambda i: np.where(inside, 7, 252))
        region = {"shape": "rectangle", "geometry": [40.1, 31.1, 81.9, 70.9]}
        result = scan_region(self.path, region, "rotation", 0, 2)["rotation"]
        np.testing.assert_allclose(result.intensity, 7., atol=.001)

    def test_rotation_ring_compatibility_and_orientation_of_each_shape(self):
        angle = np.degrees(np.arctan2(self.y - 48, self.x - 60))
        self.fill(
            lambda i: 7 + 200 * np.exp(-0.5 * ((((angle - 55 - 3 * i + 180) % 360) - 180) / 6) ** 2)
        )
        for shape, g in [
            ("annulus", [60, 48, 12, 30]),
            ("circle", [60, 48, 30]),
            ("square", [25, 13, 95, 83]),
            ("rectangle", [15, 22, 105, 74]),
            ("freehand", [[60, 8], [94, 50], [60, 88], [26, 46]]),
        ]:
            with self.subTest(shape=shape):
                region = {"shape": shape, "geometry": g}
                m = scan_region(self.path, region, "rotation", 0, 7)["rotation"]
                peaks = m.coordinates[np.nanargmax(m.intensity, axis=1)]
                np.testing.assert_allclose(peaks, 55 + 3 * np.arange(8), atol=2)
                if shape == "annulus":
                    old = scan_annulus(self.path, Annulus(*g), 0, 7)
                    np.testing.assert_array_equal(m.intensity, old.intensity)

    def test_incomplete_or_invalid_shapes_have_specific_errors(self):
        for shape in ("annulus", "circle", "rectangle", "square", "freehand"):
            self.assertEqual(validate_region(default_region(shape, 120, 96), 120, 96)["shape"], shape)
        with self.assertRaisesRegex(ValueError, "outline"):
            scan_region(self.path, default_region("freehand", 120, 96), "rotation", 0, 7)
        with self.assertRaisesRegex(ValueError, "equal"):
            validate_region({"shape": "square", "geometry": [1, 2, 21, 31]})
        with self.assertRaisesRegex(ValueError, "outside"):
            validate_region({"shape": "rectangle", "geometry": [1, 1, 125, 61]}, 120, 96)


class BrightnessRegionPointerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_square_freehand_and_ring_edits_apply_once_per_release(self):
        v = RegionView()
        self.addCleanup(v.close)
        v.resize(400, 300)
        v.set_gray(np.zeros((150, 200), np.uint8))
        v.show()
        self.app.processEvents()
        observed = []
        v.regionEdited.connect(observed.append)

        def pt(x, y):
            return v._display(x, y).toPoint()

        def drag(points):
            QTest.mousePress(v, Qt.LeftButton, pos=pt(*points[0]))
            for point in points[1:-1]:
                QTest.mouseMove(v, pt(*point))
            QTest.mouseRelease(v, Qt.LeftButton, pos=pt(*points[-1]))

        v.set_region({"shape": "square", "geometry": [45, 45, 85, 85]})
        drag([(85, 85), (105, 110)])
        x, y, x1, y1 = observed[-1]["geometry"]
        self.assertEqual((x, y), (45, 45))
        self.assertAlmostEqual(x1 - x, y1 - y)
        v.set_region(default_region("freehand", 200, 150))
        drag([(25, 30), (90, 35), (85, 90), (32, 85), (25, 30)])
        self.assertGreaterEqual(len(observed[-1]["geometry"]), 3)
        self.assertEqual(observed[-1]["shape"], "freehand")
        v.set_region({"shape": "annulus", "geometry": [60, 68, 12, 25]})
        drag([(85, 68), (91, 68)])
        self.assertEqual(observed[-1]["geometry"][:3], [60, 68, 12])
        self.assertAlmostEqual(observed[-1]["geometry"][3], 31, delta=0.3)
        self.assertEqual(len(observed), 3)
