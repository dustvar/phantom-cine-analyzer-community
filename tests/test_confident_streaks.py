"""Known optical signals for confidence shading in the direction chart."""

from dataclasses import replace
import unittest

import numpy as np

from angular_motion import AngularMap
from motion_streaks import BACKGROUND, POSITIVE, StreakLines, extract_streaks, streak_raster


class StreakConfidenceTests(unittest.TestCase):
    def test_weak_observed_light_continues_but_disappearance_stays_blank(self):
        n, width = 85, 180
        frames = np.arange(n)
        pixels = np.arange(width)
        positions = 38 + 0.63 * frames
        amplitudes = np.interp(
            frames, [0, 12, 23, 46, 56, 60, 61, 64, 65, 70, 84], [70, 70, 5, 5, 70, 70, 0, 0, 55, 65, 65]
        )
        # A strong fixed lamp and a passing light which dims, vanishes, and returns.
        image = 200 * np.exp(-0.5 * ((pixels - 145) / 3) ** 2)
        image = image + amplitudes[:, None] * np.exp(
            -0.5 * ((pixels[None, :] - positions[:, None]) / 2.4) ** 2
        )
        image += np.random.default_rng(65).normal(0, 0.17, (n, width))
        m = AngularMap(image.astype(np.float32), frames, frames * 0.001, pixels, 0, "Recorded", 0, "", "x")
        lines = extract_streaks(m)
        moving = abs(lines.starts - positions[lines.rows]) < 2
        rows = lines.rows[moving]
        scores = lines.confidence[moving]
        weak = (rows >= 24) & (rows <= 45)
        self.assertGreaterEqual(np.count_nonzero(weak), 20)
        self.assertGreater(np.median(scores[weak]), 0.03)
        self.assertLess(np.median(scores[weak]), 0.4)
        self.assertGreater(np.median(scores[rows < 12]), 0.9)
        self.assertTrue(np.all(lines.rates[moving][weak] > 0))
        self.assertFalse(np.any((rows >= 60) & (rows <= 64)))
        self.assertGreater(np.median(scores[rows >= 66]), 0.9)

    def test_resolved_branch_directions_survive_and_irregular_gap_is_empty(self):
        frames = np.arange(85)
        pixels = np.arange(180)
        distance = np.maximum(0, frames - 25) * 0.8
        left = 72 - distance
        right = 72 + distance
        image = 45 * np.exp(-0.5 * ((pixels - left[:, None]) / 2.8) ** 2)
        image += 35 * np.exp(-0.5 * ((pixels - right[:, None]) / 2.8) ** 2)
        times = frames * 0.001
        times[64:] += 0.012
        m = AngularMap(image.astype(np.float32), frames, times, pixels, 0, "Recorded", 0, "", "x")
        lines = extract_streaks(m)
        late = (lines.rows > 42) & (lines.rows < 62)
        np.testing.assert_array_equal(np.unique(lines.rows[late], return_counts=True)[1], 2)
        self.assertTrue(np.all(lines.rates[late & (lines.starts < 72)] < 0))
        self.assertTrue(np.all(lines.rates[late & (lines.starts > 72)] > 0))
        self.assertGreater(np.min(lines.confidence[late]), 0.8)
        self.assertNotIn(63, lines.rows)

    def test_opacity_changes_without_recoloring_or_weakly_overriding_strong_direction(self):
        rows = np.arange(4)
        m = AngularMap(np.ones((4, 20)), rows, rows * 0.01, np.arange(20), 0, "Recorded", 0, "", "x")

        def sample(lines):
            image = streak_raster(m, lines, 22, 20, 0, 0.03, lines.scale)
            return image[9, 10].astype(float)

        lines = StreakLines(
            np.array([1]), np.array([10.0]), np.array([0.0]), np.array([2.0]), 2.0, np.array([1.0])
        )
        np.testing.assert_array_equal(sample(lines), POSITIVE)
        for confidence in (0.0, 0.1, 0.4, 0.75):
            faded = replace(lines, confidence=np.array([confidence]))
            np.testing.assert_allclose(
                sample(faded), BACKGROUND + (POSITIVE.astype(float) - BACKGROUND) * confidence, atol=1.1
            )
        overlap = StreakLines(
            np.array([1, 1]),
            np.array([10.0, 10.0]),
            np.zeros(2),
            np.array([2.0, -2.0]),
            2.0,
            np.array([1.0, 0.04]),
        )
        self.assertLess(np.linalg.norm(sample(overlap) - POSITIVE), 12)
