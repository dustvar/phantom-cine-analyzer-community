"""Phantom-style transport for the source video in Angular Motion."""

from time import monotonic

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QLineEdit,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


from playback_icons import create_playback_icon


class AngularTransport(QWidget):
    seekRequested = Signal(int)

    def __init__(self, parent=None, *, preview_busy=lambda: False):
        super().__init__(parent)
        self.preview_busy = preview_busy
        self.position = 0
        self.count = 0
        self.native_first = 0
        self.speed = 0
        self.anchor = 0
        self.started = 0.0
        self.buttons = {}
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.timeout.connect(self._tick)
        self.setAccessibleName("Source video playback")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        seek_row = QHBoxLayout()
        seek_row.setSpacing(4)
        first = self._button("first", "First frame (Home)", lambda: self._manual(0))
        first.setIcon(create_playback_icon("first"))
        last = self._button(
            "last", "Last frame (End)", lambda: self._manual(self.count - 1)
        )
        last.setIcon(create_playback_icon("last"))
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setAccessibleName("Seek source frame")
        self.slider.sliderPressed.connect(self.pause)
        self.slider.valueChanged.connect(self._manual)
        seek_row.addWidget(first)
        seek_row.addWidget(self.slider, 1)
        seek_row.addWidget(last)
        layout.addLayout(seek_row)

        controls = QHBoxLayout()
        controls.setSpacing(2)
        actions = (
            ("fast_reverse", "Fast reverse · 4× (Shift+J)", lambda: self.play(-4)),
            (
                "previous_frame",
                "Previous frame (Left)",
                lambda: self._manual(self.position - 1),
            ),
            ("reverse", "Play in reverse (J)", lambda: self.play(-1)),
            ("pause", "Pause (Space)", self.pause),
            ("forward", "Play forward (L)", lambda: self.play(1)),
            (
                "next_frame",
                "Next frame (Right)",
                lambda: self._manual(self.position + 1),
            ),
            ("fast_forward", "Fast forward · 4× (Shift+L)", lambda: self.play(4)),
        )
        for name, tip, action in actions:
            button = self._button(name, tip, action)
            button.setIcon(create_playback_icon(name))
            button.setCheckable(name not in ("previous_frame", "next_frame"))
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            controls.addWidget(button, 1)
        layout.addLayout(controls)

        values = QHBoxLayout()
        values.setSpacing(4)
        self.frame = QSpinBox()
        self.frame.setPrefix("Frame ")
        self.frame.setAccessibleName("Native source frame")
        self.frame.setToolTip("Go to this camera frame number.")
        self.frame.setKeyboardTracking(False)
        self.frame.valueChanged.connect(
            lambda native: self._manual(native - self.native_first)
        )
        self.fps = QDoubleSpinBox()
        self.fps.setRange(0.1, 1000.0)
        self.fps.setDecimals(1)
        self.fps.setValue(30.0)
        self.fps.setSuffix(" fps")
        self.fps.setAccessibleName("Playback frame rate")
        self.fps.setToolTip(
            "Playback speed in source frames per second. Fast playback uses 4× this rate."
        )
        self.fps.setKeyboardTracking(False)
        self.fps.valueChanged.connect(self._restart_clock)
        values.addWidget(self.frame, 3)
        values.addWidget(self.fps, 2)
        layout.addLayout(values)
        self.pause()
        self.setEnabled(False)

    def _button(self, name, tip, action):
        button = QToolButton(self)
        button.setObjectName("pcc_transport_button")
        button.setAccessibleName(tip)
        button.setToolTip(tip)
        button.setIconSize(QSize(18, 18))
        button.clicked.connect(lambda _checked=False: action())
        self.buttons[name] = button
        return button

    def sync(self, position, count, first_native):
        """Update native labels and bounds without issuing a new frame request."""
        count = max(0, int(count))
        if count != self.count or first_native != self.native_first:
            self.pause()
        self.count = count
        self.native_first = int(first_native)
        position = max(0, min(int(position), count - 1))
        # A chart seek during playback becomes the new clock origin. Decoder
        # acknowledgements for frames this transport requested keep the clock.
        jumped = position != self.position
        self.position = position
        if self.speed and jumped:
            self._restart_clock()
        with QSignalBlocker(self.slider), QSignalBlocker(self.frame):
            self.slider.setRange(0, max(0, count - 1))
            self.slider.setValue(position)
            self.frame.setRange(
                self.native_first, self.native_first + max(0, count - 1)
            )
            self.frame.setValue(self.native_first + position)

    def _request(self, index):
        index = max(0, min(self.count - 1, int(index)))
        if self.count and index != self.position:
            self.position = index
            self.seekRequested.emit(index)

    def _manual(self, index):
        self.pause()
        self._request(index)

    def play(self, speed=1):
        if self.count < 2 or speed not in (-4, -1, 1, 4):
            return
        if speed > 0 and self.position == self.count - 1:
            self._request(0)
        elif speed < 0 and self.position == 0:
            self._request(self.count - 1)
        self.speed = speed
        self._restart_clock()
        self._show_speed()

    def pause(self):
        self.speed = 0
        self.timer.stop()
        self._show_speed()

    def _restart_clock(self, *_):
        self.anchor = self.position
        self.started = monotonic()
        if self.speed:
            # Bound paint/dispatch frequency. _tick consults elapsed time,
            # which keeps the requested rate independent of timer resolution.
            self.timer.start(
                max(8, min(50, round(1000 / (abs(self.speed) * self.fps.value()))))
            )

    def _show_speed(self):
        for speed, name in (
            (-4, "fast_reverse"),
            (-1, "reverse"),
            (0, "pause"),
            (1, "forward"),
            (4, "fast_forward"),
        ):
            self.buttons[name].setChecked(self.speed == speed)

    def _tick(self):
        if not self.speed or self.preview_busy():
            return
        steps = int(
            (monotonic() - self.started) * self.fps.value() * abs(self.speed) + 1.0e-9
        )
        target = self.anchor + (steps if self.speed > 0 else -steps)
        self._request(target)
        if (self.speed > 0 and target >= self.count - 1) or (
            self.speed < 0 and target <= 0
        ):
            self.pause()

    def showEvent(self, event):
        super().showEvent(event)
        QApplication.instance().installEventFilter(self)

    def hideEvent(self, event):
        self.pause()
        QApplication.instance().removeEventFilter(self)
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if (
            event.type() != QEvent.KeyPress
            or not self.isEnabled()
            or not self.isVisible()
        ):
            return False
        if (
            not isinstance(watched, QWidget)
            or watched.window() != self.window()
            or QApplication.activePopupWidget()
        ):
            return False
        if isinstance(watched, (QLineEdit, QAbstractSpinBox, QComboBox)):
            return False
        key, modifiers = event.key(), event.modifiers()
        if modifiers == Qt.ShiftModifier and key in (Qt.Key_J, Qt.Key_L):
            self.play(-4 if key == Qt.Key_J else 4)
        elif modifiers != Qt.NoModifier:
            return False
        elif key == Qt.Key_Space:
            if isinstance(watched, QCheckBox):
                return False
            if not event.isAutoRepeat():
                self.pause() if self.speed else self.play(1)
        elif key in (Qt.Key_J, Qt.Key_L):
            self.play(-1 if key == Qt.Key_J else 1)
        elif key in (Qt.Key_Left, Qt.Key_Right):
            # Arrow keys on a chart navigator or another field have their own meaning.
            if watched.focusPolicy() != Qt.NoFocus and not self.isAncestorOf(watched):
                return False
            self._manual(self.position + (1 if key == Qt.Key_Right else -1))
        elif key in (Qt.Key_Home, Qt.Key_End):
            self._manual(0 if key == Qt.Key_Home else self.count - 1)
        else:
            return False
        event.accept()
        return True
