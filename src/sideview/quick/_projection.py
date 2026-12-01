from __future__ import annotations

import shiboken6
from PySide6.QtCore import Property, QEvent, QObject, QRectF, QTimer, Signal, Slot
from PySide6.QtGui import QImage, QWindow
from PySide6.QtQuick import QQuickItem

from ._browser import QuickBrowser
from ._frames import FrameItem, FrameProducer


class SideViewFrameOutput(QObject):
    """GUI-thread subscription to the decoded frames of a SideView."""

    sourceChanged = Signal()
    activeChanged = Signal()
    frameChanged = Signal(QImage, arguments=["frame"])

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._active = False
        self._source: QuickBrowser | None = None
        self._source_producer: FrameProducer | None = None
        self._source_connections = []
        self._frame_connection = None

    @Property(bool, notify=activeChanged)
    def active(self) -> bool:
        return self._active

    @active.setter
    def active(self, value: bool) -> None:
        if self._active == value:
            return
        self._active = value
        if self._source is not None:
            self._source._set_projection_demand(self, value)
        if value:
            self._receive_frame(self._source_producer.latest if self._source_producer else QImage())
        self.activeChanged.emit()

    @Property(QQuickItem, notify=sourceChanged)
    def source(self) -> QQuickItem | None:
        return self._source

    @source.setter
    def source(self, source: QuickBrowser | None) -> None:
        if source is not None and not isinstance(source, QuickBrowser):
            raise TypeError("source must be a SideView.")
        if source is self._source:
            return
        if self._source is not None:
            self._source._set_projection_demand(self, False)
        for connection in self._source_connections:
            QObject.disconnect(connection)
        self._source_connections.clear()
        self._source = source
        if source is not None:
            self._source_connections = [
                source.ready.connect(self._sync_source),
                source.destroyed.connect(self._source_destroyed),
            ]
        if source is not None:
            source._set_projection_demand(self, self._active)
        self._sync_source()
        self.sourceChanged.emit()

    @Slot()
    def _source_destroyed(self) -> None:
        self._source = None
        self._source_connections.clear()
        self._sync_source()
        self.sourceChanged.emit()

    @Slot()
    def _sync_source(self) -> None:
        producer = self._source._producer if self._source is not None else None
        if producer is self._source_producer:
            return
        if self._frame_connection is not None:
            QObject.disconnect(self._frame_connection)
        self._source_producer = producer
        self._frame_connection = (
            producer.frameChanged.connect(self._receive_frame) if producer is not None else None
        )
        self._receive_frame(producer.latest if producer is not None else QImage())

    @Slot(QImage)
    def _receive_frame(self, frame: QImage) -> None:
        if self._active:
            self.frameChanged.emit(frame)


class SideViewProjection(FrameItem):
    sourceChanged = Signal()

    def __init__(self, parent: QQuickItem | None = None) -> None:
        super().__init__(parent)
        self._output = SideViewFrameOutput(self)
        self._output.sourceChanged.connect(self.sourceChanged)
        self._output.frameChanged.connect(self._receive_frame)
        self._projection_window: QWindow | None = None
        self._visibility_timer = QTimer(self, singleShot=True)
        self._visibility_timer.timeout.connect(self._sync_demand)
        self.visibleChanged.connect(self._sync_demand)
        self.windowChanged.connect(self._projection_window_changed)

    @Property(QQuickItem, notify=sourceChanged)
    def source(self) -> QQuickItem | None:
        return self._output.source

    @source.setter
    def source(self, source: QuickBrowser | None) -> None:
        self._output.source = source

    @Slot(QImage)
    def _receive_frame(self, frame: QImage) -> None:
        self.set_frame(frame)

    @Slot()
    def _projection_window_changed(self) -> None:
        window = self.window()
        old_window = self._projection_window
        if old_window is not None and shiboken6.isValid(old_window):
            old_window.removeEventFilter(self)
        self._projection_window = window
        if window is not None:
            window.installEventFilter(self)
        self._sync_demand()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._projection_window and event.type() in {
            QEvent.Type.Hide,
            QEvent.Type.Show,
            QEvent.Type.WindowStateChange,
        }:
            self._visibility_timer.start()
        return super().eventFilter(watched, event)

    @Slot()
    def _sync_demand(self, *_args) -> None:
        window = self._projection_window
        self._output.active = bool(
            window is not None
            and shiboken6.isValid(window)
            and window.isVisible()
            and window.visibility() != QWindow.Visibility.Minimized
            and self.isVisible()
            and self.width() > 0
            and self.height() > 0
        )

    def geometryChange(self, new: QRectF, old: QRectF) -> None:
        super().geometryChange(new, old)
        if hasattr(self, "_projection_window"):
            self._sync_demand()
