"""Stereo image navigation, synchronized overlays and time trace."""

import math

import cv2
import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, Signal, QEvent
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QImage, QFont, QLinearGradient
from PySide6.QtWidgets import QWidget

from dic_mesh import colors


def mono(size=11):
    font = QFont("Menlo")
    font.setPixelSize(size)
    font.setStyleHint(QFont.Monospace)
    return font


def preview_image(frame, pixels=None, faces=None, field=None, maximum=1.0):
    """Render on the specific camera's observed pixels, including occlusion gaps."""
    if frame is None:
        return QImage()
    # Display stretch only. MATLAB works on the original source.
    hi = max(1, np.percentile(frame[::4, ::4], 99.8))
    image = cv2.cvtColor(cv2.convertScaleAbs(frame, alpha=min(10, 238.0 / hi)), cv2.COLOR_GRAY2RGB)
    if pixels is not None and len(faces):
        ids = np.unique(faces)
        valid = np.isfinite(pixels).all(axis=1) & np.isfinite(field)
        valid &= (pixels >= 0).all(axis=1) & (pixels < [frame.shape[1], frame.shape[0]]).all(axis=1)
        ids = ids[valid[ids]]
        if len(ids):
            # Splat measured samples with compact support. No triangulation of the silhouette.
            p = np.rint(pixels[ids]).astype(np.int32)
            p = np.minimum(p, [frame.shape[1] - 1, frame.shape[0] - 1])
            x, y = p.T
            lo = np.maximum(p.min(axis=0) - 4, 0)
            right, bottom = p.max(axis=0) + 5
            patch = image[lo[1] : bottom, lo[0] : right]
            mask = np.zeros((*patch.shape[:2], 4), np.float32)
            mask[y - lo[1], x - lo[0], :3] = colors(field[ids], maximum)
            mask[y - lo[1], x - lo[0], 3] = 1.0
            mask = cv2.GaussianBlur(mask, (5, 5), 0.95)
            w = mask[:, :, 3:4]
            alpha = np.minimum(w * 4.0, 0.68)
            patch[:] = patch * (1 - alpha) + mask[:, :, :3] * (alpha / np.maximum(w, 0.0001))
    return QImage(image.data, image.shape[1], image.shape[0], image.strides[0], QImage.Format_RGB888).copy()


