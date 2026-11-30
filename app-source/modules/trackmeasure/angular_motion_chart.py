"""Interactive angle–time image for sampled, possibly nonuniform recording times."""

import cv2
import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget


ACCENTS = ("#75f1dc", "#7dcaff", "#f1aaff", "#addc78", "#ffc365")
DARK = QColor("#12151b")


def duration_text(seconds):
    if abs(seconds) < 0.001:
        return f"{seconds * 1e6:.3g} µs"
    if abs(seconds) < 1:
        return f"{seconds * 1e3:.4g} ms"
    return f"{seconds:.4g} s"


class AngularChart(QWidget):
    seekFrame = Signal(int)
    measured = Signal(object)
    detailRequested = Signal(int, int)
    viewportChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName("Angle–time brightness chart")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(250, 185)
        self.setMouseTracking(True)
        self.result = None
        self.image = None
        self.cached_width = None
        self.log_lut = cv2.applyColorMap(np.arange(256, dtype=np.uint8), cv2.COLORMAP_INFERNO)[
            :, 0, ::-1
        ].copy()
        self.mode = "seek"
        self.double_angle = False
        self.position = 0
        self.lines = []
        self.first_point = self.pointer = None
        self.view_domain = None
        self.gaps = np.empty((0, 2))
        self._empty_text = "Analyze a frame range to see its motion."
        self.setToolTip(
            "Brightness around the ring, plotted against capture time. Click to view a sampled frame."
        )

    def set_map(self, result, lines=()):
        self.result = result
        self.lines = list(lines)
        self.cached_width = self.image = None
        self.first_point = self.pointer = None
        self.view_domain = None
        self.gaps = np.empty((0, 2))
        if result is not None:
            if len(result.indices) > 2:
                strides = np.diff(result.indices)
                intervals = np.diff(result.times)
                period = np.median(intervals / strides)
                abnormal = intervals > 1.6 * period * strides
                radius = 0.5 * period * strides[abnormal]
                self.gaps = np.column_stack(
                    (result.times[:-1][abnormal] + radius, result.times[1:][abnormal] - radius)
                )
            # Limit percentile work even for a 32,000-frame dense chart. Use a
            # common intensity range across the entire map so frames are comparable.
            rows = result.intensity[:: max(1, len(result.indices) // 1024)]
            finite = rows[np.isfinite(rows)]
            if finite.size:
                self.low, self.high = np.percentile(finite, (0.8, 99.5))
                if self.high <= self.low:
                    self.low, self.high = float(finite.min()), float(finite.max())
            else:
                self.low = self.high = 0.0
            if len(result.indices) > 1200:
                if self.lines:
                    endpoints = [pt[0] for pair in self.lines for pt in pair]
                    endpoints = np.clip(endpoints, result.indices[0], result.indices[-1])
                    a, b = np.interp([min(endpoints), max(endpoints)], result.indices, result.times)
                    center = (a + b) / 2
                    span = max(self.detail_span(center), 1.2 * (b - a))
                else:
                    center = np.interp(self.position, result.indices, result.times)
                    span = self.detail_span(center)
                self.center_view(center, span)
        self.viewportChanged.emit()
        self.update()

    def plot_rect(self):
        return QRectF(55, 29, max(1, self.width() - 70), max(1, self.height() - 83))

    def set_mode(self, mode):
        self.mode = mode
        self.first_point = self.pointer = None
        self.setCursor(Qt.CrossCursor if mode != "seek" else Qt.PointingHandCursor)
        self.update()

    def set_wrap(self, wrapped):
        self.double_angle = wrapped
        self.first_point = self.pointer = None
        self.update()

    def _domain(self):
        times = self.result.times
        return self.view_domain or (float(times[0]), float(times[-1]))

    def _in_gap(self, seconds):
        index = np.searchsorted(self.gaps[:, 0], seconds, side="right") - 1
        return index >= 0 and seconds < self.gaps[index, 1]

    def reset_zoom(self):
        self.view_domain = None
        self.cached_width = None
        self.first_point = self.pointer = None
        self.viewportChanged.emit()
        self.update()

    def detail_span(self, seconds):
        """A readable excerpt near the selected time, even with uneven timing."""
        times = self.result.times
        last = len(times) - 1
        steps = min(160, last)
        left = max(0, min(last - steps, int(np.searchsorted(times, seconds)) - steps // 2))
        return times[left + steps] - times[left]

    def center_view(self, seconds, span):
        times = self.result.times
        span = min(float(span), times[-1] - times[0])
        left = float(np.clip(seconds - span / 2, times[0], times[-1] - span))
        self.view_domain = (left, left + span)
        self.cached_width = None
        self.first_point = self.pointer = None
        self.viewportChanged.emit()
        self.update()

    def zoom_at(self, fraction, factor):
        if self.result is None:
            return
        times = self.result.times
        start, end = self._domain()
        anchor = start + (end - start) * fraction
        full_span = times[-1] - times[0]
        span = np.clip((end - start) * factor, min(full_span, 2 * np.min(np.diff(times))), full_span)
        self.center_view(anchor + (0.5 - fraction) * span, span)

    def wheelEvent(self, event):
        rect = self.plot_rect()
        if self.result is None or not rect.contains(event.position()):
            event.ignore()
            return
        delta = event.angleDelta().y() or event.pixelDelta().y()
        self.zoom_at(
            (event.position().x() - rect.left()) / rect.width(), 0.8 ** np.clip(delta / 120.0, -5.0, 5.0)
        )
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self.result is not None and event.button() == Qt.LeftButton and self.mode == "seek":
            self.reset_zoom()

    def _point(self, x, y):
        rect = self.plot_rect()
        start, end = self._domain()
        seconds = start + (x - rect.left()) / rect.width() * (end - start)
        times = self.result.times
        if self._in_gap(seconds):
            return None
        i = int(np.clip(np.searchsorted(times, seconds), 0, len(times) - 1))
        if i and abs(seconds - times[i - 1]) < abs(seconds - times[i]):
            i -= 1
        maximum = 720 if self.double_angle else 360
        angle = float(np.clip((rect.bottom() - y) / rect.height() * maximum, 0, maximum))
        return int(self.result.indices[i]), round(angle, 3)

    def sample_time(self, frame):
        indices = self.result.indices
        if not indices[0] <= frame <= indices[-1]:
            return None
        return float(np.interp(frame, indices, self.result.times))

    def screen_point(self, frame, angle):
        seconds = self.sample_time(frame)
        if seconds is None:
            return None
        start, end = self._domain()
        rect = self.plot_rect()
        return QPointF(
            rect.left() + (seconds - start) / max(end - start, 1e-15) * rect.width(),
            rect.bottom() - angle / (720 if self.double_angle else 360) * rect.height(),
        )

    def _raster(self, width):
        if self.cached_width == width:
            return
        self.image = self.raster_for_domain(width, *self._domain())
        self.cached_width = width

    def raster_for_domain(self, width, lo, hi):
        data = self.result.intensity
        times = self.result.times
        edges = np.linspace(lo, hi, width + 1)
        centers = (edges[:-1] + edges[1:]) * 0.5
        # Assign nearest frames to sparse screen columns. For dense maps show the
        # brightest sample in each pixel column so short bright streaks remain visible.
        indices = np.searchsorted(times, centers).clip(0, len(times) - 1)
        prev = np.maximum(0, indices - 1)
        indices = np.where(centers - times[prev] < times[indices] - centers, prev, indices)
        rows = data[indices].copy()
        cut = np.searchsorted(times, edges)
        cut[-1] = np.searchsorted(times, edges[-1], side="right")
        dense = np.where(np.diff(cut) > 1)[0]
        for j in dense:
            rows[j] = np.fmax.reduce(data[cut[j] : cut[j + 1]], axis=0)
        if self.gaps.size:
            gap = np.searchsorted(self.gaps[:, 0], centers, side="right") - 1
            missing = (gap >= 0) & (centers < self.gaps[gap, 1]) & (np.diff(cut) == 0)
            rows[missing] = np.nan
        valid = np.isfinite(rows)
        scaled = (np.nan_to_num(rows, nan=self.low) - self.low) * (
            255.0 / max(1e-12, self.high - self.low)
        )
        rgb = self.log_lut[np.clip(scaled, 0, 255).astype(np.uint8)]
        rgb[~valid] = (47, 55, 68)
        rgb = np.ascontiguousarray(rgb.transpose(1, 0, 2)[::-1])
        return QImage(rgb.data, rgb.shape[1], rgb.shape[0], rgb.strides[0], QImage.Format_RGB888).copy()

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.fillRect(self.rect(), DARK)
        painter.setPen(QColor("#9fa6b4"))
        if self.result is None:
            painter.drawText(self.rect(), Qt.AlignCenter, self._empty_text)
            return
        rect = self.plot_rect()
        self._raster(max(1, min(2400, round(rect.width()))))
        painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
        if self.double_angle:
            half = rect.height() / 2
            painter.drawImage(QRectF(rect.x(), rect.y(), rect.width(), half), self.image)
            painter.drawImage(QRectF(rect.x(), rect.y() + half, rect.width(), half), self.image)
        else:
            painter.drawImage(rect, self.image)
        font = QFont(self.font())
        font.setPixelSize(11)
        painter.setFont(font)
        start, end = self._domain()
        interval = end - start
        if interval < 0.002:
            factor, unit = 1e6, "µs"
        elif interval < 2:
            factor, unit = 1e3, "ms"
        else:
            factor, unit = 1, "s"
        # A local time origin gives readable labels on tiny excerpts late in a recording.
        painter.setPen(QColor("#bac0ce"))
        painter.drawText(
            QRectF(rect.left(), 2, rect.width(), 23),
            Qt.AlignLeft | Qt.AlignVCenter,
            "Angle (°) · clockwise ↗",
        )
        gradient = QLinearGradient(rect.right() - 70, 0, rect.right(), 0)
        for i in range(0, 256, 17):
            gradient.setColorAt(i / 255.0, QColor(*map(int, self.log_lut[i])))
        legend = "Brightness  low → high"
        label_width = painter.fontMetrics().horizontalAdvance(legend)
        title_width = painter.fontMetrics().horizontalAdvance("Angle (°) · clockwise ↗")
        if rect.width() >= label_width + title_width + 92:
            painter.drawText(
                QRectF(rect.right() - 80 - label_width, 2, label_width + 2, 23),
                Qt.AlignRight | Qt.AlignVCenter,
                legend,
            )
        if rect.width() >= title_width + 78:
            painter.fillRect(QRectF(rect.right() - 70, 10, 70, 7), gradient)
        max_angle = 720 if self.double_angle else 360
        for angle in range(0, max_angle + 1, max_angle // 4):
            y = rect.bottom() - rect.height() * angle / max_angle
            painter.setPen(QPen(QColor(220, 225, 237, 40), 1, Qt.DotLine))
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            painter.setPen(QColor("#bac0ce"))
            painter.drawText(
                QRectF(1, y - 8, rect.left() - 8, 16), Qt.AlignRight | Qt.AlignVCenter, str(angle)
            )
        nticks = 5 if rect.width() > 400 else 3
        for i in range(nticks):
            ratio = i / (nticks - 1)
            x = rect.left() + ratio * rect.width()
            painter.setPen(QPen(QColor(220, 225, 237, 35), 1, Qt.DotLine))
            painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            painter.setPen(QColor("#bac0ce"))
            label = f"{interval * factor * ratio:.4g}"
            width = painter.fontMetrics().horizontalAdvance(label) + 5
            left = min(max(0, x - width / 2), self.width() - width)
            painter.drawText(QRectF(left, rect.bottom() + 4, width, 17), Qt.AlignCenter, label)
        origin = f"  ·  start at {duration_text(start)}" if start else ""
        painter.drawText(
            QRectF(0, rect.bottom() + 24, self.width(), 20),
            Qt.AlignCenter,
            f"Capture time from range start ({unit}){origin}",
        )
        painter.save()
        painter.setClipRect(rect.adjusted(-1, -1, 1, 1))
        current = self.screen_point(self.position, 0)
        if current:
            painter.setPen(QPen(QColor("#92ecc0"), 1))
            painter.drawLine(QPointF(current.x(), rect.top()), QPointF(current.x(), rect.bottom()))
        painter.setRenderHint(QPainter.Antialiasing, True)
        for i, (a, b) in enumerate(self.lines):
            pa, pb = self.screen_point(*a), self.screen_point(*b)
            if pa is not None and pb is not None:
                painter.setPen(QPen(QColor("#171a21"), 4))
                painter.drawLine(pa, pb)
                painter.setPen(QPen(QColor(ACCENTS[i % len(ACCENTS)]), 2))
                painter.drawLine(pa, pb)
                painter.drawEllipse(pa, 3, 3)
                painter.drawEllipse(pb, 3, 3)
        if self.first_point:
            a = self.screen_point(*self.first_point)
            b = self.screen_point(*self.pointer) if self.pointer else a
            if a and b and self.mode == "detail":
                painter.fillRect(
                    QRectF(min(a.x(), b.x()), rect.top(), abs(b.x() - a.x()), rect.height()),
                    QColor(144, 219, 210, 75),
                )
            elif a and b:
                painter.setPen(QPen(QColor("#eef3ff"), 2, Qt.DashLine))
                painter.drawLine(a, b)
                painter.drawEllipse(a, 4, 4)
        painter.restore()

    def mousePressEvent(self, event):
        if (
            event.button() != Qt.LeftButton
            or self.result is None
            or not self.plot_rect().contains(event.position())
        ):
            return
        p = self._point(event.position().x(), event.position().y())
        if p is None:
            return
        if self.mode == "seek":
            self.seekFrame.emit(p[0])
        elif self.first_point is None:
            self.first_point = p
        elif self.mode == "measure" and self.first_point[0] != p[0]:
            self.measured.emit([list(self.first_point), list(p)])
            self.first_point = None
        self.update()

    def mouseMoveEvent(self, event):
        if self.result is None or not self.plot_rect().contains(event.position()):
            return
        point = self._point(event.position().x(), event.position().y())
        if self.first_point is not None:
            self.pointer = point
            self.update()
        if point is None:
            self.setToolTip("Gap in recorded timestamps")
            return
        frame, angle = point
        row = np.searchsorted(self.result.indices, frame)
        column = min(
            int((angle % 360) / 360 * len(self.result.angle_degrees)), len(self.result.angle_degrees) - 1
        )
        value = self.result.intensity[row, column]
        reading = f"{value:.4g}" if np.isfinite(value) else "unavailable"
        self.setToolTip(
            f"Frame {frame + self.result.first_native:,} · {duration_text(self.result.times[row])} · {angle:.1f}° · brightness {reading}"
        )

    def mouseReleaseEvent(self, event):
        if (
            event.button() == Qt.LeftButton
            and self.mode == "detail"
            and self.first_point
            and self.result is not None
        ):
            p = self._point(event.position().x(), event.position().y())
            if p is None:
                self.first_point = self.pointer = None
                self.update()
                return
            low, high = sorted([self.first_point[0], p[0]])
            self.first_point = self.pointer = None
            if high > low:
                self.detailRequested.emit(low, high)
            self.update()
