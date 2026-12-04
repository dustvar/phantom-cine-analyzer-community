"""Project the brightness inside a selected region onto angle or image position over time.

Angles are measured in the displayed image plane, clockwise from the right.
Each row uses the same reference geometry and intensity scale. An optional
translation aligns annular samples with the housing in each source frame.
"""

from concurrent.futures import CancelledError
from dataclasses import dataclass
import math
from numbers import Integral, Real
import struct

import cv2
import numpy as np

from event_cine_source import EventCineSource


MAX_SAMPLES = 32_000
_OVERVIEW_READ_BUDGET = 1024**3


@dataclass(frozen=True)
class Annulus:
    cx: float
    cy: float
    inner: float
    outer: float


@dataclass(frozen=True)
class AngularMap:
    intensity: np.ndarray
    indices: np.ndarray
    times: np.ndarray
    angle_degrees: np.ndarray
    first_native: int
    time_source: str
    missing_count: int
    warning: str
    axis: str = "rotation"
    centers: np.ndarray | None = None  # Measured source (x, y) per sampled frame.

    @property
    def coordinates(self):
        """Source degrees or source pixel coordinates at the center of each bin."""
        return self.angle_degrees


SHAPES = ("annulus", "circle", "square", "rectangle", "freehand")
PROJECTIONS = ("rotation", "x", "y", "xy")


def default_region(shape, width, height):
    if shape not in SHAPES or min(width, height) < 1:
        raise ValueError("Choose a supported shape and a valid source size.")
    cx, cy = (width - 1) / 2, (height - 1) / 2
    size = min(width, height)
    if shape == "annulus":
        geometry = [cx, cy, round(size * 0.23, 1), round(size * 0.4, 1)]
    elif shape == "circle":
        geometry = [cx, cy, size * 0.4]
    elif shape == "freehand":
        geometry = []
    else:
        half_width = (min(cx, cy) if shape == "square" else cx) * 0.75
        half_height = half_width if shape == "square" else cy * 0.75
        geometry = [cx - half_width, cy - half_height, cx + half_width, cy + half_height]
    return {"shape": shape, "geometry": geometry}


def validate_region(region, width=None, height=None):
    """Validate a saved region; an empty freehand stroke represents an unfinished selection."""
    if not isinstance(region, dict) or region.get("shape") not in SHAPES:
        raise ValueError("Select a supported brightness region.")
    shape, geometry = region["shape"], region.get("geometry")
    if not isinstance(geometry, (list, tuple)):
        raise ValueError("Invalid region geometry.")

    def finite(values, length):
        return (
            isinstance(values, (list, tuple))
            and len(values) == length
            and all(
                isinstance(n, Real)
                and not isinstance(n, bool)
                and math.isfinite(n)
                and 0 <= n <= 2**31 - 1
                for n in values
            )
        )

    if shape == "freehand":
        if not geometry:
            return {"shape": shape, "geometry": []}
        if not 3 <= len(geometry) <= 4096 or not all(finite(pt, 2) for pt in geometry):
            raise ValueError("A freehand region needs a closed outline of at least three points.")
        pts = np.asarray(geometry, np.float32)
        if cv2.contourArea(pts) < 0.5:
            raise ValueError("Draw a freehand outline with a visible area.")
        centers = geometry
        values = pts.astype(float).tolist()
    else:
        if not finite(geometry, 3 if shape == "circle" else 4):
            raise ValueError("Invalid source coordinates for the region.")
        values = list(map(float, geometry))
        if shape in ("annulus", "circle"):
            if values[-1] <= (values[-2] if shape == "annulus" else 0):
                raise ValueError("Choose an outer radius larger than the inner radius.")
            centers = [values[:2]]
        else:
            x0, y0, x1, y1 = values
            if x1 <= x0 or y1 <= y0:
                raise ValueError("Draw a region with positive width and height.")
            if shape == "square" and not math.isclose(x1 - x0, y1 - y0, abs_tol=0.02):
                raise ValueError("The sides of a square must be equal.")
            centers = [(x0, y0), (x1, y1)]
    if width is not None or height is not None:
        if not all(isinstance(n, Integral) and n > 0 for n in (width, height)):
            raise ValueError("Invalid source dimensions.")
        if any(x > width - 1 or y > height - 1 for x, y in centers):
            raise ValueError("The region is outside the Cine.")
        if shape in ("annulus", "circle") and values[-1] > math.hypot(width, height):
            raise ValueError("The region radius exceeds the source diagonal.")
    return {"shape": shape, "geometry": values}