class ImageView(QWidget):
    selected = Signal(tuple, float)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(120, 110)
        self.setMouseTracking(True)
        self.image = QImage()
        self.empty = "No preview"
        self.marker = None
        self.drawing = False
        self.seed_only = False
        self.center = self.seed = self.origin = self.press = None
        self.radius = 0.0
        self.fit()

    def fit(self):
        self.factor = 1.0
        self.pan = QPointF()
        self.update()

    def set_image(self, image):
        self.image = image
        self.marker = None
        self.update()

    def focus_patch(self, xy):
        xy = xy[np.isfinite(xy).all(axis=1)]
        if not len(xy) or self.image.isNull():
            return self.fit()
        size = self.image.size()
        lo, hi = xy.min(0), xy.max(0)
        span = np.maximum(hi - lo, 8)
        self.factor = float(
            np.clip(min(self.width() / span[0], self.height() / span[1]) * 0.68 / self.base(), 1, 20)
        )
        self.pan = (
            (QPointF(size.width() / 2, size.height() / 2) - QPointF(*((hi + lo) / 2)))
            * self.factor
            * self.base()
        )
        self._bound()
        self.update()

    def base(self):
        return min(self.width() / max(1, self.image.width()), self.height() / max(1, self.image.height()))

    def rect_image(self):
        scale = self.factor * self.base()
        w, h = self.image.width() * scale, self.image.height() * scale
        return QRectF((self.width() - w) / 2 + self.pan.x(), (self.height() - h) / 2 + self.pan.y(), w, h)

    def _bound(self):
        r = self.rect_image()
        dx, dy = max(0, (r.width() - self.width()) / 2), max(0, (r.height() - self.height()) / 2)
        self.pan = QPointF(min(dx, max(-dx, self.pan.x())), min(dy, max(-dy, self.pan.y())))

    def resizeEvent(self, ev):
        old, new = ev.oldSize(), ev.size()
        if old.isValid() and not self.image.isNull():
            self.pan *= min(new.width() / self.image.width(), new.height() / self.image.height()) / max(
                0.0001, min(old.width() / self.image.width(), old.height() / self.image.height())
            )
        self._bound()
        super().resizeEvent(ev)

    def _zoom(self, pos, ratio):
        if self.image.isNull():
            return
        old = self.factor
        self.factor = min(32.0, max(1.0, old * ratio))
        d = pos - QPointF(self.width() / 2, self.height() / 2)
        self.pan = d - (d - self.pan) * (self.factor / old)
        self._bound()
        self.update()

    def wheelEvent(self, e):
        self._zoom(e.position(), 1.2 ** (e.angleDelta().y() / 120))
        e.accept()

    def event(self, e):
        if e.type() == QEvent.NativeGesture and e.gestureType() == Qt.ZoomNativeGesture:
            self._zoom(e.position(), 1 + e.value())
            return True
        return super().event(e)

    def mouseDoubleClickEvent(self, e):
        if not self.drawing:
            self.fit()

    def pixel(self, pos):
        return (pos - self.rect_image().topLeft()) / (self.base() * self.factor) - QPointF(0.5, 0.5)

    def mousePressEvent(self, e):
        if self.image.isNull():
            return
        self.press = e.position()
        if self.drawing and e.button() == Qt.LeftButton and not e.modifiers() & Qt.ShiftModifier:
            if self.rect_image().contains(self.press):
                self.origin = self.pixel(self.press)
                self.center = (self.origin.x(), self.origin.y())
                self.update()
            else:
                self.press = None
        else:
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        if self.press is None:
            self.setCursor(
                Qt.CrossCursor if self.drawing and not e.modifiers() & Qt.ShiftModifier else Qt.OpenHandCursor
            )
            return
        if self.origin is None:
            self.pan += e.position() - self.press
            self.press = e.position()
            self._bound()
        elif not self.seed_only:
            v = self.pixel(e.position()) - self.origin
            if math.hypot(v.x(), v.y()) > 4:
                self.radius = round(math.hypot(v.x(), v.y()))
        self.update()

    def mouseReleaseEvent(self, e):
        if self.origin is not None:
            self.mouseMoveEvent(e)
            self.selected.emit(self.center, self.radius)
        self.origin = self.press = None
        self.unsetCursor()

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0c1017"))
        if self.image.isNull():
            p.setPen(QColor("#a0aebe"))
            p.drawText(self.rect(), Qt.AlignCenter, self.empty)
            return
        rect = self.rect_image()
        scale = self.base() * self.factor
        p.setRenderHint(QPainter.SmoothPixmapTransform, scale < 2.5)
        p.drawImage(rect, self.image)
        p.setRenderHint(QPainter.Antialiasing)
        if self.marker is not None:
            pos = rect.topLeft() + (QPointF(*self.marker) + QPointF(0.5, 0.5)) * scale
            p.setPen(QPen(QColor("#0c1017"), 4.0))
            p.drawEllipse(pos, 7, 7)
            p.setPen(QPen(QColor("#fcfffb"), 1.5))
            p.drawEllipse(pos, 7, 7)
            p.drawPoint(pos)
        if self.drawing and self.center is not None:
            pt = rect.topLeft() + (QPointF(*self.center) + QPointF(0.5, 0.5)) * scale
            p.setPen(QPen(QColor("#77f6c7"), 1.5))
            if not self.seed_only:
                p.setBrush(QColor(83, 232, 191, 26))
                p.drawEllipse(pt, self.radius * scale, self.radius * scale)
                p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#ffdc82"), 1.6))
            p.drawEllipse(pt, 6, 6)
            p.drawLine(pt - QPointF(10, 0), pt + QPointF(10, 0))
            p.drawLine(pt - QPointF(0, 10), pt + QPointF(0, 10))
        if self.factor > 1.001:
            p.setFont(mono())
            p.fillRect(10, self.height() - 30, 57, 20, QColor(12, 16, 23, 214))
            p.setPen(QColor("#e4d4ff"))
            p.drawText(17, self.height() - 16, f"{self.factor:.1f}×")


