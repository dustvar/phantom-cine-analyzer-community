"""Bounded, centered temporal averaging for locating a faint annular housing."""
from concurrent.futures import CancelledError
import math
import struct

import cv2
import numpy as np


class HousingContext:
    """Average registration pixels only, keeping a rolling window of small housing views."""

    def __init__(self, source, geometry, cancel):
        self.source = source
        self.cancel = cancel
        cx, cy, inner, outer = geometry
        margin = math.ceil(1.85 * outer + 24)
        self.w = min(source.width, 2 * margin + 1)
        self.h = min(source.height, 2 * margin + 1)
        self.left = min(max(0, round(cx) - margin), source.width - self.w)
        self.top = min(max(0, round(cy) - margin), source.height - self.h)
        scale = min(1., 440. / max(self.w, self.h))
        self.size = (max(1, round(self.w * scale)), max(1, round(self.h * scale)))
        self.check_size = (min(40, self.size[0]), min(40, self.size[1]))
        self.scale = np.asarray([self.size[0] / self.w, self.size[1] / self.h])
        center = (np.asarray([cx-self.left, cy-self.top]) + .5) * self.scale - .5
        # A source center on the boundary can fall just beyond the first or
        # last resized pixel center. Keep the reference inside the work image.
        center = np.clip(center, 0, np.asarray(self.size) - 1)
        self.geometry = [*center, inner * self.scale.mean(), outer * self.scale.mean()]
        self.recenter_at = max(6., outer * .2)
        self.origin = (self.left, self.top)
        self.frames = {}
        self.total = np.zeros((self.size[1], self.size[0]), dtype=np.float64)

    def _read(self, i, target, raw):
        x, y = self.origin
        if i == target:
            crop = raw[y:y+self.h, x:x+self.w]
        else:
            crop = self.source.read_roi(i, (x, y, self.w, self.h))
        if crop.shape != (self.h, self.w):
            raise ValueError("Incomplete registration frame.")
        if crop.shape[::-1] != self.size:
            crop = cv2.resize(crop, self.size, interpolation=cv2.INTER_AREA)
        return crop.astype(np.float32, copy=True)

    def view(self, index, raw, hint):
        # Moving the crop lets the housing travel across a large sensor. Retain it
        # between small motions so adjacent windows reuse all overlapping samples.
        x = min(max(0, self.left + round(hint[0])), self.source.width - self.w)
        y = min(max(0, self.top + round(hint[1])), self.source.height - self.h)
        if max(abs(x - self.origin[0]), abs(y - self.origin[1])) >= self.recenter_at:
            self.origin = (x, y)
            self.frames.clear()
            self.total.fill(0.)
        origin_shift = np.asarray(self.origin) - [self.left, self.top]
        half = min(12, index, self.source.count - 1 - index)
        window = range(index - half, index + half + 1)
        for i in self.frames.keys() - set(window):
            old = self.frames.pop(i)
            if old is not None:
                self.total -= old
        for i in window:
            if i not in self.frames:
                if self.cancel is not None and self.cancel.is_set():
                    raise CancelledError()
                try:
                    view = self._read(i, index, raw)
                except (OSError, ValueError, cv2.error, struct.error):
                    view = None
                self.frames[i] = view
                if view is not None:
                    self.total += view
        current = self.frames[index]
        if current is None or current.max() <= current.min():
            return None, origin_shift
        count = sum(v is not None for v in self.frames.values())
        if count < (len(window) + 1) // 2:
            return None, origin_shift
        image = (self.total / count).astype(np.float32)
        if count >= 3:
            # A cut or obstruction can disappear in a mean over nearby frames.
            # Check coarse scene structure against the other frames alone. When
            # it disagrees, require a match on this frame's own pixels.
            now = cv2.resize(current, self.check_size, interpolation=cv2.INTER_AREA).ravel()
            nearby = cv2.resize(image, self.check_size, interpolation=cv2.INTER_AREA).ravel() * count - now
            now = now - now.mean()
            nearby -= nearby.mean()
            energy = np.linalg.norm(now) * np.linalg.norm(nearby)
            if energy <= 0 or now @ nearby < .08 * energy:
                image = current
        return image, origin_shift
