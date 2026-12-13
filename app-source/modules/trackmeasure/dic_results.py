"""Measured stereo surfaces. All indices are zero based in PCA.
The portable result stores numeric arrays and display images, never pickled objects.
"""

from dataclasses import dataclass
from functools import cached_property
import io
import json
import os
from pathlib import Path
import tempfile
import zipfile

import cv2
import numpy as np

METRICS = (
    (
        "Shape change",
        "mm",
        "Motion after aligning each measured patch to the first pair to remove travel and rotation.",
    ),
    ("Total motion", "mm", "3D distance from each initial position, including travel and rotation."),
    ("Stereo error", "px", "Reprojection error in image pixels. Smaller values indicate better agreement."),
    ("Match cost", "", "The worse of the two matching costs. Smaller means a closer match."),
    (
        "Surface strain",
        "%",
        "Largest absolute principal Green–Lagrange strain from a local two-ring surface fit.",
    ),
)
FIELDS = (
    "points",
    "aligned",
    "residual",
    "faces",
    "visible",
    "leftXY",
    "rightXY",
    "error",
    "cost",
    "baseline",
    "calibrationError",
    "cameras",
    "rotation",
    "boards",
    "boardSquares",
    "up",
    "tee",
    "groundZ",
    "ballRadius",
)


def surface_strain(ref, current, faces):
    """Largest absolute principal Green–Lagrange surface strain, in percent.

    Fit the local 3-D map with reference face-area weights over a two-ring
    neighborhood. Project the reference onto its best fit tangent plane,
    and use the same plane to fit *both* metrics, so any rigid motion gives
    zero even for curved surfaces. Only faces seen in both views contribute.
    """
    from scipy.sparse import coo_matrix

    n = len(ref)
    result = np.full(n, np.nan)
    if len(faces) == 0:
        return result
    # Do not cross holes or join unconnected patches.
    row, col = faces.T[[0, 1, 2]].ravel(), faces.T[[1, 2, 0]].ravel()
    a, b, c = ref[faces.T]
    area = np.linalg.norm(np.cross(b - a, c - a), axis=1)
    graph = coo_matrix((np.tile(area, 3), (row, col)), shape=(n, n)).tocsr()
    graph = graph + graph.T
    weights = np.asarray(graph.sum(axis=1)).ravel()
    graph.data[:] = 1.0
    graph.setdiag(1.0)
    graph = (graph @ graph).tocsr()
    graph.data[:] = 1.0
    count = np.diff(graph.indptr)
    ids = np.flatnonzero((count >= 9) & (weights > 0))
    if not len(ids):
        return result
    sub = graph[ids]
    src = np.repeat(np.arange(len(ids)), count[ids])
    dst = sub.indices
    w = weights[dst]
    w = w / np.maximum(np.bincount(src, weights=w)[src], 1e-30)

    def combine(x):
        return np.add.reduceat(x, sub.indptr[:-1], axis=0)

    def centered(p):
        x = p[dst]
        return x - combine(x * w[:, None])[src]

    x, y = centered(ref), centered(current)
    cov = combine(x[:, :, None] * (x * w[:, None])[:, None, :])
    eig, basis = np.linalg.eigh(cov)
    flat = (eig[:, 1] > 1e-6 * eig[:, 2]) & (eig[:, 1] > 1e-16)
    dual = basis[:, :, 1:] / np.maximum(eig[:, None, 1:], 1e-16)
    F = combine(y[:, :, None] * (x * w[:, None])[:, None, :]) @ dual
    principal = (np.linalg.eigvalsh(F.transpose(0, 2, 1) @ F) - 1) * 0.5
    result[ids[flat]] = np.max(np.abs(principal[flat]), axis=1) * 100
    return result


