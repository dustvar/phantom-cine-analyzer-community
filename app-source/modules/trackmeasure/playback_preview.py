"""Prepare preview frames ahead of the transport, then publish pixels and position together."""
import math
from dataclasses import dataclass

from PySide6.QtCore import QElapsedTimer

from cine_metadata import CineHandler
from playback_frames import PlaybackFrameBuffer
from simplemeas_tools import HYBRID_TRACKING_METHOD
from viewer_timeline import Timeline, copy_index, copy_offset, copy_options


@dataclass
class PreparedFrame:
    raw: object
    image: object
    metadata: object
    original_source: bool
    trigger_seconds: float | None = None


class PlaybackPreviewMixin:
    def _finish_buffering(self):
        self._stall_clock = None
        if getattr(self, '_showing_buffering', False):
            self._showing_buffering = False
            self.update_active_frame(self.frame_slider.value())

    def _reset_transport_clock(self):
        self._finish_buffering()
        self._pending_tick = None
        self._viewer_clock = QElapsedTimer()
        self._viewer_clock.start()

    def _begin_preview_buffer(self):
        self._warm_timer.stop()
        handler = getattr(self.vm, 'cine_handler', None)
        self._buffer_playback = isinstance(handler, CineHandler) and handler.cine_loaded
        if self._buffer_playback:
            if self._preview_buffer is None:
                self._preview_buffer = PlaybackFrameBuffer()
                self.destroyed.connect(self._preview_buffer.close)
            self._preview_buffer.prime(handler)
            if self._playback_active and getattr(self, '_throughput_clock', None) is None:
                self._throughput_clock = QElapsedTimer()
                self._throughput_clock.start()
                self._throughput_count = 0
                self._preview_status_before = self.status_bar.text()
                self._preview_tooltip_before = self.status_bar.toolTip()
                self._preview_status_message = None

    def _schedule_preview_warmup(self):
        if not self._playback_active:
            self._warm_timer.start()

    def _warm_paused_preview(self):
        group = getattr(self, 'group_playback', None)
        if group is not None and group.enabled():
            return
        if (self._playback_active or not self.isVisible() or self._tracking_busy()
                or self.workflow_stack.currentWidget() is not self.tab_splitter):
            return
        self._begin_preview_buffer()
        if not self._buffer_playback:
            return
        frame = self.frame_slider.value()
        viewer = self.current_tool == self.viewer_tool and self._has_viewer_edit()
        if viewer:
            plan = self._viewer_timeline()
            if not plan.frame_count:
                return
            tick = round(plan.time_for_source(frame) * plan.output_fps)
            tick = 0 if tick >= plan.frame_count - 1 else tick + 1
            frames = self._viewer_preview_frames(plan, tick, step=1)
        else:
            first, last = self._playback_bounds()
            start = first if frame >= last else frame + 1
            frames = self._analysis_preview_frames(start, step=1)
        self._prepare_preview(frames, viewer, prefetch_only=True)

    def _clear_preview_buffer(self):
        self._warm_timer.stop()
        self._finish_buffering()
        self._buffer_playback = False
        self._pending_tick = None
        self._prepared_frame = None
        self._throughput_clock = None
        message = getattr(self, '_preview_status_message', None)
        if message and self.status_bar.text() == message:
            self.status_bar.setText(getattr(self, '_preview_status_before', ''))
            self.status_bar.setToolTip(getattr(self, '_preview_tooltip_before', ''))
        self._preview_status_message = None
        if getattr(self, '_preview_buffer', None) is not None:
            self._preview_buffer.clear()

    def _preview_source(self, frame, viewer):
        """Map the edited timeline to the source and settings used to produce its pixels."""
        path = self.vm.cine_path
        settings = self.vm.image_settings_snapshot()
        ci, offset, original_source = 0, 0, True
        if viewer:
            edit = self.vm.viewer_edit
            ci = copy_index(edit, frame)
            offset = copy_offset(edit, ci)
            if ci:
                source = edit['copies'][ci].get('source_path')
                path = source or path
                original_source = not source
                settings = copy_options(edit, ci).get('image_settings')
        return path, settings, ci, offset, original_source

    def _smooth_playback_changed(self, path, first, last):
        self._stop_playback()
        self._viewer_preview_time = None
        if first is not None and self._has_viewer_edit():
            current_path, _, _, offset, _ = self._preview_source(self.frame_slider.value(), True)
            if current_path == path:
                self.frame_slider.setValue(offset + first)

    def _smooth_transport_plan(self, step=1):
        controller = getattr(self, 'smooth_playback', None)
        if controller is None:
            return None
        path, settings, _, offset, _ = self._preview_source(self.frame_slider.value(), True)
        cache = controller.lookup(path, None, settings)
        if cache is None:
            return None
        # A local viewing range has its own transport clock. The timeline/export
        # selection and saved edit remain available when preparation is cleared.
        first, last = offset + cache.first, offset + cache.last
        edit = self.vm.viewer_edit
        peak_fps = max((section['fps'] for section in edit['sections'] if section['keep']
                        and section['start'] <= last and section['end'] >= first), default=30)
        screen = self.screen()
        refresh = screen.refreshRate() if screen else 0
        if not math.isfinite(refresh) or refresh < 1:
            refresh = 60.0
        # The export cadence is independent of the Viewer display. Preserve
        # wall-clock speed through fast sections by sampling at screen refresh.
        cadence = min(refresh, max(1.0, peak_fps * abs(step)))
        return Timeline(dict(edit, output_fps=cadence), first, last)

    def _requires_native_geometry(self, ci):
        # Text/crop handles and track locations are specified in source pixels.
        # Ordinary playback can draw a compact pixmap at its native scene size.
        options = copy_options(self.vm.viewer_edit, ci)
        return (self._crop_edit_active() or options.get('texts') or
                any(options.get(k, {}).get('enabled') for k in ('overlay', 'camera_overlay', 'track_fade')) or
                any(tile.isVisible() for tile in self._preview_tiles.values()) or
                (self._show_edge_detection and any(
                    track.get('enabled') and track.get('tpl_rng_enable') and
                    track.get('tracking_method') == HYBRID_TRACKING_METHOD
                    for track in self.vm.track_data.values())))

    def _prepare_preview(self, frames, viewer, *, prefetch_only=False):
        """Read a prepared frame locally or request source frames from the background buffer."""
        if not self._buffer_playback:
            return True
        buffer = self._preview_buffer
        frame = frames[0]
        path, settings, ci, offset, original_source = self._preview_source(frame, viewer)
        local = frame - offset
        try:
            smooth = getattr(self, 'smooth_playback', None) if viewer else None
            cache = smooth.lookup(path, local, settings) if smooth is not None else None
            if cache is not None:
                if not prefetch_only:
                    image = cache.get(local, native_size=bool(self._requires_native_geometry(ci)))
                    self._prepared_frame = PreparedFrame(None, image, cache.metadata, original_source,
                                                         cache.time_from_trigger(local))
                return True
            local_frames = ([position - offset for position in frames
                             if copy_index(self.vm.viewer_edit, position) == ci] if viewer else frames)
            buffer.request(path, local_frames, settings)
            if prefetch_only:
                return True
            result = buffer.get(path, local_frames[0], settings)
            if result is None:
                return False
            self._prepared_frame = PreparedFrame(*result, buffer.metadata(path, settings), original_source)
            return True
        except Exception as error:
            self._stop_playback()
            self.status_bar.setText(f'Playback stopped at the last displayed frame: {error}')
            return False

    def _show_transport_frame(self, frame, force=False):
        try:
            if frame != self.frame_slider.value():
                self.frame_slider.setValue(frame)
            elif force:
                self._redraw_selected_frame()
                self._sync_timeline_position(frame)
            if self._playback_active and self._buffer_playback:
                self._throughput_count = getattr(self, '_throughput_count', 0) + 1
                self._update_playback_status()
        finally:
            self._prepared_frame = None

    def _update_playback_status(self):
        """Report actual display throughput, independently of requested playback FPS."""
        clock = getattr(self, '_throughput_clock', None)
        if clock is None or clock.elapsed() < 1000:
            return
        elapsed = clock.elapsed()
        fps = self._throughput_count * 1000 / max(1, elapsed)
        status = getattr(self._preview_buffer, 'status', None)
        ready, wanted = status() if status is not None else (0, 0)
        message = f'Display {fps:.1f} fps'
        if getattr(self, '_active_smooth_plan', None) is not None:
            message += ' · Smooth Playback'
        elif wanted:
            message += f' · buffer {ready}/{wanted}'
        if getattr(self, '_showing_buffering', False):
            message += ' · waiting for drive / processing'
        self.status_bar.setText(message)
        hint = 'Actual preview updates per second. Requested playback FPS and exported timing are unchanged. A slow source drive may need time to fill the buffer.'
        timings = getattr(self._preview_buffer, 'timings', None)
        if timings:
            read_ms, render_ms = timings()
            if read_ms is not None and render_ms is not None:
                hint += f'\nRecent source read/decode: {read_ms:.1f} ms per frame; image processing: {render_ms:.1f} ms per frame.'
        self.status_bar.setToolTip(hint)
        self._preview_status_message = message
        self._throughput_count = 0
        clock.restart()

    def _redraw_selected_frame(self):
        group = getattr(self, 'group_playback', None)
        if group is not None and not group.publishing and group.seek(self.frame_slider.value()):
            return
        prepared = self._prepared_frame
        if prepared is None:
            self.vm.redraw_cb()
        else:
            self.vm.draw_prepared_frame(prepared)

    def _queue_next_tick(self, fps):
        # Schedule against an absolute deadline. Rounding 33.33 ms DOWN to
        # 33 ms and flooring to output frames repeats a frame every second.
        elapsed = self._viewer_clock.elapsed()
        next_tick = math.floor(elapsed * fps / 1000) + 1
        self.playback_timer.start(max(1, math.ceil(next_tick * 1000 / fps - elapsed)))

    def _await_preview(self, tick):
        if self._playback_active:
            if self._stall_clock is None:
                self._stall_clock = QElapsedTimer()
                self._stall_clock.start()
            elif self._stall_clock.elapsed() >= 180 and not getattr(self, '_showing_buffering', False):
                self._showing_buffering = True
                self.active_frame_label.setText('Buffering…')
            self._update_playback_status()
            self._pending_tick = tick
            self.playback_timer.start(4)
