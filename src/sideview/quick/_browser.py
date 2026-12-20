from __future__ import annotations

import json
from weakref import WeakSet

import shiboken6
from PySide6.QtCore import (
    Property,
    QByteArray,
    QEvent,
    QObject,
    QPoint,
    QRectF,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QGuiApplication, QImage, QPlatformSurfaceEvent, QScreen, QWindow
from PySide6.QtQuick import QQuickItem

from .._backend import NativeBackend, NativeWebViewError
from .._controller import MESSAGE_BRIDGE_SCRIPT, BrowserController
from ._frames import FrameItem, FrameProducer

_SURFACE_GONE = QPlatformSurfaceEvent.SurfaceEventType.SurfaceAboutToBeDestroyed
_SCALE_CHANGE = getattr(QEvent.Type, "DevicePixelRatioChange", None)
_TAB_FOCUS_REASONS = {Qt.FocusReason.TabFocusReason: 1, Qt.FocusReason.BacktabFocusReason: 2}


class QuickBrowser(QQuickItem):
    urlChanged = Signal()
    titleChanged = Signal()
    loadingChanged = Signal()
    loadProgressChanged = Signal()
    historyChanged = Signal()
    initializationStateChanged = Signal()
    errorStringChanged = Signal()
    capabilitiesChanged = Signal()
    sessionIdChanged = Signal()
    sessionDataRootChanged = Signal()
    documentScriptChanged = Signal()
    zoomFactorChanged = Signal(float, arguments=["factor"])
    reloadShortcutsEnabledChanged = Signal()
    reloadRequested = Signal(bool, arguments=["clearSite"])
    siteCookiesCleared = Signal(int, arguments=["requestId"])
    siteCookiesFailed = Signal(int, str, arguments=["requestId", "error"])
    navigationStarted = Signal(QUrl, arguments=["url"])
    navigationFinished = Signal(QUrl, arguments=["url"])
    navigationFailed = Signal(str, arguments=["error"])
    scriptMessageReceived = Signal(str, arguments=["message"])
    newWindowRequested = Signal(str, arguments=["url"])
    downloadRequested = Signal(str, arguments=["url"])
    ready = Signal()
    captureFinished = Signal(int, QByteArray, str, arguments=["requestId", "data", "error"])
    javaScriptFinished = Signal(int, "QVariant", str, arguments=["requestId", "result", "error"])
    projectionSettingsChanged = Signal()
    overlayRequestedChanged = Signal()
    overlayStateChanged = Signal()
    hostWindowChanged = Signal()
    nativeHostVisibleChanged = Signal()
    projectionModeChanged = Signal()
    projectionFailed = Signal(str, arguments=["error"])

    def __init__(self, parent: QQuickItem | None = None) -> None:
        super().__init__(parent)
        self._complete = False
        self._released = False
        self._controller: BrowserController | None = None
        self._producer: FrameProducer | None = None
        self._quick_window: QWindow | None = None
        self._window_connections = []
        self._host_window: QWindow | None = None
        self._host_destruction = None
        self._surface_alive = False
        self._native_visible = False
        self._capture_requests: set[int] = set()
        self._script_requests: set[int] = set()
        self._viewport: tuple[int, int, float] | None = None
        self._host_position: tuple[QPoint, QScreen, float] | None = None
        self._leaving_native_focus = False
        self._url = QUrl()
        self._queued_url = QUrl()
        self._title = ""
        self._loading = False
        self._progress = -1
        self._history = (False, False)
        self._state = "idle"
        self._error = ""
        self._session_id = ""
        self._session_data_root = ""
        self._document_script = ""
        self._zoom_factor = 1.0
        self._reload_shortcuts_enabled = False
        self._projection_enabled = True
        self._projection_fps = 15
        self._projection_width = 1280
        self._projection_height = 720
        self._projection_consumers: WeakSet[QObject] = WeakSet()
        self._snapshot_item: FrameItem | None = None
        self._overlay_requested = False
        self._overlay_state = "native"
        self._restoring = False
        self._snapshot_revision: int | None = None
        self._snapshot_waits_for_swap = False
        self._sync_timer = QTimer(self, singleShot=True)
        self._sync_timer.timeout.connect(self._sync_host)
        self._overlay_timer = QTimer(self, singleShot=True, interval=350)
        self._overlay_timer.timeout.connect(self._use_placeholder)
        self.windowChanged.connect(self._window_changed)
        self.visibleChanged.connect(self._schedule_sync)
        app = QGuiApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.release)

    @Property(QUrl, notify=urlChanged)
    def url(self) -> QUrl:
        return QUrl(self._url)

    @url.setter
    def url(self, value: QUrl) -> None:
        if not value.isValid() or value.isEmpty():
            return
        if self._controller is None or not self._controller.native_ready:
            self._queued_url = QUrl(value)
            if self._controller is not None:
                self._controller.set_initial_url(self._encode_url(value))
            self._set_url(value)
        else:
            self._call(self._controller.navigate, self._encode_url(value))

    @Property(str, notify=titleChanged)
    def title(self) -> str:
        return self._title

    @Property(bool, notify=loadingChanged)
    def loading(self) -> bool:
        return self._loading

    @Property(int, notify=loadProgressChanged)
    def loadProgress(self) -> int:
        return self._progress

    @Property(bool, notify=historyChanged)
    def canGoBack(self) -> bool:
        return self._history[0]

    @Property(bool, notify=historyChanged)
    def canGoForward(self) -> bool:
        return self._history[1]

    @Property(str, notify=initializationStateChanged)
    def initializationState(self) -> str:
        return self._state

    @Property(str, notify=errorStringChanged)
    def errorString(self) -> str:
        return self._error

    @Property("QVariantMap", notify=capabilitiesChanged)
    def capabilities(self) -> dict[str, bool]:
        available = self._state == "ready"
        return {
            "nativeHosting": available,
            "capture": available,
            "snapshotStreaming": available,
            "nativeStreaming": available and self._controller.uses_native_stream,
            "loadProgress": available and self._controller.reports_load_progress,
            "hiddenCapture": available and self._controller.supports_hidden_projection,
            "tabTraversal": available and self._controller.supports_focus_traversal,
        }

    @Property(str, notify=sessionIdChanged)
    def sessionId(self) -> str:
        return self._session_id

    @sessionId.setter
    def sessionId(self, value: str) -> None:
        if self._controller is None and value != self._session_id:
            self._session_id = value
            self.sessionIdChanged.emit()

    @Property(str, notify=sessionDataRootChanged)
    def sessionDataRoot(self) -> str:
        return self._session_data_root

    @sessionDataRoot.setter
    def sessionDataRoot(self, value: str) -> None:
        if self._controller is None and value != self._session_data_root:
            self._session_data_root = value
            self.sessionDataRootChanged.emit()

    @Property(str, notify=documentScriptChanged)
    def documentScript(self) -> str:
        return self._document_script

    @documentScript.setter
    def documentScript(self, value: str) -> None:
        if self._controller is None and value != self._document_script:
            self._document_script = value
            self.documentScriptChanged.emit()

    @Property(float, notify=zoomFactorChanged)
    def zoomFactor(self) -> float:
        return self._zoom_factor

    @zoomFactor.setter
    def zoomFactor(self, value: float) -> None:
        if value != self._zoom_factor:
            self._apply_zoom_factor(value)

    def _apply_zoom_factor(self, value: float) -> None:
        try:
            if self._controller is not None and self._controller.native_ready:
                self._controller.set_zoom_factor(value)
            else:
                value = BrowserController.validated_zoom_factor(value)
        except ValueError as exc:
            self._set_error(str(exc))
            return
        except NativeWebViewError as exc:
            self._update_zoom_factor(self._controller.zoom_factor())
            self._set_error(str(exc))
            return
        self._update_zoom_factor(value)

    @Slot(float)
    def _update_zoom_factor(self, factor: float) -> None:
        if self._zoom_factor != factor:
            self._zoom_factor = factor
            self.zoomFactorChanged.emit(factor)

    @Property(bool, notify=reloadShortcutsEnabledChanged)
    def reloadShortcutsEnabled(self) -> bool:
        return self._reload_shortcuts_enabled

    @reloadShortcutsEnabled.setter
    def reloadShortcutsEnabled(self, value: bool) -> None:
        if value == self._reload_shortcuts_enabled:
            return
        if self._controller is not None and self._controller.native_ready:
            try:
                self._controller.set_reload_shortcuts_enabled(value)
            except NativeWebViewError as exc:
                self._set_error(str(exc))
                return
        self._reload_shortcuts_enabled = value
        self.reloadShortcutsEnabledChanged.emit()

    @Slot(bool)
    def _reload_requested(self, clear_site: bool) -> None:
        if self._reload_shortcuts_enabled:
            self.reloadRequested.emit(clear_site)

    @Property(bool, notify=projectionSettingsChanged)
    def projectionEnabled(self) -> bool:
        return self._projection_enabled

    @projectionEnabled.setter
    def projectionEnabled(self, value: bool) -> None:
        if value != self._projection_enabled:
            self._projection_enabled = value
            self._apply_projection_settings()

    @Property(int, notify=projectionSettingsChanged)
    def projectionMaxFps(self) -> int:
        return self._projection_fps

    @projectionMaxFps.setter
    def projectionMaxFps(self, value: int) -> None:
        value = max(1, min(value, 60))
        if value != self._projection_fps:
            self._projection_fps = value
            self._apply_projection_settings()

    @Property(int, notify=projectionSettingsChanged)
    def projectionMaxWidth(self) -> int:
        return self._projection_width

    @projectionMaxWidth.setter
    def projectionMaxWidth(self, value: int) -> None:
        value = max(1, min(value, 4096))
        if value != self._projection_width:
            self._projection_width = value
            self._apply_projection_settings()

    @Property(int, notify=projectionSettingsChanged)
    def projectionMaxHeight(self) -> int:
        return self._projection_height

    @projectionMaxHeight.setter
    def projectionMaxHeight(self, value: int) -> None:
        value = max(1, min(value, 4096))
        if value != self._projection_height:
            self._projection_height = value
            self._apply_projection_settings()

    @Property(str, notify=projectionModeChanged)
    def projectionMode(self) -> str:
        return self._producer.stream_mode if self._producer else "inactive"

    @Property(bool, notify=overlayRequestedChanged)
    def overlayRequested(self) -> bool:
        return self._overlay_requested

    @overlayRequested.setter
    def overlayRequested(self, value: bool) -> None:
        if value == self._overlay_requested:
            return
        self._overlay_requested = value
        self.overlayRequestedChanged.emit()
        if self._overlay_requested != value:
            return
        if value:
            self._restoring = False
            self._prepare_overlay()
        else:
            self._cancel_overlay_snapshot()
            self._restoring = self._overlay_state == "snapshot" and self._host_window is not None
            if self._restoring:
                self._schedule_sync()
            else:
                self._finish_restore()

    @Property(str, notify=overlayStateChanged)
    def overlayState(self) -> str:
        return self._overlay_state

    @Slot(result=QImage)
    def snapshotImage(self) -> QImage:
        """Return the frozen overlay frame with implicit sharing, or a null image."""
        snapshot = self._snapshot_item
        if (
            self._overlay_state == "snapshot"
            and snapshot is not None
            and shiboken6.isValid(snapshot)
        ):
            return snapshot.frame
        return QImage()

    @Property(QObject, notify=hostWindowChanged)
    def hostWindow(self) -> QWindow | None:
        return self._host_window

    @Property(bool, notify=nativeHostVisibleChanged)
    def nativeHostVisible(self) -> bool:
        return self._native_visible

    @Property(QQuickItem)
    def snapshotItem(self) -> QQuickItem | None:
        return self._snapshot_item

    @snapshotItem.setter
    def snapshotItem(self, item: FrameItem) -> None:
        if self._snapshot_item is not None and shiboken6.isValid(self._snapshot_item):
            self._snapshot_item.frameSynchronized.disconnect(self._snapshot_synchronized)
        self._snapshot_item = item
        if item is not None:
            item.frameSynchronized.connect(self._snapshot_synchronized)

    @Slot()
    def goBack(self) -> None:
        if self._state == "ready":
            self._call(self._controller.go_back)

    @Slot()
    def goForward(self) -> None:
        if self._state == "ready":
            self._call(self._controller.go_forward)

    @Slot()
    def reload(self) -> None:
        if self._state == "ready":
            self._call(self._controller.reload)

    @Slot()
    def stop(self) -> None:
        if self._state == "ready":
            self._call(self._controller.stop)

    @Slot(result=int)
    def clearSiteCookies(self) -> int:
        if self._state != "ready":
            self._set_error("The browser is not ready to clear site cookies.")
            return 0
        try:
            return self._controller.clear_site_cookies()
        except NativeWebViewError as exc:
            self._set_error(str(exc))
            return 0

    @Slot(result=int)
    def captureFrame(self) -> int:
        if self._state != "ready" or not self._native_visible:
            self._set_error("The browser surface must be ready and visible to capture a frame.")
            return 0
        try:
            request_id = self._controller.capture_frame()
        except NativeWebViewError as exc:
            self._set_error(str(exc))
            return 0
        self._capture_requests.add(request_id)
        return request_id

    @Slot(str, result=int)
    def runJavaScript(self, script: str) -> int:
        if self._state != "ready":
            self._set_error("The browser is not ready to evaluate JavaScript.")
            return 0
        try:
            request_id = self._controller.run_javascript(script)
        except NativeWebViewError as exc:
            self._set_error(str(exc))
            return 0
        self._script_requests.add(request_id)
        return request_id

    @Slot()
    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._sync_timer.stop()
        self._cancel_overlay_snapshot()
        if self._producer is not None:
            self._producer.set_active(False)
        self._release_native(self._drop_host, dispose=True)
        self._capture_requests.clear()
        self._script_requests.clear()

    def componentComplete(self) -> None:
        super().componentComplete()
        self._complete = True
        if self.window() is not self._quick_window:
            self._window_changed()
        self._schedule_sync()

    def geometryChange(self, new: QRectF, old: QRectF) -> None:
        super().geometryChange(new, old)
        self._schedule_sync()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        controller = self._controller
        if controller is None or not self._native_visible or self._leaving_native_focus:
            return
        reason = event.reason()
        if reason in _TAB_FOCUS_REASONS and controller.supports_focus_traversal:
            controller.focus(_TAB_FOCUS_REASONS[reason])
        elif reason in {Qt.FocusReason.OtherFocusReason, Qt.FocusReason.ShortcutFocusReason}:
            controller.focus(0)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        event_type = event.type()
        if watched is self._host_window and event_type == QEvent.Type.PlatformSurface:
            self._surface_alive = event.surfaceEventType() != _SURFACE_GONE
            if not self._surface_alive and not self._released and self._controller is not None:
                self._detach_browser()
            self._schedule_sync()
        elif event_type in {
            QEvent.Type.Move,
            QEvent.Type.Resize,
            QEvent.Type.Expose,
            QEvent.Type.WindowStateChange,
            _SCALE_CHANGE,
        }:
            self._schedule_sync()
        return super().eventFilter(watched, event)

    @Slot()
    def _window_changed(self) -> None:
        window = self.window()
        if self._quick_window is not None and shiboken6.isValid(self._quick_window):
            old = self._quick_window
            old.removeEventFilter(self)
        for connection in self._window_connections:
            QObject.disconnect(connection)
        self._window_connections.clear()
        if self._host_window is not None and not self._released:
            self._detach_browser(self._drop_host)
        self._quick_window = window
        if window is not None:
            window.installEventFilter(self)
            self._window_connections = [
                window.visibilityChanged.connect(self._schedule_sync),
                window.screenChanged.connect(self._schedule_sync),
                window.frameSwapped.connect(self._after_frame, Qt.ConnectionType.QueuedConnection),
            ]
        self._schedule_sync()

    @Slot()
    def _schedule_sync(self, *_args) -> None:
        if getattr(self, "_complete", False) and not self._released:
            self._sync_timer.start()

    @Slot()
    def _sync_host(self) -> None:
        window = self._quick_window
        present = bool(
            self._source_window_visible()
            and self.isVisible()
            and self.width() > 0
            and self.height() > 0
        )
        visible = (
            present
            and self._state != "error"
            and (self._overlay_state in {"native", "preparing"} or self._restoring)
        )
        self._set_native_visible(visible)
        self._sync_projection_activity()
        if not visible:
            if self._restoring:
                self._finish_restore()
            return
        if self._controller is None and not self._create_controller():
            return
        controller = self._controller
        if self._host_window is None:
            try:
                if controller.uses_foreign_window:
                    self._create_browser(0, self._attach_foreign_host)
                else:
                    self._set_host(QWindow(window))
            except NativeWebViewError as exc:
                self._initialization_failed(str(exc))
            return
        host = self._host_window
        host_visible = host.isVisible()
        if self._surface_alive and host_visible and host.width() > 0 and host.height() > 0:
            viewport = (host.width(), host.height(), host.devicePixelRatio())
            if self._viewport != viewport:
                self._viewport = viewport
                controller.resize(*viewport[:2])
                self._producer.invalidate()
            if not controller.created:
                try:
                    self._create_browser(int(host.winId()))
                except NativeWebViewError as exc:
                    self._initialization_failed(str(exc))
                    return
            position = (host.mapToGlobal(QPoint()), host.screen(), viewport[2])
            if position != self._host_position:
                self._host_position = position
                controller.parent_moved()
        if self._restoring and host_visible:
            self._finish_restore()

    def _create_controller(self) -> bool:
        platform = QGuiApplication.platformName()
        if platform not in {"windows", "cocoa", "xcb"}:
            message = (
                "SideView for Qt Quick requires XCB on Linux. Start with QT_QPA_PLATFORM=xcb "
                "to use X11 or XWayland."
                if platform.startswith("wayland")
                else f"SideView cannot embed a native browser on Qt platform {platform!r}."
            )
            self._initialization_failed(message)
            return False
        try:
            backend = NativeBackend()
        except NativeWebViewError as exc:
            self._initialization_failed(str(exc))
            return False
        scripts = (MESSAGE_BRIDGE_SCRIPT,)
        if self._document_script:
            scripts += (self._document_script,)
        controller = BrowserController(
            backend,
            self,
            session_id=self._session_id,
            session_data_root=self._session_data_root or None,
            document_scripts=scripts,
        )
        self._controller = controller
        controller.ready.connect(self._ready)
        controller.initializationFailed.connect(self._initialization_failed)
        controller.sourceChanged.connect(self._source_changed)
        controller.titleChanged.connect(self._title_changed)
        controller.historyChanged.connect(self._refresh_history)
        controller.loadProgressChanged.connect(self._set_progress)
        controller.navigationStarted.connect(self._navigation_started)
        controller.navigationFinished.connect(self._navigation_finished)
        controller.navigationFailed.connect(self._navigation_failed)
        controller.scriptMessageReceived.connect(self.scriptMessageReceived)
        controller.zoomFactorChanged.connect(self._update_zoom_factor)
        controller.zoom_request_handler = self._apply_zoom_factor
        controller.reloadRequested.connect(self._reload_requested)
        controller.siteCookiesCleared.connect(self.siteCookiesCleared)
        controller.siteCookiesFailed.connect(self.siteCookiesFailed)
        controller.newWindowRequested.connect(self.newWindowRequested)
        controller.downloadRequested.connect(self.downloadRequested)
        controller.moveFocusRequested.connect(self._move_focus)
        controller.captureCompleted.connect(self._capture_completed)
        controller.captureFailed.connect(self._capture_failed)
        controller.javaScriptFinished.connect(self._script_finished)
        self._producer = FrameProducer(controller, self)
        self._producer.failure.connect(self._projection_failed)
        self._producer.frameChanged.connect(self._projection_frame)
        self._producer.streamModeChanged.connect(self.projectionModeChanged)
        self._producer.demandChanged.connect(self._schedule_sync)
        self._apply_projection_settings()
        return True

    def _create_browser(self, parent_handle: int, attach=None) -> None:
        self._set_state("initializing")
        url = self._queued_url if not self._queued_url.isEmpty() else self._url
        if not url.isEmpty():
            self._controller.navigate(self._encode_url(url))
        self._controller.create(
            parent_handle, attach, quick=True, detach_host=self._drop_host if attach else None
        )
        if self._host_window is not None:
            self._controller.resize(self._host_window.width(), self._host_window.height())

    def _attach_foreign_host(self, native_view: int) -> None:
        wrapper = QWindow.fromWinId(native_view) if native_view else None
        if wrapper is None:
            raise NativeWebViewError("Qt could not wrap the WebKitGTK X11 window.")
        wrapper.setParent(self._quick_window)
        self._surface_alive = True
        self._set_host(wrapper)

    def _set_host(self, host: QWindow) -> None:
        self._host_window = host
        host.installEventFilter(self)
        host.visibleChanged.connect(self._host_visibility_changed)
        host.screenChanged.connect(self._schedule_sync)
        self._host_destruction = host.destroyed.connect(self._host_destroyed)
        self.hostWindowChanged.emit()

    @Slot(bool)
    def _host_visibility_changed(self, visible: bool) -> None:
        if visible and self._restoring:
            self._finish_restore()
        self._schedule_sync()

    def _drop_host(self) -> None:
        host, self._host_window = self._host_window, None
        self._surface_alive = False
        if host is not None and shiboken6.isValid(host):
            host.removeEventFilter(self)
            QObject.disconnect(self._host_destruction)
            self._host_destruction = None
            host.hide()
            self.hostWindowChanged.emit()
            if shiboken6.isValid(host):
                shiboken6.delete(host)

    @Slot()
    def _host_destroyed(self) -> None:
        if self._host_window is not None:
            self._host_window = None
            self._surface_alive = False
            if not self._released:
                self._detach_browser()
                self.hostWindowChanged.emit()
                self._schedule_sync()

    def _detach_browser(self, detach_host=None) -> None:
        if self._producer is not None:
            self._producer.set_active(False)
            self._producer.invalidate()
        self._viewport = None
        self._host_position = None
        self._release_native(detach_host)
        self._set_state("idle")
        self._set_loading(False)
        self._set_progress(-1)
        self._refresh_history()
        self._fail_pending_requests("The browser surface was destroyed.")

    def _release_native(self, drop_host=None, *, dispose: bool = False) -> None:
        controller = self._controller
        if controller is not None:
            release = controller.dispose if dispose else controller.detach
            if controller.uses_foreign_window:
                # Qt wraps the XID without owning it.
                release(drop_host)
                return
            release()
        if drop_host is not None:
            drop_host()

    def _fail_pending_requests(self, error: str) -> None:
        captures, self._capture_requests = self._capture_requests, set()
        scripts, self._script_requests = self._script_requests, set()
        for request_id in captures:
            self.captureFinished.emit(request_id, QByteArray(), error)
        for request_id in scripts:
            self.javaScriptFinished.emit(request_id, None, error)

    @Slot()
    def _ready(self) -> None:
        self._set_error("")
        if self._zoom_factor != 1.0:
            self._apply_zoom_factor(self._zoom_factor)
        if self._reload_shortcuts_enabled:
            try:
                self._controller.set_reload_shortcuts_enabled(True)
            except NativeWebViewError as exc:
                self._reload_shortcuts_enabled = False
                self.reloadShortcutsEnabledChanged.emit()
                self._set_error(str(exc))
        if not self._controller.native_ready:
            return
        self._set_state("ready")
        self._queued_url = QUrl()
        self._sync_projection_activity()
        self._refresh_history()
        self.ready.emit()

    @Slot(str)
    def _initialization_failed(self, message: str) -> None:
        self._release_native(self._drop_host)
        self._set_error(message)
        self._set_state("error")
        self._use_placeholder()
        self._schedule_sync()

    def _set_native_visible(self, visible: bool) -> None:
        if visible == self._native_visible:
            return
        self._native_visible = visible
        if not visible and self._host_window is not None and self._host_window.isVisible():
            # WindowContainer can defer hiding to polish. Remove the child before
            # the engine has a chance to clear its contents on the desktop.
            self._host_window.hide()
        self.nativeHostVisibleChanged.emit()

    def _source_window_visible(self) -> bool:
        window = self._quick_window
        return (
            window is not None
            and window.isVisible()
            and window.visibility() != QWindow.Visibility.Minimized
        )

    def _sync_projection_activity(self) -> None:
        if self._controller is None:
            return
        background_projection = (
            self._controller.supports_hidden_projection
            and self._producer.has_consumers
            and self._surface_alive
            and self._source_window_visible()
        )
        render = self._native_visible or background_projection
        # WebView2 can stream with the Qt child HWND hidden as long as its
        # controller keeps rendering. Pause when the last consumer goes away.
        self._controller.set_visible(render)
        self._producer.set_active(render and self._state == "ready")

    def _prepare_overlay(self) -> None:
        if self._state != "ready" or not self._native_visible or self._snapshot_item is None:
            self._use_placeholder()
            return
        self._set_overlay_state("preparing")
        self._overlay_timer.start()
        self._producer.request_snapshot()

    @Slot(QImage)
    def _projection_frame(self, frame: QImage) -> None:
        snapshot = self._snapshot_item
        if snapshot is None:
            return
        if self._overlay_state == "native" and frame.isNull():
            snapshot.set_frame(frame)
            return
        if self._overlay_state != "preparing":
            return
        if frame.isNull():
            self._snapshot_revision = None
            self._snapshot_waits_for_swap = False
            snapshot.set_frame(frame)
        elif self._snapshot_revision is None:
            self._snapshot_revision = snapshot.set_frame(frame)

    @Slot(int)
    def _snapshot_synchronized(self, revision: int) -> None:
        if self._overlay_state == "preparing" and revision == self._snapshot_revision:
            self._snapshot_waits_for_swap = True

    @Slot()
    def _after_frame(self) -> None:
        if self._snapshot_waits_for_swap and self._overlay_state == "preparing":
            self._cancel_overlay_snapshot()
            self._set_overlay_state("snapshot")

    @Slot(str)
    def _projection_failed(self, error: str) -> None:
        self.projectionFailed.emit(error)
        if self._overlay_state == "preparing" and self._producer.latest.isNull():
            self._use_placeholder()

    def _cancel_overlay_snapshot(self) -> None:
        self._overlay_timer.stop()
        self._snapshot_revision = None
        self._snapshot_waits_for_swap = False
        if self._producer is not None:
            self._producer.cancel_snapshot()

    @Slot()
    def _use_placeholder(self) -> None:
        if self._overlay_requested:
            self._cancel_overlay_snapshot()
            if self._snapshot_item is not None:
                self._snapshot_item.set_frame(QImage())
            self._set_overlay_state("placeholder")

    def _finish_restore(self) -> None:
        self._restoring = False
        self._set_overlay_state("native")

    def _set_overlay_state(self, state: str) -> None:
        if self._overlay_state != state:
            self._overlay_state = state
            if state in {"snapshot", "placeholder"}:
                self._set_native_visible(False)
                self._sync_projection_activity()
            self.overlayStateChanged.emit()
            self._schedule_sync()

    def _apply_projection_settings(self) -> None:
        if self._producer is not None:
            self._producer.set_limits(
                self._projection_fps, self._projection_width, self._projection_height
            )
            for consumer in self._projection_consumers:
                if shiboken6.isValid(consumer):
                    self._producer.set_demand(consumer, self._projection_enabled)
        self.projectionSettingsChanged.emit()

    def _set_projection_demand(self, consumer: QObject, active: bool) -> None:
        if active:
            self._projection_consumers.add(consumer)
        else:
            self._projection_consumers.discard(consumer)
        if self._producer is not None:
            self._producer.set_demand(consumer, active and self._projection_enabled)

    @Slot(int, bytes)
    def _capture_completed(self, request_id: int, data: bytes) -> None:
        if request_id in self._capture_requests:
            self._capture_requests.remove(request_id)
            self.captureFinished.emit(request_id, QByteArray(data), "")

    @Slot(int, str)
    def _capture_failed(self, request_id: int, message: str) -> None:
        if request_id in self._capture_requests:
            self._capture_requests.remove(request_id)
            self.captureFinished.emit(request_id, QByteArray(), message)

    @Slot(int, bool, str)
    def _script_finished(self, request_id: int, success: bool, payload: str) -> None:
        if request_id not in self._script_requests:
            return
        self._script_requests.remove(request_id)
        if not success:
            self.javaScriptFinished.emit(request_id, None, payload)
            return
        try:
            result = json.loads(payload)
        except ValueError:
            self.javaScriptFinished.emit(request_id, None, "JavaScript returned invalid JSON.")
            return
        self.javaScriptFinished.emit(request_id, result, "")

    @Slot(str)
    def _move_focus(self, direction: str) -> None:
        window = self._quick_window
        if (
            not self._native_visible
            or window is None
            or not window.isActive()
            or direction not in {"next", "previous"}
        ):
            return
        forward = direction == "next"
        item = self.nextItemInFocusChain(forward)
        if item is not None and item is not self:
            self._leaving_native_focus = True
            try:
                window.requestActivate()
                reason = (
                    Qt.FocusReason.TabFocusReason if forward else Qt.FocusReason.BacktabFocusReason
                )
                item.forceActiveFocus(reason)
            finally:
                self._leaving_native_focus = False

    @Slot(str)
    def _source_changed(self, url: str) -> None:
        self._set_url(QUrl(url))

    @Slot(str)
    def _title_changed(self, title: str) -> None:
        if title != self._title:
            self._title = title
            self.titleChanged.emit()

    @Slot()
    def _refresh_history(self) -> None:
        history = self._controller.can_go_back(), self._controller.can_go_forward()
        if history != self._history:
            self._history = history
            self.historyChanged.emit()

    @Slot(str)
    def _navigation_started(self, url: str) -> None:
        self._producer.invalidate()
        self._set_error("")
        self._set_loading(True)
        self._set_progress(-1)
        self.navigationStarted.emit(QUrl(url))

    @Slot(str)
    def _navigation_finished(self, _url: str) -> None:
        self._set_loading(False)
        self._refresh_history()
        self.navigationFinished.emit(self._url)

    @Slot(str)
    def _navigation_failed(self, error: str) -> None:
        self._set_loading(False)
        self._refresh_history()
        message = error or "Navigation failed."
        self._set_error(message)
        self.navigationFailed.emit(message)

    def _set_url(self, url: QUrl) -> None:
        if self._url != url:
            self._url = url
            self.urlChanged.emit()

    def _set_loading(self, loading: bool) -> None:
        if loading != self._loading:
            self._loading = loading
            self.loadingChanged.emit()

    @Slot(int)
    def _set_progress(self, progress: int) -> None:
        if progress != self._progress:
            self._progress = progress
            self.loadProgressChanged.emit()

    def _set_error(self, message: str) -> None:
        if message != self._error:
            self._error = message
            self.errorStringChanged.emit()

    def _set_state(self, state: str) -> None:
        if self._state != state:
            self._state = state
            traversal = state == "ready" and self._controller.supports_focus_traversal
            # Qt rejects removing an active focus item from the tab chain.
            if not traversal and self.hasActiveFocus():
                self.setFocus(False)
            self.setActiveFocusOnTab(traversal)
            self.initializationStateChanged.emit()
            self.capabilitiesChanged.emit()

    def _call(self, function, *args) -> None:
        try:
            function(*args)
        except NativeWebViewError as exc:
            self._navigation_failed(str(exc))

    @staticmethod
    def _encode_url(url: QUrl) -> str:
        return bytes(url.toEncoded()).decode("ascii")