@dataclass
class Measurement:
    data: dict
    frames: np.ndarray
    fps: float
    title: str
    path: Path

    def __post_init__(self):
        d = self.data
        n, self.count = d["residual"].shape
        t = self.count
        f = len(d["faces"])
        dims = dict(
            points=(n, 3, t),
            aligned=(n, 3, t),
            leftXY=(n, 2, t),
            rightXY=(n, 2, t),
            error=(n, t),
            cost=(n, t),
            faces=(f, 3),
            visible=(f, t),
        )
        if (
            not 0 < n * t <= 24_000_000
            or not 0 < f <= 6 * n
            or self.frames.shape != (t,)
            or self.frames.dtype.kind not in "iu"
            or not 0 <= self.fps <= 1e10
            or not isinstance(self.title, str)
            or not all(d[k].shape == dim for k, dim in dims.items())
            or any(a.dtype.kind not in "biuf" for a in d.values())
            or d["faces"].dtype.kind not in "iu"
            or d["faces"].min() < 0
            or d["faces"].max() >= n
        ):
            raise ValueError("Invalid stereo mesh dimensions or indices.")
        self.title = self.title[:128]
        d["visible"] = d["visible"].astype(bool)
        if not d["visible"][:, 0].any():
            raise ValueError("No measured surface on the reference pair.")
        self.nodes = np.zeros((n, t), bool)
        for i in range(t):
            self.nodes[self.faces(i), i] = True
        for k in ("points", "aligned"):
            if not np.all(np.isfinite(d[k]).all(axis=1)[self.nodes]):
                raise ValueError("A visible triangle is missing a position.")
        if (
            not np.isfinite(d["points"][self.nodes.any(axis=1), :, 0]).all()
            or not np.isfinite(d["residual"][self.nodes]).all()
        ):
            raise ValueError("Visible vertices need a reference position and a finite residual.")
        self.p95 = np.full(t, np.nan)
        for i in range(t):
            v = d["residual"][self.nodes[:, i], i]
            if len(v):
                self.p95[i] = np.percentile(v, 95, method="hazen")
        if not np.isfinite(self.p95).any():
            raise ValueError("No measured motion.")
        self.peak = int(np.nanargmax(self.p95))
        self._limits = {}

    def image(self, index, camera):
        name = f"preview/{index}_{camera}.png"
        # Keep the in-memory surface and timeline usable if a preview is
        # missing, damaged, or the drive is ejected during playback.
        try:
            with zipfile.ZipFile(self.path) as z:
                if z.getinfo(name).file_size > 64_000_000:
                    return None
                return cv2.imdecode(np.frombuffer(z.read(name), np.uint8), cv2.IMREAD_GRAYSCALE)
        except (OSError, KeyError, ValueError, zipfile.BadZipFile, cv2.error):
            return None

    def faces(self, i):
        return self.data["faces"][self.data["visible"][:, i]]

    @cached_property
    def distance(self):
        p = self.data["points"]
        return np.linalg.norm(p - p[:, :, :1], axis=1)

    def metric(self, i, mode):
        if mode == 4:
            return surface_strain(self.data["points"][:, :, 0], self.data["points"][:, :, i], self.faces(i))
        return self._values(mode)[:, i]

    def _values(self, mode):
        if mode == 1:
            return self.distance
        return self.data[("residual", None, "error", "cost")[mode]]

    def limit(self, mode):
        if mode == 4:
            return 10.0
        if mode not in self._limits:
            vals = self._values(mode)[self.nodes]
            vals = vals[np.isfinite(vals)]
            hi = float(np.percentile(vals, 99.9)) if len(vals) else 0.0
            unit = 10 ** np.floor(np.log10(max(hi, 0.001)))
            self._limits[mode] = float(
                unit * next(x for x in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12) if x * unit >= hi)
            )
        return self._limits[mode]

    def csv(self, path, index=None):
        # Export the actual values, never the exaggerated display geometry.
        with open(path, "w", encoding="utf-8") as file:
            file.write(
                "pair,frame,elapsed_ms,node,x_mm,y_mm,z_mm,dx_mm,dy_mm,dz_mm,residual_mm,stereo_error_px,match_cost\n"
            )
            for i in range(self.count) if index is None else [index]:
                nodes = np.flatnonzero(self.nodes[:, i])
                xyz = self.data["points"][nodes, :, i]
                displacement = xyz - self.data["points"][nodes, :, 0]
                pre = np.broadcast_to(
                    [i + 1, self.frames[i], 1000 * i / self.fps if self.fps else np.nan], (len(nodes), 3)
                )
                columns = np.column_stack(
                    [
                        pre,
                        nodes,
                        xyz,
                        displacement,
                        *[self.data[k][nodes, i] for k in ("residual", "error", "cost")],
                    ]
                )
                np.savetxt(file, columns, delimiter=",", fmt=["%d", "%d", "%.9g", "%d"] + ["%.9g"] * 9)


def load_result(path):
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as z:
            if z.getinfo("session.json").file_size > 8_000_000:
                raise ValueError("Oversized result header.")
            meta = json.loads(z.read("session.json"))
            if (
                meta["version"] != 1
                or sum(i.file_size for i in z.infolist() if i.filename.endswith(".npy")) > 3_000_000_000
            ):
                raise ValueError("Unknown or oversized result.")
            data = {
                k: np.load(io.BytesIO(z.read(k + ".npy")), allow_pickle=False)
                for k in FIELDS
                if k + ".npy" in z.NameToInfo
            }
        return Measurement(data, np.asarray(meta["frames"]), float(meta["fps"]), meta["title"], path)
    except (IndexError, TypeError, KeyError, zipfile.BadZipFile, EOFError, AttributeError) as exc:
        raise ValueError("Choose a valid PCA stereo DIC result (.pcadic).") from exc


def package_result(path, data, title, frames, fps, images, progress, cancel):
    """Write a standalone session atomically. A missing image never changes 3D data."""
    path = Path(path)
    path.parent.mkdir(exist_ok=True, parents=True)
    meta = dict(version=1, title=title, frames=list(map(int, frames)), fps=float(fps))
    numeric = {k: np.asarray(data[k]) for k in FIELDS if k in data}
    t = len(frames)
    for key in ("leftXY", "rightXY", "points", "aligned"):
        if numeric[key].ndim == 2:
            numeric[key] = numeric[key][:, :, None]
    result = Measurement(numeric, np.asarray(meta["frames"]), float(fps), title, path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".partial") as file:
        temp = Path(file.name)
    try:
        with zipfile.ZipFile(temp, "w", allowZip64=True) as z:
            z.writestr("session.json", json.dumps(meta))
            for k, v in numeric.items():
                if cancel():
                    raise InterruptedError()
                buf = io.BytesIO()
                np.save(buf, v, allow_pickle=False)
                z.writestr(k + ".npy", buf.getvalue(), zipfile.ZIP_DEFLATED, compresslevel=1)
            for i in range(t):
                if cancel():
                    raise InterruptedError()
                for cam, image in enumerate(images(i)):
                    if image is None:
                        continue
                    image = np.asarray(image)
                    if image.dtype == np.uint16:
                        image = (image >> 8).astype(np.uint8)
                    if image.dtype != np.uint8 or image.ndim != 2:
                        raise ValueError("Expected a monochrome preview.")
                    ok, raw = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 1])
                    if not ok:
                        raise ValueError("Could not prepare a stereo preview.")
                    z.writestr(f"preview/{i}_{cam}.png", raw.tobytes())
                progress(i + 1, t)
        if cancel():
            raise InterruptedError()
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return result
