"""Local, cancellable MATLAB bridge. The desktop MATLAB session is never reused."""

from collections import deque
import csv
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from PySide6.QtCore import QThread, Signal
import cv2

from app_runtime import resource_dir, user_data_dir
from dic_results import package_result, load_result

ROOT = Path(os.environ.get("PCA_DIC_ROOT") or Path.home() / "Phantom DIC").expanduser()
PRACTICE = {
    2: ("Golf · Test 2", "Golf/Test2/Results/DIC3Dstereo - Golf Test 2 practice.mat"),
    4: ("Golf · Test 4", "Golf/Results/DIC3Dstereo - Golf practice.mat"),
    0: ("Phone · Drop Shot 2", "Phone/Results/DIC3Dstereo - Phone practice.mat"),
}


def destination():
    return Path.home() / "Documents" / "PCA Jobs" / "Stereo DIC"


def sample_path(test):
    return user_data_dir() / "cache" / "dic" / f"practice-{test}.pcadic"


def matlab_binary():
    if os.getenv("PCA_MATLAB"):
        return Path(os.environ["PCA_MATLAB"])
    if sys.platform == "darwin":
        for app in sorted(Path("/Applications").glob("MATLAB*.app"), reverse=True):
            if (app / "bin/matlab").is_file():
                return app / "bin/matlab"
    return Path(shutil.which("matlab") or "matlab")


def run_matlab(work, config, progress, cancel):
    from scipy.io import loadmat

    program = matlab_binary()
    if not program.is_file():
        raise ValueError("MATLAB was not found. Install MATLAB or open an existing .pcadic result.")
    if config["mode"] in ("golf", "analyze") and not (ROOT / "DuoDIC").is_dir():
        raise ValueError(
            "The Phantom DIC folder needs DuoDIC with compiled Ncorr. You can still open saved results."
        )
    work = Path(work)
    request = work / "request.json"
    output = work / "output.mat"
    request.write_text(
        json.dumps(dict(config, root=str(ROOT), work=str(work), output=str(output))), encoding="utf-8"
    )
    shutil.copyfile(resource_dir() / "pca_stereo_dic.m", work / "pca_stereo_dic.m")
    # No user-supplied paths enter MATLAB expressions or a shell command.
    env = os.environ.copy()
    env["PCA_DIC_RUN"] = str(work)
    for name in (
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "PYTHONPATH",
        "QT_PLUGIN_PATH",
        "QT_QPA_PLATFORM",
    ):
        env.pop(name, None)
    args = [
        str(program),
        "-sd",
        str(work),
        "-batch",
        "cd(getenv('PCA_DIC_RUN'));pca_stereo_dic('request.json')",
    ]
    progress("Starting MATLAB", 0, 0)
    if sys.platform == "darwin" and (program.parent / "maca64").is_dir():
        args = ["/usr/bin/arch", "-arm64", "/bin/sh", *args]
    log = work / "matlab.log"
    tail = deque(maxlen=32)
    with log.open("wb") as destination, log.open("r", encoding="utf-8", errors="replace") as stream:
        proc = subprocess.Popen(
            args,
            cwd=work,
            stdout=destination,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
            stdin=subprocess.DEVNULL,
        )
        try:
            while True:
                if cancel():
                    raise InterruptedError()
                exit_code = proc.poll()
                for line in stream:
                    if line.strip():
                        tail.append(line.strip()[:500])
                    tick = re.search(r"PCA_PROGRESS (\d+) (\d+)", line)
                    frame = re.match(r"Frame (\d+) seed", line)
                    reconstruction = re.match(r"\s*(\d+) common ", line)
                    if reconstruction and config["mode"] == "golf":
                        progress(
                            "Reconstructing surface",
                            int(reconstruction[1]),
                            72 if config["test"] == 2 else 48,
                        )
                    elif tick:
                        label = dict(
                            golf="Matching speckles",
                            analyze="Matching speckles",
                            calibrate="Checking calibration",
                            import_="Reading MATLAB results",
                        )
                        progress(
                            label.get(config["mode"], "Reading MATLAB results"), *map(int, tick.groups())
                        )
                    elif frame and config["mode"] == "golf":
                        progress("Matching speckles", int(frame[1]), 144 if config["test"] == 2 else 96)
                if exit_code is not None:
                    break
                time.sleep(0.15)
        finally:
            if proc.poll() is None:
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    proc.terminate()
                try:
                    proc.wait(4)
                except subprocess.TimeoutExpired:
                    if os.name == "posix":
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        proc.kill()
                    proc.wait()
                # MATLAB's launcher may exit while an isolated helper is still alive.
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
    if exit_code or not output.exists():
        logging.error("DIC MATLAB output\n%s", "\n".join(tail))
        reason = [
            s
            for s in tail
            if not s.startswith(
                (
                    "PCA_PROGRESS",
                    "Error in ",
                    "Error using ",
                    "Trial License",
                    "MATLAB is exiting",
                    ">>",
                    "^",
                    "Frame ",
                    "{",
                    "}",
                )
            )
        ]
        raise ValueError(
            (" ".join(reason[-5:]) or "MATLAB stopped. Check the license, toolboxes and Ncorr setup.")[:480]
        )
    progress("Reading measured surfaces", 0, 0)
    return loadmat(output, verify_compressed_data_integrity=True)


