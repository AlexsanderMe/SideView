from __future__ import annotations

from contextlib import suppress
from pathlib import Path

import shiboken6
from PySide6 import QtCore, QtGui, QtWidgets

from ._backend import NativeBackend, NativeWebViewError
from ._controller import (
    CONTEXT_MENU_BRIDGE_SCRIPT,
    MESSAGE_BRIDGE_SCRIPT,
    BrowserController,
    DownloadPolicy,
)

_DEVICE_PIXEL_RATIO_CHANGE = getattr(
    QtCore.QEvent.Type,
    "DevicePixelRatioChange",
    None,
)


class NativeWebView(QtWidgets.QWidget):
    ready = QtCore.Signal()
    navigationStarted = QtCore.Signal(str)
    navigationFinished = QtCore.Signal(str)
    navigationFailed = QtCore.Signal(str)
    titleChanged = QtCore.Signal(str)
    downloadRequested = QtCore.Signal(str)
    newWindowRequested = QtCore.Signal(str)
    scriptMessageReceived = QtCore.Signal(str)
    contextMenuRequested = QtCore.Signal(dict)
    captureCompleted = QtCore.Signal(int, bytes)
    captureFailed = QtCore.Signal(int, str)
    frameStreamFrame = QtCore.Signal(bytes)
    frameStreamFailed = QtCore.Signal(str)
    zoomFactorChanged = QtCore.Signal(float)
    zoomFactorRequested = QtCore.Signal(float)

    def __init__(
        self,
        parent: QtWidgets.QWidget | None = None,
        *,
        url: str | None = None,
        html: str | None = None,
        session_id: str | None = None,
        session_data_root: str | Path | None = None,
        user_data_folder: str | None = None,
        runtime_path: str | None = None,
        transparent: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DontCreateNativeAncestors, False)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)

        self._browser = BrowserController(
            NativeBackend(),
            self,
            url=url,
            html=html,
            session_id=session_id,
            session_data_root=session_data_root,
            user_data_folder=user_data_folder,
            runtime_path=runtime_path,
            transparent=transparent,
        )
        self._browser.zoom_request_handler = self.set_zoom_factor
        self._browser.ready.connect(self._on_browser_ready)
        self._browser.navigationStarted.connect(self.navigationStarted)
        self._browser.navigationFinished.connect(self.navigationFinished)
        self._browser.navigationFailed.connect(self.navigationFailed)
        self._browser.titleChanged.connect(self.titleChanged)
        self._browser.downloadRequested.connect(self.downloadRequested)
        self._browser.newWindowRequested.connect(self.newWindowRequested)
        self._browser.scriptMessageReceived.connect(self.scriptMessageReceived)
        self._browser.contextMenuRequested.connect(self.contextMenuRequested)
        self._browser.captureCompleted.connect(self.captureCompleted)
        self._browser.captureFailed.connect(self.captureFailed)
        self._browser.frameStreamFrame.connect(self.frameStreamFrame)
        self._browser.frameStreamFailed.connect(self.frameStreamFailed)
        self._browser.zoomFactorChanged.connect(self.zoomFactorChanged)
        self._browser.zoomFactorRequested.connect(self.zoomFactorRequested)
        self._create_pending = False
        self._creation_error: NativeWebViewError | None = None
        self._foreign_window: QtGui.QWindow | None = None
        self._native_container: QtWidgets.QWidget | None = None
        self._native_surface_visible = True
        self._lifecycle_parent: QtCore.QObject | None = None
        self._screen_change_window: QtGui.QWindow | None = None
        self._native_bounds_sync_pending = False

        self._bind_parent_lifecycle()

    def _on_browser_ready(self) -> None:
        self._sync_native_bounds()
        self.ready.emit()

    def navigate(self, url: str) -> None:
        self._browser.navigate(url)

    def set_html(self, html: str, base_url: str | None = None) -> None:
        self._browser.set_html(html, base_url)

    def reload(self) -> None:
        self._require_created()
        self._browser.reload()

    def go_back(self) -> None:
        self._require_created()
        self._browser.go_back()

    def go_forward(self) -> None:
        self._require_created()
        self._browser.go_forward()

    def eval_js(self, script: str) -> None:
        self._require_created()
        self._browser.eval_js(script)

    def add_document_script(self, script: str) -> None:
        """Inject JavaScript at document creation for every future navigation."""
        self._browser.add_document_script(script)

    def install_script_bridge(self) -> None:
        """Expose window.nativeWebView.postMessage(message) to page scripts."""
        self._install_bridge_script(MESSAGE_BRIDGE_SCRIPT)

    def install_context_menu_bridge(self) -> None:
        """Disable the native context menu and emit contextMenuRequested payloads."""
        self.set_default_context_menu_enabled(False)
        self.install_script_bridge()
        self._install_bridge_script(CONTEXT_MENU_BRIDGE_SCRIPT)

    def _install_bridge_script(self, script: str) -> None:
        self.add_document_script(script)
        if self._browser.native_ready:
            self.eval_js(script)

    def set_default_context_menu_enabled(self, enabled: bool) -> None:
        self._browser.set_default_context_menu_enabled(enabled)

    def set_devtools_enabled(self, enabled: bool) -> None:
        self._browser.set_devtools_enabled(enabled)

    def set_zoom_factor(self, factor: float) -> None:
        self._browser.set_zoom_factor(factor)

    @property
    def _zoom_factor(self) -> float:
        """Expose the cached zoom to existing widget subclasses."""
        return self._browser.cached_zoom_factor

    def zoom_factor(self) -> float:
        return self._browser.zoom_factor()

    def set_native_surface_visible(self, visible: bool) -> None:
        """Show or hide only the embedded foreign surface on Linux.

        The webview backend remains alive, so navigation, media state, and
        off-screen snapshots are preserved while a Qt overlay covers it.
        """
        self._native_surface_visible = bool(visible)
        if self._native_container is not None:
            self._native_container.setVisible(self._native_surface_visible)

    def capture_frame(self) -> int:
        """Capture the visible webview viewport as PNG bytes.

        Returns a request id. Listen to captureCompleted(request_id, bytes)
        or captureFailed(request_id, error).
        """
        self._require_created()
        return self._browser.capture_frame()

    def capture_frame_jpeg(self) -> int:
        """Capture the visible webview viewport as JPEG bytes.

        This is intended for live projection where throughput matters more
        than lossless still-image quality.
        """
        self._require_created()
        return self._browser.capture_frame_jpeg()

    def capture_region(self, x: int, y: int, width: int, height: int) -> int:
        """Capture a viewport-relative region as PNG bytes.

        Coordinates are in widget pixels, using a top-left origin.
        """
        if width <= 0 or height <= 0:
            raise ValueError("Capture region width and height must be greater than zero.")
        self._require_created()
        return self._browser.capture_region(x, y, width, height)

    def start_frame_stream(
        self,
        *,
        quality: int = 75,
        max_width: int = 0,
        max_height: int = 0,
        every_nth_frame: int = 1,
    ) -> bool:
        """Start a native JPEG frame stream when the platform supports it.

        Frames are emitted through frameStreamFrame(bytes). On unsupported
        platforms this returns False so callers can use capture_frame_jpeg().
        """
        self._require_created()
        return self._browser.start_frame_stream(
            quality=quality,
            max_width=max_width,
            max_height=max_height,
            every_nth_frame=every_nth_frame,
        )

    def stop_frame_stream(self) -> None:
        self._browser.stop_frame_stream()

    def set_download_policy(self, callback: DownloadPolicy | None) -> None:
        """Set a synchronous whitelist callback for native downloads.

        Return True to allow the browser engine to continue the download.
        Return False to cancel it so the application can handle the URL itself.
        """
        self._browser.set_download_policy(callback)

    def set_cookie(
        self,
        *,
        name: str,
        value: str,
        domain: str,
        path: str = "/",
        expires: float = 0,
        secure: bool = False,
        http_only: bool = False,
        same_site: str = "lax",
    ) -> None:
        self._browser.set_cookie(
            name=name,
            value=value,
            domain=domain,
            path=path,
            expires=expires,
            secure=secure,
            http_only=http_only,
            same_site=same_site,
        )

    def clear_cookies(self) -> None:
        self._browser.clear_cookies()

    def can_go_back(self) -> bool:
        return self._browser.can_go_back()

    def can_go_forward(self) -> bool:
        return self._browser.can_go_forward()

    def showEvent(self, event: QtGui.QShowEvent) -> None:  # type: ignore[name-defined]
        super().showEvent(event)
        self._bind_window_screen_changes()
        self._schedule_ensure_created()
        self._schedule_native_bounds_sync()

    def event(self, event: QtCore.QEvent) -> bool:
        event_type = event.type()
        if event_type == QtCore.QEvent.Type.DeferredDelete:
            self.dispose()
        handled = super().event(event)
        if event_type == QtCore.QEvent.Type.ParentChange and hasattr(self, "_lifecycle_parent"):
            self._bind_parent_lifecycle()
            self._bind_window_screen_changes()
            self._schedule_native_bounds_sync()
        elif (
            _DEVICE_PIXEL_RATIO_CHANGE is not None
            and event_type == _DEVICE_PIXEL_RATIO_CHANGE
            and hasattr(self, "_native_bounds_sync_pending")
        ):
            self._schedule_native_bounds_sync()
        return handled

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:  # type: ignore[name-defined]
        super().resizeEvent(event)
        if self._browser.created:
            self._sync_native_bounds()
        elif self.isVisible():
            self._schedule_ensure_created()

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # type: ignore[name-defined]
        self.dispose()
        super().closeEvent(event)

    def dispose(self) -> None:
        if self._browser.disposed:
            return
        self._create_pending = False
        self._native_bounds_sync_pending = False
        self._unbind_window_screen_changes()
        self._browser.dispose(self._destroy_native_container)

    def _schedule_ensure_created(self) -> None:
        if (
            self._browser.created
            or self._browser.disposed
            or self._create_pending
            or self._creation_error
        ):
            return
        self._create_pending = True
        QtCore.QTimer.singleShot(0, self._ensure_created_if_ready)

    def _ensure_created_if_ready(self) -> None:
        self._create_pending = False
        if self._browser.created or self._browser.disposed or not self.isVisible():
            return
        if self.width() <= 0 or self.height() <= 0:
            return
        try:
            self._ensure_created()
        except NativeWebViewError as exc:
            self._creation_error = exc
            self.navigationFailed.emit(str(exc))

    def _ensure_created(self) -> None:
        if self._browser.created:
            return
        if self._browser.disposed:
            raise NativeWebViewError("This native webview has already been disposed.")
        if self._creation_error is not None:
            raise self._creation_error

        self._create_pending = False
        self.ensurePolished()

        if self._browser.uses_foreign_window:
            if QtGui.QGuiApplication.platformName().lower() != "xcb":
                raise NativeWebViewError(
                    "The Linux WebKitGTK backend requires Qt's X11/XCB platform. "
                    "On a Wayland desktop, start the application with QT_QPA_PLATFORM=xcb."
                )
            self._browser.create(
                0, self._attach_foreign_window, detach_host=self._destroy_native_container
            )
        else:
            self._browser.create(int(self.winId()))
        self._bind_window_screen_changes()
        self._sync_native_bounds()

    def _attach_foreign_window(self, native_view: int) -> None:
        foreign_window = None
        native_container = None
        try:
            if not native_view:
                raise NativeWebViewError("WebKitGTK did not expose an X11 window for embedding.")
            foreign_window = QtGui.QWindow.fromWinId(native_view)
            if foreign_window is None:
                raise NativeWebViewError("Qt could not wrap the WebKitGTK X11 window.")
            native_container = QtWidgets.QWidget.createWindowContainer(foreign_window, self)
            native_container.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
            native_container.setGeometry(self.rect())
            native_container.setVisible(self._native_surface_visible)
            self.setFocusProxy(native_container)
        except Exception as exc:
            self._destroy_foreign_window(native_container, foreign_window)
            self.setFocusProxy(None)
            if isinstance(exc, NativeWebViewError):
                raise
            raise NativeWebViewError(f"Failed to embed the native webview window: {exc}") from exc
        self._foreign_window = foreign_window
        self._native_container = native_container

    def _sync_native_bounds(self) -> None:
        if self._browser.disposed or not self._browser.created:
            return
        size = self.size()
        self._browser.resize(size.width(), size.height())
        if self._native_container is not None:
            self._native_container.setGeometry(self.rect())

    def _schedule_native_bounds_sync(self, *_args: object) -> None:
        if self._browser.disposed or not self._browser.created or self._native_bounds_sync_pending:
            return
        self._native_bounds_sync_pending = True
        QtCore.QTimer.singleShot(0, self._flush_native_bounds_sync)

    def _flush_native_bounds_sync(self) -> None:
        self._native_bounds_sync_pending = False
        self._sync_native_bounds()

    def _bind_window_screen_changes(self) -> None:
        window_handle = self.windowHandle()
        if window_handle is self._screen_change_window:
            return
        self._unbind_window_screen_changes()
        self._screen_change_window = window_handle
        if window_handle is not None:
            window_handle.screenChanged.connect(self._schedule_native_bounds_sync)

    def _unbind_window_screen_changes(self) -> None:
        window_handle = self._screen_change_window
        self._screen_change_window = None
        if window_handle is not None:
            with suppress(RuntimeError, TypeError):
                window_handle.screenChanged.disconnect(self._schedule_native_bounds_sync)

    def _destroy_native_container(self) -> None:
        self.setFocusProxy(None)
        native_container = self._native_container
        foreign_window = self._foreign_window
        self._native_container = None
        self._foreign_window = None
        self._destroy_foreign_window(native_container, foreign_window)

    def _bind_parent_lifecycle(self) -> None:
        parent = self.parent()
        if parent is self._lifecycle_parent:
            return
        if self._lifecycle_parent is not None:
            with suppress(RuntimeError, TypeError):
                self._lifecycle_parent.destroyed.disconnect(self._on_parent_destroyed)
        self._lifecycle_parent = parent
        if parent is not None:
            parent.destroyed.connect(self._on_parent_destroyed)

    def _on_parent_destroyed(self, *_args: object) -> None:
        self._lifecycle_parent = None
        self.dispose()

    @staticmethod
    def _destroy_foreign_window(
        native_container: QtWidgets.QWidget | None,
        foreign_window: QtGui.QWindow | None,
    ) -> None:
        if native_container is not None and shiboken6.isValid(native_container):
            # Qt may delete the native child while tearing down its parent.
            with suppress(RuntimeError):
                native_container.hide()
                native_container.deleteLater()
        elif foreign_window is not None and shiboken6.isValid(foreign_window):
            with suppress(RuntimeError):
                foreign_window.deleteLater()

    def _require_created(self) -> None:
        if not self._browser.created:
            self._ensure_created()
