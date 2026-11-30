"""Offline color hints for monochrome footage. Coordinates and colors use source pixels and RGB."""
from collections import OrderedDict
from concurrent.futures import CancelledError
from dataclasses import dataclass
from numbers import Integral

import cv2
import numpy as np


@dataclass(frozen=True)
class ColorHint:
    frame: int
    x: int
    y: int
    rgb: tuple[int, int, int]

    def __post_init__(self):
        if not all(isinstance(v, Integral) and v >= 0 for v in (self.frame, self.x, self.y)):
            raise ValueError('Color hints need a source frame and pixel coordinates.')
        if len(self.rgb) != 3 or not all(isinstance(v, Integral) and 0 <= v <= 255 for v in self.rgb):
            raise ValueError('Choose an RGB color between 0 and 255.')
        object.__setattr__(self, 'rgb', tuple(int(v) for v in self.rgb))


# Chroma is represented as RGB minus its BT.601 luma. Only two components are independent.
_LUMA = (0.299, 0.587, 0.114)
_MAX_SIDE = 800


def _guide(gray):
    h, w = gray.shape
    factor = min(1., _MAX_SIDE / max(h, w))
    if factor < 1.:
        gray = cv2.resize(gray, (max(1, round(w * factor)), max(1, round(h * factor))),
                          interpolation=cv2.INTER_AREA)
    # Smooth sensor grain within regions while keeping abrupt changes in tone.
    return cv2.bilateralFilter(gray, 5, 16, 3)


def _patch_bounds(x, y, radius, shape):
    h, w = shape
    return max(0, x-radius), max(0, y-radius), min(w, x+radius+1), min(h, y+radius+1)


