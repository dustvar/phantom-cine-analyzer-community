"""Interactive, reference-guided colorization of monochrome footage."""
from concurrent.futures import CancelledError
from copy import deepcopy
from pathlib import Path
import threading
import time

from PySide6.QtCore import QPointF, QRectF, QSize, QSignalBlocker, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QColorDialog, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSlider,
                               QSpinBox, QVBoxLayout, QWidget)

from camera_comparator_ui import ImageView
from colorize_frames import (ColorizeFrames, default_colorize_settings, export_colorized,
                             validate_colorize_settings)
from video_export import ExportCancelled


def choose_reference_color(initial, parent, title):
    dialog = QColorDialog(parent)
    dialog.setOption(QColorDialog.ColorDialogOption.DontUseNativeDialog)
    dialog.setWindowTitle(title)
    dialog.setCurrentColor(initial)
    neutral = QHBoxLayout()
    label = QLabel('Neutral references')
    help_text = 'Black and White keep this area neutral and preserve its recorded highlights and shadows.'
    label.setToolTip(help_text)
    neutral.addWidget(label)
    for name in ('Black', 'White'):
        color = QColor(name)
        swatch = QPixmap(16, 16)
        swatch.fill(QColor('#84919f'))
        p = QPainter(swatch)
        p.fillRect(1, 1, 14, 14, color)
        p.end()
        button = QPushButton(QIcon(swatch), name)
        button.setObjectName(f'colorize_{name.lower()}')
        button.setToolTip(help_text)
        button.setAccessibleName(f'Use {name.lower()}')
        button.setAccessibleDescription(help_text)
        button.setAutoDefault(False)
        button.clicked.connect(lambda _=False, c=color: dialog.setCurrentColor(c))
        button.clicked.connect(dialog.accept)
        neutral.addWidget(button)
    neutral.addStretch(1)
    dialog.layout().insertLayout(0, neutral)
    try:
        return QColor(dialog.currentColor()) if dialog.exec() == QColorDialog.DialogCode.Accepted else QColor()
    finally:
        dialog.deleteLater()


