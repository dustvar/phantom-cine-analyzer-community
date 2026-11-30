"""Short, locally supported brightness ridges in position–time images.

Each link joins two nearby, unambiguous brightness maxima. Adjacent links
must agree on the local slope. Links may start or end freely; they never
imply the identity of an object across gaps or intersecting streaks.
"""

from concurrent.futures import CancelledError
from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class StreakLines:
    # One entry per supported interval, sorted by first sample index.
    rows: np.ndarray
    starts: np.ndarray  # fractional bin index at the first sample
    deltas: np.ndarray  # signed change in bins; can cross the circular seam
    rates: np.ndarray  # revolutions or image pixels per second
    scale: float  # symmetric full-color scale, shared by all zoom levels


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise CancelledError()


def _peaks(values, circular):
    """Sub-bin centers of locally prominent bright ridges in each sample."""
    size = values.shape[1]
    valid = np.isfinite(values)
    filled = np.where(valid, values, 0).astype(np.float32, copy=False)
    sigma = max(2.0, min(24.0, size / 18.0))
    pad = int(np.ceil(3 * sigma))
    mode = "wrap" if circular else "edge"
    filled = np.pad(filled, ((0, 0), (pad, pad)), mode)
    mask = np.pad(valid.astype(np.float32), ((0, 0), (pad, pad)), mode)

    def smooth(s):
        radius = int(np.ceil(3 * s))
        k = (2 * radius + 1, 1)
        numer = cv2.GaussianBlur(filled, k, s)
        denom = cv2.GaussianBlur(mask, k, s)
        return (numer / np.maximum(denom, 1e-6))[:, pad:-pad]

    detail = smooth(1.25)
    prominence = detail - smooth(sigma)
    # Estimate read/texture noise from neighboring valid pixels. A frame-wide
    # flash by itself has no positive local prominence.
    diff = np.abs(np.diff(values, axis=1))
    finite_pairs = np.isfinite(diff)
    ordered = np.sort(np.where(finite_pairs, diff, np.inf), axis=1)
    noise = ordered[np.arange(len(values)), np.maximum(0, (finite_pairs.sum(axis=1) - 1) // 2)]
    upper = np.max(np.where(valid, values, -np.inf), axis=1)
    lower = np.min(np.where(valid, values, np.inf), axis=1)
    contrast = np.maximum(0.0, upper - lower)
    threshold = np.maximum(noise * 2.3, np.maximum(1e-9, contrast * 0.03))
    prev, nxt = np.roll(detail, 1, axis=1), np.roll(detail, -1, axis=1)
    flags = (
        valid
        & np.roll(valid, 1, axis=1)
        & np.roll(valid, -1, axis=1)
        & (detail >= prev)
        & (detail > nxt)
        & (prominence > threshold[:, None])
    )
    if not circular:
        flags[:, [0, -1]] = False
    rows, cols = np.where(flags)
    curvature = 2.0 * (2.0 * detail[rows, cols] - prev[rows, cols] - nxt[rows, cols])
    # Parabolic interpolation on the original, smoothed brightness.
    offsets = (nxt[rows, cols] - prev[rows, cols]) / np.maximum(curvature, 1e-15)
    centers = cols + offsets.clip(-0.5, 0.5)
    return np.split(centers, np.cumsum(np.bincount(rows, minlength=len(values)))[:-1])


def _pairs(a, b, size, circular, valid):
    delta = b[None, :] - a[:, None]
    if circular:
        delta = (delta + size * 0.5) % size - size * 0.5
    dist = np.abs(delta)
    near = dist.argmin(axis=1)
    i = np.arange(len(a))
    best = dist[i, near]
    keep = (dist.argmin(axis=0)[near] == i) & (best < max(2.5, size / 8.0))
    # Suppress an association if another bright ridge is almost as plausible.
    if len(b) > 1:
        keep &= best < 0.8 * np.partition(dist, 1, axis=1)[:, 1]
    if len(a) > 1:
        keep &= best < 0.8 * np.partition(dist, 1, axis=0)[1, near]
    i = i[keep]
    j = near[i]
    displacement = delta[i, j]
    if not valid.all() and len(i):
        # Do not draw through an unobserved sector, including at the 0° seam.
        bad = np.r_[0, np.cumsum(np.tile(~valid, 3))]
        start = a[i] + size
        end = start + displacement
        left = np.floor(np.minimum(start, end)).astype(int)
        right = np.ceil(np.maximum(start, end)).astype(int) + 1
        clear = bad[right] == bad[left]
        i, j, displacement = i[clear], j[clear], displacement[clear]
    return i, j, displacement


def extract_streaks(result, cancel=None):
    """Estimate signed slopes from recorded sample intervals, off the UI thread."""
    _check_cancel(cancel)
    values, times = result.intensity, result.times
    circular = result.axis == "rotation"
    count, size = values.shape
    empty = np.empty(0, np.float32)
    if size < 3 or count < 3:
        return StreakLines(np.empty(0, np.int32), empty, empty, empty, 0.0)
    points = []
    for start in range(0, count, 512):
        _check_cancel(cancel)
        points.extend(_peaks(values[start : start + 512], circular))
    offsets = np.r_[0, np.cumsum([len(p) for p in points])]
    dt = np.diff(times)
    stride = np.diff(result.indices)
    typical = np.median(dt / stride) if len(dt) else 0.0
    starts, ends, shifts, rows = [], [], [], []
    for i in range(count - 1):
        if i % 64 == 0:
            _check_cancel(cancel)
        if not len(points[i]) or not len(points[i + 1]) or dt[i] > 1.6 * typical * stride[i]:
            continue
        source, target, delta = _pairs(
            points[i],
            points[i + 1],
            size,
            circular,
            np.isfinite(values[i]) & np.isfinite(values[i + 1]),
        )
        if len(source):
            starts.append(source + offsets[i])
            ends.append(target + offsets[i + 1])
            shifts.append(delta)
            rows.append(np.full(len(source), i, np.int32))
    if not rows:
        return StreakLines(np.empty(0, np.int32), empty, empty, empty, 0.0)
    starts, ends, shifts, rows = map(np.concatenate, (starts, ends, shifts, rows))
    speed = shifts / dt[rows]
    # Reject isolated pairings. Normalized local speed disagreement includes
    # the uncertainty of locating a brightness maximum within one spatial bin.
    outgoing = np.full(offsets[-1], -1, dtype=np.int32)
    outgoing[starts] = np.arange(len(starts))
    prev = np.flatnonzero(outgoing[ends] >= 0)
    nxt = outgoing[ends[prev]]
    uncertainty = 1.0 / np.minimum(dt[rows[prev]], dt[rows[nxt]])
    agree = abs(speed[prev] - speed[nxt]) <= uncertainty + 0.55 * np.maximum(
        abs(speed[prev]), abs(speed[nxt])
    )
    prev, nxt = prev[agree], nxt[agree]
    keep = np.zeros(len(rows), bool)
    keep[prev] = keep[nxt] = True
    # Pool each link with its supported neighbors. A three-sample baseline
    # distinguishes persistent slow travel from single-sample localization jitter.
    displacement = shifts.copy()
    elapsed = dt[rows].copy()
    displacement[prev] += shifts[nxt]
    displacement[nxt] += shifts[prev]
    elapsed[prev] += dt[rows[nxt]]
    elapsed[nxt] += dt[rows[prev]]
    units_per_bin = 1.0 / size if circular else np.diff(result.coordinates).mean()
    velocity = displacement[keep] / elapsed[keep] * units_per_bin
    velocity[np.abs(displacement[keep]) < 0.2] = 0.0
    scale = float(np.percentile(abs(velocity), 95)) if len(velocity) else 0.0
    if scale <= 0 and len(velocity):
        scale = float(np.max(abs(velocity)))
    return StreakLines(
        rows[keep],
        np.concatenate(points)[starts[keep]].astype(np.float32),
        shifts[keep].astype(np.float32),
        velocity.astype(np.float32),
        scale,
    )


NEGATIVE = np.array([58, 199, 246], np.uint8)
STILL = np.array([203, 204, 211], np.uint8)
POSITIVE = np.array([255, 153, 60], np.uint8)
MIXED = np.array([221, 149, 235], np.uint8)
BACKGROUND = np.array([18, 21, 27], np.uint8)


def streak_raster(result, lines, width, height, lo, hi, scale):
    """Draw on the target grid so brief, thin lines survive a full-range overview."""
    rgb = np.empty((height, width, 3), np.uint8)
    rgb[:] = BACKGROUND
    if lines is None or not len(lines.rows) or hi <= lo:
        return rgb
    times = result.times
    start = max(0, np.searchsorted(times, lo) - 1)
    stop = np.searchsorted(times, hi, side="right")
    ia, ib = np.searchsorted(lines.rows, [start, stop])
    if ia == ib:
        return rgb
    layers = np.zeros((3, height, width), np.uint8)
    size = result.intensity.shape[1]
    for k in range(ia, ib, 1024):
        s = slice(k, min(k + 1024, ib))
        rows = lines.rows[s]
        t = times[rows]
        dt = times[rows + 1] - t
        f0 = np.clip((lo - t) / dt, 0.0, 1.0)
        f1 = np.clip((hi - t) / dt, 0.0, 1.0)
        x0 = ((t + f0 * dt - lo) / (hi - lo)) * (width - 1)
        dx = (f1 - f0) * dt / (hi - lo) * (width - 1)
        y0 = lines.starts[s] + f0 * lines.deltas[s]
        dy = (f1 - f0) * lines.deltas[s]
        n = np.ceil(np.maximum(dx, abs(dy) * height / size)).astype(int).clip(1) + 1
        edge = np.repeat(np.arange(len(n)), n)
        fraction = (np.arange(len(edge)) - np.repeat(np.cumsum(n) - n, n)) / (n[edge] - 1)
        x = np.rint(x0[edge] + fraction * dx[edge]).astype(int).clip(0, width - 1)
        col = y0[edge] + dy[edge] * fraction + 0.5
        if result.axis == "rotation":
            col %= size
        y = (height - 1 - np.floor(col * height / size).astype(int)).clip(0, height - 1)
        rate = lines.rates[s]
        sign = np.sign(rate).astype(int) + 1
        strength = (1 + 254 * np.sqrt(np.minimum(1.0, abs(rate) / max(1e-20, scale)))).astype(np.uint8)
        np.maximum.at(layers, (sign[edge], y, x), strength[edge])
    # A small physical stroke remains legible at both standard and Retina scale.
    if height >= 48:
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        for layer in layers:
            cv2.dilate(layer, kernel, dst=layer)
    neg, still, pos = layers
    rgb[still > 0] = STILL
    for layer, color in ((neg, NEGATIVE), (pos, POSITIVE)):
        visible = layer > 0
        blend = layer[visible, None].astype(np.float32) / 255.0
        rgb[visible] = (1.0 - blend) * STILL + blend * color
    # Two independently supported opposite slopes can share a display pixel
    # at overview scale. Blending them to neutral would imply stationarity.
    rgb[(neg > 0) & (pos > 0)] = MIXED
    return rgb
