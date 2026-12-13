"""Interactive orthographic view of a DIC stereo calibration in millimeters."""

from math import cos, sin, radians

import numpy as np
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF, QRadialGradient
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget

_INK = "#e7edf8"
_DIM = "#94a4bb"
_GOLD = "#ffcf7b"
_COLORS = ("#67ebc3", "#c299ff")
_Z = np.array([0.0, 0.0, 1.0])


def _unit(v):
    length = np.linalg.norm(v)
    if not np.isfinite(length) or length < 1e-9:
        raise ValueError("Missing camera baseline or vertical direction.")
    return v / length


def _color(name, opacity):
    color = QColor(name)
    color.setAlpha(opacity)
    return color


class RigView(QWidget):
    """Call set_geometry with the bridge's arrays. Board pose indices are zero-based."""

    poseChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("dicRigPanel")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setStyleSheet("QWidget#dicRigPanel { background: #101216; }")
        self.pose = 0
        self.scene = _Scene(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self.scene, 1)
        row = QHBoxLayout()
        row.setSpacing(5)
        layout.addLayout(row)
        self.home = QPushButton("Reset")
        self.home.setToolTip(
            "Restore the original rig view and tee target where available. Double-click to reset."
        )
        self.home.clicked.connect(self.reset_view)
        self.top = QPushButton("Top")
        self.top.setToolTip("Look down on the camera baseline and target.")
        self.top.clicked.connect(lambda: self.scene.orient("top"))
        self.focus = QPushButton("Board")
        self.focus.setToolTip("Fit the selected checkerboard to the view.")
        self.focus.clicked.connect(lambda: self.scene.orient("board"))
        self.all_poses = QPushButton("All poses")
        self.all_poses.setToolTip("Outline the other recorded checkerboard positions.")
        self.all_poses.setCheckable(True)
        self.all_poses.toggled.connect(self._all_changed)
        self.previous, self.next = QPushButton("‹"), QPushButton("›")
        for btn, text in [(self.previous, "Previous board pose"), (self.next, "Next board pose")]:
            btn.setProperty("analysisStep", True)
            btn.setToolTip(text)
            btn.setAccessibleName(text)
        self.previous.clicked.connect(lambda: self.set_pose(self.pose - 1))
        self.next.clicked.connect(lambda: self.set_pose(self.pose + 1))
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setToolTip("Select a calibration pose and aim the guides at its center.")
        self.slider.setAccessibleName("Checkerboard pose")
        self.slider.valueChanged.connect(self.set_pose)
        self.counter = QLabel()
        self.counter.setAlignment(Qt.AlignCenter)
        self.counter.setStyleSheet("color: #b6c6dd; padding: 0 4px;")
        for widget in (
            self.home,
            self.top,
            self.focus,
            self.all_poses,
            self.previous,
            self.slider,
            self.next,
            self.counter,
        ):
            if isinstance(widget, QPushButton):
                widget.setAutoDefault(False)
            row.addWidget(widget, 1 if widget == self.slider else 0)
        self.setEnabled(False)

    def set_geometry(self, data):
        self.scene.load(data)
        self.setEnabled(True)
        n = len(self.scene.boards)
        self.slider.blockSignals(True)
        self.slider.setRange(0, max(n - 1, 0))
        self.slider.blockSignals(False)
        for widget in (self.focus, self.all_poses, self.previous, self.slider, self.next):
            widget.setVisible(bool(n))
        self.all_poses.setEnabled(n > 1)
        self.set_pose(10 if self.scene.tee is not None and n >= 11 else 0)
        self.reset_view()

    def set_pose(self, index):
        n = len(self.scene.boards)
        self.pose = max(0, min(int(index), n - 1))
        self.slider.blockSignals(True)
        self.slider.setValue(self.pose)
        self.slider.blockSignals(False)
        self.previous.setEnabled(self.pose > 0)
        self.next.setEnabled(self.pose < n - 1)
        self.counter.setText(f"Pose {self.pose + 1} / {n}" if n else "No checkerboards")
        self.scene.pose = self.pose
        if n:
            self.scene.aim_tee = False
        self.scene.update()
        self.poseChanged.emit(self.pose)

    def reset_view(self):
        self.all_poses.setChecked(False)
        self.scene.orient("reset")

    def _all_changed(self, enabled):
        self.scene.show_all = enabled
        if enabled:
            self.scene.aim_tee = False
        self.scene.update()


