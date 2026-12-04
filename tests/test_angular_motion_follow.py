"""XY registration of a user-drawn ring on synthetic grayscale footage."""
import unittest

import cv2
import numpy as np

from angular_motion_follow import AnnulusFollower


class AnnulusFollowerTests(unittest.TestCase):
    def setUp(self):
        self.geometry = (78., 80., 28., 47.)
        self.h, self.w = 164, 174
        self.y, self.x = np.mgrid[:self.h, :self.w]
        self.rng = np.random.default_rng(192)

    def frame(self, dx, dy, phase, *, housing=True, spot_only=False):
        x = self.x-self.geometry[0]-dx
        y = self.y-self.geometry[1]-dy
        r = np.hypot(x, y)
        angle = np.arctan2(y, x)
        scene = np.full(r.shape, 52.)
        if housing:
            # Diffuse circular band with no sharp edge, changing angular illumination.
            scene += 38*np.exp(-.5*((r-38.)/5.5)**2)
        delta = np.angle(np.exp(1j*(angle-phase)))
        scene += 140*np.exp(-.5*((r-38.)/2.3)**2 - .5*(delta/.16)**2)
        if not spot_only:
            scene += self.rng.normal(0, 6., r.shape)
        return scene.astype(np.float32)

    def test_fuzzy_ring_follows_shift_and_ignores_orbiting_hotspot(self):
        reference = self.frame(0, 0, -.8)
        lock = AnnulusFollower(reference, self.geometry)
        for dx, dy, phase in [(5.3, -8.2, 1.5), (-7.2, 4.6, -2.4), (0., 0., .6)]:
            frame = self.frame(dx, dy, phase)*1.6+9
            with self.subTest(dx=dx, dy=dy):
                motion = lock.estimate(frame)
                self.assertIsNotNone(motion)
                np.testing.assert_allclose(motion, (dx, dy), atol=1.)

    def test_stable_texture_in_hole_or_housing_without_rim(self):
        src = self.rng.normal(0, 1, (self.h, self.w)).astype(np.float32)
        src = 70 + 35*cv2.GaussianBlur(src, (0, 0), 1.2)
        r = np.hypot(self.x-self.geometry[0], self.y-self.geometry[1])
        src[(r >= 26) & (r <= 50)] = 10
        lock = AnnulusFollower(src/255., self.geometry)
        dx, dy = 6.2, -3.3
        moved = cv2.warpAffine(src, np.float32([[1, 0, dx], [0, 1, dy]]), (self.w, self.h))
        result = lock.estimate((moved+20)/255.)
        self.assertIsNotNone(result)
        np.testing.assert_allclose(result, (dx, dy), atol=.55)

    def test_hint_reacquires_far_from_reference_after_a_blank_frame(self):
        ref = self.frame(0, 0, 0)
        lock = AnnulusFollower(ref, self.geometry)
        self.assertIsNone(lock.estimate(np.zeros_like(ref)))
        tracked = lock.estimate(self.frame(25, 14, 2.1), hint=(23, 16))
        self.assertIsNotNone(tracked)
        np.testing.assert_allclose(tracked, (25, 14), atol=1.2)
        back = lock.estimate(ref)
        np.testing.assert_allclose(back, (0, 0), atol=.25)

    def test_disappearing_object_and_unrelated_frames_are_rejected(self):
        lock = AnnulusFollower(self.frame(0, 0, 1), self.geometry)
        self.assertIsNone(lock.estimate(np.full((self.h, self.w), 100, np.uint16)))
        for _ in range(5):
            unrelated = self.rng.normal(80, 10, (self.h, self.w)).astype(np.float32)
            self.assertIsNone(lock.estimate(unrelated))

    def test_lone_orbiting_spot_without_stationary_structure_is_not_a_lock(self):
        for noise_free in (True, False):
            ref = self.frame(0, 0, -.9, housing=False, spot_only=noise_free)
            try:
                lock = AnnulusFollower(ref, self.geometry)
            except ValueError:
                continue
            for phase in (0., .6, 1.9, 3.):
                current = self.frame(0, 0, phase, housing=False, spot_only=noise_free)
                self.assertIsNone(lock.estimate(current))

    def test_invalid_and_blank_reference(self):
        with self.assertRaisesRegex(ValueError, "texture"):
            AnnulusFollower(np.ones((self.h, self.w), np.uint8), self.geometry)
        with self.assertRaises(ValueError):
            AnnulusFollower(self.frame(0, 0, 1), (78, 80, 25, 10))


class RegistrationContextTests(unittest.TestCase):
    def test_readable_frame_from_a_different_scene_uses_its_own_pixels(self):
        from angular_motion_context import HousingContext

        y, x = np.mgrid[:64, :64]
        typical = (x + y).astype(np.uint16)
        cut = 180 - typical

        class Source:
            count, width, height = 33, 64, 64

            def read_roi(self, index, roi):
                left, top, w, h = roi
                frame = cut if index == 18 else typical
                return frame[top:top+h, left:left+w]

        source = Source()
        context = HousingContext(source, [32, 32, 10, 22], None)
        context.view(17, typical, (0, 0))
        view, _ = context.view(18, cut, (0, 0))
        np.testing.assert_array_equal(view, cut)


if __name__ == "__main__":
    unittest.main()