def package_import(data, title, path, progress, cancel):
    count = data["residual"].shape[1]
    paths = [[Path(str(a.item())) for a in data[k].ravel()] for k in ("leftPaths", "rightPaths")]
    frames, fps = range(1, count + 1), 0
    if len(paths[0]) == len(paths[1]) == count:
        manifest = paths[0][0].parent.parent / "frame_map.csv"
        if manifest.is_file():
            with manifest.open(encoding="utf-8-sig") as file:
                mapping = {r["filename"]: r for r in csv.DictReader(file)}
            if all(p.name == q.name and p.name in mapping for p, q in zip(*paths)):
                frames = [int(mapping[p.name]["cine_frame"]) for p in paths[0]]
                fps = float(mapping[paths[0][0].name]["capture_fps"])

    def images(i):
        for camera in paths:
            if i >= len(camera) or not camera[i].is_file():
                yield None
            else:
                yield cv2.imread(str(camera[i]), cv2.IMREAD_GRAYSCALE)

    return package_result(
        path,
        data,
        title,
        frames,
        fps,
        images,
        lambda i, n: progress("Preparing synchronized views", i, n),
        cancel,
    )


def compute(config, progress, cancel, source=None):
    mode = config["mode"]
    if mode == "load":
        return load_result(config["path"])
    if mode == "source":
        from dic_sources import open_source

        return open_source(*config["paths"])
    args = config.copy()
    if mode == "sample":
        test = args["test"]
        title, relative = PRACTICE[test]
        mat, path = ROOT / relative, sample_path(test)
        if path.exists() and (not mat.exists() or path.stat().st_mtime_ns >= mat.stat().st_mtime_ns):
            return load_result(path)
        args.update(mode="import", mat=str(mat))
    elif mode in ("import", "golf", "analyze"):
        title = args.pop("title")
        stem = re.sub(r"[^\w -]+", "", title).strip()[:72] or "DIC"
        path = destination() / (stem + " " + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".pcadic")
    with tempfile.TemporaryDirectory(prefix="pca-dic-") as tmp:
        work = Path(tmp)
        if mode == "analyze":
            first, last = args.pop("span")
            if source.paths is None:
                folder = work / "pairs"
                source.stage(
                    folder, first, last, lambda i, n: progress("Reading stereo frames", i, n), cancel
                )
                stacks = [sorted((folder / name).glob("*.tif")) for name in ("Camera_1", "Camera_2")]
            else:
                stacks = [camera[first : last + 1] for camera in source.paths]
            args["left"], args["right"] = [list(map(str, stack)) for stack in stacks]
        if cancel():
            raise InterruptedError()
        data = run_matlab(work, args, progress, cancel)
        if mode == "calibrate":
            return data, (work / "checked.mat").read_bytes()
        if mode == "analyze":
            return package_result(
                path,
                data,
                title,
                source.frames[first : last + 1],
                args["fps"],
                lambda i: source.read(i + first),
                lambda i, n: progress("Saving stereo result", i, n),
                cancel,
            )
        return package_import(data, title, path, progress, cancel)


class AnalysisJob(QThread):
    progress = Signal(str, int, int)

    def __init__(self, config, source=None):
        super().__init__()
        self.config = config
        self.source = source
        self.stop = threading.Event()
        self.result = None
        self.problem = ""

    def run(self):
        try:
            if self.config["mode"] not in ("source", "calibrate"):
                from dic_mesh import warm_renderer

                self.progress.emit("Preparing 3D viewer", 0, 0)
                warm_renderer()
            self.result = compute(self.config, self.progress.emit, self.stop.is_set, self.source)
        except InterruptedError:
            self.stop.set()
        except Exception as exc:
            logging.exception("Stereo DIC %s failed", self.config["mode"])
            self.problem = str(exc) or type(exc).__name__
