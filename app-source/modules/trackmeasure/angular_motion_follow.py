"""Track image-plane translation from texture surrounding a user-drawn annulus."""
import math

import cv2
import numpy as np


def _bandpass(image):
    # Reject the pedestal/illumination gradient, while retaining soft marks on the housing.
    image = image.astype(np.float32, copy=False)
    smooth = cv2.GaussianBlur(image, (0, 0), 1.25)
    return smooth - cv2.GaussianBlur(smooth, (0, 0), 5.0)


class _RadialEnvelope:
    """Align a diffuse rim by combining signed radial shifts in independent sectors."""

    def __init__(self, frame, center, inner, outer):
        self.center = np.array(center, dtype=np.float32)
        angles = np.arange(192, dtype=np.float32) * (2*np.pi/192)
        self.cos, self.sin = np.cos(angles)[:, None], np.sin(angles)[:, None]
        mids = angles.reshape(24, -1).mean(axis=1)
        self.directions = np.column_stack((np.cos(mids), np.sin(mids)))
        first = max(2, int(inner*.65))
        last = max(first+10, math.ceil(outer*1.16))
        self.search = max(5, min(32, round(outer*.3)))
        self.reference_grid = self._grid(first, last)
        self.search_grid = self._grid(first-self.search, last+self.search)
        self.reference, lengths = self._profiles(frame, self.center, self.reference_grid)
        # The reference should show a shared radial brightness pattern in several quadrants.
        # A lone bright spot or unstructured noise has no such common profile.
        usable = lengths >= max(12, min(26, (last-first)//2))
        common = np.median(self.reference[usable], axis=0) if np.any(usable) else None
        self.sectors = []
        for i in np.flatnonzero(usable):
            n = lengths[i]
            a, b = self.reference[i, :n], common[:n]
            a, b = a-a.mean(), b-b.mean()
            energy = math.sqrt(float(a@a)*float(b@b))
            if energy > 1e-12 and float(a@b)/energy > .46:
                self.sectors.append((int(i), int(n)))
        self.ready = len(self.sectors) >= 10 and self._spread([i for i, _ in self.sectors])

    def _grid(self, first, last):
        r = np.arange(first, last+1, dtype=np.float32)[None, :]
        return self.cos*r, self.sin*r

    @staticmethod
    def _spread(indices):
        return len(np.unique(np.asarray(indices)//6)) >= 3

    def _profiles(self, frame, center, grid):
        x = grid[0] + np.float32(center[0])
        y = grid[1] + np.float32(center[1])
        values = cv2.remap(frame, x, y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        shape = (24, 8, values.shape[-1])
        inside = (x >= 0) & (x < frame.shape[1]-1) & (y >= 0) & (y < frame.shape[0]-1)
        good = inside.reshape(shape).all(axis=1)
        lengths = np.where(good.all(axis=1), good.shape[1], np.argmax(~good, axis=1))
        # Trim extremes across each sector so one brilliant pixel cannot steer the fit.
        profiles = np.sort(values.reshape(shape), axis=1)[:, 1:-1].mean(axis=1)
        profiles = cv2.GaussianBlur(profiles, (9, 1), 1.65)
        return profiles-cv2.GaussianBlur(profiles, (33, 1), 6.), lengths

    def estimate(self, frame, hint):
        if not self.ready:
            return None
        offset = np.array(hint, dtype=np.float32)
        for _ in range(3):
            current, lengths = self._profiles(frame, self.center+offset, self.search_grid)
            found, shifts = [], []
            for i, n in self.sectors:
                n = min(n, lengths[i]-self.search)
                if n < 12:
                    continue
                template = self.reference[i:i+1, :n]
                curve = current[i:i+1, :min(lengths[i], n+2*self.search)]
                match = cv2.matchTemplate(curve, template, cv2.TM_CCOEFF_NORMED)[0]
                j = int(np.argmax(match))
                if not 0 < j < len(match)-1 or match[j] < .63:
                    continue
                curvature = 2*match[j]-match[j-1]-match[j+1]
                fraction = .5*(match[j+1]-match[j-1])/curvature if curvature > 1e-6 else 0.
                shifts.append(float(j-self.search+fraction))
                found.append(i)
            if len(found) < 9:
                return None
            directions = self.directions[found]
            shifts = np.asarray(shifts)
            # Translation along a ray is the dot product of its direction and (dx, dy).
            # Iterative weights suppress sectors warped or obscured in the current frame.
            correction = np.linalg.lstsq(directions, shifts, rcond=None)[0]
            for _ in range(4):
                residual = np.abs(directions@correction-shifts)
                weight = 1/np.maximum(.85, residual)**1.6
                correction = np.linalg.lstsq(directions*weight[:, None], shifts*weight, rcond=None)[0]
            inliers = np.abs(directions@correction-shifts) < 2.2
            accepted = np.asarray(found)[inliers]
            if len(accepted) < 9 or not self._spread(accepted):
                return None
            if np.linalg.eigvalsh(directions[inliers].T@directions[inliers])[0] < 2.2:
                return None
            offset += correction
            if np.linalg.norm(correction) < .25:
                break
        if np.linalg.norm(offset-hint) > self.search:
            return None
        return offset


class AnnulusFollower:
    """Absolute registration to one reference. The hint only selects a search neighborhood.

    Frames and the four geometry coordinates must use the same source coordinate system.
    Both the central hole and a narrow area surrounding the outer rim can provide landmarks.
    """

    def __init__(self, reference_frame, geometry):
        self.shape = reference_frame.shape
        if reference_frame.ndim != 2 or len(geometry) != 4:
            raise ValueError("Lock needs a grayscale reference and a complete annulus.")
        cx, cy, inner, outer = map(float, geometry)
        h, w = self.shape
        if not (0 <= cx < w and 0 <= cy < h and 0 <= inner < outer <= math.hypot(w, h)):
            raise ValueError("Place the annulus inside the image before locking it.")
        span = outer * 1.62 + 12
        self.x0, self.y0 = max(0, math.floor(cx-span)), max(0, math.floor(cy-span))
        self.width = min(w, math.ceil(cx+span+1))-self.x0
        self.height = min(h, math.ceil(cy+span+1))-self.y0
        factor = min(1., 104. / outer)
        self.work_size = (max(1, round(self.width*factor)), max(1, round(self.height*factor)))
        self.sx, self.sy = self.work_size[0]/self.width, self.work_size[1]/self.height
        self.half = max(7, min(13, round(.115*outer*factor)))
        self.search = max(10, min(38, round(.36*outer*factor)))
        self.templates = []
        self.envelope = None
        if min(self.work_size) > 2*self.half+2:
            ref = self._image(reference_frame, self.x0, self.y0)
            if not np.isfinite(ref).all():
                raise ValueError("Choose a reference frame with valid grayscale intensities.")
            self._landmarks(_bandpass(ref), cx, cy, inner, outer)
            center = ((cx-self.x0+.5)*self.sx-.5, (cy-self.y0+.5)*self.sy-.5)
            self.envelope = _RadialEnvelope(ref, center, inner*factor, outer*factor)
        if len(self.templates) < 3 and not (self.envelope and self.envelope.ready):
            raise ValueError("Lock needs visible texture inside the hole or around the outer rim. Choose a clearer reference frame.")

    def _image(self, frame, x, y):
        crop = frame[y:y+self.height, x:x+self.width]
        if crop.shape[::-1] != self.work_size:
            crop = cv2.resize(crop, self.work_size, interpolation=cv2.INTER_AREA)
        return crop.astype(np.float32, copy=False)

    def _landmarks(self, ref, cx, cy, inner, outer):
        h, w = ref.shape
        half = self.half
        side = 2*half+1
        yy, xx = np.ogrid[:h, :w]
        dx = (xx+.5)/self.sx-.5+self.x0-cx
        dy = (yy+.5)/self.sy-.5+self.y0-cy
        r = np.hypot(dx, dy)
        # Entire square patch and a blur margin must fit outside the active band.
        corner = math.hypot(half/self.sx, half/self.sy)
        guard = 2/min(self.sx, self.sy)
        inside = r < inner-corner-guard
        outside = (r > outer+corner+guard) & (r < outer*1.55+guard)
        room = (xx >= half) & (xx < w-half) & (yy >= half) & (yy < h-half)
        mean = cv2.blur(ref, (side, side))
        strength = cv2.blur(ref*ref, (side, side)) - mean*mean
        for candidates in (inside & room, outside & room):
            values = np.where(candidates, strength, 0.)
            for _ in range(7):
                y, x = np.unravel_index(np.argmax(values), values.shape)
                if not np.isfinite(values[y, x]) or values[y, x] <= 1e-12:
                    break
                template = ref[y-half:y+half+1, x-half:x+half+1].copy()
                self.templates.append((int(x), int(y), template))
                values[(xx-x)**2 + (yy-y)**2 < side**2] = 0.

    def estimate(self, frame, hint=(0., 0.)):
        """Return (dx, dy) from the reference in source pixels, or None if ambiguous."""
        if frame.shape != self.shape:
            raise ValueError("The registration frame size changed.")
        hx, hy = map(float, hint)
        if not (math.isfinite(hx) and math.isfinite(hy)):
            return None
        h, w = self.shape
        if abs(hx) >= w or abs(hy) >= h:
            return None
        # Move the crop near the hint and clip it to actual recorded pixels at image edges.
        x0 = min(max(0, round(self.x0+hx)), w-self.width)
        y0 = min(max(0, round(self.y0+hy)), h-self.height)
        ox, oy = x0-self.x0, y0-self.y0
        dx0 = round((hx-ox)*self.sx)-self.search
        dy0 = round((hy-oy)*self.sy)-self.search
        cur = self._image(frame, x0, y0)
        if not np.isfinite(cur).all():
            return None
        local = self.envelope.estimate(cur, ((hx-ox)*self.sx, (hy-oy)*self.sy))
        if local is not None:
            return float(ox+local[0]/self.sx), float(oy+local[1]/self.sy)
        if len(self.templates) < 3:
            return None
        cur = _bandpass(cur)
        n = 2*self.search+1
        scores = np.zeros((len(self.templates), n, n), np.float32)
        for k, (x, y, template) in enumerate(self.templates):
            left = x-self.half+dx0
            top = y-self.half+dy0
            side = template.shape[0]
            x1, y1 = max(0, left), max(0, top)
            x2, y2 = min(cur.shape[1], left+side+n-1), min(cur.shape[0], top+side+n-1)
            if x2-x1 < side or y2-y1 < side:
                continue
            match = cv2.matchTemplate(cur[y1:y2, x1:x2], template, cv2.TM_CCOEFF_NORMED)
            i, j = y1-top, x1-left
            scores[k, i:i+match.shape[0], j:j+match.shape[1]] = match

        # Several spatially distinct patches must agree on the SAME 2-D translation.
        # Combining their surfaces handles line-like features whose along-edge motion is ambiguous.
        count = min(5, len(self.templates))
        best = np.partition(scores, -count, axis=0)[-count:]
        consensus = best.mean(axis=0)
        y, x = np.unravel_index(np.argmax(consensus), consensus.shape)
        peak = consensus[y, x]
        if min(x, y, n-1-x, n-1-y) == 0 or peak < .62 or best[0, y, x] < .40:
            return None
        rivals = consensus.copy()
        rivals[max(0, y-4):y+5, max(0, x-4):x+5] = -1
        if peak - rivals.max() < .055:
            return None

        def refine(before, after):
            curvature = 2*peak-before-after
            return .5*(after-before)/curvature if curvature > 1e-7 else 0.

        dx = dx0+x+refine(consensus[y, x-1], consensus[y, x+1])
        dy = dy0+y+refine(consensus[y-1, x], consensus[y+1, x])
        return float(ox+dx/self.sx), float(oy+dy/self.sy)
