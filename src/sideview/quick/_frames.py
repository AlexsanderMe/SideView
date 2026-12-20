from __future__ import annotations

import math
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Literal

import shiboken6
from PySide6 import QtCore, QtGui, QtQuick

from .._backend import NativeWebViewError

if TYPE_CHECKING:
    from .._controller import BrowserController


_StreamMode = Literal["inactive", "native", "snapshots"]
_SNAPSHOT_CACHE_AGE = 0.1


@dataclass(frozen=True, slots=True)
class _EncodedFrame:
    data: bytes
    received_at: float


class _DecodeResult(QtCore.QObject):
    finished = QtCore.Signal(QtGui.QImage)


class _DecodeTask(QtCore.QRunnable):
    def __init__(self, data: bytes, width: int, height: int, result: _DecodeResult) -> None:
        super().__init__()
        self._data = data
        self._width = width
        self._height = height
        self._result = result

    def run(self) -> None:
        buffer = QtCore.QBuffer()
        buffer.setData(self._data)
        buffer.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
        reader = QtGui.QImageReader(buffer)
        size = reader.size()
        if not size.isEmpty():
            width = self._width or size.width()
            height = self._height or size.height()
            if size.width() > width or size.height() > height:
                scaled = size.scaled(width, height, QtCore.Qt.AspectRatioMode.KeepAspectRatio)
                reader.setScaledSize(scaled.expandedTo(QtCore.QSize(1, 1)))
        self._result.finished.emit(reader.read())


