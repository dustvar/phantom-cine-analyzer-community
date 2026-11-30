"""A full-range navigator for the angular brightness chart."""

import numpy as np
from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QWidget

from angular_motion_chart import draw_playhead


class AngularTimeline(QWidget):
    def __init__(self, chart, label="Full range", *, joined=None):
        super().__init__()
        self.chart = chart
        self.label = label
        self.joined = joined
        self.thumbnail = None
        self.thumbnail_key = None
        self.drag_offset = 0.0
        self.setFixedHeight(32)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.OpenHandCursor)
        self.setAccessibleName(label + " · full analyzed time range")
        self.setToolTip(
            "Click to inspect a time. Drag the outlined interval to pan the charts together. The green line marks the displayed frame."
        )
        chart.viewportChanged.connect(self._changed)
        chart.time_view.frameChanged.connect(self.update)
        self._changed()

    def _changed(self):
        result = self.chart.result
        self.setVisible(result is not None and len(result.indices) > 1)
        if result is None:
            self.thumbnail = self.thumbnail_key = None
        self.update()

    def _strip(self):
        top = 0 if self.joined == "above" else 3
        bottom = 0 if self.joined == "below" else 3
        return QRectF(65, top, max(1, self.width() - 76), self.height() - top - bottom)

    def paintEvent(self, event):
        chart = self.chart
        if chart.result is None:
            return
        strip = self._strip()
        times = chart.result.times
        width = min(1200, max(1, round(strip.width())))
        cache_key = (id(chart.result), width)
        if self.thumbnail_key != cache_key:
            self.thumbnail = chart.raster_for_domain(
                width, times[0], times[-1], height=max(1, round(strip.height()))
            )
            self.thumbnail_key = cache_key
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#12151b"))
        font = QFont(self.font())
        font.setPixelSize(10)
        if QFontMetrics(font).horizontalAdvance(self.label) > strip.left() - 7:
            font.setPixelSize(8)
        painter.setFont(font)
        painter.setPen(QColor("#ccd0d8"))
        painter.drawText(
            QRectF(0, 0, strip.left() - 5, self.height()), Qt.AlignVCenter | Qt.AlignRight, self.label
        )
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawImage(strip, self.thumbnail)
        first, last = chart._domain()
        scale = strip.width() / (times[-1] - times[0])
        left, right = (strip.left() + (t - times[0]) * scale for t in (first, last))
        shade = QColor(9, 12, 18, 144)
        painter.fillRect(QRectF(strip.left(), strip.top(), left - strip.left(), strip.height()), shade)
        painter.fillRect(QRectF(right, strip.top(), strip.right() - right, strip.height()), shade)
        painter.setPen(QPen(QColor("#a1f3df"), 2 if self.hasFocus() else 1.5))
        painter.drawRect(QRectF(left, strip.top(), max(2.0, right - left), strip.height()))
        play_time = chart.sample_time(chart.position)
        if play_time is not None:
            x = strip.left() + (play_time - times[0]) * scale
            draw_playhead(painter, round(x), strip.top(), strip.bottom())

    def _time_at(self, x):
        times = self.chart.result.times
        strip = self._strip()
        fraction = np.clip((x - strip.left()) / strip.width(), 0.0, 1.0)
        return times[0] + fraction * (times[-1] - times[0])

    def _move_to(self, seconds, span, *, frame_time=None):
        chart = self.chart
        times = chart.result.times
        chart.center_view(seconds, span)
        target = seconds if frame_time is None else frame_time
        i = int(np.searchsorted(times, target).clip(0, len(times) - 1))
        if i and abs(target - times[i - 1]) < abs(target - times[i]):
            i -= 1
        index = int(chart.result.indices[i])
        if index != chart.position:
            chart.seekFrame.emit(index)

    def mousePressEvent(self, event):
        if (
            self.chart.result is None
            or event.button() != Qt.LeftButton
            or not self._strip().contains(event.position())
        ):
            return
        self.setCursor(Qt.ClosedHandCursor)
        chart = self.chart
        times = chart.result.times
        t = self._time_at(event.position().x())
        first, last = chart._domain()
        span = last - first
        if span >= 0.999 * (times[-1] - times[0]):
            span = chart.detail_span(t)
            self.drag_offset = 0.0
        else:
            self.drag_offset = (first + last) / 2 - t if first <= t <= last else 0.0
        self._move_to(t + self.drag_offset, span, frame_time=t)

    def mouseMoveEvent(self, event):
        if (
            self.chart.result is not None
            and event.buttons() & Qt.LeftButton
            and self.cursor().shape() == Qt.ClosedHandCursor
        ):
            first, last = self.chart._domain()
            t = self._time_at(event.position().x())
            self._move_to(t + self.drag_offset, last - first, frame_time=t)

    def mouseReleaseEvent(self, event):
        self.setCursor(Qt.OpenHandCursor)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Left, Qt.Key_Right) and self.chart.result is not None:
            first, last = self.chart._domain()
            span = last - first
            direction = 1 if event.key() == Qt.Key_Right else -1
            self._move_to((first + last) / 2 + direction * span / 2, span)
            event.accept()
        else:
            super().keyPressEvent(event)
