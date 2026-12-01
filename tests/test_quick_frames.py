from __future__ import annotations

from collections.abc import Callable
from threading import Event
from time import monotonic

import pytest
import shiboken6
from PySide6 import QtCore, QtGui, QtQuick

from sideview.quick import _frames
from sideview.quick._frames import FrameItem, FrameProducer


class _Controller(QtCore.QObject):
    ready = QtCore.Signal()
    captureCompleted = QtCore.Signal(int, bytes)
    captureFailed = QtCore.Signal(int, str)
    frameStreamFrame = QtCore.Signal(bytes)
    frameStreamFailed = QtCore.Signal(str)

    def __init__(self, *, native_stream: bool = False) -> None:
        super().__init__()
        self.native_ready = True
        self.uses_native_stream = native_stream
        self.captures = 0
        self.starts: list[tuple[int, int, int]] = []
        self.stops = 0

    def start_frame_stream(
        self, *, quality: int, max_width: int, max_height: int, every_nth_frame: int
    ) -> bool:
        assert 0 < quality <= 100
        self.starts.append((max_width, max_height, every_nth_frame))
        return True

    def stop_frame_stream(self) -> None:
        self.stops += 1

    def capture_frame_jpeg(self) -> int:
        self.captures += 1
        return self.captures


def _wait_for(condition: Callable[[], bool]) -> None:
    # Let the Qt event loop dispatch the queued result while the Python worker runs.
    deadline = monotonic() + 3
    loop = QtCore.QEventLoop()
    while not condition() and monotonic() < deadline:
        QtCore.QTimer.singleShot(15, loop.quit)
        loop.exec()
    assert condition()


def _image(color: str) -> QtGui.QImage:
    image = QtGui.QImage(200, 100, QtGui.QImage.Format.Format_RGB32)
    image.fill(QtGui.QColor(color))
    return image


def _jpeg(color: str) -> bytes:
    buffer = QtCore.QBuffer()
    assert buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    assert _image(color).save(buffer, "JPEG")
    return bytes(buffer.data())


def test_native_stream_shares_demand_and_coalesces_frames(app, monkeypatch):
    now = 100.0
    monkeypatch.setattr(_frames, "monotonic", lambda: now)
    controller = _Controller(native_stream=True)
    producer = FrameProducer(controller, controller)
    frames: list[QtGui.QImage] = []
    producer.frameChanged.connect(frames.append)
    producer.set_limits(30, 80, 80)
    first, second = QtCore.QObject(), QtCore.QObject()
    producer.set_demand(first, True)
    producer.set_demand(second, True)
    producer.set_active(True)
    _wait_for(lambda: producer.stream_mode == "native")
    assert controller.starts == [(80, 80, 1)]

    controller.frameStreamFrame.emit(_jpeg("red"))
    controller.frameStreamFrame.emit(_jpeg("blue"))
    _wait_for(lambda: bool(frames))
    assert len(frames) == 1
    assert frames[0].size() == QtCore.QSize(80, 40)
    assert frames[0].pixelColor(0, 0).blue() > 240

    controller.frameStreamFrame.emit(_jpeg("red"))
    app.processEvents()
    assert len(frames) == 1
    now += 1
    _wait_for(lambda: len(frames) == 2)
    assert frames[1].pixelColor(0, 0).red() > 240

    producer.set_demand(first, False)
    assert producer.stream_mode == "native"
    shiboken6.delete(second)
    assert producer.stream_mode == "inactive"
    assert controller.stops == 1
    assert producer.latest.cacheKey() == frames[1].cacheKey()

    producer.set_demand(first, True)
    _wait_for(lambda: producer.stream_mode == "native")
    producer.set_active(False)
    assert controller.stops == 2
    assert not producer.latest.isNull()
    producer.set_active(True)
    _wait_for(lambda: len(controller.starts) == 3)
    producer.set_limits(15, 80, 80)
    assert producer.stream_mode == "native"
    assert controller.stops == 2
    producer.set_active(False)