class FrameProducer(QtCore.QObject):
    """Share one GUI-thread capture pipeline among a view's visible consumers."""

    frameChanged = QtCore.Signal(QtGui.QImage)
    streamModeChanged = QtCore.Signal()
    demandChanged = QtCore.Signal()
    failure = QtCore.Signal(str)

    def __init__(self, controller: BrowserController, parent: QtCore.QObject | None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._active = False
        self._owners: dict[int, QtCore.QMetaObject.Connection] = {}
        self._stream_mode: _StreamMode = "inactive"
        self._draining_stream = False
        self._fps = 15
        self._width = 0
        self._height = 0
        self._next_frame_at = 0.0
        self._generation = 0
        self._snapshot_requested = False
        self._capture: tuple[int, int] | None = None
        self._decode: tuple[int, float, bool] | None = None
        self._pending: _EncodedFrame | None = None
        self._latest = QtGui.QImage()
        self._latest_at = 0.0

        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._pump)
        # A running task owns a reference to its result emitter independently of this view.
        self._decode_result = _DecodeResult()
        self._decode_result.finished.connect(
            self._on_decoded, QtCore.Qt.ConnectionType.QueuedConnection
        )

        controller.ready.connect(self._on_ready)
        controller.captureCompleted.connect(self._on_capture_completed)
        controller.captureFailed.connect(self._on_capture_failed)
        controller.frameStreamFrame.connect(self._on_stream_frame)
        controller.frameStreamFailed.connect(self._on_stream_failed)

    @property
    def latest(self) -> QtGui.QImage:
        return QtGui.QImage(self._latest)

    @property
    def stream_mode(self) -> _StreamMode:
        return self._stream_mode

    @property
    def has_consumers(self) -> bool:
        return bool(self._owners)

    def set_active(self, active: bool) -> None:
        """Enable capture while the native surface can produce visible frames."""
        if self._active == active:
            return
        self._active = active
        if active:
            self._schedule()
        else:
            self._discard_pending()
            self._pause_stream()
            if self._snapshot_requested:
                self._schedule()

    def set_limits(self, fps: int, width: int, height: int) -> None:
        """Set the cadence and maximum pixel dimensions. A zero dimension is unbounded."""
        fps, width, height = max(1, fps), max(0, width), max(0, height)
        dimensions_changed = (width, height) != (self._width, self._height)
        if not dimensions_changed and fps == self._fps:
            return
        self._fps, self._width, self._height = fps, width, height
        if dimensions_changed:
            self.invalidate()
        else:
            self._next_frame_at = 0.0
            if self._wanted:
                self._schedule()

    def set_demand(self, owner: QtCore.QObject, active: bool) -> None:
        """Track a GUI-thread consumer until it releases demand or is destroyed."""
        # QObject::destroyed may provide a new Python wrapper for the same Qt object.
        key = shiboken6.getCppPointer(owner)[0]
        if active == (key in self._owners):
            return
        if active:
            self._owners[key] = owner.destroyed.connect(self._on_owner_destroyed)
            self._schedule()
            if len(self._owners) == 1:
                self.demandChanged.emit()
        else:
            QtCore.QObject.disconnect(self._owners[key])
            self._remove_owner(key)

    @QtCore.Slot(QtCore.QObject)
    def _on_owner_destroyed(self, owner: QtCore.QObject) -> None:
        self._remove_owner(shiboken6.getCppPointer(owner)[0])

    def _remove_owner(self, key: int) -> None:
        if self._owners.pop(key, None) is None:
            return
        if not self._owners:
            if not self._snapshot_requested:
                self._discard_pending()
            self._pause_stream()
            if self._snapshot_requested:
                self._schedule()
            self.demandChanged.emit()

    def invalidate(self) -> None:
        """Discard frames from the previous document or viewport."""
        self._discard_pending()
        was_available = not self._latest.isNull()
        self._latest = QtGui.QImage()
        self._latest_at = 0.0
        if self._stream_mode == "native":
            self._pause_stream()
        self._schedule()
        if was_available:
            self.frameChanged.emit(QtGui.QImage())

    def request_snapshot(self) -> None:
        """Request one asynchronous dispatch via frameChanged or failure.

        Concurrent requests share the same frame. A null frameChanged reports
        invalidation and leaves the request pending.
        """
        self._snapshot_requested = True
        self._schedule()

    def cancel_snapshot(self) -> None:
        """Cancel one-shot demand while allowing live projections to continue.

        Native capture cannot be canceled. Its slot stays occupied until the
        callback or the ready signal for a newly attached surface.
        """
        if not self._snapshot_requested:
            return
        self._snapshot_requested = False
        if not self._owners:
            self._discard_pending()
            self._timer.stop()

    @property
    def _available(self) -> bool:
        return self._active and self._controller.native_ready

    @property
    def _wanted(self) -> bool:
        return self._available and (bool(self._owners) or self._snapshot_requested)

    def _discard_pending(self) -> None:
        self._generation += 1
        self._pending = None
        self._next_frame_at = 0.0

    def _schedule(self, delay_ms: int = 0) -> None:
        if not self._timer.isActive() or self._timer.remainingTime() > delay_ms:
            self._timer.start(delay_ms)

    def _set_mode(self, mode: _StreamMode) -> None:
        if self._stream_mode != mode:
            self._stream_mode = mode
            self.streamModeChanged.emit()

    def _pause_stream(self, mode: _StreamMode = "inactive") -> None:
        self._timer.stop()
        self._pending = None
        if self._stream_mode == "native":
            self._draining_stream = True
            self._controller.stop_frame_stream()
            # Drain already posted callbacks while the old stream is still rejected.
            QtCore.QMetaObject.invokeMethod(
                self, "_stream_drained", QtCore.Qt.ConnectionType.QueuedConnection
            )
        self._set_mode(mode)

    @QtCore.Slot()
    def _stream_drained(self) -> None:
        self._draining_stream = False
        if self._wanted:
            self._schedule()

    @QtCore.Slot()
    def _on_ready(self) -> None:
        self._capture = None
        self.invalidate()

    @QtCore.Slot()
    def _pump(self) -> None:
        if not self._available:
            if self._snapshot_requested:
                self._fail("The browser surface is unavailable for capture.")
            return
        if self._draining_stream:
            return

        if self._owners and self._stream_mode == "inactive":
            started = False
            if self._controller.uses_native_stream:
                with suppress(NativeWebViewError):
                    # CDP samples repaints, so a stride can skip a page's only update.
                    started = self._controller.start_frame_stream(
                        quality=75,
                        max_width=self._width,
                        max_height=self._height,
                        every_nth_frame=1,
                    )
            self._set_mode("native" if started else "snapshots")

        if not self._wanted:
            return
        now = monotonic()
        if (
            self._snapshot_requested
            and not self._latest.isNull()
            and now - self._latest_at <= _SNAPSHOT_CACHE_AGE
        ):
            self._snapshot_requested = False
            self._schedule()
            self.frameChanged.emit(self.latest)
            return
        if self._capture is not None or self._decode is not None:
            return
        if not self._snapshot_requested:
            if self._pending is None and self._stream_mode != "snapshots":
                return
            if now < self._next_frame_at:
                self._schedule(math.ceil((self._next_frame_at - now) * 1000))
                return

        self._next_frame_at = now + 1 / self._fps
        if self._pending is not None:
            frame, self._pending = self._pending, None
            self._start_decode(frame, from_stream=True)
        else:
            try:
                request_id = self._controller.capture_frame_jpeg()
            except NativeWebViewError as exc:
                self._fail(str(exc))
            else:
                self._capture = (request_id, self._generation)

    @QtCore.Slot(bytes)
    def _on_stream_frame(self, data: bytes) -> None:
        if (
            self._stream_mode == "native"
            and not self._draining_stream
            and self._wanted
            and self._capture is None
        ):
            # Overwrite while the decoder is occupied or the cadence window is closed.
            self._pending = _EncodedFrame(data, monotonic())
            if self._decode is None and not self._timer.isActive():
                self._schedule()

    @QtCore.Slot(str)
    def _on_stream_failed(self, _error: str) -> None:
        if self._stream_mode == "native" and not self._draining_stream:
            self._pause_stream("snapshots")
            self._schedule()

    def _accept_capture(self, request_id: int) -> bool:
        if self._capture is None or request_id != self._capture[0]:
            return False
        _, generation = self._capture
        self._capture = None
        return self._accept_result(generation)

    def _accept_result(self, generation: int) -> bool:
        if generation == self._generation and self._wanted:
            return True
        if self._wanted:
            self._schedule()
        return False

    @QtCore.Slot(int, bytes)
    def _on_capture_completed(self, request_id: int, data: bytes) -> None:
        if self._accept_capture(request_id):
            self._start_decode(_EncodedFrame(data, monotonic()), from_stream=False)

    @QtCore.Slot(int, str)
    def _on_capture_failed(self, request_id: int, error: str) -> None:
        if self._accept_capture(request_id):
            self._fail(error)

    def _start_decode(self, frame: _EncodedFrame, *, from_stream: bool) -> None:
        self._decode = (self._generation, frame.received_at, from_stream)
        QtCore.QThreadPool.globalInstance().start(
            _DecodeTask(frame.data, self._width, self._height, self._decode_result)
        )

    @QtCore.Slot(QtGui.QImage)
    def _on_decoded(self, image: QtGui.QImage) -> None:
        if self._decode is None:
            return
        generation, received_at, from_stream = self._decode
        self._decode = None
        if not self._accept_result(generation):
            return
        if image.isNull():
            error = "Failed to decode the browser frame."
            if from_stream:
                self._on_stream_failed(error)
            else:
                self._fail(error)
            return
        self._snapshot_requested = False
        self._latest = image
        self._latest_at = received_at
        self._schedule()
        self.frameChanged.emit(self.latest)

    def _fail(self, error: str) -> None:
        self._snapshot_requested = False
        if self._wanted:
            self._schedule()
        self.failure.emit(error)


