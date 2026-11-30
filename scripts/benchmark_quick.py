"""Benchmark one Quick browser serving one or two visible projections.

Install the SideView build under test with its Quick extra, then run
python scripts/benchmark_quick.py --consumers 1 and repeat with --consumers 2.
Use fresh processes and the same exposed screen and Qt platform plugin.

Metrics cover steady streaming and a separate phase of serial PNG captures
with projections still active. Scene Graph timing ends at frameSwapped (queued
for presentation), so it excludes compositor and display latency.
Controller JPEG deliveries are observed downstream of its mailbox. Only gaps
in projection revisions bracketed by swaps are counted as skips.
CPU is expressed relative to one logical core, and RSS is sampled working set.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import sys
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, perf_counter_ns

import shiboken6
from PySide6.QtCore import QByteArray, QEventLoop, QObject, Qt, QTimer, QUrl, qVersion
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow

from sideview import __version__
from sideview.quick import register_types

if __package__:
    from .benchmark_workload import HTML, TITLE
else:
    from benchmark_workload import HTML, TITLE

try:
    import psutil
except ImportError:
    psutil = None

QML = b"""
import QtQuick
import QtQuick.Controls
import SideView

ApplicationWindow {
    id: root
    visible: true
    width: 850
    height: 530
    color: "#182334"
    title: "SideView Quick projection benchmark"
    required property url home
    required property string profileRoot
    required property int consumers
    required property int capFps
    required property int capWidth
    required property int capHeight

    SideView {
        id: browser
        objectName: "browser"
        x: 12; y: 35; width: 620; height: 460
        url: root.home
        sessionId: "quick-benchmark"
        sessionDataRoot: root.profileRoot
        projectionMaxFps: root.capFps
        projectionMaxWidth: root.capWidth
        projectionMaxHeight: root.capHeight
    }

    Column {
        x: 643; y: 35
        spacing: 12
        SideViewProjection {
            objectName: "projection0"
            width: 192; height: 144
            source: browser
        }
        SideViewProjection {
            objectName: "projection1"
            width: 192; height: 144
            source: root.consumers === 2 ? browser : null
            visible: root.consumers === 2
        }
    }
}
"""


def latency_summary(samples_ns: list[int]) -> dict:
    ordered = sorted(samples_ns)
    return {
        "samples": len(ordered),
        **{
            f"p{percentile}_ms": (
                round(ordered[math.ceil(len(ordered) * percentile / 100) - 1] / 1e6, 3)
                if ordered
                else None
            )
            for percentile in (50, 95)
        },
    }


class SceneGraphProbe:
    def __init__(self, browser, window: QQuickWindow, projections: list) -> None:
        self.lock = Lock()
        self.active = False
        self.pending = {}
        self.presented: list[list[tuple[int, int]]] = [[] for _ in projections]
        self.controller_deliveries = 0
        self.publications = 0
        self.image_size = None
        self.window_swaps = 0
        # frameSynchronized is relayed to the GUI thread, possibly after
        # frameSwapped. Observe its render-thread precursor directly.
        self.connections = [
            projection._framePrepared.connect(
                lambda revision, i=index: self.synchronized(i, revision),
                Qt.ConnectionType.DirectConnection,
            )
            for index, projection in enumerate(projections)
        ]
        self.connections.extend(
            [
                window.beforeSynchronizing.connect(
                    self.begin_sync, Qt.ConnectionType.DirectConnection
                ),
                window.frameSwapped.connect(self.swapped, Qt.ConnectionType.DirectConnection),
                browser._producer.frameChanged.connect(self.published),
                browser._controller.frameStreamFrame.connect(self.received),
            ]
        )

    def begin_sync(self) -> None:
        with self.lock:
            self.pending.clear()

    def synchronized(self, index: int, revision: int) -> None:
        timestamp = perf_counter_ns()
        with self.lock:
            if self.active:
                self.pending[index] = (revision, timestamp)

    def swapped(self) -> None:
        timestamp = perf_counter_ns()
        with self.lock:
            if self.active:
                self.window_swaps += 1
                for index, (revision, synchronized_at) in self.pending.items():
                    self.presented[index].append((revision, timestamp - synchronized_at))
            self.pending.clear()

    def published(self, image: QImage) -> None:
        # Both this signal and the phase transitions run on the GUI thread.
        if self.active and not image.isNull():
            self.publications += 1
            if self.image_size is None:
                self.image_size = [image.width(), image.height()]

    def received(self, _data: bytes) -> None:
        if self.active:
            self.controller_deliveries += 1

    def measure(self, seconds: float) -> dict:
        with self.lock:
            start = perf_counter_ns()
            self.active = True
        try:
            event_loop_delay(seconds)
        finally:
            with self.lock:
                elapsed = (perf_counter_ns() - start) / 1e9
                self.active = False
            for connection in self.connections:
                QObject.disconnect(connection)
            self.connections.clear()
        projections = []
        for frames in self.presented:
            revisions = [revision for revision, _ in frames]
            projections.append(
                {
                    "presented": len(frames),
                    "fps": round(len(frames) / elapsed, 2),
                    "revision_gaps_between_swaps": sum(
                        current - previous - 1 for previous, current in pairwise(revisions)
                    ),
                    "synchronize_to_swap": latency_summary([duration for _, duration in frames]),
                }
            )
        return {
            "seconds": round(elapsed, 3),
            "window_swaps": self.window_swaps,
            "controller_jpeg_deliveries": self.controller_deliveries,
            "publications": self.publications,
            "publication_fps": round(self.publications / elapsed, 2),
            "published_size_px": self.image_size,
            "projections": projections,
        }


class ProcessSampler:
    """Sample the app and descendants without double-counting process lifetimes."""

    def __init__(self) -> None:
        self.process = psutil.Process()
        self.app_pid = self.process.pid
        self.samples = []
        self.incomplete = False
        self.timer = QTimer()
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.sample)

    def sample(self) -> None:
        timestamp = perf_counter_ns()
        processes = {}
        for process in [self.process, *self.process.children(recursive=True)]:
            try:
                with process.oneshot():
                    times = process.cpu_times()
                    processes[(process.pid, process.create_time())] = (
                        times.user + times.system,
                        process.memory_info().rss,
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                self.incomplete = True
        self.samples.append((timestamp, processes))

    def results(self) -> dict:
        start, initial = self.samples[0]
        end, final = self.samples[-1]
        common = initial.keys() & final.keys()
        app = next(key for key in common if key[0] == self.app_pid)
        stable = all(sample.keys() == common for _, sample in self.samples)
        cpu_scale = 100e9 / (end - start)
        return {
            "samples": len(self.samples),
            "logical_cores": psutil.cpu_count(),
            "app_cpu_pct_one_core": round((final[app][0] - initial[app][0]) * cpu_scale, 2),
            "tree_cpu_pct_one_core": round(
                sum(final[key][0] - initial[key][0] for key in common) * cpu_scale, 2
            ),
            "app_peak_rss_mib": round(max(sample[app][1] for _, sample in self.samples) / 2**20, 2),
            "tree_peak_rss_mib": round(
                max(sum(rss for _, rss in sample.values()) for _, sample in self.samples) / 2**20,
                2,
            ),
            "descendants_at_end": len(final) - 1,
            "tree_samples_complete": stable and not self.incomplete,
        }


def event_loop_delay(seconds: float) -> None:
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.timeout.connect(loop.quit)
    timer.start(max(1, round(seconds * 1000)))
    loop.exec()


def wait_until(predicate, description: str, timeout: float = 12) -> None:
    deadline = monotonic() + timeout
    while not predicate():
        if monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {description}")
        event_loop_delay(0.015)


def benchmark(browser, window: QQuickWindow, projections: list, args) -> dict:
    synchronized = set()
    connections = [
        projection.frameSynchronized.connect(lambda _revision, i=index: synchronized.add(i))
        for index, projection in enumerate(projections)
    ]

    def ready() -> bool:
        if browser.property("initializationState") == "error":
            raise RuntimeError(browser.property("errorString"))
        return (
            browser.property("initializationState") == "ready"
            and browser.property("title") == TITLE
            and not browser.property("loading")
            and len(synchronized) == len(projections)
        )

    try:
        wait_until(ready, "browser navigation and all projections", timeout=12)
    except TimeoutError as exc:
        diagnostics = {
            name: browser.property(name)
            for name in ("initializationState", "title", "loading", "projectionMode", "errorString")
        }
        raise RuntimeError(
            f"{exc}. Browser={diagnostics}, exposed={window.isExposed()}, "
            f"synchronized={len(synchronized)}/{len(projections)}"
        ) from exc
    finally:
        for connection in connections:
            QObject.disconnect(connection)
    event_loop_delay(args.warmup)
    if "PySide6.QtWidgets" in sys.modules:
        raise RuntimeError("QtWidgets was loaded in the Quick benchmark process")

    # Read-only instrumentation of the existing producer and its ingress.
    mode = browser.property("projectionMode")
    resources = ProcessSampler() if psutil is not None else None
    if resources is not None:
        resources.sample()
        resources.timer.start()
    try:
        streaming = SceneGraphProbe(browser, window, projections).measure(args.seconds)
    finally:
        if resources is not None:
            resources.timer.stop()
    if resources is not None:
        resources.sample()
    if streaming["publications"] == 0 or any(
        row["presented"] == 0 for row in streaming["projections"]
    ):
        raise RuntimeError("No live frames reached one or more projections")
    if browser.property("projectionMode") != mode:
        raise RuntimeError("Projection transport changed during the measurement")
    if mode != "native":
        streaming["controller_jpeg_deliveries"] = None

    return {
        "window_dpr": window.devicePixelRatio(),
        "refresh_rate_hz": window.screen().refreshRate(),
        "graphics_api": window.rendererInterface().graphicsApi().name,
        "projection_mode": mode,
        "streaming": streaming,
        "resources": resources.results() if resources is not None else None,
        "capture_frame_png": capture_latency(browser, args.captures),
    }


def capture_latency(browser, count: int) -> dict:
    pending = {}
    durations = []
    image_size = None

    def finished(request: int, data: QByteArray, error: str) -> None:
        pending[request] = (perf_counter_ns(), data, error)

    browser.captureFinished.connect(finished)
    try:
        for _ in range(count):
            start = perf_counter_ns()
            request = browser.captureFrame()
            if not request:
                raise RuntimeError(browser.property("errorString") or "Could not request a capture")
            wait_until(
                lambda request=request: request in pending, f"captureFrame request {request}"
            )
            end, data, error = pending.pop(request)
            if error or data.isEmpty():
                raise RuntimeError(error or "captureFrame returned an empty PNG")
            durations.append(end - start)
            if image_size is None:
                image = QImage.fromData(data, "PNG")
                if image.isNull():
                    raise RuntimeError("captureFrame did not return a decodable PNG")
                image_size = [image.width(), image.height()]
    finally:
        browser.captureFinished.disconnect(finished)
    return {"size_px": image_size, **latency_summary(durations)}


def run_benchmark(engine: QQmlApplicationEngine, folder: Path, args) -> dict:
    home = folder / "index.html"
    home.write_text(HTML, encoding="utf-8")
    failed = False

    def creation_failed(_url: QUrl) -> None:
        nonlocal failed
        failed = True

    engine.objectCreationFailed.connect(creation_failed)
    engine.setInitialProperties(
        {
            "home": QUrl.fromLocalFile(str(home)),
            "profileRoot": str(folder),
            "consumers": args.consumers,
            "capFps": args.fps,
            "capWidth": args.max_width,
            "capHeight": args.max_height,
        }
    )
    engine.loadData(QByteArray(QML), QUrl.fromLocalFile(str(folder / "Benchmark.qml")))
    wait_until(lambda: failed or bool(engine.rootObjects()), "benchmark QML")
    if failed:
        raise RuntimeError("Could not load benchmark QML")
    window = engine.rootObjects()[0]
    try:
        browser = window.findChild(QObject, "browser")
        projections = [window.findChild(QObject, f"projection{i}") for i in range(args.consumers)]
        return benchmark(browser, window, projections, args)
    finally:
        window.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--consumers", type=int, choices=(1, 2), required=True)
    parser.add_argument("--seconds", type=float, default=12.0)
    parser.add_argument("--warmup", type=float, default=3.0)
    parser.add_argument("--fps", type=int, default=15)
    parser.add_argument("--max-width", type=int, default=480)
    parser.add_argument("--max-height", type=int, default=360)
    parser.add_argument("--captures", type=int, default=40)
    parser.add_argument("--output", type=Path, help="Write the JSON report to this file.")
    args = parser.parse_args()
    if (
        not all(math.isfinite(value) for value in (args.seconds, args.warmup))
        or min(args.seconds, args.warmup, args.fps, args.max_width, args.max_height, args.captures)
        <= 0
    ):
        parser.error("Duration, warmup, capture count, FPS and dimensions must be positive")

    app = QGuiApplication([])
    register_types()
    with TemporaryDirectory(
        prefix="sideview-quick-bench-", ignore_cleanup_errors=True
    ) as directory:
        engine = QQmlApplicationEngine()
        try:
            results = run_benchmark(engine, Path(directory), args)
        finally:
            shiboken6.delete(engine)
            app.processEvents()
    report = json.dumps(
        {
            "sideview": __version__,
            "qt": qVersion(),
            "qpa": app.platformName(),
            "platform": platform.platform(),
            "settings": {name: value for name, value in vars(args).items() if name != "output"},
            **results,
        },
        indent=2,
    )
    if args.output is None:
        print(report)
    else:
        args.output.write_text(report + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
