"""Angular Motion's two aligned columns and full-width time navigators."""
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import QSplitter, QVBoxLayout, QWidget


class MotionPanes(QSplitter):
    def __init__(self):
        super().__init__(Qt.Vertical)
        self.setChildrenCollapsible(False)
        self.upper = QSplitter(Qt.Horizontal)
        self.lower = QSplitter(Qt.Horizontal)
        self.band = QWidget()
        self.bars = QVBoxLayout(self.band)
        self.bars.setContentsMargins(0, 0, 0, 0)
        self.bars.setSpacing(0)
        self.addWidget(self.upper)
        self.addWidget(self.band)
        self.addWidget(self.lower)

        self.preview, self.brightness = self._columns(self.upper)
        self.playback, self.direction = self._columns(self.lower)
        self._source_fraction = 0.25
        self._align_timer = QTimer(self)
        self._align_timer.setSingleShot(True)
        self._align_timer.timeout.connect(self._align_columns)
        for row in (self.upper, self.lower):
            row.splitterMoved.connect(self._column_dragged)
            row.installEventFilter(self)
        self.setStretchFactor(0, 1)
        self.setStretchFactor(2, 1)

    @staticmethod
    def _columns(row):
        row.setChildrenCollapsible(False)
        layouts = []
        for column in range(2):
            pane = QWidget()
            layout = QVBoxLayout(pane)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(5 if column == 0 else 2)
            row.addWidget(pane)
            layouts.append(layout)
        row.setSizes([250, 750])
        return layouts

    def set_navigators(self, brightness_bar, direction_bar):
        self.bars.addWidget(brightness_bar)
        self.bars.addWidget(direction_bar)
        self.band.setFixedHeight(brightness_bar.height() + direction_bar.height())
        self.setSizes([360, self.band.height(), 360])
        self.band.hide()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest, QEvent.Show):
            # Wait until both rows have received their new sizes and minimums.
            self._align_timer.start(0)
        return super().eventFilter(watched, event)

    def _column_dragged(self, position, _index):
        width = sum(self.sender().sizes())
        if width > 0:
            self._source_fraction = position / width
            self._align_columns()

    def _align_columns(self):
        rows = (self.upper, self.lower)
        width = sum(self.upper.sizes())
        if not width or width != sum(self.lower.sizes()):
            return
        # Both chart left edges must coincide, including when playback controls
        # impose a wider minimum than the source preview.
        bounds = [row.getRange(1) for row in rows]
        low = max(bound[0] for bound in bounds)
        high = min(bound[1] for bound in bounds)
        if low > high:
            return
        position = min(high, max(low, round(width * self._source_fraction)))
        sizes = [position, width - position]
        for row in rows:
            if row.sizes() != sizes:
                row.setSizes(sizes)
