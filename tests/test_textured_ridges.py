"""Known optical tracks across textured position–time maps."""

import unittest

import cv2
import numpy as np

from angular_motion import AngularMap
from motion_streaks import extract_streaks


def moving_bands(sign, *, opposing=False):
    """Two blurred lights on a wheel, continuously accelerating and decelerating."""
    n, width = 190, 240
    random = np.random.default_rng(79)
    frames = np.arange(n)
    coordinate = np.arange(width)
    step = sign * (17.0 + 4.0 * np.sin(frames / 23))
    center = 30.2 + np.r_[0, np.cumsum(step[:-1])]
    second = 145.0 - center * 0.71 if opposing else center + 105.0
    tracks = np.stack([center, second])
    # Uneven stationary illumination, local grain, and a pulsing source.
    pattern = 5.0 * np.sin(coordinate * 2 * np.pi / 37)
    pattern += 2.5 * np.sin(coordinate * 2 * np.pi / 11)
    grain = random.normal(size=(n, width)).astype(np.float32)
    grain = 3.5 * grain + 11.0 * cv2.GaussianBlur(grain, (5, 5), 1.0)
    image = 39.0 + pattern + grain + 8.0 * np.sin(frames[:, None] / 3)
    for band, brightness, sigma in zip(tracks, [59, 46], [6.0, 7.5]):
        flicker = 0.75 + 0.21 * np.cos(frames / 4) + 0.11 * random.normal(size=n)
        distance = (coordinate - band[:, None] + width / 2) % width - width / 2
        image += brightness * flicker[:, None] * np.exp(-0.5 * (distance / sigma) ** 2)
    result = AngularMap(
        image.astype(np.float32), frames, frames * 0.001, coordinate * 360 / width,
        0, "Recorded", 0, "", "rotation",
    )
    return result, tracks


def supported_intervals(result, lines, tracks):
    """Count a line only if its midpoint and signed displacement agree with truth."""
    width = len(result.coordinates)
    true_midpoint = 0.5 * (tracks[:, 1:] + tracks[:, :-1])
    true_step = np.diff(tracks, axis=1)
    mid = lines.starts + 0.5 * lines.deltas
    distance = abs((mid - true_midpoint[:, lines.rows] + width / 2) % width - width / 2)
    correct_step = abs(lines.deltas - true_step[:, lines.rows]) <= 0.30 * abs(true_step[:, lines.rows])
    match = (distance <= 5.0) & correct_step & (lines.confidence >= 0.25)
    coverage = np.zeros_like(true_step, dtype=bool)
    track, link = np.nonzero(match)
    coverage[track, lines.rows[link]] = True
    return coverage


class TexturedRidgeTests(unittest.TestCase):
    def test_broad_flickering_ridges_retain_their_position_and_direction(self):
        for sign in (-1, 1):
            with self.subTest(direction=sign):
                result, tracks = moving_bands(sign)
                coverage = supported_intervals(result, extract_streaks(result), tracks)
                for band in coverage:
                    self.assertGreater(band.mean(), 0.85)
                    # High average coverage should not hide a long break mid-trace.
                    self.assertGreater(np.convolve(band, np.ones(16), mode="valid").min(), 8)

    def test_opposing_ridges_recover_both_directions_outside_their_crossings(self):
        result, tracks = moving_bands(1, opposing=True)
        width = len(result.coordinates)
        separation = abs((tracks[0] - tracks[1] + width / 2) % width - width / 2)
        resolved = (separation[:-1] > 30) & (separation[1:] > 30)
        coverage = supported_intervals(result, extract_streaks(result), tracks)
        for band in coverage:
            self.assertGreater(band[resolved].mean(), 0.75)

    def test_fixed_texture_and_flashes_do_not_produce_a_travelling_ridge(self):
        random = np.random.default_rng(71)
        n, width = 190, 240
        frames = np.arange(n)
        coordinates = np.arange(width)
        texture = 8 * np.sin(2 * np.pi * coordinates / 39)
        texture += 5 * np.cos(2 * np.pi * coordinates / 13)
        noise = random.normal(0, 3.0, (n, width))
        image = noise + cv2.GaussianBlur(noise, (5, 5), 1.2) + texture
        image[40:52] += 42
        image[108:115] -= 21
        result = AngularMap(
            image.astype(np.float32), frames, frames * 0.001, coordinates * 360 / width,
            0, "Recorded", 0, "", "rotation",
        )
        lines = extract_streaks(result)
        # Static texture can legitimately give stationary estimates. A bright
        # fast-moving trace would have no corresponding feature in this image.
        moving = (abs(lines.deltas) >= 7) & (lines.confidence >= 0.45)
        self.assertLessEqual(np.unique(lines.rows[moving]).size, 2)

    def test_equally_plausible_opposite_slopes_do_not_get_a_confident_direction(self):
        # Four identical lights advance half of their separation per frame.
        # Clockwise and counterclockwise motion produce identical images here.
        width = 240
        frames = np.arange(55)
        coordinates = np.arange(width)
        distance = (coordinates - 24 - 30 * frames[:, None] + 30) % 60 - 30
        image = 30 + 40 * np.exp(-0.5 * (distance / 4) ** 2)
        result = AngularMap(
            image.astype(np.float32), frames, frames * 0.001, coordinates * 360 / width,
            0, "Recorded", 0, "", "rotation",
        )
        lines = extract_streaks(result)
        self.assertFalse(np.any((lines.rates != 0) & (lines.confidence >= 0.45)))