def test_snapshot_cancellation_and_invalidation_do_not_overlap_capture(app, monkeypatch):
    now = 100.0
    monkeypatch.setattr(_frames, "monotonic", lambda: now)
    controller = _Controller()
    producer = FrameProducer(controller, controller)
    frames: list[QtGui.QImage] = []
    producer.frameChanged.connect(frames.append)
    producer.set_active(True)
    producer.request_snapshot()
    producer.request_snapshot()
    _wait_for(lambda: controller.captures == 1)

    producer.cancel_snapshot()
    producer.request_snapshot()
    app.processEvents()
    assert controller.captures == 1
    controller.captureCompleted.emit(1, _jpeg("red"))
    _wait_for(lambda: controller.captures == 2)
    assert frames == []

    producer.invalidate()
    controller.captureCompleted.emit(2, _jpeg("red"))
    _wait_for(lambda: controller.captures == 3)
    assert frames == []
    controller.captureCompleted.emit(3, _jpeg("blue"))
    _wait_for(lambda: len(frames) == 1)
    assert frames[0].pixelColor(0, 0).blue() > 240

    producer.request_snapshot()
    assert len(frames) == 1
    _wait_for(lambda: len(frames) == 2)
    assert controller.captures == 3
    assert frames[1].cacheKey() == frames[0].cacheKey()

    now += 1
    producer.request_snapshot()
    _wait_for(lambda: controller.captures == 4)
    producer.invalidate()
    assert frames[-1].isNull()
    assert producer.latest.isNull()
    producer.cancel_snapshot()


def test_native_failure_falls_back_and_reports_snapshot_failure(app):
    controller = _Controller(native_stream=True)
    producer = FrameProducer(controller, controller)
    errors: list[str] = []
    producer.failure.connect(errors.append)
    projection = QtCore.QObject()
    producer.set_demand(projection, True)
    producer.set_active(True)
    _wait_for(lambda: producer.stream_mode == "native")

    producer.request_snapshot()
    controller.frameStreamFailed.emit("stream unavailable")
    _wait_for(lambda: controller.captures == 1)
    assert producer.stream_mode == "snapshots"
    assert not errors
    controller.captureFailed.emit(71, "unrelated capture")
    assert not errors
    producer.set_demand(projection, False)
    controller.captureFailed.emit(1, "snapshot unavailable")
    assert errors == ["snapshot unavailable"]
    assert producer.stream_mode == "inactive"


def test_recreated_surface_releases_abandoned_capture_slot(app):
    controller = _Controller()
    producer = FrameProducer(controller, controller)
    producer.set_active(True)
    producer.request_snapshot()
    _wait_for(lambda: controller.captures == 1)

    producer.cancel_snapshot()
    producer.set_active(False)
    controller.native_ready = False
    producer.set_active(True)
    controller.native_ready = True
    controller.ready.emit()
    producer.request_snapshot()
    _wait_for(lambda: controller.captures == 2)

    controller.captureCompleted.emit(1, _jpeg("red"))
    controller.captureCompleted.emit(2, _jpeg("blue"))
    _wait_for(lambda: not producer.latest.isNull())
    assert producer.latest.pixelColor(0, 0).blue() > 240


def test_pending_decode_can_finish_after_its_view_is_destroyed(app, monkeypatch):
    started, resume, finished = Event(), Event(), Event()
    decode = _frames._DecodeTask.run

    def delayed_decode(task):
        started.set()
        try:
            resume.wait(3)
            decode(task)
        finally:
            finished.set()

    monkeypatch.setattr(_frames._DecodeTask, "run", delayed_decode)
    controller = _Controller()
    producer = FrameProducer(controller, controller)
    frames: list[QtGui.QImage] = []
    producer.frameChanged.connect(frames.append)
    producer.set_active(True)
    producer.request_snapshot()
    _wait_for(lambda: controller.captures == 1)
    try:
        controller.captureCompleted.emit(1, _jpeg("red"))
        _wait_for(started.is_set)
        shiboken6.delete(producer)
    finally:
        resume.set()
    _wait_for(finished.is_set)
    app.processEvents()
    assert frames == []


@pytest.mark.skipif(
    QtCore.QLibraryInfo.version() < QtCore.QVersionNumber(6, 8),
    reason="SideView projection rendering requires PySide6 6.8",
)
def test_frame_item_synchronizes_repeated_image_and_preserves_aspect_ratio(app):
    window = QtQuick.QQuickWindow()
    window.setColor(QtGui.QColor("black"))
    window.resize(200, 160)
    item = FrameItem(window.contentItem())
    item.setWidth(200)
    item.setHeight(160)
    revisions: list[int] = []
    item.frameSynchronized.connect(revisions.append)
    window.show()
    try:
        image = _image("red")
        first = item.set_frame(image)
        _wait_for(lambda: first in revisions)
        second = item.set_frame(image)
        assert second != first
        _wait_for(lambda: second in revisions)
        rendered = window.grabWindow()
        assert rendered.pixelColor(rendered.width() // 2, rendered.height() // 2) == QtGui.QColor(
            "red"
        )
        assert rendered.pixelColor(rendered.width() // 2, 0) == QtGui.QColor("black")

        item.set_frame(QtGui.QImage())
        rendered = window.grabWindow()
        assert rendered.pixelColor(rendered.width() // 2, rendered.height() // 2) == QtGui.QColor(
            "black"
        )
    finally:
        window.close()
        app.processEvents()
