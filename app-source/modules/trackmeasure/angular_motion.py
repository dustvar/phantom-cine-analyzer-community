"""Turn a selected annulus into an angle–time brightness image.

Angles are measured in the displayed image plane, clockwise from the right.
Each row uses the same sampling geometry and intensity scale. Only the current
source region and the selected rows of the angle–time map are retained.
"""
from concurrent.futures import CancelledError
from dataclasses import dataclass
import math
from numbers import Integral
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


class _RingSampler:
    """Precomputed area-weighted quadrature, with bilinear source sampling.

    Radial nodes are uniform in r². Angular nodes oversample each bin to cover
    its finite width. Clipped sectors renormalize over visible samples only.
    """
    def __init__(self, ring, width, height, bins):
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
        if not np.any(valid):
            raise ValueError('The selected ring contains no visible image samples.')
        self.clipped = not valid.all()
        self.angle_degrees = (np.arange(bins)+.5)*(360./bins)
        self.sample_shape = (radials, bins, subangles)
        self.counts = valid.reshape(self.sample_shape).sum(axis=(0, 2))
        # Read just the rectangle needed for interpolation (including border neighbors).
        left = math.floor(xs[valid].min())
        top = math.floor(ys[valid].min())
        right = math.ceil(xs[valid].max())+1
        bottom = math.ceil(ys[valid].max())+1
        self.roi = (left, top, right-left, bottom-top)
        self.valid = valid
        self.map_x = np.ascontiguousarray(np.clip(xs-left, 0, right-left-1), dtype=np.float32)
        self.map_y = np.ascontiguousarray(np.clip(ys-top, 0, bottom-top-1), dtype=np.float32)

    def profile(self, region):
        _, _, width, height = self.roi
        if region.shape != (height, width):
            raise ValueError('The source frame dimensions changed inside the chosen range.')
        if max(width, height) < 32767:
            samples = cv2.remap(region, self.map_x, self.map_y, cv2.INTER_LINEAR,
                                borderMode=cv2.BORDER_REPLICATE).astype(np.float32, copy=False)
        else:
            # OpenCV's remap uses signed 16-bit source coordinates internally.
            x0, y0 = self.map_x.astype(np.int32), self.map_y.astype(np.int32)
            x1, y1 = np.minimum(x0+1, width-1), np.minimum(y0+1, height-1)
            fx, fy = self.map_x-x0, self.map_y-y0
            samples = ((1-fy)*((1-fx)*region[y0,x0]+fx*region[y0,x1]) +
                       fy*((1-fx)*region[y1,x0]+fx*region[y1,x1]))
        if self.clipped:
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


def scan_annulus(path, annulus, first, last, step=1, *, bins=360, cancel=None, progress=None):
    """Read only sampled frames. A read failure leaves one transparent map row."""
    indices = sample_indices(first, last, step)
    if cancel is not None and cancel.is_set():
        raise CancelledError()
    source = EventCineSource(path)
    try:
        if last >= source.count:
            raise ValueError('The frame range extends beyond the recording.')
        sampler = _RingSampler(annulus, source.width, source.height, bins)
        times, time_source, timing_issue = _sample_times(source, indices)
        notes = [timing_issue] if timing_issue else []
        if sampler.clipped:
            notes.append('Part of the ring lies outside the image. Empty sectors have no brightness value.')
        result = np.full((len(indices),bins), np.nan, np.float32)
        missing = 0
        for row, index in enumerate(indices):
            if cancel is not None and cancel.is_set():
                raise CancelledError()
            try:
                region = source.read_roi(int(index), sampler.roi)
                result[row] = sampler.profile(region)
            except (OSError, ValueError, cv2.error, struct.error):
                missing += 1
            if progress is not None:
                progress(row+1, len(indices))
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        if missing == len(indices):
            raise ValueError('Could not read brightness values for any frame in this range.')
        if missing:
            notes.append(f'{missing:,} unreadable frame(s) are blank.')
        return AngularMap(result, indices, times, sampler.angle_degrees, source.first_frame,
                          time_source, missing, ' '.join(notes))
    finally:
        source.close()
