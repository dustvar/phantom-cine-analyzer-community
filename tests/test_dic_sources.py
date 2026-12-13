import csv
from pathlib import Path
import struct
import tempfile
import unittest

import numpy as np
from PIL import Image

from dic_sources import open_source
from test_cine_metadata import write_cine


class DICInputs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dest = self.root / "prepared"
        self.left, self.right = (self.root / name for name in ("left.cine", "right.cine"))

    def test_cine_range_reopens_at_native_frame_numbers(self):
        expected = write_cine(self.left)
        write_cine(self.right, start_second=1680000000)
        updates = []
        with open_source(self.left, self.right) as source:
            self.assertEqual((source.count, source.fps, source.width, source.height), (8, 2000, 32, 24))
            self.assertIsNone(source.paths)
            self.assertEqual(source.read(4)[0][0, 0], 100)
            source.stage(self.dest, 2, 5, lambda n, count: updates.append((n, count)))
            with self.assertRaisesRegex(ValueError, "empty"):
                source.stage(self.dest, 2, 5)
        with self.assertRaises(ValueError):
            source.read(1)
        with open_source(self.dest) as result:
            np.testing.assert_array_equal(result.frames, [-8, -7, -6, -5])
            np.testing.assert_array_equal(result.times, source.times[:, 2:6])
            self.assertEqual(updates, [(i, 4) for i in range(1, 5)])
            self.assertEqual(result.paths[1][-1].name, "frame_0004.tif")
            for n in range(4):
                for image in result.read(n):
                    np.testing.assert_array_equal(image, expected[2 + n])

    def test_camera_mismatches(self):
        write_cine(self.left)
        with self.assertRaisesRegex(ValueError, "distinct"):
            open_source(self.left, self.left)
        for options, message in [({"width": 64}, "image size"), ({"frames": 9}, "native frame")]:
            write_cine(self.right, **options)
            with self.assertRaisesRegex(ValueError, message):
                open_source(self.left, self.right)
        for offset, value, message in [(84 + 768, 3000, "FPS"), (36, round(0.00025 * 2**32), "timing")]:
            write_cine(self.right)
            with self.right.open("r+b") as stream:
                stream.seek(offset)
                stream.write(struct.pack("<I", value))
            with self.assertRaisesRegex(ValueError, message):
                open_source(self.left, self.right)

    def tiffs(self):
        for camera in ("Camera_1", "Camera_2"):
            folder = self.root / camera
            folder.mkdir()
            (folder / "._ignore.tif").write_bytes(b"AppleDouble")
            for n in (10, 8, 9):
                Image.fromarray(np.full((16, 24), n * 256 + 17, np.uint16)).save(folder / f"img{n}.tif")

    def test_tiffs_natural_order_and_bit_depth(self):
        self.tiffs()
        with open_source(self.root) as source:
            self.assertEqual((source.fps, source.count, source.bits), (0, 3, 16))
            self.assertEqual(source.read(0)[0].dtype, np.uint8)
            self.assertEqual(source.read(0)[0][0, 0], 8)
            source.stage(self.dest, 1, 2)
        with open_source(self.dest) as result:
            self.assertEqual(result.fps, 0)
            self.assertIsNone(result.times)
            with Image.open(result.paths[1][1]) as image:
                self.assertEqual(image.getpixel((0, 0)), 10 * 256 + 17)

    def test_check_all_headers_and_missing_file(self):
        self.tiffs()
        last = self.root / "Camera_2/img10.tif"
        Image.new("L", (24, 16)).save(last)
        with self.assertRaisesRegex(ValueError, "bit depth"):
            open_source(self.root)
        Image.new("RGB", (24, 16)).save(last)
        with self.assertRaisesRegex(ValueError, "monochrome"):
            open_source(self.root)
        last.unlink()
        with self.assertRaisesRegex(ValueError, "matching TIFF"):
            open_source(self.root)

    def test_invalid_frame_map(self):
        self.tiffs()
        with (self.root / "frame_map.csv").open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["filename", "cine_frame", "capture_fps"])
            for i in [8, 10, 9]:
                writer.writerow([f"img{i}.tif", i, 38000])
        with self.assertRaisesRegex(ValueError, "frame_map"):
            open_source(self.root)

    def test_invalid_ranges_and_cancellation(self):
        self.tiffs()
        with open_source(self.root) as src:
            for start, end in ((-1, 2), (0, 3), (1, 1), (1, 0), (False, 1)):
                with self.assertRaises(ValueError):
                    src.stage(self.dest, start, end)
            self.assertFalse(self.dest.exists())
            progress = []
            with self.assertRaises(InterruptedError):
                src.stage(self.dest, 0, 2, lambda i, n: progress.append(i), lambda: bool(progress))
            self.assertEqual(progress, [1])
            self.assertEqual(len(list((self.dest / "Camera_1").glob("*.tif"))), 1)


if __name__ == "__main__":
    unittest.main()
