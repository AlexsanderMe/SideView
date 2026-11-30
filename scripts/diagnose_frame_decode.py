import faulthandler
import runpy
from collections import deque
from contextlib import nullcontext
from threading import get_ident
from time import monotonic

import pytest
from PySide6 import QtCore, QtWidgets

from sideview.quick import _frames


app = QtWidgets.QApplication([])
cases = runpy.run_path("tests/test_quick_frames.py")
events = deque(maxlen=24)
producers = deque(maxlen=8)
worker_run = _frames._DecodeTask.run
producer_start = _frames.FrameProducer._start_decode
producer_init = _frames.FrameProducer.__init__


def log(*args):
    events.append((round(monotonic(), 4), get_ident(), *args))


def run(task):
    log("worker entered", id(task._result))
    try:
        worker_run(task)
    finally:
        log("worker returned", id(task._result))


def start(producer, frame, *, from_stream):
    log("submit", id(producer._decode_result), len(frame.data), from_stream)
    producer_start(producer, frame, from_stream=from_stream)


def init(producer, *args):
    producer_init(producer, *args)
    producers.append(producer)
    key = id(producer._decode_result)
    producer._decode_result.finished.connect(
        lambda image: log("signal delivered", key, image.isNull()),
        QtCore.Qt.ConnectionType.QueuedConnection,
    )


_frames.FrameProducer.__init__ = init
_frames.FrameProducer._start_decode = start
_frames._DecodeTask.run = run

try:
    for attempt in range(100):
        for name, needs_patch in [
            ("test_native_stream_shares_demand_and_coalesces_frames", True),
            ("test_snapshot_cancellation_and_invalidation_do_not_overlap_capture", True),
            ("test_native_failure_falls_back_and_reports_snapshot_failure", False),
            ("test_recreated_surface_releases_abandoned_capture_slot", False),
            ("test_pending_decode_can_finish_after_its_view_is_destroyed", True),
        ]:
            with pytest.MonkeyPatch.context() if needs_patch else nullcontext() as patch:
                cases[name](app, patch) if needs_patch else cases[name](app)
except BaseException:
    print(f"Attempt {attempt}, case {name}")
    for event in tuple(events):
        print(event)
    for producer in list(producers)[-3:]:
        print(id(producer._decode_result), producer._capture, producer._decode,
              producer._snapshot_requested, producer._active, producer._generation)
    pool = QtCore.QThreadPool.globalInstance()
    print("Active worker count", pool.activeThreadCount(), "/", pool.maxThreadCount())
    faulthandler.dump_traceback()
    raise
else:
    print("100 lifecycle sequences completed")
