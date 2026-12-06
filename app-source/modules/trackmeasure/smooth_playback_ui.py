"""Range selection and preparation for the Viewer's local playback preview."""
import threading
from pathlib import Path

from PySide6.QtCore import QElapsedTimer, QObject, QSignalBlocker, QThread, Qt, Signal
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QMessageBox,
                               QProgressBar, QPushButton, QSpinBox, QToolButton,
                               QVBoxLayout)

from smooth_playback_cache import PreparationCancelled, plan_preview, prepare_playback
from viewer_scrubber import ViewerScrubber
from viewer_timeline import copy_options


def _size_text(size):
    if size >= 1_000_000_000:
        return f'{size / 1_000_000_000:.1f} GB'
    if size >= 1_000_000:
        return f'{size / 1_000_000:.1f} MB'
    return f'{max(1, round(size / 1000)):,} kB'


class SmoothPlaybackDialog(QDialog):
    prepareRequested = Signal(int, int)
    cancelRequested = Signal()
    clearRequested = Signal()

    def __init__(self, parent, path, metadata, prepared=None):
        super().__init__(parent)
        self.setWindowTitle('Smooth Playback')
        self.setWindowModality(Qt.WindowModal)
        self.setMinimumWidth(400)
        self.metadata = metadata
        self.origin = int(metadata.FirstImageNo)
        self.end = self.origin + int(metadata.ImageCount) - 1
        self.preparing = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)
        self.source = QLabel(Path(path).name)
        self.source.setTextFormat(Qt.PlainText)
        self.source.setWordWrap(True)
        header = QHBoxLayout()
        header.addWidget(self.source, 1)
        self.full = QToolButton()
        self.full.setText('Full Cine')
        self.full.setToolTip('Select every frame in the recording.')
        self.full.clicked.connect(lambda: self.range.clip_range.setValues(self.origin, self.end))
        header.addWidget(self.full)
        layout.addLayout(header)
        instructions = QLabel('Drag the brackets to choose which frames to prepare locally.')
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        self.range = ViewerScrubber(range_only=True)
        self.range.set_viewer_mode(True)
        self.range.setAccessibleName('Smooth playback frame range')
        self.range.setAccessibleDescription('Drag the brackets or enter the first and last frames below.')
        self.range.setToolTip('Drag either bracket to set the first or last preview frame.')
        self.range.setFocusPolicy(Qt.NoFocus)
        self.range.setRange(self.origin, self.end)
        self.range.clip_range.setEnabled(True)
        self.range.clip_range.setRange(self.origin, self.end)
        layout.addWidget(self.range)
        fields = QHBoxLayout()
        self.first = QSpinBox()
        self.last = QSpinBox()
        for title, spin in (('First frame', self.first), ('Last frame', self.last)):
            label = QLabel(title)
            label.setBuddy(spin)
            fields.addWidget(label)
            spin.setAccessibleName(title)
            spin.setGroupSeparatorShown(True)
            spin.setKeyboardTracking(False)
            spin.setAccelerated(True)
            spin.setRange(self.origin, self.end)
            fields.addWidget(spin, 1)
        layout.addLayout(fields)
        self.selection = QLabel()
        self.selection.setWordWrap(True)
        layout.addWidget(self.selection)
        self.progress = QProgressBar()
        self.progress.setAccessibleName('Frames prepared')
        self.progress.hide()
        layout.addWidget(self.progress)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.hide()
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.clear = QPushButton('Clear preview')
        self.clear.setToolTip('Remove the local preview and return to the original playback range.')
        self.clear.setVisible(prepared is not None)
        self.clear.clicked.connect(self.clearRequested)
        actions.addWidget(self.clear)
        actions.addStretch()
        self.cancel = QPushButton('Cancel')
        self.cancel.clicked.connect(self.reject)
        actions.addWidget(self.cancel)
        self.prepare = QPushButton('Prepare')
        self.prepare.setProperty('primaryAction', True)
        self.prepare.setDefault(True)
        self.prepare.clicked.connect(lambda: self.prepareRequested.emit(*self.local_range()))
        actions.addWidget(self.prepare)
        layout.addLayout(actions)
        self.range.markerPreview.connect(self._show_range)
        self.range.clip_range.rangeChanged.connect(self._show_range)
        self.first.valueChanged.connect(lambda value: self.range.clip_range.setValues(value, self.last.value()))
        self.last.valueChanged.connect(lambda value: self.range.clip_range.setValues(self.first.value(), value))
        low, high = prepared if prepared is not None else (0, self.end - self.origin)
        self.range.clip_range.setValues(self.origin + low, self.origin + high)
        self._show_range(self.origin + low, self.origin + high)
        self.resize(max(460, self.minimumSizeHint().width()), self.sizeHint().height())

    def local_range(self):
        return self.first.value() - self.origin, self.last.value() - self.origin

    def _show_range(self, first, last):
        with QSignalBlocker(self.first), QSignalBlocker(self.last):
            self.first.setMaximum(last)
            self.last.setMinimum(first)
            self.first.setValue(first)
            self.last.setValue(last)
        self.full.setEnabled(first != self.origin or last != self.end)
        self.status.hide()
        count = last - first + 1
        count_text = f'{count:,} frame' + ('s' if count != 1 else '')
        try:
            plan = plan_preview(self.metadata, first - self.origin, last - self.origin)
        except (OSError, ValueError) as error:
            self.selection.setText(count_text)
            self.show_error(str(error))
            self.prepare.setEnabled(False)
            return
        self.selection.setText(f'{count_text}  ·  {plan.width:,} × {plan.height:,} preview  ·  about {_size_text(plan.estimated_bytes)}')
        self.prepare.setEnabled(True)

    def set_preparing(self):
        self.preparing = True
        for widget in (self.range, self.first, self.last, self.full, self.prepare, self.clear):
            widget.setEnabled(False)
        self.status.hide()
        self.progress.setRange(0, self.last.value() - self.first.value() + 1)
        self.progress.setValue(0)
        self.progress.setFormat('Preparing · %p%')
        self.timer = QElapsedTimer()
        self.timer.start()
        self.progress.show()

    def update_progress(self, done, total):
        self.progress.setMaximum(total)
        self.progress.setValue(done)
        elapsed = self.timer.elapsed() / 1000
        if done >= 8 and elapsed >= 3 and 0 < done < total and self.cancel.isEnabled():
            remaining = max(1, round(elapsed * (total - done) / done))
            minutes, seconds = divmod(remaining, 60)
            eta = f'{minutes}m {seconds:02d}s' if minutes else f'{seconds}s'
            self.progress.setFormat(f'Preparing · %p% · about {eta} left')

    def show_error(self, message):
        self.preparing = False
        self.progress.hide()
        for widget in (self.range, self.first, self.last, self.prepare, self.clear, self.cancel):
            widget.setEnabled(True)
        self.full.setEnabled(self.first.value() != self.origin or self.last.value() != self.end)
        self.status.setText(message)
        self.status.show()

    def reject(self):
        if self.preparing:
            self.cancel.setEnabled(False)
            self.progress.setFormat('Cancelling…')
            self.cancelRequested.emit()
        else:
            super().reject()


