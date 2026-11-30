import unittest
from concurrent.futures import CancelledError

import cv2
import numpy as np

from colorize_engine import ColorHint, Colorizer, _broader_support


class ColorizerTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(45)
        self.background = rng.integers(18, 25, (110, 180), dtype=np.uint8)
        self.tile = np.linspace(75, 160, 34, dtype=np.uint8)[None, :] + rng.integers(
            0, 15, (36, 34), dtype=np.uint8)

    def frame(self, x):
        image = self.background.copy()
        image[38:74, x:x+34] = self.tile
        return image

    def test_color_stays_on_connected_region_and_preserves_native_shading(self):
        image = self.frame(18)
        image[38:74, 100:134] = self.tile  # Same tones on a different surface.
        engine = Colorizer(lambda _: image)
        hint = ColorHint(0, 35, 55, (240, 20, 35))
        rgb = engine.render(0, [hint])
        self.assertGreater(int(rgb[55, 35, 0])-int(rgb[55, 35, 1]), 110)
        np.testing.assert_array_equal(rgb[55, 115], [image[55, 115]]*3)
        luma_delta = cv2.absdiff(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), image)
        self.assertLessEqual(luma_delta.max(), 1)
        np.testing.assert_array_equal(engine.render(0, [hint], 0), cv2.cvtColor(image, cv2.COLOR_GRAY2RGB))

    def test_translation_occlusion_backward_seek_and_editing(self):
        frames = [self.frame(25), self.frame(29), self.background.copy(), self.frame(70)]
        hint = ColorHint(1, 46, 54, (30, 80, 220))
        engine = Colorizer(frames.__getitem__)
        for index, expected_x in ((3, 87), (0, 42), (1, 46)):
            rgb = engine.render(index, [hint])
            self.assertEqual(engine.last_positions, ((expected_x, 54),))
            self.assertGreater(int(rgb[54, expected_x, 2])-int(rgb[54, expected_x, 0]), 70)
        blank = engine.render(2, [hint])
        self.assertEqual(engine.last_positions, (None,))
        np.testing.assert_array_equal(blank[:, :, 0], self.background)
        np.testing.assert_array_equal(blank[:, :, 2], self.background)
        red = ColorHint(1, 46, 54, [220, 25, 25])
        rgb = engine.render(3, [red])
        self.assertGreater(int(rgb[54, 87, 0])-int(rgb[54, 87, 2]), 70)
        self.assertEqual(ColorHint(1, 46, 54, red.rgb), red)
        clean = engine.render(3, [])
        self.assertEqual(engine.last_positions, ())
        np.testing.assert_array_equal(clean, cv2.cvtColor(frames[3], cv2.COLOR_GRAY2RGB))

    def test_disappeared_texture_does_not_jump_to_identical_survivor(self):
        reference = self.frame(15)
        reference[38:74, 100:134] = self.tile
        target = self.frame(100)
        # Identical extended neighborhoods make the inverse match ambiguous.
        reference[30:82, 92:142] = reference[30:82, 7:57]
        target[30:82, 92:142] = reference[30:82, 92:142]
        engine = Colorizer([reference, target].__getitem__)
        engine.render(1, [ColorHint(0, 32, 56, (255, 0, 0))])
        self.assertEqual(engine.last_positions, (None,))

    def test_flat_field_hints_mix_locally_and_keep_black_and_white(self):
        image = np.full((100, 200), 100, np.uint8)
        image[0, :2] = [0, 255]
        engine = Colorizer(lambda _: image)
        red, blue = ColorHint(0, 40, 50, (255, 0, 0)), ColorHint(0, 160, 50, (0, 0, 255))
        rgb = engine.render(0, [red, blue])
        self.assertGreater(int(rgb[50, 40, 0])-int(rgb[50, 40, 2]), 150)
        self.assertGreater(int(rgb[50, 160, 2])-int(rgb[50, 160, 0]), 150)
        np.testing.assert_array_equal(rgb[0, :2], [[0, 0, 0], [255, 255, 255]])

    def test_black_and_white_references_protect_shading_beside_a_colored_surface(self):
        yy, xx = np.mgrid[:100, :240]
        # A red panel, adjacent dark trim, and a mid-gray label with brighter lettering.
        image = (100 + 8*yy/99 - 10*(xx > 95)).astype(np.uint8)
        image[:, 126:] = 155 + 8*yy[:, 126:]/99
        cv2.putText(image, '42', (145, 69), cv2.FONT_HERSHEY_SIMPLEX, 1.8, 215, 5, cv2.LINE_AA)
        engine = Colorizer(lambda _: image)
        red = ColorHint(0, 75, 52, (215, 32, 12))
        black = ColorHint(0, 109, 52, (0, 0, 0))
        white = ColorHint(0, 155, 44, (255, 255, 255))
        rgb = engine.render(0, [red, black, white])
        gray = cv2.cvtColor(image, cv2.COLOR_GRAY2RGB)
        self.assertGreater(int(np.ptp(rgb[52, 75])), 180)
        self.assertGreater(int(np.ptp(image[36:68, 99:120])), 1)
        self.assertGreater(int(np.ptp(image[36:68, 135:230])), 50)
        np.testing.assert_array_equal(rgb[36:68, 99:120], gray[36:68, 99:120])
        np.testing.assert_array_equal(rgb[36:68, 135:230], gray[36:68, 135:230])
        np.testing.assert_array_equal(engine.render(0, [black, white]), gray)
        # Swapping black and white asks for the same achromatic shading.
        swap = [red, ColorHint(0, black.x, black.y, white.rgb), ColorHint(0, white.x, white.y, black.rgb)]
        np.testing.assert_array_equal(engine.render(0, swap), rgb)

    def test_native_black_and_white_samples_next_to_red(self):
        image = np.full((80, 3840), 127, np.uint8)
        engine = Colorizer(lambda _: image)
        refs = [ColorHint(0, 1200, 40, (0, 0, 0)), ColorHint(0, 1201, 40, (230, 10, 10)),
                ColorHint(0, 1202, 40, (255, 255, 255))]
        row = engine.render(0, refs)[40]
        self.assertGreater(int(np.ptp(row[1201])), 120)
        for x in (1199, 1200, 1202, 1203):
            np.testing.assert_array_equal(row[x], [127, 127, 127])

    def test_bounded_random_seek_and_native_size_at_edges(self):
        requests = []
        image = np.full((33, 1951), 125, dtype=np.uint8)
        def read(index):
            requests.append(index)
            return image
        engine = Colorizer(read)
        hint = ColorHint(0, 1950, 32, (0, 255, 0))
        rendered = engine.render(50000, [hint, ColorHint(0, 0, 0, (0, 255, 0))])
        self.assertEqual(requests, [50000, 0])
        self.assertEqual(engine.last_positions, ((1950, 32), (0, 0)))
        self.assertEqual(rendered.shape, (33, 1951, 3))
        self.assertGreater(int(rendered[-1,-1,1])-int(rendered[-1,-1,0]), 100)

    def test_blurred_object_boundary_on_shaded_wall(self):
        # A defocused edge rises only a few intensity levels per guide pixel.
        # The wall is connected by that gentle ramp but belongs to a different surface.
        yy, xx = np.mgrid[:160, :320]
        wall = np.broadcast_to(80 + xx / 12, xx.shape)
        distance = np.maximum(abs(xx-160)-28, abs(yy-80)-32).clip(0, 20)
        image = (32 + (wall-32) * distance/20).astype(np.uint8)
        engine = Colorizer(lambda _: image)
        rgb = engine.render(0, [ColorHint(0, 155, 71, (220, 50, 25)),
                                ColorHint(0, 282, 123, (100, 100, 100))])
        span = np.ptp(rgb, axis=2)
        self.assertGreater(int(span[85, 170]), 50)
        self.assertEqual(int(span[distance == 20].max()), 0)

    def test_native_adjacent_seeds_and_thin_details(self):
        image = np.full((160, 3840), 130, np.uint8)
        image[10:150, 1218] = 235  # a one-pixel bright detail on the tinted surface
        engine = Colorizer(lambda _: image)
        red = ColorHint(0, 1200, 80, (255, 0, 0))
        blue = ColorHint(0, 1201, 80, (0, 0, 255))
        rgb = engine.render(0, [red, blue])
        self.assertGreater(int(rgb[80,1200,0])-int(rgb[80,1200,2]), 130)
        self.assertGreater(int(rgb[80,1201,2])-int(rgb[80,1201,0]), 130)
        self.assertLessEqual(int(np.ptp(rgb[80,1218])), 1)
        self.assertLessEqual(cv2.absdiff(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), image).max(), 1)
        np.testing.assert_array_equal(rgb, engine.render(0, [blue, red]))

    def test_rotating_textured_surface_has_stable_seek_and_rejects_occlusion(self):
        ref = np.full((210, 300), 115, np.uint8)
        rng = np.random.default_rng(57)
        material = cv2.GaussianBlur(rng.integers(25, 95, (66, 58), np.uint8), (3, 3), .7)
        ref[70:136, 120:178] = material
        cx, cy = 140, 92
        hint = ColorHint(0, cx, cy, (15, 40, 235))
        frames, expected = [], []
        for angle in (0, 5, 15, 30, 45, 55):
            matrix = cv2.getRotationMatrix2D((149, 103), angle, 1)
            matrix[:, 2] += [angle*.3, angle*.08]
            frames.append(cv2.warpAffine(ref, matrix, (300, 210), borderValue=115))
            expected.append(matrix @ [cx, cy, 1])
        frames.append(np.full_like(ref, 115))
        engine = Colorizer(frames.__getitem__)
        for index in (0, 1, 2, 3, 4, 5, 2):
            rgb = engine.render(index, [hint])
            self.assertIsNotNone(engine.last_positions[0])
            np.testing.assert_allclose(engine.last_positions[0], expected[index], atol=2)
            x, y = engine.last_positions[0]
            self.assertGreater(int(rgb[y,x,2])-int(rgb[y,x,0]), 80)
        occluded = engine.render(6, [hint])
        self.assertEqual(engine.last_positions, (None,))
        self.assertFalse(np.any(np.ptp(occluded, axis=2)))

    def test_coverage_brings_one_color_through_shading_inside_a_closed_silhouette(self):
        yy, xx = np.mgrid[:140, :260]
        subject = ((xx-125)/44)**2 + ((yy-70)/40)**2 < 1
        image = np.full((140, 260), 24, np.uint8)
        image[subject] = 78 + 112*(xx[subject]-81)/88 + 7*np.sin(xx[subject]*1.8)
        hints = [ColorHint(0, 110, 66, (180, 45, 25)), ColorHint(0, 40, 52, (0, 0, 0))]
        engine = Colorizer(lambda _: image)
        inside = ((xx-125)/36)**2 + ((yy-70)/30)**2 < 1
        outside = ((xx-125)/47)**2 + ((yy-70)/44)**2 > 1
        strict = engine.render(0, hints, coverage=0)
        broad = engine.render(0, hints, coverage=1)
        self.assertLess(np.mean(np.ptp(strict[inside], axis=1) > 28), .8)
        self.assertGreater(np.mean(np.ptp(broad[inside], axis=1) > 28), .98)
        self.assertEqual(int(np.ptp(broad[outside], axis=1).max()), 0)
        self.assertLessEqual(cv2.absdiff(cv2.cvtColor(broad, cv2.COLOR_RGB2GRAY), image).max(), 1)
        np.testing.assert_array_equal(engine.render(0, hints), engine.render(0, hints, coverage=.5))
        with self.assertRaises(ValueError):
            engine.render(0, hints, coverage=1.01)

    def test_carried_coverage_survives_split_silhouette_and_leaves_new_occluder_gray(self):
        yy, xx = np.mgrid[:160, :280]
        subject = ((xx-136)/48)**2 + ((yy-80)/43)**2 < 1
        reference = np.full((160, 280), 26, np.uint8)
        grain = np.random.default_rng(44).integers(-5, 6, subject.sum())
        reference[subject] = 70 + 105*(xx[subject]-88)/96 + grain
        occluded = reference.copy()
        occluded[:, 139:147] = 234  # bar splits the object's silhouette
        frames = [reference, occluded]
        hints = [ColorHint(0, 111, 76, (180, 30, 20))]
        engine = Colorizer(frames.__getitem__)
        # Start on the occluded frame, without any sequential playback history.
        result = engine.render(1, hints, coverage=.93)
        self.assertGreater(np.mean(np.ptp(result[65:96, 152:170], axis=2) > 40), .95)
        self.assertEqual(int(np.ptp(result[65:96, 141:145], axis=2).max()), 0)
        self.assertEqual(int(np.ptp(result[:16], axis=2).max()), 0)
        engine.render(0, hints, coverage=.93)
        np.testing.assert_array_equal(engine.render(1, hints, coverage=.93), result)

    def test_oversized_merged_outline_is_rejected_against_reference(self):
        shape = (100, 110)
        guide = np.full(shape, 125, np.uint8)
        strict = np.zeros(shape, np.float32)
        strict[38:62, 38:62] = 1
        expected = np.zeros(shape, np.uint8)
        expected[35:65, 35:65] = 1
        # An adjacent structure has joined the previously independent contour.
        contour = np.array([[[26, 24]], [[79, 24]], [[79, 77]], [[26, 77]]], np.int32)
        surfaces = [(cv2.contourArea(contour), cv2.boundingRect(contour), contour)]
        broad = strict.copy()
        _broader_support(broad, surfaces, 49, 49, 1., np.ones(shape, np.float32), False, guide)
        self.assertGreater(float(broad[71, 71]), .9)
        tested = strict.copy()
        _broader_support(tested, surfaces, 49, 49, 1., np.ones(shape, np.float32), False, guide, expected)
        np.testing.assert_array_equal(tested, strict)

    def test_cancelled_or_invalid_input(self):
        with self.assertRaises(CancelledError):
            Colorizer(lambda _: self.fail('cancelled read'), cancelled=lambda: True).render(0, [])
        with self.assertRaises(ValueError):
            Colorizer(lambda _: np.zeros((3, 3), np.uint16)).render(0, [])
        with self.assertRaises(ValueError):
            Colorizer(lambda _: self.background).render(0, [ColorHint(0, 999, 0, (1,2,3))])
        with self.assertRaises(ValueError):
            ColorHint(0, 0, 0, (0,256,0))


if __name__ == '__main__':
    unittest.main()
