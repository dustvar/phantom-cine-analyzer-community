"""Orthographic stereo DIC viewport. Camera 1 axes are right, down, into scene."""

from __future__ import annotations

from itertools import product
from math import atan2, ceil, cos, degrees, floor, hypot, log10, radians, sin

import cv2
import numpy as np
from numba import njit
from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QWidget


# The 2D overlay, 3D field and key all share the same data-to-color mapping.
_STOPS = np.array(
    [
        [86, 83, 189],
        [61, 124, 218],
        [36, 175, 211],
        [36, 213, 188],
        [126, 232, 156],
        [216, 237, 132],
        [255, 209, 91],
        [255, 147, 77],
        [255, 90, 95],
    ]
)
_LUT = (
    np.column_stack([np.interp(np.linspace(0, len(c) - 1, 1024), np.arange(len(c)), c) for c in _STOPS.T])
    .round()
    .astype(np.uint8)
)


def colors(values, maximum):
    """Map nonnegative values to RGB. A missing sample has no field color."""
    values = np.asarray(values)
    scaled = np.clip(values / maximum, 0, 1) if maximum > 0 else np.zeros_like(values)
    ok = np.isfinite(values)
    indices = np.rint(np.where(ok, scaled, 0) * (len(_LUT) - 1)).astype(np.int32)
    return np.where(ok[..., None], _LUT[indices], np.uint8(0))


@njit(nogil=True)
def _draw_triangles(xyz, faces, values, lut, light, edge_width, ghost, image, depth, nodes):
    """Software z-buffer. Interpolate the scalar first, then apply the color ramp.

    Keeping this inner loop in the existing JIT runtime avoids a GL dependency
    and gives the same rendering in headless exports and on the Mac display.
    """
    height, width = depth.shape
    for index in range(len(faces)):
        a, b, c = faces[index]
        x0, y0, z0 = xyz[a]
        x1, y1, z1 = xyz[b]
        x2, y2, z2 = xyz[c]
        dx1, dy1 = x1 - x0, y1 - y0
        dx2, dy2 = x2 - x0, y2 - y0
        area = dx1 * dy2 - dy1 * dx2
        if abs(area) < 1e-7:
            continue
        left = max(0, ceil(min(x0, x1, x2)))
        right = min(width - 1, floor(max(x0, x1, x2)))
        top = max(0, ceil(min(y0, y1, y2)))
        bottom = min(height - 1, floor(max(y0, y1, y2)))
        # Distances to edges from normalized barycentric coordinates.
        ha = abs(area) / hypot(x2 - x1, y2 - y1)
        hb = abs(area) / hypot(dx2, dy2)
        hc = abs(area) / hypot(dx1, dy1)
        ink = min(1.0, min(ha, hb, hc) / 5.0) if edge_width > 0 else 0.0
        for y in range(top, bottom + 1):
            for x in range(left, right + 1):
                u = ((x - x0) * dy2 - (y - y0) * dx2) / area
                v = ((y - y0) * dx1 - (x - x0) * dy1) / area
                w = 1.0 - u - v
                if min(u, v, w) < -1.0e-9:
                    continue
                z = w * z0 + u * z1 + v * z2
                if z >= depth[y, x]:
                    continue
                depth[y, x] = z
                line = 0.0
                if ink:
                    d = min(w * ha, u * hb, v * hc)
                    line = ink * max(0.0, 1.0 - d / edge_width)
                if ghost:
                    image[y, x, 0] = 255
                    image[y, x, 1] = 193
                    image[y, x, 2] = 79
                    image[y, x, 3] = int(56 + 116 * line)
                    continue
                val = w * values[a] + u * values[b] + v * values[c]
                i = int(min(len(lut) - 1, max(0.0, val * (len(lut) - 1) + 0.5)))
                gain = (w * light[a] + u * light[b] + v * light[c]) * (1.0 - 0.56 * line)
                for k in range(3):
                    image[y, x, k] = min(255.0, gain * lut[i, k] + 0.5)
                image[y, x, 3] = 255
                nodes[y, x] = a if w >= max(u, v) else (b if u >= v else c)


