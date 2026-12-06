"""Temporary, independently seekable display frames for the Viewer transport."""
from array import array
from contextlib import closing
from dataclasses import dataclass
import errno
import math
import os
import shutil
import tempfile
from threading import Lock
import time

import cv2
import numpy as np
from pyphantom_image.imagetools import ImageTools

from viewer_effects import default_image_settings
from viewer_media import VideoReader, open_media
from viewer_processing import render_cine_image


_MAX_EDGE = 1280
_MIN_EDGE = 160
_RESERVE = 1024**3
_SPACE_CHECK_INTERVAL = 16 * 1024**2
_SPACE_ERROR = 'Not enough local storage for Smooth Playback. Free up space or choose a shorter range.'


class PreparationCancelled(Exception):
    """The user stopped preparation before the range was published."""


@dataclass(frozen=True)
class PreviewPlan:
    width: int
    height: int
    estimated_bytes: int
    available_bytes: int


def plan_preview(metadata, first, last, *, root=None):
    """Size an inclusive frame range using local free space. Does not open the source."""
    if not 0 <= first <= last < metadata.ImageCount:
        raise ValueError('Select a range within the source recording.')
    w, h = int(metadata.ImWidth), int(metadata.ImHeight)
    if min(w, h) < 1:
        raise ValueError('The source has invalid frame dimensions.')
    available = max(0, shutil.disk_usage(root or tempfile.gettempdir()).free - _RESERVE)
    count = last - first + 1
    channels = 1 if metadata.CFA == 'Mono' else 3
    # Storing plain pixels whenever JPEG would be larger guarantees this bound,
    # including for sensor noise or very small frames. Leave room for other work.
    scale = min(1., _MAX_EDGE / max(w, h),
                math.sqrt(.9 * available / (count * w * h * channels)))
    width, height = max(1, int(w * scale)), max(1, int(h * scale))
    frame_bytes = width * height * channels
    if max(width, height) < min(_MIN_EDGE, max(w, h)) or count * frame_bytes > available:
        raise OSError(errno.ENOSPC, _SPACE_ERROR)
    estimate = count * min(frame_bytes, int(512 + .25 * frame_bytes))
    return PreviewPlan(width, height, estimate, available)


def _display_pixels(image, width, height):
    if image.shape[:2] != (height, width):
        image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    if image.dtype == np.uint16:
        # The renderer stretches mono to 16-bit full scale. Quantize for display
        # after area sampling to retain the brightness of small bright objects.
        image = cv2.convertScaleAbs(image, alpha=1 / 257.)
    if image.dtype != np.uint8:
        raise ValueError(f'Unsupported playback pixel format: {image.dtype}')
    return np.ascontiguousarray(image)


def _encode(image):
    # Tiny frames often cost more as JPEG than as plain pixels.
    if image.nbytes <= 512:
        return image
    bgr = cv2.cvtColor(image, cv2.COLOR_RGB2BGR) if image.ndim == 3 else image
    ok, encoded = cv2.imencode('.jpg', bgr, (cv2.IMWRITE_JPEG_QUALITY, 88))
    if not ok:
        raise OSError('Could not encode a Smooth Playback frame.')
    return encoded if encoded.nbytes < image.nbytes else image


