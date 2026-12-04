"""Edit a brightness-sampling region directly on its source preview."""

from copy import deepcopy
from math import hypot

import cv2
import numpy as np
from angular_motion import region_center, validate_region
from camera_comparator_ui import ImageView
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QLabel

HINTS = {
    "annulus": "Click to place the center. Drag either edge to resize the ring.",
    "circle": "Click to place the center. Drag the edge to resize the circle.",
    "rectangle": "Drag outside to draw. Drag a corner to resize or drag inside to move.",
    "square": "Drag outside to draw. Drag a corner to resize or drag inside to move.",
    "freehand": "Draw a closed outline. Drag its center to move it or draw again to replace it.",
}


class RegionView(ImageView):
    regionEdited = Signal(object)

    def __init__(self):
        super().__init__()
        self.region = None
        self.editable = True
        self.lock_label = QLabel(self)
        self.lock_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.lock_label.setStyleSheet(
            "QLabel { color: #e8ebee; background: #22262c; padding: 2px 5px; }"
            'QLabel[unmatched="true"] { color: #ffd49c; }'
        )
        self.lock_label.move(4, 4)
        self.lock_label.hide()
        self._original = self._action = self._press = None
        self.message = "Open a Cine to select a region."
        self.setAccessibleName("Source footage and sampling region")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

    def set_gray(self, array):
        self.image = QImage(
            array.data, array.shape[1], array.shape[0], array.strides[0], QImage.Format_Grayscale8
        ).copy()
        self.update()

    def set_region(self, region):
        self._original = self._action = self._press = None
        self.region = deepcopy(region)
        self.setToolTip(HINTS[region["shape"]] if region else "")
        self.update()

    def show_region(self, region, *, label="", editable=True):
        self.set_region(region)
        self.editable = editable
        if label != self.lock_label.text():
            self.lock_label.setText(label)
            self.lock_label.setProperty("unmatched", label == "Lock lost")
            self.lock_label.style().unpolish(self.lock_label)
            self.lock_label.style().polish(self.lock_label)
            self.lock_label.adjustSize()
        self.lock_label.setVisible(bool(label))
        if label and (region is None or not editable):
            self.setToolTip("Use the Ref button to edit the ring on its reference frame.")
            self.unsetCursor()

    def _source_xy(self, pos):
        box = self.image_rect()
        w, h = self.image.width(), self.image.height()
        # Pixel coordinates refer to centers, including the first and last pixel.
        x = (pos.x() - box.x()) * w / box.width() - 0.5
        y = (pos.y() - box.y()) * h / box.height() - 0.5
        return max(0.0, min(w - 1.0, x)), max(0.0, min(h - 1.0, y))

    def _display(self, x, y):
        box = self.image_rect()
        return QPointF(
            box.x() + (x + 0.5) * box.width() / self.image.width(),
            box.y() + (y + 0.5) * box.height() / self.image.height(),
        )

    def _target(self, x, y):
        shape, g = self.region["shape"], self.region["geometry"]
        tol = 7 * self.image.width() / self.image_rect().width()
        if shape == "freehand":
            center = region_center(self.region)
            return "move" if center and hypot(x - center[0], y - center[1]) <= tol else "draw"
        if shape in ("circle", "annulus"):
            cx, cy = g[:2]
            dist = hypot(x - cx, y - cy)
            if shape == "annulus" and dist > tol and abs(dist - g[2]) <= min(tol, abs(dist - g[-1])):
                return "inner"
            if dist > tol and abs(dist - g[-1]) <= tol:
                return "outer"
            return "center"
        corners = self._corners(g)
        i = min(range(4), key=lambda n: hypot(x - corners[n][0], y - corners[n][1]))
        if hypot(x - corners[i][0], y - corners[i][1]) <= tol:
            return i
        return "move" if g[0] <= x <= g[2] and g[1] <= y <= g[3] else "draw"

    @staticmethod
    def _corners(g):
        x0, y0, x1, y1 = g
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    def mousePressEvent(self, event):
        if (
            event.button() != Qt.LeftButton
            or not self.editable
            or self.image is None
            or self.region is None
            or not self.image_rect().contains(event.position())
        ):
            return
        x, y = self._source_xy(event.position())
        self._original = deepcopy(self.region)
        self._press = x, y
        self._action = self._target(x, y)
        if self._action == "draw" and self.region["shape"] == "freehand":
            self.region["geometry"] = [[x, y]]
        self._drag(x, y)
        event.accept()

    def _drag(self, x, y):
        shape = self.region["shape"]
        g = self._original["geometry"]
        dx, dy = x - self._press[0], y - self._press[1]
        w, h = self.image.width() - 1, self.image.height() - 1
        if shape in ("annulus", "circle"):
            values = g[:]
            if self._action == "center":
                values[:2] = x, y
            else:
                r = hypot(x - g[0], y - g[1])
                if self._action == "inner":
                    values[2] = min(r, g[-1] - 0.05)
                else:
                    min_r = g[2] + 0.05 if shape == "annulus" else 0.05
                    values[-1] = max(min_r, min(hypot(w + 1, h + 1), r))
        elif self._action == "move":
            pts = g if shape == "freehand" else self._corners(g)
            xs, ys = zip(*pts)
            dx = max(-min(xs), min(w - max(xs), dx))
            dy = max(-min(ys), min(h - max(ys), dy))
            if shape == "freehand":
                values = [[px + dx, py + dy] for px, py in pts]
            else:
                values = [g[0] + dx, g[1] + dy, g[2] + dx, g[3] + dy]
        elif shape == "freehand":
            values = self.region["geometry"]
            # Retain image detail at any preview size. Bound long gestures before reducing the outline.
            if hypot(x - values[-1][0], y - values[-1][1]) >= 0.3:
                if len(values) >= 4096:
                    values = values[::2]
                values.append([x, y])
        else:
            ax, ay = (
                self._press if self._action == "draw" else self._corners(g)[(self._action + 2) % 4]
            )
            if shape == "square":
                sx = 1 if x >= ax else -1
                sy = 1 if y >= ay else -1
                side = min(
                    max(abs(x - ax), abs(y - ay)), w - ax if sx > 0 else ax, h - ay if sy > 0 else ay
                )
                x, y = ax + sx * side, ay + sy * side
            values = [min(ax, x), min(ay, y), max(ax, x), max(ay, y)]
        self.region["geometry"] = values
        self.update()

    def mouseMoveEvent(self, event):
        if self.image is None or self.region is None or not self.editable:
            return
        x, y = self._source_xy(event.position())
        if self._action is not None:
            self._drag(x, y)
            return
        if not self.image_rect().contains(event.position()):
            self.unsetCursor()
            return
        target = self._target(x, y)
        if isinstance(target, int):
            cursor = Qt.SizeFDiagCursor if target in (0, 2) else Qt.SizeBDiagCursor
        elif target == "move":
            cursor = Qt.OpenHandCursor
        elif target in ("outer", "inner"):
            cursor = Qt.SizeAllCursor
        else:
            cursor = Qt.CrossCursor
        self.setCursor(cursor)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._action is None:
            return
        self._drag(*self._source_xy(event.position()))
        if self._action == "draw" and self.region["shape"] == "freehand":
            pts = np.asarray(self.region["geometry"], np.float32)
            pts = cv2.approxPolyDP(pts, 0.25, True)
            self.region["geometry"] = pts.reshape(-1, 2).tolist()
        try:
            edited = validate_region(self.region, self.image.width(), self.image.height())
        except ValueError:
            edited = self._original
        changed = edited != self._original
        self.set_region(edited)
        if changed:
            self.regionEdited.emit(deepcopy(edited))
        event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self._action is not None:
            self.set_region(self._original)
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.image is None or self.region is None or not self.region["geometry"]:
            return
        box = self.image_rect()
        path = QPainterPath()
        path.setFillRule(Qt.OddEvenFill)
        shape, g = self.region["shape"], self.region["geometry"]
        if shape in ("annulus", "circle"):
            center = self._display(*g[:2])
            radii = g[2:]
            for r in radii:
                path.addEllipse(
                    center,
                    r * box.width() / self.image.width(),
                    r * box.height() / self.image.height(),
                )
            handles = [self._display(g[0] + g[-1], g[1])]
            if shape == "annulus":
                handles.append(self._display(g[0] - g[2], g[1]))
        elif shape in ("rectangle", "square"):
            path.addRect(QRectF(self._display(*g[:2]), self._display(*g[2:])))
            handles = [self._display(*point) for point in self._corners(g)]
        else:
            path.moveTo(self._display(*g[0]))
            for point in g[1:]:
                path.lineTo(self._display(*point))
            if self._action != "draw":
                path.closeSubpath()
            handles = []
        center = region_center(self.region)
        p = QPainter(self)
        p.setClipRect(box)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillPath(path, QColor(135, 213, 185, 24))
        for ink, width in (("#172324", 3.2), ("#94e4c2", 1.4)):
            p.setPen(QPen(QColor(ink), width))
            p.drawPath(path)
            if center is not None and self._action != "draw":
                pt = self._display(*center)
                p.drawLine(pt + QPointF(-5, 0), pt + QPointF(5, 0))
                p.drawLine(pt + QPointF(0, -5), pt + QPointF(0, 5))
        p.setBrush(QColor("#99edcd"))
        if self.editable:
            for pt in handles:
                p.drawEllipse(pt, 3.0, 3.0)