def region_center(region):
    shape, g = region["shape"], region["geometry"]
    if shape in ("circle", "annulus"):
        return g[0], g[1]
    if shape in ("square", "rectangle"):
        return (g[0] + g[2]) / 2, (g[1] + g[3]) / 2
    if not g:
        return None
    moments = cv2.moments(np.asarray(g, np.float32))
    if moments["m00"] == 0:
        return None
    return moments["m10"] / moments["m00"], moments["m01"] / moments["m00"]


def _check_bounds(first, last):
    if not all(isinstance(i, Integral) and not isinstance(i, bool) for i in (first, last)):
        raise ValueError('Frame limits must be integer source indices.')
    if not 0 <= first <= last:
        raise ValueError('The first frame must be at or before the last frame.')


def overview_step(first, last, limit=8192, *, width=None, height=None):
    """Suggested stride, including both endpoints within the overview budget."""
    _check_bounds(first, last)
    if not isinstance(limit, Integral) or limit < 2:
        raise ValueError('The overview needs room for at least two frames.')
    limit = min(limit, MAX_SAMPLES)
    if width is not None or height is not None:
        if not all(isinstance(n, Integral) and n > 0 for n in (width, height)):
            raise ValueError('Invalid source dimensions.')
        limit = min(limit, max(2, _OVERVIEW_READ_BUDGET // (2*width*height)))
    return max(1, math.ceil((last-first) / (limit-1)))


def sample_indices(first, last, step=1):
    _check_bounds(first, last)
    if not isinstance(step, Integral) or isinstance(step, bool) or step < 1:
        raise ValueError('The frame stride must be a positive integer.')
    count, remainder = divmod(last-first, step)
    if 1 + count + bool(remainder) > MAX_SAMPLES:
        raise ValueError(f'Select a shorter frame range or a larger stride (up to {MAX_SAMPLES:,} samples).')
    result = np.arange(first, last+1, step, dtype=np.int64)
    return np.append(result, last) if remainder else result


def measure_rotation(t1, angle1, t2, angle2):
    """Apparent turns/s from the explicitly selected, unwrapped angles."""
    if not all(math.isfinite(v) for v in (t1, angle1, t2, angle2)) or t1 == t2:
        raise ValueError('Pick two points at different recorded times.')
    return ((angle2-angle1) / 360.) / (t2-t1)


def _bilinear(image, x, y):
    height, width = image.shape
    if max(width, height, *x.shape) < 32767:
        return cv2.remap(image, x, y, cv2.INTER_LINEAR,
                         borderMode=cv2.BORDER_REPLICATE).astype(np.float32, copy=False)
    # OpenCV remap uses signed 16-bit coordinates internally.
    x = np.clip(x, 0, width - 1)
    y = np.clip(y, 0, height - 1)
    x0, y0 = x.astype(np.int32), y.astype(np.int32)
    x1, y1 = np.minimum(x0 + 1, width - 1), np.minimum(y0 + 1, height - 1)
    fx, fy = x - x0, y - y0
    return ((1 - fy) * ((1 - fx) * image[y0, x0] + fx * image[y0, x1])
            + fy * ((1 - fx) * image[y1, x0] + fx * image[y1, x1]))


class _RingSampler:
    """Precomputed area-weighted quadrature, with bilinear source sampling.

    Radial nodes are uniform in r². Angular nodes oversample each bin to cover
    its finite width. Clipped sectors renormalize over visible samples only.
    """
    def __init__(self, ring, width, height, bins, contains=None):
        if not isinstance(bins, Integral) or not 12 <= bins <= 720:
            raise ValueError('Choose between 12 and 720 angular bins.')
        if not isinstance(ring, Annulus) or not all(math.isfinite(v) for v in
                                                    (ring.cx, ring.cy, ring.inner, ring.outer)):
            raise ValueError('Choose a center and two finite ring radii.')
        if not 0 <= ring.cx <= width-1 or not 0 <= ring.cy <= height-1:
            raise ValueError('Place the center inside the image.')
        if not 0 <= ring.inner < ring.outer <= math.hypot(width, height):
            raise ValueError('Choose an outer radius larger than the inner radius and within the image diagonal.')
        radials = min(96, max(2, math.ceil(ring.outer-ring.inner)))
        subangles = min(8, max(1, math.ceil(math.tau*ring.outer / bins)))
        radial_fraction = (np.arange(radials, dtype=np.float64)+.5) / radials
        radii = np.sqrt(ring.inner**2 + radial_fraction*(ring.outer**2-ring.inner**2))
        theta = (np.arange(bins*subangles)+.5) * (math.tau/(bins*subangles))
        xs = ring.cx + radii[:, None]*np.cos(theta)
        ys = ring.cy + radii[:, None]*np.sin(theta)
        valid = (xs >= 0) & (xs <= width-1) & (ys >= 0) & (ys <= height-1)
        self.clipped = not valid.all()
        if contains is not None:
            valid &= contains(xs, ys)
        if not np.any(valid):
            raise ValueError('The selected ring contains no visible image samples.')
        self.angle_degrees = (np.arange(bins)+.5)*(360./bins)
        self.sample_shape = (radials, bins, subangles)
        # Read just the rectangle needed for interpolation (including border neighbors).
        left = math.floor(xs[valid].min())
        top = math.floor(ys[valid].min())
        right = math.ceil(xs[valid].max())+1
        bottom = math.ceil(ys[valid].max())+1
        self.roi = (left, top, right-left, bottom-top)
        self.map_x = np.ascontiguousarray(xs-left, dtype=np.float32)
        self.map_y = np.ascontiguousarray(ys-top, dtype=np.float32)

        self.pixel_mask = None
        if contains is not None:
            # A bilinear sample at a shape edge may otherwise borrow brightness from
            # a neighboring pixel outside the selection. Normalize its remaining support.
            py, px = np.ogrid[top:bottom, left:right]
            pixel_mask = contains(px, py)
            if not pixel_mask.all():
                self.pixel_mask = pixel_mask.astype(np.float32)
                support = self._resample(self.pixel_mask)
                valid &= support > 0
                self.inverse_support = np.divide(1., support, out=np.zeros_like(support), where=valid)
        self.valid = valid
        self.all_valid = bool(valid.all())
        self.counts = valid.reshape(self.sample_shape).sum(axis=(0, 2))
        if not self.counts.any():
            raise ValueError('The selected shape contains no visible angular samples.')

    def _resample(self, region):
        return _bilinear(region, self.map_x, self.map_y)

    def moving_profile(self, frame, offset):
        x = self.map_x + (self.roi[0] + offset[0])
        y = self.map_y + (self.roi[1] + offset[1])
        valid = (x >= 0) & (x <= frame.shape[1] - 1) & (y >= 0) & (y <= frame.shape[0] - 1)
        samples = np.where(valid, _bilinear(frame, x, y), 0)
        totals = samples.reshape(self.sample_shape).sum(axis=(0, 2), dtype=np.float64)
        counts = valid.reshape(self.sample_shape).sum(axis=(0, 2))
        return np.divide(totals, counts, out=np.full_like(totals, np.nan), where=counts > 0)

    def profile(self, region):
        _, _, width, height = self.roi
        if region.shape != (height, width):
            raise ValueError('The source frame dimensions changed inside the chosen range.')
        if self.pixel_mask is None:
            samples = self._resample(region)
        else:
            samples = self._resample(region * self.pixel_mask) * self.inverse_support
        if not self.all_valid:
            samples = np.where(self.valid, samples, 0.)
        totals = samples.reshape(self.sample_shape).sum(axis=(0,2), dtype=np.float64)
        return np.divide(totals, self.counts, out=np.full_like(totals, np.nan),
                         where=self.counts > 0)


def _sample_times(source, indices):
    issue = ''
    try:
        times = source.reader.relative_capture_timestamps(indices)
        if times is not None and times[0] >= 0 and np.isfinite(times).all() and np.all(np.diff(times) > 0):
            if len(indices) > 2:
                periods = np.diff(times) / np.diff(indices)
                if periods.max() > 1.5*np.median(periods):
                    issue = 'Frame spacing varies. The time axis uses the recorded intervals.'
            return times, 'Recorded timestamps', issue
        issue = 'Capture timestamps are absent.' if times is None else 'Capture timestamps are inconsistent.'
    except (OSError, ValueError, struct.error):
        issue = 'Capture timestamps could not be read.'
    rate = source.reader.metadata.DecimatedFrameRate
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError(issue + ' A valid saved frame rate is required to measure elapsed time.')
    return indices / rate, 'Nominal frame rate', issue + ' Times use the saved frame rate.'


class _RegionMask:
    """Pixel-center membership inside the source-coordinate shape."""

    def __init__(self, region, width, height):
        self.region = region
        self.cx, self.cy = region_center(region)
        shape, g = region["shape"], region["geometry"]
        if shape in ("annulus", "circle"):
            self.radius = g[-1]
            xmin, ymin = self.cx - self.radius, self.cy - self.radius
            xmax, ymax = self.cx + self.radius, self.cy + self.radius
        elif shape in ("square", "rectangle"):
            xmin, ymin, xmax, ymax = g
            self.radius = math.hypot(xmax - self.cx, ymax - self.cy)
        else:
            pts = np.asarray(g)
            xmin, ymin = pts.min(axis=0)
            xmax, ymax = pts.max(axis=0)
            self.radius = np.hypot(pts[:, 0] - self.cx, pts[:, 1] - self.cy).max()
        self.clipped = xmin < 0 or ymin < 0 or xmax > width - 1 or ymax > height - 1
        x, y = max(0, math.ceil(xmin)), max(0, math.ceil(ymin))
        w, h = min(width - 1, math.floor(xmax)) - x + 1, min(height - 1, math.floor(ymax)) - y + 1
        if w < 1 or h < 1:
            raise ValueError("The region contains no source pixels.")
        self.roi = x, y, w, h
        if shape == "freehand":
            local = (np.asarray(g) - (x, y)) * 256
            mask = np.zeros((h, w), np.uint8)
            cv2.fillPoly(mask, [np.rint(local).astype(np.int32)], 1, shift=8)
            self.mask = mask.view(np.bool_)
        elif shape in ("square", "rectangle"):
            self.mask = np.ones((h, w), dtype=bool)
        else:
            ys, xs = np.ogrid[y : y + h, x : x + w]
            self.mask = self.contains(xs, ys)
        if not self.mask.any():
            raise ValueError("The region contains no source pixels.")

    def contains(self, x, y):
        shape, g = self.region["shape"], self.region["geometry"]
        if shape in ("circle", "annulus"):
            r2 = (x - self.cx) ** 2 + (y - self.cy) ** 2
            inside = r2 <= self.radius**2
            if shape == "annulus":
                inside &= r2 >= g[2] ** 2
            return inside
        if shape in ("square", "rectangle"):
            return (x >= g[0]) & (x <= g[2]) & (y >= g[1]) & (y <= g[3])
        left, top, w, h = self.roi
        ix, iy = np.rint(x - left).astype(np.int32), np.rint(y - top).astype(np.int32)
        valid = (ix >= 0) & (ix < w) & (iy >= 0) & (iy < h)
        return valid & self.mask[np.clip(iy, 0, h - 1), np.clip(ix, 0, w - 1)]


def _linear_coordinates(start, length, bins):
    if length < 2:
        raise ValueError("Enlarge the region to include at least two pixels along each selected axis.")
    count = min(length, bins)
    return start - 0.5 + (np.arange(count) + 0.5) * length / count


def _linear_groups(offsets, length, bins):
    return np.minimum(bins - 1, ((offsets + 0.5) * bins / length).astype(int))


class _LinearSampler:
    def __init__(self, mask, axis, bins):
        x, y, w, h = mask.roi
        start, length = (x, w) if axis == "x" else (y, h)
        self.coordinates = _linear_coordinates(start, length, bins)
        n = len(self.coordinates)
        self.groups = _linear_groups(np.arange(length), length, n)
        self.mask = mask.mask
        self.axis = 0 if axis == "x" else 1
        self.weights = np.bincount(self.groups, self.mask.sum(axis=self.axis), minlength=n)
        self.all_valid = self.mask.all()

    def profile(self, frame):
        totals = np.sum(frame, axis=self.axis, where=True if self.all_valid else self.mask,
                        dtype=np.float64)
        sums = np.bincount(self.groups, totals, minlength=len(self.coordinates))
        return np.divide(sums, self.weights, out=np.full_like(sums, np.nan), where=self.weights > 0)


class _MovingLinearAnnulus:
    """Keep bins fixed in the reference frame; intersect the moving ring with each image."""
    def __init__(self, geometry, axes, bins):
        self.cx, self.cy, self.inner, self.outer = geometry
        self.left, self.right = math.ceil(self.cx - self.outer), math.floor(self.cx + self.outer)
        self.top, self.bottom = math.ceil(self.cy - self.outer), math.floor(self.cy + self.outer)
        self.width = self.right - self.left + 1
        self.height = self.bottom - self.top + 1
        self.coordinates = {
            axis: _linear_coordinates(self.left, self.width, bins) if axis == "x"
            else _linear_coordinates(self.top, self.height, bins) for axis in axes
        }

    def profiles(self, frame, offset):
        dx, dy = map(float, offset)
        h, w = frame.shape
        left = max(self.left, math.ceil(-dx))
        right = min(self.right, math.floor(w - 1 - dx))
        top = max(self.top, math.ceil(-dy))
        bottom = min(self.bottom, math.floor(h - 1 - dy))
        sums = {a: np.zeros(len(c)) for a, c in self.coordinates.items()}
        weights = {a: np.zeros_like(s) for a, s in sums.items()}
        if left <= right and top <= bottom:
            xs = np.arange(left, right + 1)
            # A ring in a wide, shallow image can be far taller than the image itself.
            # Work only on the visible intersection and bound 2D scratch arrays to a strip.
            strip_height = max(1, 512 * 1024 // len(xs))
            x2 = (xs - self.cx) ** 2
            if "x" in sums:
                xgroups = _linear_groups(xs - self.left, self.width, len(sums["x"]))
            for y0 in range(top, bottom + 1, strip_height):
                ys = np.arange(y0, min(y0 + strip_height, bottom + 1))
                radius2 = (ys[:, None] - self.cy) ** 2 + x2
                mask = (radius2 >= self.inner**2) & (radius2 <= self.outer**2)
                if dx.is_integer() and dy.is_integer():
                    image_y, image_x = y0 + int(dy), left + int(dx)
                    pixels = frame[image_y:image_y + len(ys), image_x:image_x + len(xs)]
                else:
                    # OpenCV preserves the input dtype. Convert the small interpolation
                    # neighborhood to float to retain fractional brightness in integer Cines.
                    x0, sy = math.floor(left + dx), math.floor(y0 + dy)
                    patch = frame[sy:math.ceil(ys[-1] + dy) + 1, x0:math.ceil(right + dx) + 1]
                    x, y = np.broadcast_arrays((xs + dx - x0).astype(np.float32),
                                               (ys[:, None] + dy - sy).astype(np.float32))
                    pixels = _bilinear(patch.astype(np.float32, copy=False), x, y)
                for axis, totals in sums.items():
                    if axis == "x":
                        reduce_axis, groups = 0, xgroups
                    else:
                        reduce_axis = 1
                        groups = _linear_groups(ys - self.top, self.height, len(totals))
                    brightness = np.sum(pixels, axis=reduce_axis, where=mask, dtype=np.float64)
                    totals += np.bincount(groups, brightness, minlength=len(totals))
                    weights[axis] += np.bincount(groups, mask.sum(axis=reduce_axis), minlength=len(totals))
        return {a: np.divide(s, weights[a], out=np.full_like(s, np.nan), where=weights[a] > 0)
                for a, s in sums.items()}


def _samplers(region, projection, w, h, bins, *, moving=False):
    if not isinstance(bins, Integral) or not 12 <= bins <= 720:
        raise ValueError("Choose between 12 and 720 position bins.")
    if projection not in PROJECTIONS:
        raise ValueError("Choose Rotation, X, Y, or X and Y.")
    shape, g = region["shape"], region["geometry"]
    if not g:
        raise ValueError("Draw a freehand outline first.")
    if projection == "rotation":
        if shape in ("annulus", "circle"):
            ring = Annulus(g[0], g[1], g[2] if shape == "annulus" else 0.0, g[-1])
            sampler = _RingSampler(ring, w, h, bins)
            clipped = sampler.clipped
        else:
            mask = _RegionMask(region, w, h)
            ring = Annulus(mask.cx, mask.cy, 0.0, mask.radius)
            sampler = _RingSampler(ring, w, h, bins, contains=mask.contains)
            clipped = mask.clipped
        return sampler.roi, clipped, {"rotation": (sampler.angle_degrees, sampler)}
    axes = ("x", "y") if projection == "xy" else (projection,)
    if moving and shape == "annulus":
        sampler = _MovingLinearAnnulus(g, axes, bins)
        return None, False, {axis: (sampler.coordinates[axis], sampler) for axis in axes}
    mask = _RegionMask(region, w, h)
    columns = {}
    for axis in axes:
        sampler = _LinearSampler(mask, axis, bins)
        columns[axis] = sampler.coordinates, sampler
    return mask.roi, mask.clipped, columns


class _AnnulusScan:
    """Apply the housing translation in source-pixel coordinates."""

    def __init__(self, source, region, reference, denoise, cancel):
        from angular_motion_context import HousingContext
        from angular_motion_follow import AnnulusFollower

        if region["shape"] != "annulus":
            raise ValueError("Choose an annulus to follow the housing.")
        if isinstance(reference, bool) or not isinstance(reference, Integral) or not 0 <= reference < source.count:
            raise ValueError("Select a reference frame inside the Cine.")
        self.reference = int(reference)
        self.full_roi = (0, 0, source.width, source.height)
        self.frame = source.read_roi(self.reference, self.full_roi)
        geometry = region["geometry"]
        self.context = HousingContext(source, geometry, cancel) if denoise else None
        reference_frame = self.frame
        if self.context is not None:
            reference_frame, _ = self.context.view(self.reference, self.frame, (0., 0.))
            if reference_frame is None:
                raise ValueError("Choose a reference frame with visible housing detail.")
            geometry = self.context.geometry
        self.follower = AnnulusFollower(reference_frame, geometry)
        self.center = np.array(region["geometry"][:2])
        self.radius = region["geometry"][-1]
        self.hint = (0., 0.)
        self.clipped = False

    def rows(self, indices):
        # Work outward from the reference. Each direction starts with its own hint.
        split = int(np.searchsorted(indices, self.reference))
        for rows in (range(split, len(indices)), range(split - 1, -1, -1)):
            self.hint = (0., 0.)
            yield from rows

    def sample(self, source, index, samplers, maps, row):
        if index == self.reference:
            frame, offset = self.frame, (0., 0.)
        else:
            frame = source.read_roi(index, self.full_roi)
            if self.context is None:
                offset = self.follower.estimate(frame, hint=self.hint)
            else:
                view, shift = self.context.view(index, frame, self.hint)
                if view is None:
                    return None
                scale = self.context.scale
                offset = self.follower.estimate(view, hint=(self.hint-shift)*scale)
                if offset is not None:
                    offset = shift + np.asarray(offset)/scale
            if offset is None:
                return None
        # Keep scalar arithmetic on float32 OpenCV maps in their native dtype.
        offset = (float(offset[0]), float(offset[1]))
        self.hint = offset
        center = self.center + offset
        h, w = frame.shape
        self.clipped |= bool(min(center[0], center[1], w-1-center[0], h-1-center[1]) < self.radius)
        if "rotation" in samplers:
            maps["rotation"][row] = samplers["rotation"][1].moving_profile(frame, offset)
        else:
            sampler = next(iter(samplers.values()))[1]
            for axis, profile in sampler.profiles(frame, offset).items():
                maps[axis][row] = profile
        return center


def scan_region(
    path, region, projection, first, last, step=1, *, bins=360, cancel=None, progress=None,
    follow_reference=None, follow_denoise=True,
):
    """Measure source brightness for each sampled frame, optionally relative to a moving center."""
    indices = sample_indices(first, last, step)
    if cancel is not None and cancel.is_set():
        raise CancelledError()
    source = EventCineSource(path)
    try:
        if last >= source.count:
            raise ValueError("The frame range extends beyond the recording.")
        region = validate_region(region, source.width, source.height)
        roi, clipped, samplers = _samplers(region, projection, source.width, source.height, bins,
                                            moving=follow_reference is not None)
        times, time_source, timing_issue = _sample_times(source, indices)
        notes = [timing_issue] if timing_issue else []
        maps = {
            key: np.full((len(indices), len(coords)), np.nan, np.float32)
            for key, (coords, _) in samplers.items()
        }
        follow = None
        centers = None
        if follow_reference is not None:
            follow = _AnnulusScan(source, region, follow_reference, follow_denoise, cancel)
            centers = np.full((len(indices), 2), np.nan, dtype=np.float32)
        missing = lost = 0
        rows = follow.rows(indices) if follow else range(len(indices))
        for completed, row in enumerate(rows, 1):
            index = int(indices[row])
            if cancel is not None and cancel.is_set():
                raise CancelledError()
            try:
                if follow:
                    center = follow.sample(source, index, samplers, maps, row)
                    if center is None:
                        lost += 1
                    else:
                        centers[row] = center
                else:
                    pixels = source.read_roi(index, roi)
                    if pixels.shape != (roi[3], roi[2]):
                        raise ValueError("Frame dimensions changed.")
                    for key, (_, sampler) in samplers.items():
                        maps[key][row] = sampler.profile(pixels)
            except (OSError, ValueError, cv2.error, struct.error):
                missing += 1
                for arr in maps.values():
                    arr[row] = np.nan
            if progress is not None:
                progress(completed, len(indices))
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        if missing == len(indices):
            raise ValueError("Could not read brightness values for any frame in this range.")
        if clipped or (follow and follow.clipped):
            notes.append("Part of the region lies outside the image. Empty bins have no brightness value.")
        if lost:
            if lost + missing == len(indices):
                raise ValueError("No housing lock in this range. Choose a reference with clearer housing detail.")
            notes.append(f"Housing lock unavailable on {lost:,} sampled frame(s). Those rows are blank.")
        if missing:
            notes.append(f"{missing:,} unreadable frame(s) are blank.")
        return {
            key: AngularMap(
                maps[key],
                indices,
                times,
                samplers[key][0],
                source.first_frame,
                time_source,
                missing,
                " ".join(notes),
                key,
                centers,
            )
            for key in samplers
        }
    finally:
        source.close()


def scan_annulus(path, annulus, first, last, step=1, *, bins=360, cancel=None, progress=None,
                 follow_reference=None, follow_denoise=True):
    """Backward-compatible angular profile for an annular region."""
    if not isinstance(annulus, Annulus):
        raise ValueError("Choose a center and two finite ring radii.")
    shape = {"shape": "annulus", "geometry": [annulus.cx, annulus.cy, annulus.inner, annulus.outer]}
    return scan_region(
        path, shape, "rotation", first, last, step, bins=bins, cancel=cancel, progress=progress,
        follow_reference=follow_reference, follow_denoise=follow_denoise,
    )["rotation"]
