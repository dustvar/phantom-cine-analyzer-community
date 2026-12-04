"""Interactive angle–time image for sampled, possibly nonuniform recording times."""

import cv2
import numpy as np
from PySide6.QtCore import QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from motion_streaks import NEGATIVE, STILL, POSITIVE, MIXED, streak_raster


ACCENTS = ("#75f1dc", "#7dcaff", "#f1aaff", "#addc78", "#ffc365")
DARK = QColor("#12151b")
PLAYHEAD = QColor("#7dffb5")


def draw_playhead(painter, x, top, bottom):
    for color, width in ((QColor(8, 22, 17, 215), 4), (PLAYHEAD, 2)):
        painter.setPen(QPen(color, width, Qt.SolidLine, Qt.FlatCap))
        painter.drawLine(QPointF(x, top), QPointF(x, bottom))


class ChartTime(QObject):
    """Time coordinates shared by the brightness plot, direction plot and navigators."""

    windowChanged = Signal()
    frameChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.window = None
        self.frame = 0

    def set_window(self, window):
        if window != self.window:
            self.window = window
            self.windowChanged.emit()

    def set_frame(self, frame):
        if frame != self.frame:
            self.frame = int(frame)
            self.frameChanged.emit()


def duration_text(seconds):
    if abs(seconds) < 0.001:
        return f"{seconds * 1e6:.3g} µs"
    if abs(seconds) < 1:
        return f"{seconds * 1e3:.4g} ms"
    return f"{seconds:.4g} s"