class _Prepare(QThread):
    progress = Signal(int, int)

    def __init__(self, parent, source, ci, first, last, settings, snapshot):
        super().__init__(parent)
        self.source = source
        self.copy_index = ci
        self.first = first
        self.last = last
        self.settings = settings
        self.snapshot = snapshot
        self.cancel = threading.Event()
        self.result = self.error = None

    def run(self):
        try:
            self.result = prepare_playback(self.source, self.first, self.last, self.settings,
                                           index_snapshot=self.snapshot, cancel=self.cancel,
                                           progress=self.progress.emit)
        except PreparationCancelled:
            self.cancel.set()
        except Exception as error:
            self.error = str(error)


class SmoothPlaybackController(QObject):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.cache = self.worker = self.dialog = None
        self.handler = self.base_metadata = None
        self.button = QToolButton()
        self.button.setText('Smooth Playback')
        self.button.setAccessibleName('Smooth Playback')
        self.button.clicked.connect(self.open)

    def _same_session(self):
        vm = self.owner.vm
        handler = getattr(vm, 'cine_handler', None)
        return (handler is not None and handler is self.handler and handler.cine_loaded
                and handler.metadata is self.base_metadata)

    def lookup(self, path, index, settings):
        cache = self.cache
        if cache is not None and self._same_session() and cache.matches(path, settings):
            if index is None or cache.first <= index <= cache.last:
                return cache
        return None

    def _source(self):
        w = self.owner
        vm = w.vm
        path = vm.cine_path
        ci = w._viewer_copy() if w._has_viewer_edit() else 0
        settings = vm.image_settings_snapshot()
        if ci:
            path = vm.viewer_edit['copies'][ci].get('source_path') or path
            settings = copy_options(vm.viewer_edit, ci).get('image_settings')
        return path, ci, settings

    def sync(self, viewer):
        w = self.owner
        if self.handler is not None and not self._same_session():
            self.clear()
            if self.dialog is not None:
                self.dialog.reject()
        has_cine = bool(viewer and w.cine_path and getattr(w.vm, 'cine_handler', None)
                        and w.vm.cine_handler.cine_loaded)
        group = getattr(w, 'group_playback', None)
        grouped = has_cine and group is not None and group.enabled()
        self.button.setVisible(has_cine and not grouped)
        if not has_cine or grouped:
            return
        path, _, settings = self._source()
        cached = self.lookup(path, None, settings)
        self.button.setEnabled(str(path).lower().endswith('.cine'))
        self.button.setText('Smooth Playback ✓' if cached else 'Smooth Playback')
        if not self.button.isEnabled():
            hint = 'Smooth Playback prepares Cine recordings.'
        elif cached:
            origin = int(cached.metadata.FirstImageNo)
            hint = f'Prepared frames {cached.first + origin:,} to {cached.last + origin:,}. Click to change the range or clear the preview.'
        else:
            hint = 'Prepare a range on this computer for smoother playback.'
        self.button.setToolTip(hint)

    def open(self):
        if self.dialog is not None:
            self.dialog.raise_()
            return
        w = self.owner
        w._stop_playback()
        path, ci, settings = self._source()
        try:
            reader = (w._media_reader(w.vm.workspace_contexts[w.vm.active_cine_index], ci)
                      if ci else w.vm.cine_handler)
            md = reader.metadata
            snapshot = reader.playback_index()
        except (OSError, ValueError, AttributeError) as error:
            QMessageBox.warning(w, 'Smooth Playback', str(error))
            return
        cached = self.lookup(path, None, settings)
        if not self.cache:
            self.handler = w.vm.cine_handler
            self.base_metadata = self.handler.metadata
        dialog = SmoothPlaybackDialog(w, path, md, (cached.first, cached.last) if cached else None)
        self.dialog = dialog
        dialog.clear.setVisible(self.cache is not None)
        dialog.prepareRequested.connect(
            lambda first, last: self._start(path, ci, first, last, settings, snapshot))
        dialog.cancelRequested.connect(self._cancel)
        dialog.clearRequested.connect(self._discard)
        dialog.finished.connect(self._dialog_finished)
        dialog.open()

    def _start(self, path, ci, first, last, settings, snapshot):
        if self.worker is not None:
            return
        job = _Prepare(self, path, ci, first, last, settings, snapshot)
        self.worker = job
        job.progress.connect(self.dialog.update_progress)
        job.finished.connect(self._finished)
        self.dialog.set_preparing()
        job.start()

    def _cancel(self):
        if self.worker is not None:
            self.worker.cancel.set()

    def _finished(self):
        job = self.worker
        self.worker = None
        dialog = self.dialog
        cache = job.result
        job.deleteLater()
        if not self._same_session() or job.cancel.is_set() or dialog is None:
            if cache is not None:
                cache.close()
            if dialog is not None:
                dialog.preparing = False
                dialog.reject()
            return
        if job.error is not None:
            dialog.show_error(job.error)
            return
        path, selected_copy, settings = self._source()
        if (job.copy_index != selected_copy or self.owner.current_tool is not self.owner.viewer_tool
                or not cache.matches(path, settings)):
            cache.close()
            dialog.preparing = False
            dialog.reject()
            return
        previous = self.cache
        self.cache = cache
        if previous is not None:
            previous.close()
        dialog.accept()
        self.owner._smooth_playback_changed(path, cache.first, cache.last)
        self.sync(True)

    def _dialog_finished(self):
        self.dialog.deleteLater()
        self.dialog = None
        if self.cache is None and self.worker is None:
            self.handler = self.base_metadata = None

    def _discard(self):
        path = self.cache.path
        self.clear()
        self.dialog.accept()
        self.owner._smooth_playback_changed(path, None, None)
        self.sync(True)

    def clear(self):
        self._cancel()
        if self.cache is not None:
            self.cache.close()
            self.cache = None
        self.handler = self.base_metadata = None

    def close(self):
        self.clear()
        if self.worker is not None:
            return False
        if self.dialog is not None:
            self.dialog.reject()
        return True
