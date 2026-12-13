"""Portable stereo results and analytic checks of local surface strain."""

import tempfile
import unittest
import zipfile
from pathlib import Path

import numpy as np

from dic_results import Measurement, load_result, package_result, surface_strain


def square_grid(side):
    """Camera coordinates and two triangles per cell, without a diagonal bridge."""
    y, x = np.indices((side, side), dtype=float).reshape(2, -1) - (side - 1) / 2
    points = np.column_stack([x, y, np.full_like(x, 100.0)])
    a = np.arange(side**2).reshape(side, side)[:-1, :-1].ravel()
    faces = np.vstack(
        [np.column_stack([a, a + 1, a + side + 1]), np.column_stack([a, a + side + 1, a + side])]
    )
    return points, faces


class StrainTests(unittest.TestCase):
    def setUp(self):
        self.p, self.faces = square_grid(13)

    def check_supported(self, strain, expected):
        valid = np.isfinite(strain)
        self.assertTrue(valid[len(valid) // 2])
        self.assertGreater(valid.mean(), 0.9)
        np.testing.assert_allclose(strain[valid], expected, atol=1e-9)

    def test_curved_patch_rigid_motion_and_uniform_stretch(self):
        p = self.p
        p[:, 2] += 0.04 * p[:, 0] ** 2 + 0.08 * p[:, 1] ** 2
        rotation = np.array([[0, 1, 0], [0, 0, 1], [1, 0, 0]])
        for factor in (1.0, 1.02, 0.98):
            transformed = factor * (p @ rotation.T) + [73, -99, 22]
            strain = surface_strain(p, transformed, self.faces)
            # Green–Lagrange E = (lambda^2 - 1) / 2, as an absolute percentage.
            self.check_supported(strain, 50 * abs(factor**2 - 1))

    def test_signs_compression_can_exceed_extension(self):
        p = self.p
        for strain_x, strain_y, expected in [
            (1.01, 1.0, 1.005),
            (1.0, 0.99, 0.995),
            (1.02, 0.95, 4.875),
            (0.95, 1.02, 4.875),
        ]:
            strain = surface_strain(p, p * [strain_x, strain_y, 1], self.faces)
            self.check_supported(strain, expected)

    def test_opposite_shear_directions_same_absolute_principal_value(self):
        p = self.p
        for shear in (0.16, -0.16):
            current = p.copy()
            current[:, 0] += shear * p[:, 1]
            # Analytic larger eigenvalue of [[0,g/2],[g/2,g^2/2]], in %.
            expected = 25 * (shear**2 + abs(shear) * np.sqrt(shear**2 + 4))
            self.check_supported(surface_strain(p, current, self.faces), expected)

    def test_hole_keeps_independent_patches_separate(self):
        p = self.p
        left, right = p[:, 0] < 0, p[:, 0] > 0
        f = self.faces[(p[self.faces, 0] != 0).all(axis=1)]
        current = p.copy()
        current[left] += [9.0, -18.0, 32.0]
        current[right, 1] *= 0.9
        current[~(left | right)] = np.nan
        strain = surface_strain(p, current, f)
        self.assertTrue(np.isnan(strain[~(left | right)]).all())
        self.check_supported(strain[left], 0.0)
        self.check_supported(strain[right], 9.5)
        for unsupported in (f[:0], f[:1]):
            self.assertTrue(np.isnan(surface_strain(p, current, unsupported)).all())


class ResultTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "impact.pcadic"
        p, f = square_grid(10)
        stretched = p * [1.1, 1.0, 1.0]
        points = np.stack([p, stretched + [1.5, -2.0, 3.0], p], axis=-1)
        aligned = np.stack([p, stretched, p], axis=-1)
        residual = np.linalg.norm(aligned - p[:, :, None], axis=1)
        visible = np.ones((len(f), 3), dtype=bool)
        visible[:, 1] = (p[f, 0] < 4.5).all(axis=1)
        visible[:, 2] = False
        # Hidden data must not affect the legend or peak, even if finite.
        residual[p[:, 0] == 4.5, 1] = 999.0
        points[:, :, 2] = np.nan
        self.data = dict(
            points=points,
            aligned=aligned,
            faces=f,
            visible=visible,
            residual=residual,
            leftXY=points[:, :2],
            rightXY=points[:, :2] + 3,
            baseline=422.8,
            cost=np.full_like(residual, 0.04),
            error=np.full_like(residual, 0.15),
            leftPaths=["original/source.tif"],
        )
        self.frames = [-7, -6, -5]
        self.frame = np.arange(48, dtype=np.uint8).reshape(6, 8)
        self.progress = []

    def save(self, cancel=lambda: False):
        return package_result(
            self.path,
            self.data,
            "Test · Stereo",
            self.frames,
            4000.0,
            lambda i: (self.frame + i, None if i == 2 else self.frame[:, ::-1]),
            lambda i, n: self.progress.append((i, n)),
            cancel,
        )

    def test_portable_archive_roundtrip_metrics_and_views(self):
        original = self.save()
        self.assertEqual(self.progress, [(1, 3), (2, 3), (3, 3)])
        moved = self.path.rename(self.path.with_name("copy.pcadic"))
        with zipfile.ZipFile(moved) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("session.json", archive.namelist())
            self.assertNotIn("leftPaths.npy", archive.namelist())
        saved = load_result(moved)
        self.assertEqual(saved.path, moved)
        self.assertEqual((saved.title, saved.count, saved.fps), ("Test · Stereo", 3, 4000.0))
        np.testing.assert_array_equal(saved.frames, self.frames)
        self.assertEqual(saved.data.keys(), original.data.keys())
        for key, data in original.data.items():
            np.testing.assert_array_equal(saved.data[key], data, strict=True)
        np.testing.assert_array_equal(saved.image(1, 0), self.frame + 1)
        np.testing.assert_array_equal(saved.image(1, 1), self.frame[:, ::-1])
        self.assertIsNone(saved.image(2, 1))
        np.testing.assert_array_equal(saved.nodes.sum(axis=0), [100, 90, 0])
        np.testing.assert_allclose(saved.p95, [0.0, 0.45, np.nan])
        self.assertEqual(saved.peak, 1)
        self.assertLess(saved.limit(0), 1.0)
        for mode, field in [(0, "residual"), (2, "error"), (3, "cost")]:
            np.testing.assert_array_equal(saved.metric(1, mode), self.data[field][:, 1])
        self.assertAlmostEqual(saved.metric(1, 4)[55], 10.5)
        self.assertTrue(np.isnan(saved.metric(2, 4)).all())
        self.assertAlmostEqual(saved.metric(1, 1)[55], np.linalg.norm([1.55, -2.0, 3.0]))

    def test_csv_retains_raw_position_signed_motion_and_time(self):
        result = self.save()
        path = self.path.with_suffix(".csv")
        for index, size in ((None, 190), (1, 90)):
            result.csv(path, index=index)
            rows = np.genfromtxt(path, names=True, delimiter=",")
            self.assertEqual(len(rows), size)
            (row,) = rows[(rows["node"] == 55) & (rows["pair"] == 2)]
            self.assertEqual((row["frame"], row["elapsed_ms"]), (-6, 0.25))
            self.assertEqual((row["x_mm"], row["y_mm"], row["z_mm"]), (2.05, -1.5, 103.0))
            self.assertEqual((row["dx_mm"], row["dy_mm"], row["dz_mm"]), (1.55, -2.0, 3.0))
            self.assertEqual(
                (row["residual_mm"], row["stereo_error_px"], row["match_cost"]), (0.05, 0.15, 0.04)
            )

    def test_cancellation_preserves_the_previous_archive(self):
        self.save()
        original = self.path.read_bytes()
        self.progress.clear()
        with self.assertRaises(InterruptedError):
            self.save(lambda: bool(self.progress))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_malformed_archive_and_unsupported_geometry(self):
        self.path.write_bytes(b"incomplete file")
        with self.assertRaises(ValueError):
            load_result(self.path)
        self.data.pop("leftPaths")
        self.data["baseline"] = np.array(422.8)
        for key, invalid in (("faces", -1), ("faces", 100), ("points", np.nan), ("aligned", np.nan)):
            data = {k: v.copy() for k, v in self.data.items()}
            data[key].flat[0] = invalid
            with self.assertRaises(ValueError):
                Measurement(data, np.asarray(self.frames), 4000.0, "Test", self.path)

    def test_offline_preview_keeps_numeric_results(self):
        result = self.save()
        self.path.unlink()
        self.assertIsNone(result.image(1, 0))
        self.assertAlmostEqual(result.p95[1], 0.45)
        self.assertTrue(len(result.faces(1)))

    def test_workspace_links_playhead_probe_and_exports_without_matlab(self):
        import os
        from unittest.mock import patch

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QFileDialog
        from app_runtime import launch_config
        from dic_ui import DICPanel

        app = QApplication.instance() or QApplication([])
        result = self.save()
        panel = DICPanel()
        self.addCleanup(panel.deleteLater)
        self.addCleanup(panel.shutdown)
        self.assertEqual(launch_config([self.path]), {"dic_path": str(self.path.resolve())})
        panel.set_result(result)
        self.assertEqual(panel.slider.value(), 1)
        panel.mesh.probed.emit(55)
        np.testing.assert_array_equal(panel.video.marker, result.data["leftXY"][55, :, 1])
        panel.cam.setCurrentIndex(1)
        panel.mesh.probed.emit(55)
        np.testing.assert_array_equal(panel.video.marker, result.data["rightXY"][55, :, 1])
        panel.gain.setCurrentIndex(2)
        self.assertEqual(panel.reading.text(), "0.450 mm")
        panel.metric_combo.setCurrentIndex(4)
        self.assertTrue(panel.gain.isHidden())
        self.assertEqual(panel.reading.text(), "0.450 mm")
        panel.expand.click()
        self.assertTrue(panel.trace_pane.isHidden())
        panel.last.click()
        self.assertEqual(panel.reading.text(), "No data")
        panel.first.click()
        self.assertEqual(panel.index.value(), 1)
        panel.chart.seek.emit(1)
        self.assertEqual(panel.index.value(), 2)
        copy = self.path.with_name("portable.pcadic")
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(copy), "")):
            panel.export()
        self.assertEqual(self.path.read_bytes(), copy.read_bytes())
        self.assertEqual(app, QApplication.instance())