class AngularChart(QWidget):
    seekFrame = Signal(int)
    measured = Signal(object)
    measuredAxis = Signal(str, object)
    detailRequested = Signal(int, int)
    viewportChanged = Signal()

    def __init__(self, parent=None, *, time_view=None):
        super().__init__(parent)
        self.setAccessibleName("Angle–time brightness chart")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(160, 100)
        self.setMouseTracking(True)
        self.result = None
        self.image = None
        self.cached_width = None
        self.log_lut = cv2.applyColorMap(np.arange(256, dtype=np.uint8), cv2.COLORMAP_INFERNO)[
            :, 0, ::-1
        ].copy()
        self.mode = "seek"
        self.double_angle = False
        self.time_view = ChartTime(self) if time_view is None else time_view
        self._owns_time_view = time_view is None
        self.time_view.windowChanged.connect(self._window_changed)
        self.time_view.frameChanged.connect(self.update)
        self.maps = {}
        self.channel_lines = {}
        self.levels = {}
        self.first_axis = None
        self.first_point = self.pointer = None
        self._pan_start = None
        self._dragging = False
        self.gaps = np.empty((0, 2))
        self._empty_text = "Analyze a frame range to see its motion."
        self.setToolTip("Click to inspect a sampled frame. Scroll to zoom. Drag to pan both charts.")

    @property
    def view_domain(self):
        return self.time_view.window

    @property
    def position(self):
        return self.time_view.frame

    @position.setter
    def position(self, frame):
        self.time_view.set_frame(frame)

    def set_map(self, result, lines=()):
        self.set_maps({result.axis: result} if result is not None else {}, lines)

    @property
    def lines(self):
        return self.channel_lines.get(next(iter(self.maps), "rotation"), [])

    @lines.setter
    def lines(self, value):
        self.channel_lines[next(iter(self.maps), "rotation")] = list(value)

    def set_lines(self, lines):
        if isinstance(lines, dict):
            self.channel_lines = {axis: list(pairs) for axis, pairs in lines.items()}
        else:
            self.channel_lines = {next(iter(self.maps), "rotation"): list(lines or ())}
        self.update()

    def set_maps(self, maps, lines=None):
        self.maps = dict(maps or {})
        result = self.result = next(iter(self.maps.values()), None)
        self.set_lines(lines)
        self.cached_width = self.image = None
        self.first_point = self.pointer = self.first_axis = None
        self._pan_start = None
        self._dragging = False
        if self._owns_time_view:
            self.time_view.set_window(None)
        self.gaps = np.empty((0, 2))
        self.levels = {}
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
            for axis, channel in self.maps.items():
                rows = channel.intensity[:: max(1, len(channel.indices) // 1024)]
                finite = rows[np.isfinite(rows)]
                low = high = 0.0
                if finite.size:
                    low, high = np.percentile(finite, (0.8, 99.5))
                    if high <= low:
                        low, high = finite.min(), finite.max()
                self.levels[axis] = float(low), float(high)
            if self._owns_time_view and len(result.indices) > 1200:
                pairs = [pair for group in self.channel_lines.values() for pair in group]
                if pairs:
                    endpoints = [pt[0] for pair in pairs for pt in pair]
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
        return QRectF(54, 23, max(1, self.width() - 65), max(1, self.height() - 62))

    def lane_rect(self, axis):
        rect = self.plot_rect()
        n = max(1, len(self.maps))
        i = list(self.maps).index(axis)
        return QRectF(rect.left(), rect.top() + i * rect.height() / n, rect.width(), rect.height() / n)

    def _axis_at(self, y):
        rect = self.plot_rect()
        i = int(np.clip((y - rect.top()) / rect.height() * len(self.maps), 0, len(self.maps) - 1))
        return list(self.maps)[i]

    def _limits(self, axis):
        if axis == "rotation":
            return (0.0, 720.0 if self.double_angle else 360.0)
        coords = self.maps[axis].coordinates
        spacing = coords[1] - coords[0] if len(coords) > 1 else 1.0
        return float(coords[0] - spacing / 2), float(coords[-1] + spacing / 2)

    def set_mode(self, mode):
        self.mode = mode
        self.first_point = self.pointer = None
        self._restore_cursor()
        self.update()

    def _restore_cursor(self):
        if self.mode != "seek":
            self.setCursor(Qt.CrossCursor)
        else:
            self.setCursor(Qt.OpenHandCursor if self.view_domain is not None else Qt.PointingHandCursor)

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
        self.time_view.set_window(None)

    def _window_changed(self):
        self.cached_width = None
        if self.mode != "measure":
            self.first_point = self.pointer = None
        if not self._dragging:
            self._restore_cursor()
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
        if span >= times[-1] - times[0]:
            self.reset_zoom()
            return
        left = float(np.clip(seconds - span / 2, times[0], times[-1] - span))
        self.time_view.set_window((left, min(float(times[-1]), left + span)))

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
        pixels = event.pixelDelta()
        delta = pixels if not pixels.isNull() else event.angleDelta()
        if abs(delta.x()) > abs(delta.y()) or event.modifiers() & Qt.ShiftModifier:
            start, end = self._domain()
            distance = delta.x() or delta.y()
            offset = distance / rect.width() if not pixels.isNull() else distance / 120 * 0.12
            self.center_view((start + end) / 2 - offset * (end - start), end - start)
        else:
            self.zoom_at(
                (event.position().x() - rect.left()) / rect.width(),
                0.8 ** np.clip(delta.y() / (60.0 if not pixels.isNull() else 120.0), -5.0, 5.0),
            )
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self.result is not None and event.button() == Qt.LeftButton and self.mode == "seek":
            self._pan_start = None
            self.reset_zoom()

    def _time_at(self, x):
        rect = self.plot_rect()
        start, end = self._domain()
        return start + (x - rect.left()) / rect.width() * (end - start)

    def _point(self, x, y):
        seconds = self._time_at(x)
        times = self.result.times
        if self._in_gap(seconds):
            return None
        i = int(np.clip(np.searchsorted(times, seconds), 0, len(times) - 1))
        if i and abs(seconds - times[i - 1]) < abs(seconds - times[i]):
            i -= 1
        axis = self._axis_at(y)
        lane = self.lane_rect(axis)
        low, high = self._limits(axis)
        coordinate = low + np.clip((lane.bottom() - y) / lane.height(), 0, 1) * (high - low)
        return int(self.result.indices[i]), round(float(coordinate), 3)

    def sample_time(self, frame):
        indices = self.result.indices
        if not indices[0] <= frame <= indices[-1]:
            return None
        return float(np.interp(frame, indices, self.result.times))

    def screen_point(self, frame, angle, axis=None):
        seconds = self.sample_time(frame)
        if seconds is None:
            return None
        start, end = self._domain()
        axis = axis or next(iter(self.maps))
        rect = self.lane_rect(axis)
        low, high = self._limits(axis)
        return QPointF(
            rect.left() + (seconds - start) / max(end - start, 1e-15) * rect.width(),
            rect.bottom() - (angle - low) / (high - low) * rect.height(),
        )

    def _raster(self, width):
        key = (width, round(self.plot_rect().height()))
        if self.cached_width != key:
            self.image = self.raster_for_domain(width, *self._domain(), height=key[1])
            self.cached_width = key

    def raster_for_domain(self, width, lo, hi, height=None):
        height = max(2, int(height or self.plot_rect().height()))
        lane_height = max(1, height // len(self.maps))
        images = [self.channel_image(axis, width, lo, hi, lane_height) for axis in self.maps]
        if len(images) == 1:
            return images[0]
        full = QImage(width, height, QImage.Format_RGB32)
        full.fill(DARK)
        painter = QPainter(full)
        for i, img in enumerate(images):
            painter.drawImage(QRectF(0, i * height / len(images), width, height / len(images)), img)
        painter.end()
        return full

    def channel_image(self, axis, width, lo, hi, height):
        channel = self.maps[axis]
        data, times = channel.intensity, channel.times
        low, high = self.levels[axis]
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
        scaled = (np.nan_to_num(rows, nan=low) - low) * (255.0 / max(1e-12, high - low))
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
        if self.double_angle and "rotation" in self.maps:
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
        self.paint_header(painter, rect)
        for axis in self.maps:
            lane = self.lane_rect(axis)
            low, high = self._limits(axis)
            ticks = 5 if lane.height() >= 118 else 3 if lane.height() >= 50 else 2
            for tick in range(ticks):
                fraction = tick / (ticks - 1)
                y = lane.bottom() - fraction * lane.height()
                painter.setPen(QPen(QColor(220, 225, 237, 40), 1, Qt.DotLine))
                painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
                value = low + fraction * (high - low)
                if len(self.maps) > 1:
                    label = f"{axis.upper()} {value:.0f}" if tick == ticks - 1 else f"{value:.0f}"
                    # Separate the two lane labels at their shared boundary.
                    label_y = np.clip(y, lane.top() + 7, lane.bottom() - 7)
                else:
                    label, label_y = f"{value:.4g}", y
                painter.setPen(QColor("#bac0ce"))
                painter.drawText(
                    QRectF(0, label_y - 7, rect.left() - 6, 14), Qt.AlignRight | Qt.AlignVCenter, label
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
            QRectF(0, rect.bottom() + 19, self.width(), 16),
            Qt.AlignCenter,
            f"Time in view ({unit}){origin}",
        )
        painter.save()
        painter.setClipRect(rect.adjusted(-1, -1, 1, 1))
        painter.setRenderHint(QPainter.Antialiasing, True)
        rows = (
            (axis, i, a, b) for axis in self.maps for i, (a, b) in enumerate(self.channel_lines.get(axis, ()))
        )
        for axis, i, a, b in rows:
            pa, pb = self.screen_point(*a, axis), self.screen_point(*b, axis)
            if pa is not None and pb is not None:
                painter.setPen(QPen(QColor("#171a21"), 4))
                painter.drawLine(pa, pb)
                painter.setPen(QPen(QColor(ACCENTS[i % len(ACCENTS)]), 2))
                painter.drawLine(pa, pb)
                painter.drawEllipse(pa, 3, 3)
                painter.drawEllipse(pb, 3, 3)
        if self.first_point:
            a = self.screen_point(*self.first_point, self.first_axis)
            b = self.screen_point(*self.pointer, self.first_axis) if self.pointer else a
            if a and b and self.mode == "detail":
                painter.fillRect(
                    QRectF(min(a.x(), b.x()), rect.top(), abs(b.x() - a.x()), rect.height()),
                    QColor(144, 219, 210, 75),
                )
            elif a and b:
                painter.setPen(QPen(QColor("#eef3ff"), 2, Qt.DashLine))
                painter.drawLine(a, b)
                painter.drawEllipse(a, 4, 4)
        current = self.screen_point(self.position, 0)
        if current is not None and rect.left() <= current.x() <= rect.right():
            painter.setRenderHint(QPainter.Antialiasing, False)
            draw_playhead(painter, round(current.x()), rect.top(), rect.bottom())
        painter.restore()

    def mousePressEvent(self, event):
        if self.result is None or not self.plot_rect().contains(event.position()):
            return
        if event.button() == Qt.MiddleButton or (self.mode == "seek" and event.button() == Qt.LeftButton):
            self._pan_start = (event.button(), event.position().x(), *self._domain())
            self._dragging = False
            event.accept()
            return
        if event.button() != Qt.LeftButton:
            return
        p = self._point(event.position().x(), event.position().y())
        if p is None:
            return
        axis = self._axis_at(event.position().y())
        channel = self.maps[axis]
        if self.mode == "measure" and channel.centers is not None:
            _, brightness = self._sample_value(channel, *p)
            if not np.isfinite(brightness):
                self.setToolTip("Choose a streak on a frame with a measured brightness value.")
                return
        if self.first_point is None:
            self.first_point = p
            self.first_axis = axis
        elif self.mode == "measure" and self.first_point[0] != p[0]:
            if axis != self.first_axis:
                self.setToolTip("Finish the measurement in the same axis lane.")
                return
            pair = [list(self.first_point), list(p)]
            self.measuredAxis.emit(self.first_axis, pair)
            self.measured.emit(pair)
            self.first_point = None
        self.update()

    def mouseMoveEvent(self, event):
        if self._pan_start is not None:
            self._pan_to(event.position().x())
            event.accept()
            return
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
        axis = self._axis_at(event.position().y())
        if self.mode == "measure" and self.first_point is not None and axis != self.first_axis:
            self.pointer = None
            self.setToolTip("Finish the measurement in the same axis lane.")
            return
        self.setToolTip(self.reading(axis, frame, angle, seconds=self._time_at(event.position().x())))

    def _pan_to(self, x):
        _, initial_x, start, end = self._pan_start
        distance = x - initial_x
        if not self._dragging and abs(distance) < QApplication.startDragDistance():
            return
        self._dragging = True
        self.setCursor(Qt.ClosedHandCursor)
        span = end - start
        self.center_view((start + end) / 2 - distance * span / self.plot_rect().width(), span)

    @staticmethod
    def _sample_value(channel, frame, coord):
        row = int(np.searchsorted(channel.indices, frame))
        rawcoord = coord % 360 if channel.axis == "rotation" else coord
        col = int(np.abs(channel.coordinates - rawcoord).argmin())
        return row, channel.intensity[row, col]

    def reading(self, axis, frame, coord, *, seconds=None):
        channel = self.maps[axis]
        row, value = self._sample_value(channel, frame, coord)
        reading = f"{value:.4g}" if np.isfinite(value) else "unavailable"
        unit = "°" if axis == "rotation" else " px"
        return f"Frame {frame + channel.first_native:,} · {duration_text(channel.times[row])} · {coord:.1f}{unit} · brightness {reading}"

    def paint_header(self, painter, rect):
        title = {"rotation": "Angle (°) · clockwise ↗", "x": "X (px) · right +", "y": "Y (px) · down +"}
        axes = "X / Y (px)" if len(self.maps) > 1 else title[next(iter(self.maps))]
        legend = "Brightness   low → high"
        self._header(
            painter,
            rect,
            axes,
            legend,
            [(i / 255.0, QColor(*map(int, self.log_lut[i]))) for i in range(0, 256, 17)],
        )

    def _header(self, painter, rect, title, legend, stops):
        metrics = painter.fontMetrics()
        title_width = metrics.horizontalAdvance(title)
        label_width = metrics.horizontalAdvance(legend)
        painter.setPen(QColor("#d5d8e2"))
        painter.drawText(QRectF(rect.left(), 0, rect.width(), 21), Qt.AlignLeft | Qt.AlignVCenter, title)
        bar = min(75, max(27, int(rect.width() * 0.14)))
        if rect.width() >= title_width + label_width + bar + 14:
            painter.drawText(
                QRectF(rect.right() - bar - label_width - 8, 0, label_width + 2, 21),
                Qt.AlignRight | Qt.AlignVCenter,
                legend,
            )
        if rect.width() >= title_width + bar + 7:
            gradient = QLinearGradient(rect.right() - bar, 0, rect.right(), 0)
            for pos, color in stops:
                gradient.setColorAt(pos, color)
            painter.fillRect(QRectF(rect.right() - bar, 8, bar, 6), gradient)

    def mouseReleaseEvent(self, event):
        if self._pan_start is not None and self._pan_start[0] == event.button():
            self._pan_to(event.position().x())
            click = not self._dragging and event.button() == Qt.LeftButton
            self._pan_start = None
            self._dragging = False
            self._restore_cursor()
            if click and self.plot_rect().contains(event.position()):
                p = self._point(event.position().x(), event.position().y())
                if p is not None:
                    self.seekFrame.emit(p[0])
            event.accept()
            return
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


class DirectionChart(AngularChart):
    """Local streak directions in capture-time coordinates."""

    def __init__(self, parent=None, *, time_view=None):
        super().__init__(parent, time_view=time_view)
        self.streaks = {}
        self.scale = 0.0
        self.setAccessibleName("Streak direction chart")
        self._empty_text = "Analyze a frame range to see streak directions."
        self.legend_hint = (
            "Cyan is negative and orange is positive. Hue shows apparent speed. "
            "Brighter strokes have stronger local support. Weak matches fade into the background. "
            "Gray marks near-zero motion. Violet marks opposing lines in the same display pixel. "
            "Dark areas have no clear streak."
        )
        self.setToolTip(self.legend_hint)

    def mouseMoveEvent(self, event):
        if self._pan_start is None and not self.plot_rect().contains(event.position()):
            self.setToolTip(self.legend_hint)
            return
        super().mouseMoveEvent(event)

    def set_maps(self, maps, streaks=None):
        self.streaks = dict(streaks or {})
        self.scale = max((s.scale for s in self.streaks.values()), default=0.0)
        super().set_maps(maps)

    def channel_image(self, axis, width, lo, hi, height):
        channel = self.maps[axis]
        rgb = streak_raster(channel, self.streaks.get(axis), width, height, lo, hi, self.scale)
        if len(self.gaps):
            centers = lo + (np.arange(width) + 0.5) * (hi - lo) / width
            gap = np.searchsorted(self.gaps[:, 0], centers, side="right") - 1
            missing = (gap >= 0) & (centers < self.gaps[gap, 1])
            rgb[:, missing] = (47, 55, 68)
        return QImage(rgb.data, width, height, rgb.strides[0], QImage.Format_RGB888).copy()

    def paint_header(self, painter, rect):
        axis = next(iter(self.maps))
        if len(self.maps) > 1:
            neg, pos = "Left / up", "Right / down"
        else:
            neg, pos = {"rotation": ("CCW", "CW"), "x": ("Left", "Right"), "y": ("Up", "Down")}[axis]
        painter.setPen(QColor("#d5d8e2"))
        title = (
            "X / Y (px)"
            if len(self.maps) > 1
            else {"rotation": "Angle (°)", "x": "X (px)", "y": "Y (px)"}[axis]
        )
        painter.drawText(QRectF(rect.left(), 0, rect.width(), 21), Qt.AlignLeft | Qt.AlignVCenter, title)
        fm = painter.fontMetrics()
        nw, pw = fm.horizontalAdvance(neg), fm.horizontalAdvance(pos)
        room = rect.width() - fm.horizontalAdvance(title) - nw - pw - 18
        if room < 25:
            return
        bar = min(75.0, room)
        end = rect.right() - pw - 5
        gradient = QLinearGradient(end - bar, 0, end, 0)
        for frac, color in ((0, NEGATIVE), (0.5, STILL), (1, POSITIVE)):
            gradient.setColorAt(frac, QColor(*map(int, color)))
        painter.fillRect(QRectF(end - bar, 8, bar, 6), gradient)
        painter.setPen(QColor(*map(int, NEGATIVE)))
        painter.drawText(QRectF(end - bar - nw - 6, 0, nw + 2, 21), Qt.AlignRight | Qt.AlignVCenter, neg)
        painter.setPen(QColor(*map(int, POSITIVE)))
        painter.drawText(QRectF(end + 4, 0, pw + 2, 21), Qt.AlignRight | Qt.AlignVCenter, pos)
        unit = "rev/s" if axis == "rotation" else "px/s"
        limit = f"±{self.scale:.3g} {unit}" if self.scale else ""
        if room - bar > fm.horizontalAdvance(limit) + 15:
            painter.setPen(QColor("#9fa6b4"))
            painter.drawText(
                QRectF(
                    end - bar - nw - 14 - fm.horizontalAdvance(limit),
                    0,
                    fm.horizontalAdvance(limit) + 2,
                    21,
                ),
                Qt.AlignCenter,
                limit,
            )

        x = rect.left() + fm.horizontalAdvance(title) + 17
        key_end = end - bar - nw - 24 - fm.horizontalAdvance(limit)
        support_label = "Trace support"
        ramp_width = 26
        support_width = fm.horizontalAdvance(support_label)
        if x + support_width + ramp_width + 9 < key_end:
            painter.setPen(QColor("#bac0ce"))
            painter.drawText(
                QRectF(x, 0, support_width + 1, 21), Qt.AlignLeft | Qt.AlignVCenter, support_label
            )
            x += support_width + 6
            gradient = QLinearGradient(x, 0, x + ramp_width, 0)
            gradient.setColorAt(0.0, DARK)
            gradient.setColorAt(1.0, QColor(*map(int, STILL)))
            painter.fillRect(QRectF(x, 8, ramp_width, 5), gradient)
            x += ramp_width + 12
        for label, color in (
            ("Near zero", QColor(*map(int, STILL))),
            ("Opposing", QColor(*map(int, MIXED))),
            ("No trace", QColor("#5c606b")),
        ):
            label_width = fm.horizontalAdvance(label)
            if x + label_width + 11 > key_end:
                break
            painter.setPen(QPen(color, 1))
            if label == "No trace":
                painter.fillRect(QRectF(x, 7, 6, 6), DARK)
                painter.drawRect(QRectF(x, 7, 6, 6))
            else:
                painter.fillRect(QRectF(x, 7, 6, 6), color)
            painter.setPen(QColor("#bac0ce"))
            painter.drawText(QRectF(x + 10, 0, label_width + 1, 21), Qt.AlignLeft | Qt.AlignVCenter, label)
            x += label_width + 22

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.result is not None and not any(len(s.rows) for s in self.streaks.values()):
            painter = QPainter(self)
            painter.setPen(QColor("#c6c9d4"))
            painter.drawText(self.plot_rect(), Qt.AlignCenter, "No coherent brightness streaks")

    def reading(self, axis, frame, coord, *, seconds=None):
        track = self.streaks.get(axis)
        channel = self.maps[axis]
        row = int(np.searchsorted(channel.indices, frame))
        label = f"Frame {frame + channel.first_native:,} · {duration_text(channel.times[row])}"
        if track is not None and len(track.rows):
            a, b = np.searchsorted(track.rows, [max(0, row - 1), row + 1])
            if b > a:
                t = channel.times[row] if seconds is None else seconds
                rows = track.rows[a:b]
                fraction = (t - channel.times[rows]) / (channel.times[rows + 1] - channel.times[rows])
                centers = track.starts[a:b] + fraction * track.deltas[a:b]
                if axis == "rotation":
                    bins = channel.intensity.shape[1]
                    distance = abs((centers + 0.5 - coord * bins / 360 + bins / 2) % bins - bins / 2)
                else:
                    spacing = (
                        channel.coordinates[1] - channel.coordinates[0]
                        if len(channel.coordinates) > 1
                        else 1.0
                    )
                    distance = abs(centers - (coord - channel.coordinates[0]) / spacing)
                # Only hit-test the portion drawn at the pointer time. A steep
                # stroke can be many bins away from either frame's center.
                distance = np.where((fraction >= 0) & (fraction <= 1), distance, np.inf)
                best = int(distance.argmin())
                if distance[best] <= max(
                    1.25, 3.5 * channel.intensity.shape[1] / self.lane_rect(axis).height()
                ):
                    speed = track.rates[a + best]
                    name = {"rotation": ("CCW", "CW"), "x": ("left", "right"), "y": ("up", "down")}[axis]
                    direction = name[0] if speed < 0 else name[1] if speed > 0 else "still"
                    unit = "rev/s" if axis == "rotation" else "px/s"
                    score = track.confidence[a + best]
                    support = "strong" if score >= 0.75 else "moderate" if score >= 0.4 else "weak"
                    return f"{label} · {direction} · apparent slope {speed:+.3g} {unit} · {support} trace support"
        return label + " · No clear streak here"