def warm_renderer():
    """Compile the CPU rasterizer on the loading worker without involving Qt."""
    plane = np.zeros((1, 1), dtype=np.float32)
    _draw_triangles(
        np.empty((0, 3)),
        np.empty((0, 3), np.int32),
        np.empty(0),
        _LUT,
        np.empty(0),
        1.0,
        False,
        np.zeros((1, 1, 4), np.uint8),
        plane,
        np.zeros((1, 1), np.int32),
    )


def _mesh(points, faces, values=None):
    p = np.asarray(points, dtype=float).reshape(-1, 3)
    f = np.asarray(faces, dtype=np.int32).reshape(-1, 3)
    ok = np.isfinite(p).all(axis=1)
    if values is not None:
        if len(values) != len(p):
            raise ValueError("Expected one DIC value per vertex.")
        ok &= np.isfinite(values)
    if np.any(f < 0) or np.any(f >= len(p)):
        raise ValueError("DIC face refers to a missing vertex.")
    return p, f[ok[f].all(axis=1)]


def _normals(p, f):
    # Area-weighted vertex normals smooth the lighting, never the coordinates.
    a, b, c = p[f].transpose(1, 0, 2)
    crosses = np.cross(b - a, c - a)
    n = np.zeros_like(p)
    for ids in f.T:
        np.add.at(n, ids, crosses)
    return n / np.maximum(1.0e-12, np.linalg.norm(n, axis=1, keepdims=True))


def _basis(yaw, pitch):
    a, b = radians(yaw), radians(pitch)
    return np.array(
        [
            [cos(a), 0, sin(a)],
            [sin(a) * sin(b), cos(b), -cos(a) * sin(b)],
            [-sin(a) * cos(b), sin(b), cos(a) * cos(b)],
        ]
    )


_CORNERS = np.array(list(product((-1.0, 1.0), repeat=3)))
_AXIS_INK = ("#ff8893", "#6fe0bb", "#84baff")
_FACES = (("LEFT", "RIGHT"), ("TOP", "BASE"), ("FRONT", "BACK"))
_VIEWS = {
    "iso": (-38.0, 24.0),
    "front": (0.0, 0.0),
    "back": (180.0, 0.0),
    "side": (-90.0, 0.0),
    "left": (-90.0, 0.0),
    "right": (90.0, 0.0),
    "top": (0.0, 90.0),
    "bottom": (0.0, -90.0),
}


def _font(size, bold=False):
    font = QFont()
    font.setFamilies(["Menlo", "Consolas", "monospace"])
    font.setPixelSize(size)
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    return font


