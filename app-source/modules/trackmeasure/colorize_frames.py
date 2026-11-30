"""Source-local color references, decoded display frames and streaming movie export."""
from concurrent.futures import CancelledError
from pathlib import Path
import math

import cv2
from pyphantom_image.imagetools import ImageTools

from colorize_engine import ColorHint, Colorizer
from video_export import ExportCancelled, video_frame, write_video_frames
from viewer_effects import default_image_settings
from viewer_media import VideoReader, open_media
from viewer_processing import render_cine_image


def default_colorize_settings():
    return dict(path='', position=0, hints=[], strength=1.0, coverage=.5, fps=30.0, first=0, last=None)


def validate_colorize_settings(settings):
    if not isinstance(settings, dict):
        raise ValueError('Invalid Colorize settings.')
    state = {k: settings.get(k, v) for k, v in default_colorize_settings().items()}
    if not isinstance(state['path'], str):
        raise ValueError('Invalid Colorize source path.')

    def index(n):
        return type(n) is int and 0 <= n < 2**31

    if (not index(state['position']) or not index(state['first']) or
            (state['last'] is not None and (not index(state['last']) or state['last'] < state['first']))):
        raise ValueError('Invalid Colorize frame range.')
    for key, minimum, maximum in [('fps', 1, 120), ('strength', 0, 1), ('coverage', 0, 1)]:
        v = state[key]
        if type(v) not in (float, int) or not math.isfinite(v) or not minimum <= v <= maximum:
            raise ValueError(f'Invalid Colorize {key}.')
    if not isinstance(state['hints'], list):
        raise ValueError('Invalid color references.')
    hints = []
    for item in state['hints']:
        if (not isinstance(item, dict) or not all(index(item.get(k)) for k in ('frame', 'x', 'y')) or
                not isinstance(item.get('rgb'), (list, tuple)) or len(item['rgb']) != 3 or
                not all(type(v) is int and 0 <= v <= 255 for v in item['rgb'])):
            raise ValueError('Invalid color reference.')
        hints.append(dict(frame=item['frame'], x=item['x'], y=item['y'], rgb=list(item['rgb'])))
    state['hints'] = hints
    return state


class ColorizeFrames:
    """Used by one worker at a time. Keep the input display transform fixed across the clip."""
    def __init__(self, path, position=0):
        self.path = path
        self.reader = open_media(path, initial_index=position)
        self.md = self.reader.metadata
        self.first = int(self.md.FirstImageNo)
        self.count = int(self.md.ImageCount)
        self.width, self.height = int(self.md.ImWidth), int(self.md.ImHeight)
        self.cancel = None
        self.image_tools = ImageTools()
        self.display_settings = default_image_settings(self.md)
        self._index = self._rgb = self._gray = None
        self.engine = Colorizer(self.gray, cancelled=self.cancelled)

    def cancelled(self):
        return self.cancel is not None and self.cancel.is_set()

    def close(self):
        self.reader.close()

    def original(self, index):
        if self.cancelled():
            raise CancelledError()
        if index != self._index:
            raw = self.reader.get_img(index)
            display = (raw if isinstance(self.reader, VideoReader) else
                       render_cine_image(raw, self.md, self.display_settings, self.image_tools))
            rgb = video_frame(display, pad_even=False)
            self._rgb = rgb
            self._gray = None
            self._index = index
        return self._rgb

    def gray(self, index):
        rgb = self.original(index)
        if self._gray is None:
            self._gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        return self._gray

    def hints(self, values):
        result = []
        for h in values:
            if h['frame'] >= self.count or h['x'] >= self.width or h['y'] >= self.height:
                raise ValueError('A saved color reference falls outside this source.')
            result.append(ColorHint(h['frame'], h['x'], h['y'], tuple(h['rgb'])))
        return result


def export_colorized(settings, destination, cancel, progress=None):
    state = validate_colorize_settings(settings)
    dest = Path(destination)
    if dest.suffix.lower() != '.mp4' or dest.resolve() == Path(state['path']).resolve():
        raise ValueError('Choose a separate MP4 file for the colorized movie.')
    source = ColorizeFrames(state['path'], state['first'])
    try:
        source.cancel = cancel
        hints = source.hints(state['hints'])
        first = state['first']
        last = source.count - 1 if state['last'] is None else state['last']
        if not 0 <= first <= last < source.count:
            raise ValueError('The export range is outside the source footage.')

        def frames():
            for index in range(first, last + 1):
                if cancel.is_set():
                    raise ExportCancelled()
                yield video_frame(source.engine.render(index, hints, state['strength'], coverage=state['coverage']))

        return write_video_frames(dest, frames(), source.width + source.width % 2,
                                  source.height + source.height % 2, state['fps'],
                                  last - first + 1, cancel, progress)
    except CancelledError as error:
        raise ExportCancelled() from error
    finally:
        source.close()