def _match(image, patch, minimum_peak=.78):
    scores = cv2.matchTemplate(image, patch, cv2.TM_CCOEFF_NORMED)
    _, peak, _, (x, y) = cv2.minMaxLoc(scores)
    if peak < minimum_peak:
        return None
    # Do not accept a different occurrence of a repeated texture. Adjacent peaks
    # from a single broad feature are part of the same candidate.
    radius = max(3, min(patch.shape) // 3)
    left, top, right, bottom = _patch_bounds(x, y, radius, scores.shape)
    scores[top:bottom, left:right] = -1
    if peak - cv2.minMaxLoc(scores)[1] < .055:
        return None
    return x, y


def _rotated_patch(image, x, y, radius, angle):
    matrix = cv2.getRotationMatrix2D((x, y), angle, 1.)
    matrix[:, 2] += (radius-x, radius-y)
    side = radius * 2 + 1
    return cv2.warpAffine(image, matrix, (side, side), borderMode=cv2.BORDER_REFLECT_101)


def _track_rotation(reference, current, x, y, radius):
    h, w = reference.shape
    if min(x, y, w-1-x, h-1-y) < radius:
        return None
    coarse = cv2.pyrDown(current)
    peaks = []
    for angle in range(-180, 180, 15):
        sample = cv2.pyrDown(_rotated_patch(reference, x, y, radius, angle))
        scores = cv2.matchTemplate(coarse, sample, cv2.TM_CCOEFF_NORMED)
        peaks.append((cv2.minMaxLoc(scores)[1], angle))
    score, angle = max(peaks)
    if score < .80:
        return None
    candidates = []
    for refined in (angle-5, angle, angle+5):
        sample = _rotated_patch(reference, x, y, radius, refined)
        found = _match(current, sample, minimum_peak=.83)
        if found is not None:
            left, top = found
            actual = current[top:top+sample.shape[0], left:left+sample.shape[1]]
            score = float(cv2.matchTemplate(actual, sample, cv2.TM_CCOEFF_NORMED)[0, 0])
            candidates.append((score, refined, left+radius, top+radius))
    if candidates:
        _, refined, px, py = max(candidates)
        # Verify the inverse maps the match uniquely back to the original site.
        back = _match(reference, _rotated_patch(current, px, py, radius, -refined))
        if back is not None and abs(back[0]+radius-x) <= 2 and abs(back[1]+radius-y) <= 2:
            return px, py, refined
    return None


def _track(reference, current, x, y):
    h, w = reference.shape
    radius = max(8, min(22, round(min(h, w) * .055)))
    sx, sy, ex, ey = _patch_bounds(x, y, 2, reference.shape)
    center_tone = float(np.median(reference[sy:ey, sx:ex]))
    for size in (radius, radius * 2, radius * 4):
        x0, y0, x1, y1 = _patch_bounds(x, y, size, reference.shape)
        patch = reference[y0:y1, x0:x1]
        deviation = patch.std()
        original_site = current[y0:y1, x0:x1]
        if (cv2.norm(original_site, patch, cv2.NORM_L1) / patch.size < 1.5
                and abs(center_tone - float(np.median(current[sy:ey, sx:ex]))) < 5):
            return x, y, 0.
        if deviation < 4:
            continue

        if size == radius*2:
            rotated = _track_rotation(reference, current, x, y, round(radius*1.5))
            if rotated is not None:
                px, py, _ = rotated
                a, b, c, d = _patch_bounds(px, py, 2, current.shape)
                if abs(center_tone - float(np.median(current[b:d, a:c]))) <= 26:
                    return rotated

        found = _match(current, patch, minimum_peak=.92)
        if found is None:
            # A patch on a flat surface or a straight edge can need a wider
            # neighborhood before its position is distinguishable.
            continue
        left, top = found
        dx, dy = left-x0, top-y0
        if abs(center_tone - float(np.median(current[sy+dy:ey+dy, sx+dx:ex+dx]))) > 26:
            continue
        matched = current[top:top+patch.shape[0], left:left+patch.shape[1]]
        back = _match(reference, matched)
        if back is not None and abs(back[0]-x0) <= 2 and abs(back[1]-y0) <= 2:
            return x+dx, y+dy, 0.
    return None


def _influence(guide, gradient, x, y, coverage=.5):
    # A blurred edge can consist entirely of small single-pixel changes.
    # Measure the contrast across a neighborhood as well as from the sample.
    h, w = guide.shape
    tone = int(guide[y, x])
    delta = cv2.absdiff(guide, tone)
    mask = np.zeros((h+2, w+2), np.uint8)
    span = 27 + 14*coverage
    step = round(10 + 6*coverage)
    mask[1:-1, 1:-1] = (delta > span) | ((gradient > 22) & (delta > 10))
    cv2.floodFill(guide, mask, (x, y), 0, loDiff=step, upDiff=step,
                  flags=4 | cv2.FLOODFILL_MASK_ONLY | (2 << 8))
    region = (mask[1:-1, 1:-1] == 2).astype(np.float32)
    # Feather the last pixel of the region; the tone weight protects the other
    # side of the edge. Lettering and deep shadows retain their own shading.
    affinity = cv2.GaussianBlur(region, (3, 3), .65) * np.exp(-.5 * (delta.astype(np.float32) / 22.)**2)
    affinity[y, x] = 1.
    return affinity


def _closed_surfaces(guide):
    # At this scale, sensor grain and small markings recede while an object's
    # outer silhouette still produces a continuous contour.
    smooth = cv2.GaussianBlur(guide, (0, 0), 2.)
    edges = cv2.Canny(smooth, 12, 27, L2gradient=True)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
    contours, tree = cv2.findContours(edges, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    bounds = [cv2.boundingRect(contour) for contour in contours]
    surfaces = []
    for i, contour in enumerate(contours):
        parent = tree[0, i, 3]
        # Canny frequently gives the inside and outside of the same outline.
        # Keep the exterior; the interior can have deep notches from texture.
        if parent >= 0 and max(abs(a-b) for a, b in zip(bounds[i], bounds[parent])) <= 3:
            continue
        area = cv2.contourArea(contour)
        if area >= 24:
            x, y, w, h = bounds[i]
            if .30*w*h < area < .65*guide.size:
                surfaces.append((area, (x, y, w, h), contour))
    surfaces.sort(key=lambda item: item[0])
    return surfaces


def _broader_support(affinity, surfaces, px, py, coverage, detail, neutral, guide, expected=None):
    core = affinity > .35
    core_mask = core.view(np.uint8)
    size = cv2.countNonZero(core_mask)
    _, _, core_w, core_h = cv2.boundingRect(core_mask)
    outline = None
    max_span = 2.5 + max(0., coverage-.5)*3
    expected_area = cv2.countNonZero(expected) if expected is not None else None
    for area, (x, y, w, h), contour in surfaces:
        if w > max(20, max_span*core_w) or h > max(20, max_span*core_h):
            continue
        if (w > 2.5*core_w or h > 2.5*core_h) and area < .6 * cv2.contourArea(cv2.convexHull(contour)):
            continue
        if expected_area is not None and area > 1.8*expected_area:
            continue
        if not (x <= px < x+w and y <= py < y+h) or area < .7*size:
            continue
        # A tiny edge fragment does not identify an entire surrounding object.
        # Printed neutral markings can be smaller than the reduced guide cells.
        limit = max(8*size, 250) if neutral else max(40*size, 1200)
        if area > limit or cv2.pointPolygonTest(contour, (px, py), False) < 0:
            continue
        local = np.zeros((h, w), np.uint8)
        cv2.drawContours(local, [contour], -1, 1, cv2.FILLED, offset=(-x, -y))
        if expected is not None and cv2.countNonZero(expected[y:y+h, x:x+w] & local) < .55*area:
            continue
        if np.count_nonzero(core[y:y+h, x:x+w] & (local != 0)) < .75*size:
            continue
        # Fill the inside of the measured outline; avoid crossing it to chase
        # a similar tone elsewhere in the scene. Keep fine specular detail.
        inside = cv2.GaussianBlur(local.astype(np.float32), (3, 3), .7,
                                  borderType=cv2.BORDER_CONSTANT)
        outline = (x, y, inside.copy())
        inside *= (coverage * (2.-coverage)) * detail[y:y+h, x:x+w]
        np.maximum(affinity[y:y+h, x:x+w], inside, out=affinity[y:y+h, x:x+w])
        break
    if neutral:
        # A click on the printing of a sticker may fall between several thin
        # contours. Protect its immediate neighborhood across the ink strokes.
        radius = max(2, round(min(affinity.shape)*.028))
        a, b, c, d = _patch_bounds(px, py, 4, guide.shape)
        if guide[b:d, a:c].std() > 20:
            # The gray of an ink stroke may also occur on distant smooth skin.
            # Localize a neutral marking sampled in a high-contrast texture.
            yy, xx = np.ogrid[:guide.shape[0], :guide.shape[1]]
            locality = np.clip(2.-((xx-px)**2+(yy-py)**2)/float(radius**2), 0., 1.)
            global_weight = (1.-coverage)**4
            affinity *= global_weight + (1.-global_weight)*locality
        x, y, right, bottom = _patch_bounds(px, py, radius, affinity.shape)
        yy, xx = np.ogrid[y:bottom, x:right]
        local = np.maximum(1.-((xx-px)**2+(yy-py)**2)/radius**2, 0)**2
        np.maximum(affinity[y:bottom, x:right], coverage*local,
                   out=affinity[y:bottom, x:right])
    return outline


def _normalize_hints(chroma, total, neutral):
    denominator = np.maximum(total, 1e-12)
    if neutral is not None:
        # A black, gray or white reference asks to retain the recorded shade.
        # Keep its region achromatic when neutral references have the majority
        # of the local support. Taper chroma across the competing boundary.
        gain = np.clip(2. - 4. * neutral / denominator, 0., 1.)
        chroma *= gain[:, :, None]
    chroma /= denominator[:, :, None]


def _refine_samples(gray, offsets, top, end, anchors, radius):
    # Distinct source pixels can land in one reduced guide cell. Reapply the
    # samples on their own small native neighborhoods, with tone-aware falloff.
    nearby = [a for a in anchors if top-radius <= a[1] < end+radius]
    if not nearby:
        return
    total = np.ones((end-top, gray.shape[1]), np.float32)
    neutral = np.zeros_like(total) if any(a[2] == a[3] == 0 for a in nearby) else None
    for x, y, red, blue in nearby:
        x0, y0, x1, y1 = _patch_bounds(x, y, radius, gray.shape)
        y0, y1 = max(top, y0), min(end, y1)
        yy, xx = np.ogrid[y0:y1, x0:x1]
        d2 = ((xx-x)**2 + (yy-y)**2).astype(np.float32)
        delta = gray[y0:y1, x0:x1].astype(np.float32) - float(gray[y, x])
        weight = np.maximum(1 - d2/radius**2, 0)**2 / (.0001 + d2/radius**2)
        weight *= np.exp(-.5 * (delta / 18)**2)
        offsets[y0:y1, x0:x1, 0] += weight * red
        offsets[y0:y1, x0:x1, 1] += weight * blue
        total[y0-top:y1-top, x0:x1] += weight
        if red == blue == 0:
            neutral[y0-top:y1-top, x0:x1] += weight
    _normalize_hints(offsets[top:end], total, neutral)


def _apply_chroma(gray, offsets, guide, strength, anchors, coverage):
    h, w = gray.shape
    upsampled = guide.shape != gray.shape
    if upsampled:
        offsets = cv2.resize(offsets, (w, h), interpolation=cv2.INTER_LINEAR)
        # A tiny bright or dark feature may have disappeared when the guide was
        # reduced. Keep its own brightness and attenuate unsupported chroma.
        expanded = cv2.resize(guide, (w, h), interpolation=cv2.INTER_LINEAR)
        difference = np.arange(256, dtype=np.float32)
        confidence = np.exp(-.5 * (difference / (18. + 24.*coverage))**2)
        confidence *= np.clip((80.-difference)/20., 0., 1.)
        offsets *= confidence[cv2.absdiff(expanded, gray)][:, :, None]
    result = np.empty((h, w, 3), np.uint8)
    # Tile the full-resolution conversion; high-resolution Cines only need
    # the two chroma channels in full-frame floating-point storage.
    for top in range(0, h, 128):
        end = min(h, top + 128)
        if upsampled:
            radius = max(2, round(max(h / guide.shape[0], w / guide.shape[1])))
            _refine_samples(gray, offsets, top, end, anchors, radius)
        y = gray[top:end].astype(np.float32)
        red, blue = offsets[top:end, :, 0], offsets[top:end, :, 1]
        green = (-_LUMA[0]*red - _LUMA[2]*blue) / _LUMA[1]
        hi = np.maximum(np.maximum(red, green), blue)
        lo = np.minimum(np.minimum(red, green), blue)
        # Compress all channels together at the limits of the RGB gamut.
        # Independent clipping would shift the recorded brightness.
        gain = np.minimum(strength, np.minimum((255-y) / np.maximum(hi, 1e-6),
                                                y / np.maximum(-lo, 1e-6)))
        for c, channel in enumerate((red, green, blue)):
            result[top:end, :, c] = np.rint(y + gain*channel).clip(0, 255).astype(np.uint8)
    return result


class Colorizer:
    """Random-access renderer for one Cine and one thread, with a bounded reference cache.

    read_gray(index) supplies a two-dimensional uint8 display image. Every hint is
    matched against its own source frame; an uncertain or occluded site is skipped.
    No camera colors are inferred for regions without a matching user hint.
    """
    def __init__(self, read_gray, cancelled=None):
        self.read_gray = read_gray
        self.cancelled = cancelled
        self._references = OrderedDict()
        self._outlines = OrderedDict()
        self.last_positions = ()

    def _check_cancelled(self):
        if self.cancelled is not None and self.cancelled():
            raise CancelledError()

    def _read_gray(self, index):
        gray = np.asarray(self.read_gray(index))
        if gray.dtype != np.uint8 or gray.ndim != 2 or not gray.size:
            raise ValueError('Colorize requires a nonempty 8-bit monochrome display frame.')
        return gray

    def _reference(self, index, shape):
        if index not in self._references:
            gray = self._read_gray(index)
            if gray.shape != shape:
                raise ValueError('Color reference and displayed image must have the same dimensions.')
            self._references[index] = _guide(gray)
            if len(self._references) > 8:
                self._references.popitem(last=False)
        self._references.move_to_end(index)
        return self._references[index]

    def _original_outline(self, reference, frame, x, y, coverage):
        key = (frame, x, y, coverage)
        if key not in self._outlines:
            gradient = cv2.morphologyEx(reference, cv2.MORPH_GRADIENT,
                                        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
            core = _influence(reference, gradient, x, y, coverage)
            outline = _broader_support(core, _closed_surfaces(reference), x, y, coverage,
                                       np.ones_like(core), False, reference)
            self._outlines[key] = outline
            if len(self._outlines) > 8:
                self._outlines.popitem(last=False)
        self._outlines.move_to_end(key)
        return self._outlines[key]

    def render(self, index, hints, strength=1.0, coverage=.5):
        if not isinstance(index, Integral) or index < 0 or not 0 <= strength <= 1:
            raise ValueError('Choose a valid frame and a color strength from 0 to 1.')
        if not 0 <= coverage <= 1:
            raise ValueError('Choose color coverage from 0 to 1.')
        self._check_cancelled()
        gray = self._read_gray(index)
        self.last_positions = ()
        if not hints:
            return cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
        guide = _guide(gray)
        h, w = guide.shape
        source_h, source_w = gray.shape
        scale_x, scale_y = w / source_w, h / source_h
        yy, xx = np.ogrid[:h, :w]
        chroma = np.zeros((h, w, 2), np.float32)
        total = np.zeros((h, w), np.float32)
        neutral = None
        gradient = cv2.morphologyEx(guide, cv2.MORPH_GRADIENT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
        surfaces = _closed_surfaces(guide) if coverage else []
        local_mean = cv2.GaussianBlur(guide, (0, 0), 3.)
        highlight = np.maximum(guide.astype(np.float32) - local_mean - 8., 0.)
        detail = np.exp(-.5 * (highlight / 13.)**2)
        reach = max(5., min(h, w) * .12)
        positions = []
        anchors = []
        for hint in hints:
            self._check_cancelled()
            if hint.x >= source_w or hint.y >= source_h:
                raise ValueError('Color sample is outside the source image.')
            x = min(w-1, int((hint.x + .5) * scale_x))
            y = min(h-1, int((hint.y + .5) * scale_y))
            point = (x, y, 0.)
            reference = None
            if hint.frame != index:
                reference = self._reference(hint.frame, gray.shape)
                point = _track(reference, guide, x, y)
            if point is None:
                positions.append(None)
                continue
            px, py, angle = point
            positions.append((int(np.clip(hint.x + round((px-x)/scale_x), 0, source_w-1)),
                              int(np.clip(hint.y + round((py-y)/scale_y), 0, source_h-1))))
            r, g, b = hint.rgb
            affinity = _influence(guide, gradient, px, py, coverage)
            expected = None
            if coverage > .5 and reference is not None and not (r == g == b):
                outline = self._original_outline(reference, hint.frame, x, y, coverage)
                if outline is not None:
                    left, top, mask = outline
                    # Align the original material footprint directly to this
                    # frame. A changed or occluded surface loses support.
                    matrix = cv2.getRotationMatrix2D((x, y), angle, 1.)
                    matrix[:, 2] += (px-x, py-y)
                    aligned = cv2.warpAffine(reference, matrix, (w, h))
                    matrix[:, 2] += matrix[:, :2] @ np.array((left, top))
                    footprint = cv2.warpAffine(mask, matrix, (w, h))
                    residual = cv2.GaussianBlur(cv2.absdiff(guide, aligned), (3, 3), .8)
                    agreement = np.clip((38.-residual.astype(np.float32))/28., 0., 1.)
                    carried = footprint * agreement * detail * min(1., (coverage-.5)*3)
                    expected = (footprint > .35).view(np.uint8)
            if coverage:
                _broader_support(affinity, surfaces, px, py, coverage, detail, r == g == b, guide, expected)
                if expected is not None:
                    np.maximum(affinity, carried, out=affinity)
            distance = ((xx - px).astype(np.float32)**2 + (yy - py).astype(np.float32)**2) / reach**2
            # Each selected pixel anchors its own hue even when two samples
            # have identical gray levels and sit only a few pixels apart.
            weight = affinity**2 / ((distance + .002 / reach**2) * (1 + distance))
            contribution = weight * affinity / (1 + (.04 - .035*coverage)*distance)
            if r == g == b:
                if neutral is None:
                    neutral = np.zeros_like(total)
                neutral += weight
                luma = r
            else:
                luma = r*_LUMA[0] + g*_LUMA[1] + b*_LUMA[2]
            anchors.append((*positions[-1], r-luma, b-luma))
            chroma[:, :, 0] += contribution * (r-luma)
            chroma[:, :, 1] += contribution * (b-luma)
            total += weight

        self._check_cancelled()
        self.last_positions = tuple(positions)
        if not any(p is not None for p in positions) or strength == 0:
            return cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
        _normalize_hints(chroma, total, neutral)
        return _apply_chroma(gray, chroma, guide, strength, anchors, coverage)