class MotionPlot(QWidget):
    seek = Signal(int)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(82)
        self.setMaximumHeight(132)
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)
        self.result = None
        self.index = 0
        self.hover = None
        self.setToolTip(
            "Scrub the 95th percentile of shape change over all visible nodes. Gaps have no measurement."
        )

    def _area(self):
        return QRectF(66, 13, max(1, self.width() - 97), max(1, self.height() - 38))

    def _at(self, e):
        a = self._area()
        return int(round(max(0, min(1, (e.position().x() - a.left()) / a.width())) * (self.result.count - 1)))

    def mousePressEvent(self, e):
        if self.result is not None:
            self.seek.emit(self._at(e))

    def mouseMoveEvent(self, e):
        if self.result is None:
            return
        if e.buttons() & Qt.LeftButton:
            self.hover = None
            self.seek.emit(self._at(e))
        else:
            self.hover = self._at(e)
        self.update()

    def leaveEvent(self, e):
        self.hover = None
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#10141c"))
        if self.result is None:
            return
        r, a = self.result, self._area()
        p.setFont(mono())
        hi = max(0.001, r.p95[r.peak] * 1.1)

        def x(i):
            return a.left() + a.width() * i / max(1, r.count - 1)

        def y(v):
            return a.bottom() - v / hi * a.height()

        for tick in (0, 0.5, 1):
            p.setPen(QColor("#27303b"))
            p.drawLine(QPointF(a.left(), y(tick * hi)), QPointF(a.right(), y(tick * hi)))
            p.setPen(QColor("#aeb8ca"))
            p.drawText(
                QRectF(0, y(tick * hi) - 8, 56, 16), Qt.AlignRight | Qt.AlignVCenter, f"{tick * hi:.3f}"
            )
        labels = min(r.count, max(2, min(9, int(a.width() / 95))))
        for i in np.linspace(0, r.count - 1, labels).round().astype(int):
            txt = f"{1000 * i / r.fps:.3f}" if r.fps else str(i + 1)
            p.drawText(QRectF(x(i) - 30, a.bottom() + 5, 60, 16), Qt.AlignCenter, txt)
        p.setRenderHint(QPainter.Antialiasing)
        curve = QPainterPath()
        start = None
        brush = QLinearGradient(0, a.top(), 0, a.bottom())
        brush.setColorAt(0, QColor(188, 141, 255, 95))
        brush.setColorAt(1, QColor(188, 141, 255, 6))
        for i, v in enumerate(r.p95):
            if np.isfinite(v):
                if start is None:
                    curve.moveTo(x(i), y(v))
                    start = i
                else:
                    curve.lineTo(x(i), y(v))
            if start is not None and (i == r.count - 1 or not np.isfinite(r.p95[i + 1])):
                fill = QPainterPath(curve)
                fill.lineTo(x(i), a.bottom())
                fill.lineTo(x(start), a.bottom())
                p.fillPath(fill, brush)
                p.strokePath(curve, QPen(QColor("#c098ff"), 1.8))
                start = None
                curve = QPainterPath()
        for i, col in ((self.index, "#7ef0bf"), (self.hover, "#f6e4ff")):
            if i is None or i >= r.count:
                continue
            p.setPen(QPen(QColor(col), 1.3))
            p.drawLine(QPointF(x(i), a.top()), QPointF(x(i), a.bottom()))
            if np.isfinite(r.p95[i]):
                p.setBrush(QColor(col))
                p.drawEllipse(QPointF(x(i), y(r.p95[i])), 3.5, 3.5)
            if i == self.hover:
                txt = (
                    f"Pair {i + 1}   {r.p95[i]:.3f} mm"
                    if np.isfinite(r.p95[i])
                    else f"Pair {i + 1}   No data"
                )
                w = p.fontMetrics().horizontalAdvance(txt) + 16
                xx = min(x(i) + 7, a.right() - w)
                p.fillRect(QRectF(xx, 5, w, 22), QColor("#262436"))
                p.drawText(QRectF(xx, 5, w, 22), Qt.AlignCenter, txt)
