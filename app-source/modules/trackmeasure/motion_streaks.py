"""Trace bright ridges in position–time images using short, oriented neighborhoods.

Links join observed brightness maxima in adjacent samples. Their opacity
expresses local evidence from image contrast, competing matches and slope
continuity. Sampling gaps and unsupported sectors interrupt a trace.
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
    confidence: np.ndarray  # relative support in [0, 1] for each measured interval


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise CancelledError()


def _fixed_texture(values):
    """Bound stationary illumination correction by the observed spatial noise floor."""
    stride = max(1, (len(values) + 255) // 256)
    sample = np.ma.masked_invalid(values[::stride])
    background = np.ma.median(sample, axis=0)
    background = (background - np.ma.median(background)).filled(0.0)
    noise = np.ma.median(np.ma.abs(np.diff(sample, axis=1)))
    limit = 0.0 if np.ma.is_masked(noise) else 2.0 * float(noise)
    return np.clip(background, -limit, limit).astype(np.float32)


def _peaks(values, circular, background):
    """Sub-bin centers of locally prominent bright ridges in each sample."""
    size = values.shape[1]
    valid = np.isfinite(values)
    filled = np.where(valid, values - background, 0).astype(np.float32, copy=False)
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

    fine = smooth(1.25)
    # The wider foreground kernel centers a diffuse stripe without following
    # every ripple on its crest. Keep the fine response for narrow bright peaks.
    foreground_sigma = max(1.25, min(4.5, size / 72))
    detail = smooth(foreground_sigma) if foreground_sigma > 1.25 else fine
    baseline = smooth(sigma)
    prominence = detail - baseline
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
        & (prominence > 0.34 * threshold[:, None])
    )
    if not circular:
        flags[:, [0, -1]] = False
    rows, cols = np.where(flags)
    curvature = 2.0 * (2.0 * detail[rows, cols] - prev[rows, cols] - nxt[rows, cols])
    # Sub-bin interpolation on the smoothed spatial profile.
    offsets = (nxt[rows, cols] - prev[rows, cols]) / np.maximum(curvature, 1e-15)
    centers = cols + offsets.clip(-0.5, 0.5)
    fine_prominence = fine - baseline
    support = np.maximum(prominence[rows, cols], fine_prominence[rows, cols]) / threshold[rows]
    breaks = np.cumsum(np.bincount(rows, minlength=len(values)))[:-1]
    evidence = np.where(valid, prominence / threshold[:, None], 0).astype(np.float32)
    return np.split(centers, breaks), np.split(support, breaks), evidence


def _pairs(row, points, strengths, evidence, times, continuous, circular, valid):
    """Score candidate displacements against up to four other observed profiles."""
    size = evidence.shape[1]
    a, b = points[row], points[row + 1]
    strength_a, strength_b = strengths[row], strengths[row + 1]
    delta = b[None, :] - a[:, None]
    if circular:
        delta = (delta + size * 0.5) % size - size * 0.5
    # Vote along each proposed ridge at neighboring recorded times. This
    # distinguishes a moving broad band from stationary bumps on its flanks.
    dt = times[row + 1] - times[row]
    weaker = np.minimum(strength_a[:, None], strength_b[None, :])
    affinity = np.sqrt(weaker * np.sqrt(strength_a[:, None] * strength_b[None, :]))
    votes = np.zeros_like(delta)
    count = 0
    for offset in (-2, -1, 2, 3):
        k = row + offset
        if k < 0 or k >= len(times) or not continuous[min(k, row) : max(k, row + 1)].all():
            continue
        predicted = a[:, None] + (times[k] - times[row]) / dt * delta
        index = np.rint(predicted).astype(int)
        if circular:
            observed = evidence[k, index % size]
        else:
            observed = np.where((index >= 0) & (index < size), evidence[k, index.clip(0, size - 1)], 0)
        votes += np.clip(observed / np.maximum(weaker, 1e-4), 0, 1.4)
        count += 1
    affinity *= (0.15 + votes / max(1, count)) ** 2
    # Modest preference for shorter links only after scoring the image evidence.
    # A repeated texture supporting two opposite links equally gives zero margin.
    affinity /= 1.0 + 3.0 * abs(delta) / size
    near = affinity.argmax(axis=1)
    i = np.arange(len(a))
    best = affinity[i, near]
    keep = (affinity.argmax(axis=0)[near] == i) & (best > 0)
    second = np.zeros(len(i))
    if len(b) > 1:
        second = np.maximum(second, np.partition(affinity, -2, axis=1)[:, -2])
    if len(a) > 1:
        second = np.maximum(second, np.partition(affinity, -2, axis=0)[-2, near])
    margin = np.clip((1 - second / np.maximum(best, 1.0e-12)) / 0.48, 0, 1)
    if circular:
        # An exact half-turn lands in the same bin in either direction.
        margin *= np.clip(size * 0.5 - abs(delta[i, near]), 0, 1)
    keep &= margin > 0.025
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
    return i, j, displacement, margin[i]


def extract_streaks(result, cancel=None):
    """Estimate signed slopes from recorded sample intervals, off the UI thread."""
    _check_cancel(cancel)
    values, times = result.intensity, result.times
    circular = result.axis == "rotation"
    count, size = values.shape
    empty = np.empty(0, np.float32)
    if size < 3 or count < 3:
        return StreakLines(np.empty(0, np.int32), empty, empty, empty, 0.0, empty)
    background = _fixed_texture(values)
    dt = np.diff(times)
    stride = np.diff(result.indices)
    typical = np.median(dt / stride)
    regular = dt <= 1.6 * typical * stride
    points, strengths = [], []
    starts, ends, shifts, rows, margins = [], [], [], [], []
    point_count = 0
    # An overlapping block contains all six observed profiles used by links
    # in its interior. The oriented-filter workspace stays bounded on long clips.
    for start in range(0, count, 512):
        _check_cancel(cancel)
        stop = min(start + 512, count)
        lo, hi = max(0, start - 2), min(count, stop + 3)
        centers, support, evidence = _peaks(values[lo:hi], circular, background)
        valid = np.isfinite(values[lo:hi])
        observed = valid.any(axis=1)
        continuous = regular[lo : hi - 1] & observed[:-1] & observed[1:]
        first, last = start - lo, stop - lo
        offsets = np.r_[0, np.cumsum([len(p) for p in centers])]
        offsets += point_count - offsets[first]
        point_count = offsets[last]
        points.extend(centers[first:last])
        strengths.extend(support[first:last])
        for i in range(first, min(last, hi - lo - 1)):
            if i % 64 == 0:
                _check_cancel(cancel)
            if not continuous[i] or not len(centers[i]) or not len(centers[i + 1]):
                continue
            source, target, delta, margin = _pairs(
                i, centers, support, evidence, times[lo:hi], continuous, circular, valid[i] & valid[i + 1]
            )
            if len(source):
                starts.append(source + offsets[i])
                ends.append(target + offsets[i + 1])
                shifts.append(delta)
                margins.append(margin)
                rows.append(np.full(len(source), lo + i, np.int32))
    if not rows:
        return StreakLines(np.empty(0, np.int32), empty, empty, empty, 0.0, empty)
    starts, ends, shifts, rows, margins = map(np.concatenate, (starts, ends, shifts, rows, margins))
    speed = shifts / dt[rows]
    # Compare slopes using actual time and one spatial bin of localization uncertainty.
    outgoing = np.full(point_count, -1, dtype=np.int32)
    outgoing[starts] = np.arange(len(starts))
    prev = np.flatnonzero(outgoing[ends] >= 0)
    nxt = outgoing[ends[prev]]
    uncertainty = 1.0 / np.minimum(dt[rows[prev]], dt[rows[nxt]])
    error = abs(speed[prev] - speed[nxt]) / (
        uncertainty + 0.55 * np.maximum(abs(speed[prev]), abs(speed[nxt]))
    )
    agreement = np.exp(-(error**2))
    continuity = np.zeros(len(rows))
    np.maximum.at(continuity, prev, agreement)
    np.maximum.at(continuity, nxt, agreement)
    peak_support = np.concatenate(strengths)
    weaker = np.minimum(peak_support[starts], peak_support[ends])
    contrast = np.clip((weaker - 0.24) / 1.8, 0.0, 1.0)
    anchor = ((weaker >= 1.0) & (margins >= 0.4) & (continuity >= 0.45)).astype(float)
    # A faint but sustained peak can establish support independently of bright
    # features. Require five successive links with consistent displacement and
    # distinct matches before assigning this lower-strength anchor.
    stable = (weaker >= 0.52) & (margins >= 0.75)
    run = stable
    for _ in range(4):
        extended = np.zeros(len(rows), bool)
        extended[nxt] = run[prev] & stable[nxt] & (agreement >= 0.82)
        run = extended
    anchor[run] = np.maximum(anchor[run], 0.72)
    # Hysteresis along the one-to-one links lets a strong trace fade into a
    # few weaker observations. Every propagated link still needs a detected
    # peak at both ends and a locally compatible slope.
    transfer = 0.83 * agreement * np.minimum(margins[prev], margins[nxt])
    for _ in range(5):
        neighbors = anchor.copy()
        np.maximum.at(neighbors, prev, anchor[nxt] * transfer)
        np.maximum.at(neighbors, nxt, anchor[prev] * transfer)
        anchor = neighbors
    confidence = anchor * contrast * margins * continuity
    keep = confidence >= 0.025
    supported = (confidence[prev] >= 0.025) & (confidence[nxt] >= 0.025)
    prev, nxt, agreement = prev[supported], nxt[supported], agreement[supported]
    # Pool each link with its supported neighbors. A three-sample baseline
    # distinguishes persistent slow travel from single-sample localization jitter.
    displacement = shifts.copy()
    elapsed = dt[rows].copy()
    displacement[prev] += agreement * shifts[nxt]
    displacement[nxt] += agreement * shifts[prev]
    elapsed[prev] += agreement * dt[rows[nxt]]
    elapsed[nxt] += agreement * dt[rows[prev]]
    units_per_bin = 1.0 / size if circular else np.diff(result.coordinates).mean()
    velocity = displacement[keep] / elapsed[keep] * units_per_bin
    velocity[np.abs(displacement[keep]) < 0.2] = 0.0
    reliable = abs(velocity[confidence[keep] >= 0.5])
    scale = float(np.percentile(reliable, 95)) if len(reliable) else 0.0
    if scale <= 0 and len(velocity):
        scale = float(np.max(abs(velocity)))
    return StreakLines(
        rows[keep],
        np.concatenate(points)[starts[keep]].astype(np.float32),
        shifts[keep].astype(np.float32),
        velocity.astype(np.float32),
        scale,
        confidence[keep].astype(np.float32),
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
    # Select the most reliable stroke per sign in each screen pixel. Keeping
    # confidence and the signed-speed color separate also preserves both when
    # the thumbnail collapses thousands of samples into a few hundred columns.
    layers = np.zeros((3, height, width), np.uint16)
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
        hue = np.rint(255 * np.sqrt(np.minimum(1.0, abs(rate) / max(1e-20, scale)))).astype(np.uint16)
        opacity = np.rint(255 * lines.confidence[s]).astype(np.uint16)
        encoded = (opacity << 8) | hue
        np.maximum.at(layers, (sign[edge], y, x), encoded[edge])
    # A small physical stroke remains legible at both standard and Retina scale.
    if height >= 48:
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        for layer in layers:
            cv2.dilate(layer, kernel, dst=layer)
    visible = layers.any(axis=0)
    if visible.any():
        strokes = layers[:, visible]
        negative, still, positive = (strokes >> 8).astype(np.float32) / 255.0
        dominant = positive > negative
        movement = np.maximum(positive, negative)
        hue = np.where(dominant, strokes[2], strokes[0]) & 255
        color = np.where(dominant[:, None], POSITIVE, NEGATIVE)
        tone = STILL + (color.astype(np.float32) - STILL) * (hue[:, None] / 255.0)
        # A weak opposite hypothesis cannot turn a confident stroke violet.
        # Comparable, overlapping directions remain identifiable in an overview.
        competing = np.minimum(positive, negative) / np.maximum(movement, 1.0e-8)
        tone += (MIXED - tone) * competing[:, None]
        alpha = np.maximum(movement, still)
        tone = np.where((still > movement)[:, None], STILL, tone)
        rgb[visible] = np.rint(BACKGROUND + (tone - BACKGROUND) * alpha[:, None]).astype(np.uint8)
    return rgb