class HintView(ImageView):
    def __init__(self):
        super().__init__()
        self.markers = []
        self.candidate = None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName('Click a pixel to assign its color')
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.message = 'Open footage to place your first color reference.'

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        rect = self.image_rect()
        pos = event.position()
        self.candidate = None
        if self.image and rect.contains(pos):
            x = min(self.image.width()-1, int((pos.x()-rect.x()) * self.image.width() / rect.width()))
            y = min(self.image.height()-1, int((pos.y()-rect.y()) * self.image.height() / rect.height()))
            self.candidate = (x, y)
            if self.window().isActiveWindow():
                self.setFocus(Qt.FocusReason.MouseFocusReason)
        self.update()

    def leaveEvent(self, event):
        self.candidate = None
        self.update()
        super().leaveEvent(event)

    def keyPressEvent(self, event):
        arrows = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0),
                  Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1)}
        if self.image and event.key() in arrows:
            x, y = self.candidate or (self.image.width() // 2, self.image.height() // 2)
            dx, dy = arrows[event.key()]
            self.candidate = (min(max(0, x+dx), self.image.width()-1),
                              min(max(0, y+dy), self.image.height()-1))
            self.update()
        elif self.candidate and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.point_clicked.emit(*self.candidate)
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.image is None or (not self.markers and self.candidate is None):
            return
        rect = self.image_rect()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for pos, color, selected in self.markers:
            if pos is None:
                continue
            center = QPointF(rect.x() + (pos[0]+.5) * rect.width() / self.image.width(),
                             rect.y() + (pos[1]+.5) * rect.height() / self.image.height())
            radius = 8 if selected else 5
            painter.setPen(QPen(Qt.GlobalColor.black, 4))
            painter.drawEllipse(center, radius, radius)
            painter.setPen(QPen(color, 2))
            painter.drawEllipse(center, radius, radius)
            if selected:
                painter.setPen(QPen(Qt.GlobalColor.white, 1))
                painter.drawEllipse(center, radius + 2, radius + 2)
        if self.candidate is not None:
            self._paint_loupe(painter, rect)

    def _paint_loupe(self, painter, rect):
        from tracking_precision import PointPickerOverlay
        x, y = self.candidate
        if x >= self.image.width() or y >= self.image.height():
            return
        position = QPointF(rect.x()+(x+.5)*rect.width()/self.image.width(),
                           rect.y()+(y+.5)*rect.height()/self.image.height())
        lens = 96
        card_width = 152
        left = 6 if position.x() > self.width()/2 else self.width()-card_width-6
        card = QRectF(left, 6, card_width, lens+45)
        painter.fillRect(card, QColor(23, 27, 33, 244))
        painter.setPen(QPen(QColor('#76818f'), 1))
        painter.drawRect(card)
        target = QRectF(card.center().x()-lens/2, 10, lens, lens)
        painter.fillRect(target, QColor('#111318'))
        painter.save()
        painter.setClipRect(target)
        painter.translate(target.center())
        painter.scale(8, 8)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.drawImage(QPointF(-x-.5, -y-.5), self.image)
        painter.restore()
        PointPickerOverlay._crosshair(painter, target.center(), lens/2-3)
        PointPickerOverlay._crosshair(painter, position, 8)
        painter.setPen(QColor('#e2e4eb'))
        painter.drawText(QRectF(left, target.bottom()+2, card_width, 17),
                         Qt.AlignmentFlag.AlignCenter, f'8×   ({x}, {y})')
        painter.drawText(QRectF(left, target.bottom()+19, card_width, 17),
                         Qt.AlignmentFlag.AlignCenter, 'Arrows · Enter to pick')


class PreviewJob(QThread):
    def __init__(self, parent, state, session, generation):
        super().__init__(parent)
        self.state, self.session, self.generation = state, session, generation
        self.cancel = threading.Event()
        self.started = time.monotonic()
        self.result = self.error = None

    def run(self):
        try:
            if self.session is None:
                self.session = ColorizeFrames(self.state['path'], self.state['position'])
            stream = self.session
            stream.cancel = self.cancel
            index = min(self.state['position'], stream.count - 1)
            hints = stream.hints(self.state['hints'])
            original = stream.original(index)
            colored = stream.engine.render(index, hints, self.state['strength'], coverage=self.state['coverage'])
            self.result = (index, original, colored, stream.engine.last_positions)
        except CancelledError:
            pass
        except Exception as error:
            self.error = str(error)


class ColorizeExportJob(QThread):
    progress = Signal(int, int)

    def __init__(self, parent, state, path):
        super().__init__(parent)
        self.state, self.path = state, path
        self.cancel = threading.Event()
        self.error = self.result = None

    def run(self):
        try:
            self.result = export_colorized(self.state, self.path, self.cancel, self.progress.emit)
        except ExportCancelled:
            pass
        except Exception as error:
            self.error = str(error)


class HintList(QListWidget):
    def sizeHint(self):
        return QSize(175, 68)


class ColorizePanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('colorize_workspace')
        self.state = default_colorize_settings()
        self.remembered = {}
        self.generation = 0
        self.session = self.job = self.last_result = self.export_job = None
        self.closing = False
        self.first_native = self.count = 0
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._advance)
        self._build_ui()
        self._restore_controls()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(6)
        top = QHBoxLayout()
        title = QLabel('Colorize')
        title.setObjectName('source_heading')
        top.addWidget(title)
        top.addStretch(1)
        self.source = QComboBox()
        self.source.setAccessibleName('Colorize source')
        self.source.setMinimumContentsLength(12)
        self.source.setMaximumWidth(360)
        self.source.currentIndexChanged.connect(self._source_changed)
        top.addWidget(self.source)
        open_button = QPushButton('Open footage…')
        open_button.clicked.connect(self.browse)
        top.addWidget(open_button)
        root.addLayout(top)

        body = QHBoxLayout()
        self.view = HintView()
        self.view.point_clicked.connect(self._pick)
        body.addWidget(self.view, 1)
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFixedWidth(265)
        side = QWidget()
        layout = QVBoxLayout(side)
        layout.setContentsMargins(2, 0, 3, 0)
        layout.setSpacing(8)
        refs = QGroupBox('Color references')
        r = QVBoxLayout(refs)
        r.setSpacing(6)
        instruction = QLabel('Click a pixel in the image, then choose the color it should have.')
        instruction.setWordWrap(True)
        r.addWidget(instruction)
        self.references = HintList()
        self.references.setAccessibleName('Color references')
        self.references.setMinimumHeight(58)
        self.references.setIconSize(QSize(18, 18))
        self.references.currentRowChanged.connect(self._selection_changed)
        self.references.itemDoubleClicked.connect(self._go_to_hint)
        r.addWidget(self.references, 1)
        actions = QHBoxLayout()
        self.edit = QPushButton('Edit color…')
        self.edit.clicked.connect(self._edit_hint)
        self.remove = QPushButton('Remove')
        self.remove.clicked.connect(self._remove_hint)
        actions.addWidget(self.edit)
        actions.addWidget(self.remove)
        r.addLayout(actions)
        self.strength = QSpinBox()
        self.strength.setRange(0, 100)
        self.strength.setSuffix('%')
        self.strength.setKeyboardTracking(False)
        self.strength.valueChanged.connect(self._strength_changed)
        form = QFormLayout()
        self.strength.setToolTip('Adjust the intensity of the assigned colors.')
        self.coverage = QSlider(Qt.Orientation.Horizontal)
        self.coverage.setAccessibleName('Color coverage')
        self.coverage.setRange(0, 100)
        self.coverage.setPageStep(10)
        coverage_help = ('Lower coverage stays near the sampled tones. Higher coverage extends the '
                         'assigned color across shading and texture inside a detected outline.')
        self.coverage.setToolTip(coverage_help)
        self.coverage.setAccessibleDescription(coverage_help)
        self.coverage.valueChanged.connect(self._coverage_changed)
        self.coverage_value = QLabel()
        self.coverage_value.setMinimumWidth(self.coverage_value.fontMetrics().horizontalAdvance('100%') + 3)
        self.coverage_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        coverage_row = QHBoxLayout()
        coverage_row.setSpacing(5)
        coverage_row.addWidget(self.coverage, 1)
        coverage_row.addWidget(self.coverage_value)
        coverage_label = QLabel('Color coverage')
        coverage_label.setBuddy(self.coverage)
        coverage_label.setToolTip(coverage_help)
        form.addRow(coverage_label, coverage_row)
        form.addRow('Strength', self.strength)
        r.addLayout(form)
        self.compare = QPushButton('Show original')
        self.compare.setCheckable(True)
        self.compare.setToolTip('Compare the original footage with your assigned colors.')
        self.compare.toggled.connect(self._display)
        r.addWidget(self.compare)
        layout.addWidget(refs, 1)
        clip = QGroupBox('Export')
        c = QVBoxLayout(clip)
        c.setSpacing(6)
        summary = QHBoxLayout()
        self.duration = QLabel()
        self.duration.setWordWrap(True)
        summary.addWidget(self.duration, 1)
        self.range_toggle = QPushButton('Range…')
        self.range_toggle.setCheckable(True)
        self.range_toggle.setToolTip('Choose the first and last frames to export.')
        summary.addWidget(self.range_toggle)
        c.addLayout(summary)
        self.range_fields = QWidget()
        cf = QFormLayout(self.range_fields)
        cf.setContentsMargins(0, 0, 0, 0)
        self.range_toggle.toggled.connect(self.range_fields.setVisible)
        self.range_fields.hide()
        self.mark_in, self.mark_out = QSpinBox(), QSpinBox()
        for caption, spin, handler in [('Mark in', self.mark_in, self._set_in),
                                        ('Mark out', self.mark_out, self._set_out)]:
            spin.setKeyboardTracking(False)
            row = QHBoxLayout()
            row.addWidget(spin, 1)
            current = QPushButton('Set here')
            current.setAccessibleName(f'{caption} at displayed frame')
            current.setToolTip(f'{caption} at the displayed frame.')
            current.clicked.connect(lambda _=False, h=handler: h(self.displayed_native()))
            row.addWidget(current)
            cf.addRow(caption, row)
            spin.valueChanged.connect(handler)
        c.addWidget(self.range_fields)
        self.export_button = QPushButton('Export colorized MP4…')
        self.export_button.setProperty('primaryAction', True)
        self.export_button.clicked.connect(self.export_dialog)
        c.addWidget(self.export_button)
        self.progress = QProgressBar()
        self.progress.hide()
        c.addWidget(self.progress)
        self.cancel_export = QPushButton('Cancel export')
        self.cancel_export.hide()
        self.cancel_export.clicked.connect(self._cancel_export)
        c.addWidget(self.cancel_export)
        layout.addWidget(clip)
        scroll.setWidget(side)
        body.addWidget(scroll)
        root.addLayout(body, 1)
        self.refs_box, self.range_box = refs, clip

        transport = QHBoxLayout()
        self.previous = QPushButton('‹')
        self.previous.setAccessibleName('Previous frame')
        self.previous.setToolTip('Previous frame')
        self.previous.setProperty('analysisStep', True)
        self.previous.clicked.connect(lambda: self._step(-1))
        self.play = QPushButton('Play')
        self.play.setCheckable(True)
        self.play.setProperty('analysisPlay', True)
        self.play.toggled.connect(self._playing)
        self.next = QPushButton('›')
        self.next.setAccessibleName('Next frame')
        self.next.setToolTip('Next frame')
        self.next.setProperty('analysisStep', True)
        self.next.clicked.connect(lambda: self._step(1))
        for w in (self.previous, self.play, self.next):
            transport.addWidget(w)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName('Seek frame')
        self.slider.sliderPressed.connect(self.pause)
        self.slider.valueChanged.connect(self.seek)
        transport.addWidget(self.slider, 1)
        self.frame = QSpinBox()
        self.frame.setKeyboardTracking(False)
        self.frame.setPrefix('Frame ')
        self.frame.valueChanged.connect(lambda n: self.seek(n - self.first_native))
        transport.addWidget(self.frame)
        self.fps = QDoubleSpinBox()
        self.fps.setRange(1, 120)
        self.fps.setDecimals(2)
        self.fps.setSuffix(' fps')
        self.fps.setAccessibleName('Playback and export frame rate')
        self.fps.setToolTip('Frame rate for playback and the exported MP4.')
        self.fps.setKeyboardTracking(False)
        self.fps.valueChanged.connect(self._change_fps)
        transport.addWidget(self.fps)
        root.addLayout(transport)
        self.status = QLabel('')
        self.status.setObjectName('status_bar')
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        root.addWidget(self.status)

    def settings(self):
        return deepcopy(self.state)

    def set_sources(self, paths, active_path=None, position=None):
        choices = list(dict.fromkeys(str(Path(p).resolve()) for p in paths if p))
        current = self.state['path']
        for path in (*self.remembered, current):
            if path and path not in choices:
                choices.append(path)
        active = str(Path(active_path).resolve()) if active_path else ''
        target = active if active in choices else current or next(iter(choices), '')
        with QSignalBlocker(self.source):
            self.source.clear()
            for path in choices:
                self.source.addItem(Path(path).name, path)
            self.source.setCurrentIndex(self.source.findData(target))
        if target != current:
            self._switch_source(target, position)
        elif self.job is None and self.last_result is None:
            self._start()

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Open footage', self.state['path'],
            'Footage (*.cine *.CINE *.mp4 *.MP4 *.mov *.MOV *.avi *.AVI)')
        if path:
            self.set_sources([self.source.itemData(i) for i in range(self.source.count())] + [path], path)

    def _source_changed(self):
        path = self.source.currentData() or ''
        if path != self.state['path']:
            self._switch_source(path)

    def _switch_source(self, path, position=None):
        current = self.state['path']
        if current:
            self.remembered[current] = self.settings()
        state = self.remembered.pop(path, default_colorize_settings())
        state['path'] = path
        if position is not None:
            state['position'] = max(0, int(position))
        self._replace_state(state)

    def apply_settings(self, settings):
        state = validate_colorize_settings(settings)
        self.remembered.clear()
        with QSignalBlocker(self.source):
            self.source.clear()
            if state['path']:
                state['path'] = str(Path(state['path']).resolve())
                self.source.addItem(Path(state['path']).name, state['path'])
        self._replace_state(state)

    def _replace_state(self, state):
        self.pause()
        self.state = state
        self.count = self.first_native = 0
        self.last_result = None
        self._close_session()
        self.view.image = None
        self.view.candidate = None
        self.view.markers = []
        self.view.message = 'Opening footage…' if state['path'] else 'Open footage to place your first color reference.'
        self.view.update()
        self.status.setText('')
        self.compare.setChecked(False)
        self._restore_controls()
        self._request()

    def _restore_controls(self):
        for widget, value in ((self.strength, round(self.state['strength'] * 100)),
                              (self.coverage, round(self.state['coverage'] * 100)),
                              (self.fps, self.state['fps'])):
            with QSignalBlocker(widget):
                widget.setValue(value)
        self.coverage_value.setText(f'{self.coverage.value()}%')
        self._update_references()
        self._controls()

    def _controls(self):
        ready = bool(self.count)
        for w in (self.refs_box, self.range_box, self.previous, self.next, self.play,
                  self.slider, self.frame, self.fps):
            w.setEnabled(ready)
        if self.export_job:
            self.range_box.setEnabled(True)
        self._selection_changed()
        self._range_controls()

    def _update_references(self, select=None):
        if select is None:
            select = self.references.currentRow()
        with QSignalBlocker(self.references):
            self.references.clear()
            for i, hint in enumerate(self.state['hints']):
                color = QColor(*hint['rgb'])
                swatch = QPixmap(18, 18)
                swatch.fill(color)
                native = hint['frame'] + self.first_native
                item = QListWidgetItem(QIcon(swatch), f"{i+1}   ({hint['x']}, {hint['y']})   ·   f {native:,}")
                item.setToolTip(f'Frame {native:,} · {color.name().upper()}\nDouble-click to return to this frame.')
                self.references.addItem(item)
            self.references.setCurrentRow(min(max(0, select), self.references.count()-1))
        self._selection_changed()

    def _selection_changed(self, *_):
        row = self.references.currentRow()
        for w in (self.edit, self.remove):
            w.setEnabled(0 <= row < len(self.state['hints']))
        self._markers()

    def _markers(self):
        self.view.markers = []
        if (self.last_result and self.last_result[4] == self.generation
                and len(self.last_result[3]) == len(self.state['hints']) and not self.compare.isChecked()):
            for i, (pos, h) in enumerate(zip(self.last_result[3], self.state['hints'])):
                self.view.markers.append((pos, QColor(*h['rgb']), i == self.references.currentRow()))
        self.view.update()

    def _pick(self, x, y):
        if self.last_result is None:
            return
        self.pause()
        index, original = self.last_result[:2]
        # Playback or scrubbing can already be decoding a later frame. Place
        # the reference on the exact image the operator clicked.
        self.seek(index)
        height, width = original.shape[:2]
        if not (0 <= x < width and 0 <= y < height):
            return
        pos = (int(x), int(y))
        hints = self.state['hints']
        existing = next((i for i, h in enumerate(hints) if (h['frame'], h['x'], h['y']) == (index, *pos)), None)
        if existing is not None:
            self.references.setCurrentRow(existing)
            self._edit_hint()
            return
        initial = QColor(*hints[-1]['rgb']) if hints else QColor('#49a680')
        selected = choose_reference_color(initial, self, 'Choose a color for this pixel')
        if selected.isValid():
            hints.append(dict(frame=index, x=pos[0], y=pos[1], rgb=list(selected.getRgb()[:3])))
            self.compare.setChecked(False)
            self._update_references(len(hints) - 1)
            self._request()

    def _edit_hint(self):
        row = self.references.currentRow()
        if row < 0:
            return
        self.pause()
        hint = self.state['hints'][row]
        selected = choose_reference_color(QColor(*hint['rgb']), self, 'Edit reference color')
        if selected.isValid():
            hint['rgb'] = list(selected.getRgb()[:3])
            self.compare.setChecked(False)
            self._update_references(row)
            self._request()

    def _remove_hint(self):
        row = self.references.currentRow()
        if row >= 0:
            self.state['hints'].pop(row)
            self._update_references(row)
            self._request()

    def _go_to_hint(self, *_):
        row = self.references.currentRow()
        if row >= 0:
            self.pause()
            self.seek(self.state['hints'][row]['frame'])

    def _coverage_changed(self, value):
        self.coverage_value.setText(f'{value}%')
        self.state['coverage'] = value / 100
        self._request()

    def _strength_changed(self, value):
        self.state['strength'] = value / 100
        self._request()

    def seek(self, value):
        if not self.count:
            return
        value = min(max(0, value), self.count - 1)
        if value != self.state['position']:
            self.state['position'] = value
            self._sync_position()
            self._request()

    def _sync_position(self):
        if not self.count:
            return
        for w, base in ((self.slider, 0), (self.frame, self.first_native)):
            with QSignalBlocker(w):
                w.setRange(base, base + self.count - 1)
                w.setValue(base + self.state['position'])

    def displayed_native(self):
        return self.first_native + (self.last_result[0] if self.last_result else self.state['position'])

    def _step(self, amount):
        self.pause()
        self.seek(self.state['position'] + amount)

    def _playing(self, enabled):
        self.play.setText('Pause' if enabled else 'Play')
        if enabled and self.count > 1:
            if self.state['position'] >= self.count - 1:
                self.seek(0)
            else:
                self._advance()
        else:
            self.timer.stop()

    def _advance(self):
        if not self.play.isChecked() or self.job:
            return
        if self.state['position'] >= self.count - 1:
            self.pause()
        else:
            self.seek(self.state['position'] + 1)

    def _change_fps(self, value):
        self.state['fps'] = value
        self._range_controls()

    def pause(self):
        self.play.setChecked(False)
        self.timer.stop()

    def _set_in(self, native):
        if self.count:
            index = min(max(0, native - self.first_native), self.count - 1)
            self.state['first'] = index
            if self.state['last'] is not None and self.state['last'] < index:
                self.state['last'] = index
            self._range_controls()

    def _set_out(self, native):
        if self.count:
            index = min(max(0, native - self.first_native), self.count - 1)
            self.state['last'] = index
            self.state['first'] = min(index, self.state['first'])
            self._range_controls()

    def _range_controls(self):
        if self.count:
            last = self.count - 1 if self.state['last'] is None else self.state['last']
            for spin, idx in [(self.mark_in, self.state['first']), (self.mark_out, last)]:
                with QSignalBlocker(spin):
                    spin.setRange(self.first_native, self.first_native + self.count - 1)
                    spin.setValue(self.first_native + idx)
            n = last - self.state['first'] + 1
            self.duration.setText(f"{n:,} frames · {n / self.state['fps']:.2f} s")
        else:
            self.duration.setText('')
        self.export_button.setEnabled(bool(self.count and self.state['hints'] and not self.export_job))

    def _request(self):
        self.generation += 1
        if self.job:
            self.job.cancel.set()
        self._start()

    def _start(self):
        if self.job or self.closing or not self.isVisible() or not self.state['path']:
            return
        self.job = PreviewJob(self, self.settings(), self.session, self.generation)
        self.session = None
        self.job.finished.connect(self._ready)
        self.job.start()

    def _ready(self):
        job = self.job
        self.job = None
        current_path = self.state['path'] == job.state['path']
        if current_path and not self.closing and self.isVisible() and not job.error:
            self.session = job.session
        elif job.session:
            job.session.close()
        job.deleteLater()
        if self.closing or not self.isVisible():
            return
        if job.generation != self.generation:
            self._start()
            return
        if job.error or not job.result:
            self.pause()
            self.last_result = None
            self.view.image = None
            self.view.message = job.error or 'The preview was interrupted.'
            self.view.markers = []
            self.view.update()
            self.status.setText(self.view.message)
            return
        index, original, colored, positions = job.result
        initial = not self.count
        self.first_native, self.count = self.session.first, self.session.count
        self.state['position'] = index
        self.state['first'] = min(self.state['first'], self.count - 1)
        if self.state['last'] is not None:
            self.state['last'] = min(self.state['last'], self.count - 1)
        self.last_result = (index, original, colored, positions, self.generation)
        if initial:
            self._update_references()
        self._sync_position()
        self._controls()
        self._display()
        if self.play.isChecked():
            remaining = 1 / self.state['fps'] - (time.monotonic() - job.started)
            self.timer.start(max(1, round(1000 * remaining)))

    def _display(self):
        if self.last_result is None:
            return
        original = self.compare.isChecked()
        self.view.set_frame(self.last_result[1 if original else 2])
        self._markers()
        positions = self.last_result[3]
        if original:
            self.status.setText('Original footage')
        elif positions:
            matched = sum(p is not None for p in positions)
            self.status.setText(f'{matched} of {len(positions)} color references matched on this frame.')
        else:
            self.status.setText('Click the image to add a color reference.')

    def export_dialog(self):
        if not self.count or self.export_job or not self.state['hints']:
            return
        self.pause()
        src = Path(self.state['path'])
        path, _ = QFileDialog.getSaveFileName(self, 'Export colorized movie',
                                              str(src.with_name(src.stem + '-colorized.mp4')), 'MP4 movie (*.mp4)')
        if path:
            self.start_export(path)

    def start_export(self, path):
        if self.export_job:
            return
        self.export_job = ColorizeExportJob(self, self.settings(), path)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.show()
        self.cancel_export.setEnabled(True)
        self.cancel_export.show()
        self.export_job.progress.connect(self._progress)
        self.export_job.finished.connect(self._export_done)
        self._range_controls()
        self.export_job.start()

    def _progress(self, done, total):
        self.progress.setValue(round(100 * done / max(1, total)))

    def _cancel_export(self):
        if self.export_job:
            self.export_job.cancel.set()
            self.cancel_export.setEnabled(False)

    def _export_done(self):
        job = self.export_job
        self.export_job = None
        self.progress.hide()
        self.cancel_export.hide()
        self.status.setText(job.error or (f'Saved {Path(job.result).name}' if job.result else 'Export canceled.'))
        self.status.setToolTip(job.error or job.result or '')
        self._controls()
        job.deleteLater()

    def _close_session(self):
        if self.session:
            self.session.close()
            self.session = None

    def busy(self):
        return self.job is not None or self.export_job is not None

    def shutdown(self):
        self.closing = True
        self.pause()
        if self.job:
            self.job.cancel.set()
        self._cancel_export()
        self._close_session()
        return not self.busy()

    def showEvent(self, event):
        super().showEvent(event)
        self.closing = False
        if self.last_result is None:
            self._start()

    def hideEvent(self, event):
        self.pause()
        self.generation += 1
        if self.job:
            self.job.cancel.set()
        self._close_session()
        self.last_result = None
        super().hideEvent(event)