class MeshView(QWidget):
    """Orbit around a stable reference. Only supported triangles are rendered."""

    probed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setAccessibleName("3D displacement mesh")
        self.setToolTip(
            "Drag to rotate · Shift-drag to pan · Scroll to zoom\n"
            "Cube or keys 1–3 for front, side, top · I for isometric\n"
            "Double-click or F to fit · Hover to inspect a vertex"
        )
        self.clear()

    def sizeHint(self):
        return QSize(560, 460)

    def clear(self):
        self._surface = self._reference = self._center = None
        self._nodes = self._projected = None
        self._drag = None
        self._targets = []
        self._hover = None
        self._probe = -1
        self.reset_view()

    def reset_view(self, name="iso"):
        self._yaw, self._pitch = _VIEWS[name.lower()]
        self._fit()

    def _fit(self):
        self._zoom = 1.0
        self._offset = np.zeros(2)
        self._fit_basis = _basis(self._yaw, self._pitch)
        self._invalidate()

    def set_bounds(self, points):
        """Optionally lock framing to the extent of a full sequence."""
        p = np.asarray(points, dtype=float).reshape(-1, 3)
        p = p[np.isfinite(p).all(axis=1)]
        if not len(p):
            return
        low, high = p.min(axis=0), p.max(axis=0)
        self._center = (high + low) * 0.5
        span = max(float(np.max(high - low)), 1.0e-6)
        self._half = np.maximum((high - low) * 0.5, 0.24 * span) + 0.035 * span
        self._invalidate()

    def set_surface(self, points, faces, values, maximum, reference=None, edges=True, unit="mm"):
        """Set a frame. Call clear() between datasets to forget the previous view."""
        self._values = np.asarray(values, dtype=float).ravel()
        self._maximum = float(maximum) if np.isfinite(maximum) and maximum > 0 else 1.0
        self._unit = str(unit)
        self._edges = bool(edges)
        self._reference = _mesh(*reference) if reference is not None else None
        self._surface = _mesh(points, faces, self._values)
        self._normal = _normals(*self._surface)
        if self._center is None:
            p, f = self._reference or self._surface
            self.set_bounds(p[f.ravel()])
        self._invalidate()

    def _invalidate(self):
        self._image = None
        self._nodes = None
        if self._probe != -1:
            self.probed.emit(-1)
        self._probe = -1
        self.update()

    def _raster(self, scale, origin, ratio, basis):
        # Supersample on standard displays too. Bound memory on large displays.
        h, w = int(self.height() * ratio), int(self.width() * ratio)
        rgba = np.zeros((h, w, 4), np.uint8)
        depth = np.full((h, w), np.inf, dtype=np.float32)
        self._nodes = np.full((h, w), -1, dtype=np.int32)
        self._ratio = ratio

        def project(p):
            coords = np.ascontiguousarray((p - self._center) @ basis.T)
            coords[:, :2] = (coords[:, :2] * scale + origin) * ratio - 0.5
            return coords

        if self._reference is not None:
            ref, f = self._reference
            dummy = np.empty(0)
            _draw_triangles(project(ref), f, dummy, _LUT, dummy, ratio * 0.62, True, rgba, depth, self._nodes)
            # Outline the first frame underneath the current measurement.
            alpha = rgba[:, :, 3]
            mask = (alpha > 0).astype(np.uint8)
            k = max(1, int(round(0.65 * ratio)))
            outline = mask > cv2.erode(mask, None, iterations=k)
            alpha[outline] = 225
            depth.fill(np.inf)

        pts, f = self._surface
        self._projected = project(pts)
        light = np.abs(self._normal @ (basis.T @ [-0.34, -0.40, -0.85]))
        gain = 0.76 + 0.28 * light
        _draw_triangles(
            self._projected,
            f,
            self._values / self._maximum,
            _LUT,
            gain,
            ratio * 0.72 if self._edges else 0.0,
            False,
            rgba,
            depth,
            self._nodes,
        )
        # Copy into Qt-owned storage before the numpy buffer goes out of scope.
        self._image = QImage(rgba.data, w, h, rgba.strides[0], QImage.Format_RGBA8888).copy()

    def _draw_box(self, painter, basis, scale, origin):
        xyz = (_CORNERS * self._half) @ basis.T
        screen = xyz[:, :2] * scale + origin
        painter.setPen(QPen(QColor("#394456"), 0.85))
        for i, start in enumerate(screen):
            for bit in (1, 2, 4):
                if not i & bit:
                    painter.drawLine(QPointF(*start), QPointF(*screen[i | bit]))
        # Short bright registration marks at the corners.
        painter.setPen(QPen(QColor("#64758b"), 1.1))
        for i, start in enumerate(screen):
            for bit in (1, 2, 4):
                end = screen[i ^ bit]
                painter.drawLine(QPointF(*start), QPointF(*(start * 0.94 + end * 0.06)))

    def _draw_axes(self, painter, basis):
        center = np.array([48.0, self.height() - 94.0])
        painter.setFont(_font(11, True))
        for i in np.argsort(basis[2])[::-1]:
            vec = basis[:2, i]
            if np.linalg.norm(vec) < 0.15:
                continue
            color = QColor(_AXIS_INK[i])
            tip = QPointF(*(center + vec * 23))
            painter.setPen(QPen(color, 1.6))
            painter.drawLine(QPointF(*center), tip)
            painter.setBrush(color)
            painter.drawEllipse(tip, 1.8, 1.8)
            x, y = center + vec * 34
            painter.drawText(QRectF(x - 7, y - 7, 14, 14), Qt.AlignCenter, "XYZ"[i])
        painter.setBrush(QColor("#e4ecfa"))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(*center), 3.0, 3.0)

    def _draw_cube(self, painter, basis):
        """The navigational cube shares the exact orientation of the mesh."""
        self._targets.clear()
        r = min(31.0, self.width() * 0.066, self.height() * 0.087)
        center = np.array([self.width() - r * 1.84 - 8, r * 1.84 + 8])
        screen = (_CORNERS @ basis.T)[:, :2] * r + center
        towards = -basis[2]
        straight = np.max(np.abs(towards)) > 0.99999
        key = 0

        def polygon(coords, target, tint, label=""):
            nonlocal key
            poly = QPolygonF([QPointF(*xy) for xy in coords])
            self._targets.append((poly, target))
            painter.setBrush(QColor("#ddc5ff") if key == self._hover else tint)
            painter.setPen(QPen(QColor("#111720"), 1.2))
            painter.drawPolygon(poly)
            if label:
                font = _font(10 if r >= 28 else 8, True)
                painter.setFont(font)
                width = painter.fontMetrics().horizontalAdvance(label) + 2
                c = poly.boundingRect().center()
                if all(
                    poly.containsPoint(c + QPointF(s * width / 2, t * 4), Qt.OddEvenFill)
                    for s, t in product((-1, 1), repeat=2)
                ):
                    painter.drawText(poly.boundingRect(), Qt.AlignCenter, label)
            key += 1

        for axis in range(3):
            if abs(towards[axis]) < 0.001:
                continue
            side = np.sign(towards[axis])
            ids = np.flatnonzero(_CORNERS[:, axis] == side)[[0, 1, 3, 2]]
            normal = np.eye(3)[axis] * side
            polygon(
                screen[ids],
                -normal if straight else normal,
                QColor(("#8caada", "#8bdecb", "#c0b0ed")[axis]),
                _FACES[axis][int(side > 0)],
            )
        if straight:
            for direction in (basis[0], -basis[0], basis[1], -basis[1]):
                screen_dir = basis[:2] @ direction
                across = np.array([-screen_dir[1], screen_dir[0]])
                base = center + screen_dir * (r + 6)
                polygon(
                    [base + across * 7, base - across * 7, base + screen_dir * 9],
                    direction,
                    QColor("#a0adc2"),
                )
        # Clickable corners snap to an isometric view. Omit hidden corners.
        used = []
        for i in np.argsort(_CORNERS @ towards)[::-1]:
            p = screen[i]
            if not np.any(_CORNERS[i] * towards > 0.001) or any(np.linalg.norm(p - q) < 13 for q in used):
                continue
            corner = QPointF(*p)
            self._targets.append((QRectF(p[0] - 6, p[1] - 6, 12, 12), _CORNERS[i]))
            painter.setPen(QPen(QColor("#161c26"), 1.2))
            painter.setBrush(QColor("#f6d48d" if key == self._hover else "#edf2ff"))
            painter.drawEllipse(corner, 4.0, 4.0)
            key += 1
            used.append(p)

    def _draw_legend(self, painter, scale):
        painter.setFont(_font(11))
        painter.setPen(QColor("#ccd6e5"))
        if self.width() >= 180 and self.height() >= 150:
            span = min(80, self.width() * 0.21) / scale
            power = 10.0 ** floor(log10(span))
            length = max(n * power for n in (1, 2, 5, 10) if n * power <= span * (1.0 + 1.0e-10))
            pixels = length * scale
            painter.fillRect(QRectF(9, 8, max(59.0, pixels + 10), 30), QColor("#cd0c1017"))
            painter.drawText(QPointF(14.0, 22.0), f"{length:g} mm")
            painter.drawLine(QPointF(14.0, 29.0), QPointF(14.0 + pixels, 29.0))
            for x in (14.0, 14.0 + pixels):
                painter.drawLine(QPointF(x, 26.0), QPointF(x, 32.0))
        left, bottom = 16.0, self.height() - 29.0
        length = max(40.0, self.width() - left * 2 - 49.0)
        ramp = QLinearGradient(left, 0.0, left + length, 0.0)
        for i, rgb in enumerate(_STOPS):
            ramp.setColorAt(i / (len(_STOPS) - 1), QColor(*rgb.tolist()))
        painter.fillRect(QRectF(left, bottom - 7, length, 7), ramp)
        count = 4 if length > 240 else 2 if length > 110 else 1
        for i in range(count + 1):
            x = left + length * i / count
            painter.drawLine(QPointF(x, bottom), QPointF(x, bottom + 3))
            label = f"{self._maximum * i / count:.3g}" + ("+" if i == count else "")
            tx = x - painter.fontMetrics().horizontalAdvance(label) * (0.5 if i else 0.0)
            painter.drawText(QPointF(tx, bottom + 18), label)
        painter.setFont(_font(12, True))
        painter.drawText(QRectF(left + length, bottom - 9, 50, 19), Qt.AlignRight, self._unit)

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor("#0c1017"))
            painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
            if self._center is None or not self._surface:
                painter.setPen(QColor("#9baabc"))
                painter.drawText(self.rect(), Qt.AlignCenter, "No measured surface")
                return
            w, h = self.width(), self.height()
            basis = _basis(self._yaw, self._pitch)
            origin = np.array([w * 0.5, (h - 35.0) * 0.5]) + self._offset
            # Keep the scale unchanged during a drag. A cube click or fit
            # recomputes framing. Keep the cube clear in face-on views.
            straight = max(np.abs(self._fit_basis[2])) > 0.99999
            pad = min(74.0, w * 0.18) if straight else min(18.0, w * 0.045)
            projected_size = np.abs(self._fit_basis[:2]) @ self._half * 2.0
            scale = np.min(np.maximum([w - 36.0 - pad, h - 74.0 - pad], 1.0) / projected_size) * self._zoom
            ratio = min(2.0, (3_200_000 / max(w * h, 1)) ** 0.5)
            if self._image is None:
                self._raster(scale, origin, ratio, basis)
            painter.save()
            painter.setClipRect(0, 0, w, max(h - 46, 0))
            self._draw_box(painter, basis, scale, origin)
            painter.drawImage(QRectF(self.rect()), self._image)
            painter.restore()
            if h > 235 and w > 225:
                self._draw_axes(painter, basis)
            self._draw_legend(painter, scale)
            self._draw_cube(painter, basis)
            if not len(self._surface[1]):
                painter.setFont(_font(11, True))
                label = "No measured surface"
                box = QRectF((w - 158) * 0.5, h * 0.5 - 15, 158, 30)
                painter.fillRect(box, QColor("#ef101621"))
                painter.setPen(QColor("#ffe1a4"))
                painter.drawText(box, Qt.AlignCenter, label)
            if self._probe >= 0:
                x, y = (self._projected[self._probe, :2] + 0.5) / ratio
                painter.setPen(QPen(QColor("#f2fff9"), 1.5))
                painter.setBrush(QColor("#0d1422"))
                painter.drawEllipse(QPointF(x, y), 3.0, 3.0)
                label = f"{self._values[self._probe]:.4g} {self._unit}"
                painter.setFont(_font(12, True))
                width = painter.fontMetrics().horizontalAdvance(label) + 16
                box = QRectF(min(x + 10, w - width - 6), max(5, y - 29), width, 23)
                painter.fillRect(box, QColor("#ed101621"))
                painter.drawText(box, Qt.AlignCenter, label)
        finally:
            painter.end()

    def resizeEvent(self, event):
        self._invalidate()
        super().resizeEvent(event)

    def _hit(self, pt):
        for index in reversed(range(len(self._targets))):
            region = self._targets[index][0]
            if isinstance(region, QRectF):
                inside = region.contains(pt)
            else:
                inside = region.containsPoint(pt, Qt.OddEvenFill)
            if inside:
                return index

    def mousePressEvent(self, event):
        if self._surface is None:
            return
        pos = event.position()
        hit = self._hit(pos)
        if hit is not None and event.button() == Qt.LeftButton:
            x, y, z = self._targets[hit][1]
            self._yaw = degrees(atan2(x, -z)) if hypot(x, z) > 1.0e-6 else 0.0
            self._pitch = degrees(atan2(-y, hypot(x, z)))
            self._hover = None
            self._fit()
            return
        if event.button() in (Qt.LeftButton, Qt.MiddleButton, Qt.RightButton):
            self._pan = event.button() != Qt.LeftButton or bool(event.modifiers() & Qt.ShiftModifier)
            self._drag = pos
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event):
        pos = event.position()
        if self._drag is not None:
            delta = pos - self._drag
            self._drag = pos
            if self._pan:
                self._offset += [delta.x(), delta.y()]
            else:
                self._yaw = (self._yaw - delta.x() * 0.45) % 360.0
                self._pitch = np.clip(self._pitch + delta.y() * 0.45, -90.0, 90.0)
            self._invalidate()
            return
        hover = self._hit(pos)
        self.setCursor(Qt.PointingHandCursor if hover is not None else Qt.OpenHandCursor)
        probe = -1
        if hover is None and self._nodes is not None and pos.y() < self.height() - 46:
            i, j = int(pos.y() * self._ratio), int(pos.x() * self._ratio)
            if 0 <= i < self._nodes.shape[0] and 0 <= j < self._nodes.shape[1]:
                probe = self._nodes[i, j]
        if self._hover != hover or self._probe != probe:
            self._hover, self._probe = hover, probe
            self.probed.emit(int(probe))
            self.update()

    def mouseReleaseEvent(self, event):
        self._drag = None
        self.setCursor(Qt.OpenHandCursor)

    def leaveEvent(self, event):
        self._hover, self._probe = None, -1
        self.probed.emit(-1)
        self.update()

    def mouseDoubleClickEvent(self, event):
        if self._hit(event.position()) is None:
            self._fit()

    def keyPressEvent(self, event):
        names = {Qt.Key_1: "front", Qt.Key_2: "side", Qt.Key_3: "top", Qt.Key_I: "iso"}
        key = event.key()
        if self._surface is None or event.modifiers() & (
            Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
        ):
            super().keyPressEvent(event)
        elif key in names:
            self.reset_view(names[key])
        elif key in (Qt.Key_F, Qt.Key_Home):
            self._fit()
        elif key in (Qt.Key_Plus, Qt.Key_Equal, Qt.Key_Minus):
            self._magnify(
                QPointF(self.width() / 2, (self.height() - 35) / 2), 1.2 if key != Qt.Key_Minus else 1 / 1.2
            )
        else:
            super().keyPressEvent(event)

    def _magnify(self, pos, factor):
        zoom = np.clip(self._zoom * factor, 0.1, 60.0)
        anchor = np.array([pos.x() - self.width() * 0.5, pos.y() - (self.height() - 35.0) * 0.5])
        self._offset = anchor + (self._offset - anchor) * (zoom / self._zoom)
        self._zoom = zoom
        self._invalidate()

    def wheelEvent(self, event):
        self._magnify(event.position(), 1.18 ** np.clip(event.angleDelta().y() / 120.0, -6.0, 6.0))
        event.accept()

    def event(self, event):
        if event.type() == QEvent.ToolTip and self._probe >= 0:
            return True
        if event.type() == QEvent.NativeGesture and event.gestureType() == Qt.ZoomNativeGesture:
            self._magnify(event.position(), 1.0 + event.value())
            return True
        return super().event(event)