class PreparedPlayback:
    """A completed range, read locally in either direction. Never contains sensor data."""

    def __init__(self, path, settings, metadata, first, last, plan, shape, data, offsets, times):
        self.path = os.path.abspath(path)
        self._key = os.path.normcase(self.path)
        self._settings = dict(settings)
        self.metadata = metadata
        self.first, self.last = first, last
        self.width, self.height = plan.width, plan.height
        self.size_bytes = offsets[-1]
        self._times = times
        self._shape = shape
        self._plain_size = math.prod(shape)
        self._offsets = offsets
        self._data = data
        self._lock = Lock()

    def matches(self, path, settings):
        return (self._data is not None and path is not None
                and os.path.normcase(os.path.abspath(path)) == self._key
                and (settings if settings is not None else default_image_settings(self.metadata)) == self._settings)

    def time_from_trigger(self, index):
        """Original source-local TIME64 in seconds, or None if unavailable."""
        if not self.first <= index <= self.last:
            raise IndexError('The frame is outside the prepared playback range.')
        times = self._times
        return float(times[index - self.first]) if times is not None else None

    def get(self, index, native_size=True):
        if not self.first <= index <= self.last:
            raise IndexError('The frame is outside the prepared playback range.')
        i = index - self.first
        with self._lock:
            if self._data is None:
                raise ValueError('The prepared preview has been released.')
            start, end = self._offsets[i], self._offsets[i + 1]
            self._data.seek(start)
            block = self._data.read(end - start)
        if len(block) != end - start:
            raise OSError('Could not read the complete local playback frame.')
        encoded = np.frombuffer(block, dtype=np.uint8)
        if encoded.size == self._plain_size:
            image = encoded.reshape(self._shape).copy()
        else:
            image = cv2.imdecode(encoded, cv2.IMREAD_UNCHANGED)
            if image is None or image.shape != self._shape:
                raise OSError('Could not decode the local playback frame.')
            if image.ndim == 3:
                image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        if native_size and (self.width, self.height) != (self.metadata.ImWidth, self.metadata.ImHeight):
            image = cv2.resize(image, (self.metadata.ImWidth, self.metadata.ImHeight),
                               interpolation=cv2.INTER_LINEAR)
        return image

    def close(self):
        with self._lock:
            if self._data is not None:
                self._data.close()
                self._data = None
                self._offsets = self._times = None


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise PreparationCancelled()


def prepare_playback(path, first, last, settings, *, index_snapshot=None, root=None, cancel=None, progress=None):
    """Build on a worker thread. The caller owns the result only after success."""
    _check_cancel(cancel)
    if first < 0 or last < first:
        raise ValueError('Select a range within the source recording.')
    directory = root or tempfile.gettempdir()
    with closing(open_media(path, initial_index=first, index_snapshot=index_snapshot)) as reader:
        metadata = reader.metadata
        plan = plan_preview(metadata, first, last, root=directory)
        settings = dict(settings) if settings is not None else default_image_settings(metadata)
        video = isinstance(reader, VideoReader)
        if index_snapshot is not None and not video and reader.playback_index()[0] != index_snapshot[0]:
            raise OSError('The recording changed on disk. Reopen it before preparing playback.')
        times = None
        if not video:
            try:
                indices = None if first == 0 and last + 1 == metadata.ImageCount else np.arange(first, last + 1)
                times = reader.capture_timestamps_from_trigger(indices)
            except ValueError:
                # A truncated optional time tag should not prevent watching the frames.
                pass
        image_tools = ImageTools()
        count = last - first + 1
        offsets = array('Q', [0])
        total_bytes = 0
        check_at = 0
        available = plan.available_bytes
        next_progress = 0.
        shape = None
        # TemporaryFile unlinks immediately on POSIX and uses delete-on-close
        # on Windows. A crash cannot leave a multi-GB proxy waiting for cleanup.
        data = tempfile.TemporaryFile(prefix='pca-playback-', dir=directory)
        try:
            if progress is not None:
                progress(0, count)
            for done, index in enumerate(range(first, last + 1), start=1):
                _check_cancel(cancel)
                raw = reader.get_img(index)
                image = raw if video else render_cine_image(raw, metadata, settings, image_tools)
                pixels = _display_pixels(image, plan.width, plan.height)
                if shape is None:
                    shape = pixels.shape
                elif pixels.shape != shape:
                    raise ValueError('The frame format changed within the selected range.')
                block = _encode(pixels)
                _check_cancel(cancel)
                if total_bytes >= check_at:
                    free = max(0, shutil.disk_usage(directory).free - _RESERVE)
                    available = min(plan.available_bytes, total_bytes + free)
                    check_at = total_bytes + _SPACE_CHECK_INTERVAL
                if total_bytes + block.nbytes > available:
                    raise OSError(errno.ENOSPC, _SPACE_ERROR)
                data.write(block)
                total_bytes += block.nbytes
                offsets.append(total_bytes)
                now = time.monotonic()
                if progress is not None and (now >= next_progress or done == count):
                    progress(done, count)
                    next_progress = now + .1
            _check_cancel(cancel)
            data.flush()
            return PreparedPlayback(path, settings, metadata, first, last, plan, shape, data, offsets, times)
        except BaseException:
            data.close()
            raise