class _Scene(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setMinimumSize(320, 220)
        self.pan_mode = False
        self.setCursor(Qt.OpenHandCursor)
        self.setToolTip("Drag to orbit · Scroll to zoom · Right-drag to pan · Double-click to reset")
        self.cameras = None
        self.boards = []
        self.anchor = None
        self.show_all = False
        self.aim_tee = False
        self.pose = 0

    def load(self, data):
        cameras = np.array(data["cameras"], float).reshape(2, 3)
        rotations = np.asarray(data["rotation"], float).reshape(3, 3, 2)
        boards = np.asarray(data.get("boards", []), float).reshape(4, 3, -1).transpose(2, 0, 1)
        if not all(
            np.isfinite(x).all() and np.max(np.abs(x), initial=0) < 1e8 for x in (cameras, rotations, boards)
        ):
            raise ValueError("Check the stereo calibration. Invalid camera or board position.")
        if len(boards):
            self.cols, self.rows = map(int, np.asarray(data["boardSquares"]).reshape(2))
            if not (1 <= self.cols <= 500 and 1 <= self.rows <= 500 and self.cols * self.rows <= 10000):
                raise ValueError("Unsupported calibration board size.")
        # Reorient all objects together, preserving distances and angles.
        # General calibrations have no gravity reference. Their "up" is camera 1 image up.
        up = _unit(np.array(data.get("up", [0, -1, 0]), float).reshape(3))
        side = cameras[0] - cameras[1]
        side = _unit(side)
        if "up" in data:
            up = _unit(up - side * np.dot(up, side))
        elif np.linalg.norm(np.cross(side, up)) < 0.1:
            side = np.array([1.0, 0.0, 0.0])
        forward = _unit(np.cross(up, side))
        basis = np.stack([np.cross(forward, up), forward, up], axis=1)
        center = cameras.mean(axis=0)
        self.baseline = float(np.linalg.norm(cameras[0] - cameras[1]))
        self.error = float(np.asarray(data["calibrationError"]).item())
        if not np.isfinite(self.error) or self.error < 0:
            raise ValueError("Invalid stereo calibration error.")
        self.boards = (boards - center) @ basis
        self.rotations = rotations.transpose(2, 1, 0) @ basis
        self.cameras = (cameras - center) @ basis
        self.tee = None
        if "tee" in data and "up" in data:
            self.tee = (np.array(data["tee"], float).reshape(3) - center) @ basis
            self.radius = float(np.asarray(data.get("ballRadius", 0)).item())
            self.floor = (
                float(np.asarray(data["groundZ"]).item()) - center @ up if "groundZ" in data else self.tee[2]
            )
            if not np.all(np.isfinite([*self.tee, self.radius, self.floor])) or self.radius < 0:
                raise ValueError("Invalid tee display geometry.")
            self.tilt = np.degrees(np.arcsin(np.clip(-self.rotations[:, 2, 2], -1, 1))).mean()
        pts = [self.cameras, self.boards.reshape(-1, 3)]
        if self.tee is not None:
            pts.extend([self.tee, [*self.tee[:2], self.floor]])
        self.extent = np.vstack(pts)
        self.length = np.linalg.norm(np.ptp(self.extent, axis=0))
        self.orient("reset")

    def orient(self, mode):
        self.zoom = 1.0
        self.pan = np.zeros(2)
        self.focus = mode == "board"
        if self.focus:
            self.aim_tee = False
            self.yaw, self.pitch = 0.0, 39.0 if self.tee is not None else 10.0
        elif mode == "top":
            self.yaw, self.pitch = 0.0, 90.0
        else:
            self.aim_tee = self.tee is not None
            self.yaw, self.pitch = (0.0, 16.0) if self.aim_tee else (-32.0, 36.0)
        self.update()

    def mousePressEvent(self, event):
        if self.cameras is not None and event.button() in (Qt.LeftButton, Qt.RightButton, Qt.MiddleButton):
            self.pan_mode = event.button() != Qt.LeftButton or bool(event.modifiers() & Qt.ShiftModifier)
            self.anchor = event.position()
            self.setCursor(Qt.ClosedHandCursor)

    def mouseReleaseEvent(self, event):
        self.anchor = None
        self.setCursor(Qt.OpenHandCursor)

    def mouseDoubleClickEvent(self, event):
        if self.cameras is not None:
            self.parent().reset_view()

    def mouseMoveEvent(self, event):
        if self.anchor is not None:
            delta = event.position() - self.anchor
            self.anchor = event.position()
            if self.pan_mode:
                self.pan += [delta.x(), delta.y()]
            else:
                self.yaw = (self.yaw - delta.x() * 0.45) % 360.0
                self.pitch = np.clip(self.pitch + delta.y() * 0.45, -90.0, 90.0)
            self.update()

    def wheelEvent(self, event):
        if self.cameras is None:
            return
        delta = event.angleDelta().y() or event.pixelDelta().y()
        self._magnify(event.position(), np.exp(np.clip(delta / 650, -1, 1)))
        event.accept()

    def event(self, event):
        if (
            event.type() == QEvent.NativeGesture
            and event.gestureType() == Qt.ZoomNativeGesture
            and self.cameras is not None
        ):
            self._magnify(event.position(), 1 + event.value())
            return True
        return super().event(event)

    def _magnify(self, pos, amount):
        zoom = np.clip(self.zoom * amount, 0.35, 20)
        cursor = np.array(pos.toTuple()) - [self.width() / 2, self.height() / 2]
        self.pan = cursor + (self.pan - cursor) * (zoom / self.zoom)
        self.zoom = zoom
        self.update()

    def _projection(self):
        y, p = radians(self.yaw), radians(self.pitch)
        self.proj = np.array(
            [
                [cos(y), sin(y), 0.0],
                [sin(y) * sin(p), -cos(y) * sin(p), -cos(p)],
                [sin(y) * cos(p), -cos(y) * cos(p), sin(p)],
            ]
        ).T
        if self.focus:
            span = self.boards.reshape(-1, 3) if self.show_all else self.boards[self.pose]
        else:
            span = self.extent
        xy = span @ self.proj[:, :2]
        dx, dy = np.maximum(1e-6, np.ptp(xy, axis=0))
        w, h = (100, 134) if self.focus else (214, 162)
        self.scale = self.zoom * min((self.width() - w) / dx, (self.height() - h) / dy)
        self.offset = (
            [self.width() / 2, self.height() / 2]
            + self.pan
            - (xy.max(axis=0) + xy.min(axis=0)) * (0.5 * self.scale)
        )

    def _xy(self, pts):
        return pts @ self.proj[:, :2] * self.scale + self.offset

    def _tag(self, p, xy, text, color, align=0):
        width = p.fontMetrics().horizontalAdvance(text) + 14
        x, y = xy
        rect = QRectF(x - width * (1 - align) / 2, y - 10, width, 20)
        p.fillRect(rect, QColor(12, 16, 23, 218))
        p.setPen(QColor(color))
        p.drawText(rect, Qt.AlignCenter, text)

    def _wire(self, p, points, color, width=1.0, dashed=False):
        points = self._xy(points)
        p.setPen(QPen(QColor(color), width, Qt.DashLine if dashed else Qt.SolidLine))
        p.drawLine(QPointF(*points[0]), QPointF(*points[1]))

    def _grid(self, p):
        # Golf only. The plane estimate is a visual aid, never an input to triangulation.
        for i in range(-6, 7):
            col = "#233544" if i == 0 else "#192531"
            x, y = i * 100, 600 + i * 100
            self._wire(p, [[x, 0, self.floor], [x, 1200, self.floor]], col)
            self._wire(p, [[-600, y, self.floor], [600, y, self.floor]], col)

    def _camera(self, p, index):
        tint = _COLORS[index]
        rotation, center = self.rotations[index], self.cameras[index]
        # Glyph size is schematic. Optical center and orientation use the stereo solve.
        size = np.clip(0.055 * self.length * self.scale, 26.0, 64.0) / self.scale

        def transform(shape):
            return np.asarray(shape) @ rotation * size + center

        rect = np.array([[-0.52, -0.39], [0.52, -0.39], [0.52, 0.39], [-0.52, 0.39]])
        angle = np.arange(12) * np.pi / 6
        circle = np.stack([np.cos(angle), np.sin(angle)], axis=1)

        def ring(coords, z):
            return transform(np.column_stack([coords, np.full(len(coords), z)]))

        # A small illuminated lens cone depicts the optical axis. Its outline is
        # schematic, not a sensor field-of-view calculation.
        lip = ring(rect * 0.64, 0.6)
        far = ring(rect * 0.9, 1.36)
        p.setPen(QPen(_color(tint, 125), 0.85))
        p.setBrush(_color(tint, 16))
        for i in range(4):
            p.drawPolygon(
                QPolygonF([QPointF(*q) for q in self._xy([lip[i - 1], lip[i], far[i], far[i - 1]])])
            )
        # Depth-sort planar faces of the camera housing and lens barrel for orbiting.
        faces = []
        for coords, z1, z2, body in [
            (rect, -0.75, 0, True),
            (circle * 0.31, 0, 0.48, False),
            (circle * 0.35, 0.43, 0.55, False),
        ]:
            lo, hi = ring(coords, z1), ring(coords, z2)
            faces.extend([(lo, 0.26), (hi, 0.15)])
            for i in range(len(coords)):
                face = np.stack([lo[i - 1], lo[i], hi[i], hi[i - 1]])
                faces.append(
                    (face, (0.23 + 0.09 * (i % 3)) if body else 0.18 + 0.14 * abs(cos(i * np.pi / 6)))
                )
        for face, factor in sorted(faces, key=lambda item: item[0].mean(axis=0) @ self.proj[:, 2]):
            p.setPen(QPen(_color(tint, 145), 0.7))
            p.setBrush(QColor(tint).darker(int(100 / factor)))
            p.drawPolygon(QPolygonF([QPointF(*v) for v in self._xy(face)]))
        p.setBrush(Qt.NoBrush)

    def _board(self, p):
        if self.show_all:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#5d6d8e"), 0.9))
            for i, quad in enumerate(self.boards):
                if i != self.pose:
                    p.drawPolygon(QPolygonF([QPointF(*q) for q in self._xy(quad)]))
        corners = self._xy(self.boards[self.pose])
        a, b, _, d = corners
        u, v = (b - a) / self.cols, (d - a) / self.rows
        polygon = QPolygonF([QPointF(*q) for q in corners])
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#e6e6ec"))
        p.drawPolygon(polygon)
        p.setBrush(QColor("#171d28"))
        for j in range(self.rows):
            for i in range(j % 2, self.cols, 2):
                origin = a + i * u + j * v
                p.drawPolygon(
                    QPolygonF([QPointF(*q) for q in (origin, origin + u, origin + u + v, origin + v)])
                )
        p.setPen(QPen(QColor(_GOLD), 1.5))
        p.setBrush(Qt.NoBrush)
        p.drawPolygon(polygon)

    def _draw_tee(self, p):
        q = self._xy(self.tee)
        self._wire(p, [self.tee, [*self.tee[:2], self.floor]], _GOLD, 2.0)
        if self.radius:
            xy = self._xy(self.tee + self.radius * _Z)
            radius = self.radius * self.scale
            grad = QRadialGradient(QPointF(*(xy - radius * 0.3)), radius * 1.35)
            grad.setColorAt(0, QColor("#f2f8ff"))
            grad.setColorAt(1, QColor("#62768e"))
            p.setBrush(grad)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(*xy), radius, radius)
        p.setPen(QPen(_color(_GOLD, 140), 1))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(*q), 8, 8)
        p.setBrush(QColor(_GOLD))
        p.drawEllipse(QPointF(*q), 3, 3)
        self._tag(p, q + [14, 0], "Tee top · est.", _GOLD, 1)

    def _draw(self, p):
        self._projection()
        if self.tee is not None:
            self._grid(p)
        if not self.focus:
            if self.tee is not None:
                self._wire(p, self.cameras, "#38465e", 5.0)
            self._wire(p, self.cameras, "#869bb6", 1.4 if self.tee is not None else 1.0)
        target = None
        if self.aim_tee:
            target = self.tee
        elif len(self.boards):
            target = self.boards[self.pose].mean(axis=0)
        if target is not None and not self.focus:
            for i, camera in enumerate(self.cameras):
                self._wire(p, [camera, target], _color(_COLORS[i], 156), 1.2, True)
        if self.focus:
            self._board(p)
            return
        front = target is None or (target - self.cameras.mean(axis=0)) @ self.proj[:, 2] > 0
        for layer in [0, 1] if front else [1, 0]:
            if layer == 0:
                for i in np.argsort(self.cameras @ self.proj[:, 2]):
                    self._camera(p, i)
            elif self.aim_tee:
                self._draw_tee(p)
            elif target is not None:
                self._board(p)
        camera_xy = self._xy(self.cameras)
        for i, q in enumerate(camera_xy):
            sign = 1 if (camera_xy[0, 0] >= camera_xy[1, 0]) == (i == 0) else -1
            shift = np.clip(0.055 * self.length * self.scale, 26.0, 64.0) * 0.9
            self._tag(p, q + [shift * sign, 0], f"CAM {i + 1}", _COLORS[i], sign)

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            p.fillRect(self.rect(), QColor("#0c1017"))
            if self.cameras is None:
                return
            p.setRenderHint(QPainter.Antialiasing)
            font = QFont("Menlo")
            font.setPixelSize(12)
            p.setFont(font)
            p.save()
            p.setClipRect(0, 28, self.width(), self.height() - 56)
            self._draw(p)
            p.restore()
            if self.aim_tee or len(self.boards):
                target = self.tee if self.aim_tee else self.boards[self.pose].mean(axis=0)
                distances = np.linalg.norm(self.cameras - target, axis=1)
                p.setPen(QColor(_DIM))
                p.drawText(
                    QRectF(0, 0, self.width(), 28),
                    Qt.AlignCenter,
                    "TO TEE  /  EST." if self.aim_tee else "TO BOARD CENTER",
                )
                for i, side in enumerate((Qt.AlignRight, Qt.AlignLeft)):
                    p.setPen(QColor(_COLORS[i]))
                    p.drawText(
                        QRectF(13, 0, self.width() - 26, 28),
                        side | Qt.AlignVCenter,
                        f"CAM {i + 1}   {distances[i]:.1f} mm",
                    )
            else:
                p.setPen(QColor(_INK))
                p.drawText(13, 19, f"BASELINE   {self.baseline:.1f} mm")
            p.setPen(QColor(_DIM))
            font.setPixelSize(11)
            p.setFont(font)
            if self.tee is not None:
                hint = f"Level bar  /  {self.tilt:.0f}° down (est.)  /  100 mm grid"
            else:
                hint = "Camera 1 coordinates"
            p.drawText(13, self.height() - 10, hint)
            if self.width() >= 535:
                p.drawText(
                    QRectF(6, self.height() - 28, self.width() - 19, 28),
                    Qt.AlignRight | Qt.AlignVCenter,
                    "Drag to orbit  /  Scroll to zoom",
                )
        finally:
            p.end()