class FrameItem(QtQuick.QQuickItem):
    """Present an implicitly shared image with centered, aspect-preserving fit."""

    frameSynchronized = QtCore.Signal(int)
    _framePrepared = QtCore.Signal(int)

    def __init__(self, parent: QtQuick.QQuickItem | None = None) -> None:
        super().__init__(parent)
        self._frame = QtGui.QImage()
        self._revision = 0
        self._texture_key = 0
        self._synchronized_revision = 0
        self._framePrepared.connect(
            self._notify_synchronized, QtCore.Qt.ConnectionType.QueuedConnection
        )

    @property
    def frame(self) -> QtGui.QImage:
        return QtGui.QImage(self._frame)

    def set_frame(self, image: QtGui.QImage) -> int:
        """Set the image on the GUI thread and return its Scene Graph revision.

        A non-null revision emits frameSynchronized after its texture enters
        the scene graph. Superseded revisions may be skipped.
        """
        if self._frame.cacheKey() != image.cacheKey():
            self._frame = QtGui.QImage(image)
        if not image.isNull() and not self.flags() & QtQuick.QQuickItem.Flag.ItemHasContents:
            # Before the first image there is no render work. Registering the
            # paint callback during QML creation could make its first render
            # wait for Python while the GUI thread is constructing the window.
            self.setFlag(QtQuick.QQuickItem.Flag.ItemHasContents)
        self._revision += 1
        self.update()
        return self._revision

    @QtCore.Slot(int)
    def _notify_synchronized(self, revision: int) -> None:
        if revision == self._revision:
            self.frameSynchronized.emit(revision)

    def geometryChange(self, new_geometry: QtCore.QRectF, old_geometry: QtCore.QRectF) -> None:
        super().geometryChange(new_geometry, old_geometry)
        if new_geometry.size() != old_geometry.size():
            self.update()

    def updatePaintNode(
        self, old_node: QtQuick.QSGImageNode | None, _data: QtQuick.QQuickItem.UpdatePaintNodeData
    ) -> QtQuick.QSGImageNode | None:
        # Qt blocks the GUI thread during synchronization, allowing read-only
        # access to the shared image and geometry here.
        if self._frame.isNull():
            if old_node is not None:
                shiboken6.delete(old_node)
            return None
        window = self.window()
        width, height = self.width(), self.height()
        if window is None or width <= 0 or height <= 0:
            return old_node

        node = old_node
        key = self._frame.cacheKey()
        if node is None or self._texture_key != key:
            texture = window.createTextureFromImage(self._frame)
            if texture is None:
                return old_node
            if node is None:
                node = window.createImageNode()
                node.setOwnsTexture(True)
                node.setFiltering(QtQuick.QSGTexture.Filtering.Linear)
            node.setTexture(texture)
            self._texture_key = key

        scale = min(width / self._frame.width(), height / self._frame.height())
        fitted_width, fitted_height = self._frame.width() * scale, self._frame.height() * scale
        node.setRect(
            QtCore.QRectF(
                (width - fitted_width) / 2,
                (height - fitted_height) / 2,
                fitted_width,
                fitted_height,
            )
        )
        if self._synchronized_revision != self._revision:
            self._synchronized_revision = self._revision
            self._framePrepared.emit(self._revision)
        return node
