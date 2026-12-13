"""Read synchronized monochrome stereo pairs without applying viewer effects."""

import csv
import math
from pathlib import Path
import re
import shutil
from threading import RLock

import numpy as np
from PIL import Image

from cine_metadata import CineHandler
from multi_cine_timing import CaptureClock


_VIEWS = ("Camera_1", "Camera_2")


def _stack(folder):
    if not folder.is_dir():
        raise ValueError("Choose the folder containing Camera_1 and Camera_2 TIFF folders.")
    files = {}
    for path in folder.iterdir():
        if path.name.startswith(".") or path.suffix.lower() not in (".tif", ".tiff"):
            continue
        key = path.stem.casefold()
        if key in files:
            raise ValueError(f"Duplicate frame name in {folder.name}: {key}.")
        files[key] = path
    return files


def _natural(name):
    return tuple(int(v) if v.isdecimal() else v for v in re.split(r"(\d+)", name))


def _header(path):
    with Image.open(path) as image:
        if (
            image.format != "TIFF"
            or image.n_frames != 1
            or image.mode not in ("L", "I;16", "I;16B", "I;16L")
            or image.tag_v2.get(274, 1) != 1
            or image.tag_v2.get(262) != 1
        ):
            raise ValueError(
                f"{path.name} must be a single, upright, black-zero monochrome 8- or 16-bit TIFF."
            )
        return (*image.size, 8 if image.mode == "L" else 16)


def _check_timing(times, fps):
    if not np.isfinite(times).all() or np.any(np.diff(times, axis=1) <= 0):
        raise ValueError("Camera timestamps must be finite and increase with frame number.")
    gaps = np.diff(times, axis=1) * fps
    if np.any((gaps < 0.5) | (gaps > 1.5)):
        raise ValueError(
            "Capture timestamps show a gap or the wrong frame rate. Use consecutive synchronized frames."
        )
    skew = np.max(np.abs(times[0] - times[1]))
    if skew * fps > 0.25:
        raise ValueError(
            "Stereo timing differs by more than ¼ frame. Check camera triggers and matching frame numbers."
        )
    return f"Maximum trigger skew {skew * 1e6:.3g} µs"


class StereoSource:
    """Open with open_source(). Methods take zero-based pair indices, including both endpoints."""

    def __init__(self):
        self._lock = RLock()
        self._readers = []
        self._closed = False
        self.paths = None
        self.times = None
        self.serials = ("", "")
        self.fps = 0.0
        self.note = ""

    @property
    def count(self):
        return len(self.frames)

    def _open_tiffs(self, folder):
        a, b = (_stack(folder / name) for name in _VIEWS)
        if len(a) < 2 or a.keys() != b.keys():
            raise ValueError("Use at least two matching TIFF filenames in Camera_1 and Camera_2.")
        names = sorted(a, key=_natural)
        if len(set(map(_natural, names))) != len(names):
            raise ValueError("Two TIFFs appear to have the same frame number. Check zero padding.")
        self.paths = tuple(tuple(stack[name] for name in names) for stack in (a, b))
        shape = _header(a[names[0]])
        for left, right in zip(*self.paths):
            if left.samefile(right):
                raise ValueError("Choose distinct files for camera 1 and camera 2.")
            if _header(left) != shape or _header(right) != shape:
                raise ValueError(f"TIFF size or bit depth changes at {left.name}.")
        self.width, self.height, self.bits = shape
        self.frames = np.arange(1, len(names) + 1, dtype=np.int64)
        self.note = "Paired by filename. Confirm both cameras were synchronized."
        manifest = folder / "frame_map.csv"
        if not manifest.exists():
            return
        with manifest.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        try:
            if [r["filename"].casefold() for r in rows] != [p.name.casefold() for p in self.paths[0]]:
                raise ValueError("Frame map filenames or order differ from the TIFFs.")
            self.frames = np.asarray([int(r["cine_frame"]) for r in rows], dtype=np.int64)
            if np.any(np.diff(self.frames) != 1):
                raise ValueError("Use consecutive Cine frame numbers.")
            rates = {float(r["capture_fps"] or 0) for r in rows}
            if len(rates) != 1 or not math.isfinite(min(rates)) or min(rates) < 0:
                raise ValueError("Use a single valid capture FPS.")
            self.fps = rates.pop()
            self.serials = tuple(rows[0].get(f"camera_{c}_serial", "") for c in (1, 2))
            stamps = [[r.get(f"camera_{c}_trigger_s", "") for r in rows] for c in (1, 2)]
            if any(any(view) for view in stamps):
                if not self.fps:
                    raise ValueError("Provide capture FPS with trigger times.")
                self.times = np.asarray(stamps, dtype=float)
                self.note = _check_timing(self.times, self.fps)
        except (ValueError, KeyError, AttributeError, TypeError, OverflowError) as error:
            raise ValueError(f"Check frame_map.csv. {error}") from error

    def _open_cines(self, left, right):
        if left.samefile(right):
            raise ValueError("Choose two distinct camera recordings.")
        for path in (left, right):
            reader = CineHandler()
            self._readers.append(reader)
            reader.load_cine(str(path))
            if reader.metadata.CFA != "Mono" or reader.metadata.PcaRendered:
                raise ValueError("Choose original monochrome Cines for stereo DIC.")
        a, b = (reader.metadata for reader in self._readers)
        if (a.ImWidth, a.ImHeight, a.RealBPP) != (b.ImWidth, b.ImHeight, b.RealBPP):
            raise ValueError("Match the image size and sensor bit depth on both cameras.")
        if (a.FirstImageNo, a.ImageCount) != (b.FirstImageNo, b.ImageCount) or a.ImageCount < 2:
            raise ValueError("Use the same native frame range in both Cines, with at least two pairs.")
        if (
            not math.isfinite(a.FrameRate)
            or a.FrameRate <= 0
            or not math.isclose(a.FrameRate, b.FrameRate, rel_tol=1e-6)
            or a.fDecimation != 1
            or b.fDecimation != 1
        ):
            raise ValueError("Choose two Cines recorded at the same capture FPS with no skipped frames.")
        self.width, self.height, self.bits = a.ImWidth, a.ImHeight, a.RealBPP
        self.fps = a.FrameRate
        self.frames = np.arange(a.ImageCount, dtype=np.int64) + a.FirstImageNo
        self.serials = (a.Serial or "", b.Serial or "")
        clocks = [CaptureClock.from_handler(reader) for reader in self._readers]
        if any(clock.estimated for clock in clocks):
            self.note = "Timing estimated from frame numbers. Confirm both cameras were synchronized."
        else:
            self.times = np.array([clock.times for clock in clocks])
            self.note = _check_timing(self.times, self.fps)

    def _check_index(self, i):
        if isinstance(i, bool) or not isinstance(i, (int, np.integer)) or not 0 <= i < self.count:
            raise ValueError("Choose a frame inside the stereo pair range.")

    def _pair(self, i):
        self._check_index(i)
        with self._lock:
            if self._closed:
                raise ValueError("This stereo pair is closed.")
            if self.paths is not None:
                pair = []
                for stack in self.paths:
                    with Image.open(stack[i]) as image:
                        pair.append(np.asarray(image, dtype=np.uint8 if self.bits == 8 else np.uint16))
            else:
                pair = [reader.get_img(int(i)) for reader in self._readers]
            if any(im.shape != (self.height, self.width) for im in pair):
                raise ValueError("Stereo frame dimensions changed. Reopen the source.")
            # Both cameras use the same constant, reversible scaling. No exposure
            # auto-stretch, per-frame normalization or display curves enter DIC.
            shift = (16 if self.bits > 8 else 8) - self.bits
            if shift:
                if any(im.max() >= 1 << self.bits for im in pair):
                    raise ValueError("Decoded pixels exceed the declared Cine bit depth.")
                pair = [im << shift for im in pair]
            return tuple(pair)

    def read(self, i):
        """Return two unmodified-size, single-channel 8-bit previews."""
        return tuple(
            np.ascontiguousarray(im if self.bits <= 8 else (im >> 8).astype(np.uint8)) for im in self._pair(i)
        )

    def stage(self, dest, first, last, progress=None, cancel=None):
        """Stream a selected range to a new or empty directory. Never write over source data."""
        self._check_index(first)
        self._check_index(last)
        if first >= last:
            raise ValueError("Select a reference and at least one subsequent stereo pair.")
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if any(dest.iterdir()):
            raise ValueError("Stage stereo data in an empty directory.")
        total = int(last - first + 1)
        digits = max(4, len(str(total)))
        needed = total * 2 * (self.width * self.height * (2 if self.bits > 8 else 1) + 4096)
        if shutil.disk_usage(dest).free < needed:
            raise OSError(
                f"Allow at least {needed / 1e9:.2f} GB for stereo TIFFs or shorten the frame range."
            )
        folders = [dest / name for name in _VIEWS]
        for folder in folders:
            folder.mkdir()
        with (dest / "frame_map.csv").open("x", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                (
                    "filename",
                    "cine_frame",
                    "capture_fps",
                    "camera_1_serial",
                    "camera_2_serial",
                    "camera_1_trigger_s",
                    "camera_2_trigger_s",
                )
            )
            for done, i in enumerate(range(first, last + 1), 1):
                if cancel and cancel():
                    raise InterruptedError("Stereo preparation cancelled.")
                name = f"frame_{done:0{digits}d}.tif"
                for folder, image in zip(folders, self._pair(i)):
                    with (folder / name).open("xb") as out:
                        Image.fromarray(image).save(out, format="TIFF")
                stamps = ("", "") if self.times is None else self.times[:, i]
                writer.writerow((name, self.frames[i], self.fps or "", *self.serials, *stamps))
                if progress:
                    progress(done, total)
        return dest

    def close(self):
        with self._lock:
            self._closed = True
            for reader in self._readers:
                reader.close()
            self._readers.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def open_source(path1, path2=None):
    """Open a folder of Camera_1 and Camera_2 TIFFs, or two Cines in calibration order."""
    source = StereoSource()
    try:
        if path2 is None:
            source._open_tiffs(Path(path1).resolve())
        else:
            source._open_cines(Path(path1).resolve(), Path(path2).resolve())
        return source
    except Exception:
        source.close()
        raise
