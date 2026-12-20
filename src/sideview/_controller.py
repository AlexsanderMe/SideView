from __future__ import annotations

import json
import math
from collections.abc import Callable
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from PySide6 import QtCore

from ._backend import NativeBackend, NativeCookie, NativeOptions, NativeWebViewError

DownloadPolicy = Callable[[str], bool]
MIN_ZOOM_FACTOR = 0.25
MAX_ZOOM_FACTOR = 5.0
MESSAGE_BRIDGE_SCRIPT = """
(() => {
  if (window.nativeWebView && window.nativeWebView.postMessage) return;
  window.nativeWebView = {
    postMessage(message) {
      const value = typeof message === "string" ? message : JSON.stringify(message);
      if (window.chrome && window.chrome.webview) {
        window.chrome.webview.postMessage(value);
      } else if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.nativeWebView) {
        window.webkit.messageHandlers.nativeWebView.postMessage(value);
      }
    }
  };
})();
""".strip()
CONTEXT_MENU_BRIDGE_SCRIPT = """
document.addEventListener("contextmenu", function(event) {
  event.preventDefault();
  const target = event.target;
  const anchor = target && target.closest ? target.closest("a[href]") : null;
  const image = target && target.closest ? target.closest("img[src]") : null;
  window.nativeWebView.postMessage({
    type: "contextmenu",
    x: event.clientX,
    y: event.clientY,
    href: anchor ? anchor.href : "",
    src: image ? (image.currentSrc || image.src || "") : "",
    text: target && target.innerText ? target.innerText.slice(0, 500) : ""
  });
}, true);
""".strip()


class _NativeLifetime:
    def __init__(self, backend: NativeBackend) -> None:
        self.backend = backend
        self.handle = 0

    def on_destroyed(self) -> None:
        self.close()

    def close(self, detach: Callable[[], None] | None = None) -> None:
        handle, self.handle = self.handle, 0
        try:
            if handle:
                self.backend.stop_frame_stream(handle)
            if detach is not None:
                detach()
        finally:
            if handle:
                self.backend.destroy(handle)


class _EventBridge(QtCore.QObject):
    received = QtCore.Signal(int, int, str)
    captureReceived = QtCore.Signal(int, int, bool, bytes, str)
    scriptFinished = QtCore.Signal(int, int, bool, str)
    streamPending = QtCore.Signal(int)


class BrowserController(QtCore.QObject):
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

    sourceChanged = QtCore.Signal(str)
    historyChanged = QtCore.Signal()
    loadProgressChanged = QtCore.Signal(int)
    initializationFailed = QtCore.Signal(str)
    moveFocusRequested = QtCore.Signal(str)
    javaScriptFinished = QtCore.Signal(int, bool, str)
    siteCookiesCleared = QtCore.Signal(int)
    siteCookiesFailed = QtCore.Signal(int, str)
    reloadRequested = QtCore.Signal(bool)

    def __init__(
        self,
        backend: NativeBackend,
        parent: QtCore.QObject | None = None,
        *,
        url: str | None = None,
        html: str | None = None,
        session_id: str | None = None,
        session_data_root: str | Path | None = None,
        user_data_folder: str | None = None,
        runtime_path: str | None = None,
        transparent: bool = False,
        document_scripts: tuple[str, ...] = (),
    ) -> None:
        super().__init__(parent)
        self._backend = backend
        self._lifetime = _NativeLifetime(backend)
        self.destroyed.connect(self._lifetime.on_destroyed)
        self._created = False
        self._native_ready = False
        self._disposed = False
        self._generation = 0
        self._quick_mode = False
        self._pending_stream: tuple[bool, bytes, str] | None = None
        self.zoom_request_handler: Callable[[float], None] | None = None
        self._pending_url = url
        self._current_url = ""
        self._site_cookie_requests: set[int] = set()
        self._pending_html = html
        self._pending_base_url: str | None = None
        self._pending_cookies: list[NativeCookie] = []
        self._pending_clear_cookies = False
        self._document_scripts = document_scripts
        self._pending_document_scripts: list[str] = []
        self._pending_default_context_menu_enabled: bool | None = None
        self._pending_devtools_enabled: bool | None = None
        self._pending_zoom_factor: float | None = None
        self._zoom_factor = 1.0
        self._next_request_id = 1
        self._download_policy: DownloadPolicy | None = None
        resolved_session_id = session_id or "default"
        self._options = NativeOptions(
            user_data_folder=user_data_folder
            or self._session_data_folder(resolved_session_id, session_data_root),
            runtime_path=runtime_path,
            session_id=str(uuid5(NAMESPACE_URL, f"sideview:{resolved_session_id}")),
            transparent=transparent,
        )
        self._bridge = _EventBridge(self)
        self._bridge.received.connect(
            self._receive_native_event, QtCore.Qt.ConnectionType.QueuedConnection
        )
        self._bridge.captureReceived.connect(
            self._receive_capture_event, QtCore.Qt.ConnectionType.QueuedConnection
        )
        self._bridge.streamPending.connect(
            self._receive_quick_stream, QtCore.Qt.ConnectionType.QueuedConnection
        )
        self._bridge.scriptFinished.connect(
            self._receive_script_result, QtCore.Qt.ConnectionType.QueuedConnection
        )

    @property
    def _handle(self) -> int:
        return self._lifetime.handle

    @property
    def created(self) -> bool:
        return self._created

    @property
    def disposed(self) -> bool:
        return self._disposed

    @property
    def native_ready(self) -> bool:
        return self._native_ready

    @property
    def uses_foreign_window(self) -> bool:
        return self._backend.uses_foreign_window

    @property
    def uses_native_stream(self) -> bool:
        return self._backend.uses_native_stream

    @property
    def reports_load_progress(self) -> bool:
        return self._backend.reports_load_progress

    @property
    def supports_hidden_projection(self) -> bool:
        return self._backend.supports_hidden_projection

    @property
    def supports_focus_traversal(self) -> bool:
        return self._backend.supports_focus_traversal

    def create(
        self,
        parent_handle: int,
        attach: Callable[[int], None] | None = None,
        *,
        quick: bool = False,
        detach_host: Callable[[], None] | None = None,
    ) -> None:
        if self._created:
            return
        if self._disposed:
            raise NativeWebViewError("This native webview has already been disposed.")

        self._generation += 1
        generation = self._generation
        self._quick_mode = quick

        def on_event(event_type: int, message: str) -> None:
            if generation == self._generation:
                self._emit_native_event(event_type, message)

        def on_capture(request_id: int, success: bool, data: bytes, error: str) -> None:
            if generation != self._generation:
                return
            if quick and request_id == 0:
                # Native delivery runs on the owning UI thread. Keep only one
                # queued delivery, retaining failures until dispatch.
                previous = self._pending_stream
                if previous is None or previous[0]:
                    self._pending_stream = (success, data, error)
                if previous is None:
                    self._bridge.streamPending.emit(generation)
                return
            self._bridge.captureReceived.emit(generation, request_id, success, data, error)

        create = self._backend.create_for_quick if quick else self._backend.create
        handle = create(parent_handle, self._options, on_event)
        self._lifetime.handle = handle
        try:
            if attach is not None:
                attach(self._backend.native_view(handle))
            self._backend.set_policy_callback(handle, self._handle_policy_request)
            self._backend.set_capture_callback(handle, on_capture)
        except Exception:
            self.detach(detach_host)
            raise
        self._created = True

    def detach(self, detach_host: Callable[[], None] | None = None) -> None:
        self._generation += 1
        self._pending_stream = None
        self._current_url = ""
        requests, self._site_cookie_requests = self._site_cookie_requests, set()
        if self._quick_mode:
            self._zoom_factor = 1.0
        self._created = False
        self._native_ready = False
        self._lifetime.close(detach_host)
        for request_id in requests:
            if self._disposed:
                break
            self.siteCookiesFailed.emit(request_id, "The browser surface was destroyed.")

    def dispose(self, detach_host: Callable[[], None] | None = None) -> None:
        if not self._disposed:
            self._disposed = True
            self.detach(detach_host)
            self.zoom_request_handler = None

    def resize(self, width: int, height: int) -> None:
        if self._handle:
            self._backend.resize(self._handle, width, height)

    def set_visible(self, visible: bool) -> None:
        if self._handle:
            self._backend.quick_set_visible(self._handle, visible)

    def parent_moved(self) -> None:
        if self._handle:
            self._backend.quick_parent_moved(self._handle)

    def focus(self, reason: int) -> None:
        if self._native_ready:
            self._backend.quick_focus(self._handle, reason)

    def stop(self) -> None:
        self._require_created()
        if not self._backend.quick_stop(self._handle):
            raise NativeWebViewError("Failed to stop navigation.")

    def run_javascript(self, script: str) -> int:
        if not self._native_ready:
            raise NativeWebViewError("Native webview is not ready to evaluate JavaScript.")
        request_id = self._new_request_id()
        generation = self._generation

        def completed(request_id: int, success: bool, message: str) -> None:
            self._bridge.scriptFinished.emit(generation, request_id, success, message)

        if not self._backend.quick_eval_js(self._handle, request_id, script, completed):
            raise NativeWebViewError("Failed to start JavaScript evaluation.")
        return request_id

    def _receive_script_result(
        self, generation: int, request_id: int, success: bool, message: str
    ) -> None:
        if generation == self._generation and self._created:
            self.javaScriptFinished.emit(request_id, success, message)

    def _new_request_id(self) -> int:
        request_id = self._next_request_id
        self._next_request_id = request_id % (2**31 - 1) + 1
        return request_id

    def _require_created(self) -> None:
        if not self._created:
            raise NativeWebViewError("Native webview has no attached surface.")

    def set_initial_url(self, url: str) -> None:
        self._pending_url = url
        self._pending_html = None

    def navigate(self, url: str) -> None:
        if not self._created or not self._native_ready:
            self.set_initial_url(url)
            return
        if not self._backend.navigate(self._handle, url):
            raise NativeWebViewError(f"Failed to navigate to {url!r}.")

    def set_html(self, html: str, base_url: str | None = None) -> None:
        if not self._created or not self._native_ready:
            self._pending_html = html
            self._pending_url = None
            self._pending_base_url = base_url
            return
        if not self._backend.set_html(self._handle, html, base_url):
            raise NativeWebViewError("Failed to set HTML content.")

    def reload(self) -> None:
        self._require_created()
        self._backend.reload(self._handle)

    def set_reload_shortcuts_enabled(self, enabled: bool) -> None:
        self._require_created()
        if not self._backend.set_reload_shortcuts_enabled(self._handle, enabled):
            raise NativeWebViewError("Failed to update native reload shortcuts.")

    def go_back(self) -> None:
        self._require_created()
        self._backend.go_back(self._handle)

    def go_forward(self) -> None:
        self._require_created()
        self._backend.go_forward(self._handle)

    def eval_js(self, script: str) -> None:
        self._require_created()
        if not self._backend.eval_js(self._handle, script):
            raise NativeWebViewError("Failed to evaluate JavaScript.")

    def add_document_script(self, script: str) -> None:
        """Inject JavaScript at document creation for every future navigation."""
        if not self._created or not self._native_ready:
            self._pending_document_scripts.append(script)
            return
        if not self._backend.add_document_script(self._handle, script):
            raise NativeWebViewError("Failed to add document script.")

    def set_default_context_menu_enabled(self, enabled: bool) -> None:
        if not self._created or not self._native_ready:
            self._pending_default_context_menu_enabled = enabled
            return
        if not self._backend.set_default_context_menu_enabled(self._handle, enabled):
            raise NativeWebViewError("Failed to update native context menu setting.")

    def set_devtools_enabled(self, enabled: bool) -> None:
        if not self._created or not self._native_ready:
            self._pending_devtools_enabled = enabled
            return
        if not self._backend.set_devtools_enabled(self._handle, enabled):
            raise NativeWebViewError("Failed to update devtools setting.")

    def set_zoom_factor(self, factor: float) -> None:
        factor = self.validated_zoom_factor(factor)
        if not self._created or not self._native_ready:
            self._pending_zoom_factor = factor
            self._zoom_factor = factor
            return
        if not self._backend.set_zoom_factor(self._handle, factor):
            raise NativeWebViewError("Failed to update native zoom factor.")
        self._zoom_factor = factor

    @property
    def cached_zoom_factor(self) -> float:
        return self._zoom_factor

    def zoom_factor(self) -> float:
        if self._created and self._native_ready:
            factor = self._backend.get_zoom_factor(self._handle)
            if MIN_ZOOM_FACTOR <= factor <= MAX_ZOOM_FACTOR:
                self._zoom_factor = factor
        return self._zoom_factor

    def capture_frame(self) -> int:
        """Capture the visible webview viewport as PNG bytes.

        Returns a request id. Listen to captureCompleted(request_id, bytes)
        or captureFailed(request_id, error).
        """
        return self._capture_png(0, 0, 0, 0)

    def capture_frame_jpeg(self) -> int:
        """Capture the visible webview viewport as JPEG bytes.

        This is intended for live projection where throughput matters more
        than lossless still-image quality.
        """
        self._require_created()
        if not self._native_ready:
            raise NativeWebViewError("Native webview is not ready for capture yet.")

        request_id = self._new_request_id()
        if not self._backend.capture_jpeg(self._handle, request_id):
            raise NativeWebViewError("Failed to start native JPEG capture.")
        return request_id

    def capture_region(self, x: int, y: int, width: int, height: int) -> int:
        """Capture a viewport-relative region as PNG bytes.

        Coordinates are in widget pixels, using a top-left origin.
        """
        if width <= 0 or height <= 0:
            raise ValueError("Capture region width and height must be greater than zero.")
        return self._capture_png(x, y, width, height)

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
        if not self._native_ready:
            raise NativeWebViewError("Native webview is not ready for frame streaming yet.")

        return self._backend.start_frame_stream(
            self._handle,
            int(quality),
            int(max_width),
            int(max_height),
            int(every_nth_frame),
        )

    def stop_frame_stream(self) -> None:
        if self._handle:
            self._backend.stop_frame_stream(self._handle)

    def set_download_policy(self, callback: DownloadPolicy | None) -> None:
        """Set a synchronous whitelist callback for native downloads.

        Return True to allow the browser engine to continue the download.
        Return False to cancel it so the application can handle the URL itself.
        """
        self._download_policy = callback
        if self._created:
            self._backend.set_policy_callback(self._handle, self._handle_policy_request)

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
        cookie = NativeCookie(
            name=name,
            value=value,
            domain=domain,
            path=path,
            expires=expires,
            secure=secure,
            http_only=http_only,
            same_site=same_site,
        )
        if not self._created or not self._native_ready:
            self._pending_cookies.append(cookie)
            return
        if not self._backend.set_cookie(self._handle, cookie):
            raise NativeWebViewError(f"Failed to set cookie {name!r} for {domain!r}.")

    def clear_cookies(self) -> None:
        self._pending_cookies.clear()
        if not self._created or not self._native_ready:
            self._pending_clear_cookies = True
            return
        if not self._backend.clear_cookies(self._handle):
            raise NativeWebViewError("Failed to clear cookies.")

    def clear_site_cookies(self) -> int:
        if not self._native_ready:
            raise NativeWebViewError("The browser is not ready to clear site cookies.")
        # A requested navigation may still be pending or redirect to another host.
        url = QtCore.QUrl(self._current_url, QtCore.QUrl.ParsingMode.StrictMode)
        if not url.isValid() or url.scheme() not in {"http", "https"} or not url.host():
            raise NativeWebViewError("Clearing site cookies requires a current HTTP or HTTPS URL.")
        request_id = self._new_request_id()
        if not self._backend.clear_site_cookies(self._handle, self._current_url, request_id):
            raise NativeWebViewError("Failed to start clearing site cookies.")
        self._site_cookie_requests.add(request_id)
        return request_id

    def can_go_back(self) -> bool:
        return self._created and self._backend.can_go_back(self._handle)

    def can_go_forward(self) -> bool:
        return self._created and self._backend.can_go_forward(self._handle)

    def _emit_native_event(self, event_type: int, message: str) -> None:
        if (
            self._backend.uses_foreign_window
            and not self._quick_mode
            and event_type
            in {
                NativeBackend.EVENT_ZOOM_FACTOR_CHANGED,
                NativeBackend.EVENT_ZOOM_FACTOR_REQUESTED,
            }
            and QtCore.QThread.currentThread() == self.thread()
        ):
            self._handle_native_event(event_type, message)
            return
        self._bridge.received.emit(self._generation, event_type, message)

    def _receive_native_event(self, generation: int, event_type: int, message: str) -> None:
        if generation == self._generation:
            self._handle_native_event(event_type, message)

    def _receive_capture_event(
        self, generation: int, request_id: int, success: bool, data: bytes, error: str
    ) -> None:
        if generation == self._generation:
            self._handle_capture_event(request_id, success, data, error)

    def _receive_quick_stream(self, generation: int) -> None:
        if generation == self._generation:
            frame, self._pending_stream = self._pending_stream, None
            if frame is not None:
                self._handle_capture_event(0, *frame)

    def _handle_native_event(self, event_type: int, message: str) -> None:
        if self._disposed or not self._created:
            return
        if event_type == NativeBackend.EVENT_READY:
            self._native_ready = True
            # Widgets have historically let ready handlers run before initial
            # navigation. QML's ready state describes a configured browser.
            if not self._quick_mode:
                self.ready.emit()
            for flush in (
                self._flush_pending_settings,
                self._flush_pending_document_scripts,
                self._flush_pending_clear_cookies,
                self._flush_pending_cookies,
                self._flush_pending_load,
            ):
                if not self._native_ready:
                    return
                flush()
            if self._quick_mode and self._native_ready:
                self.ready.emit()
        elif event_type == NativeBackend.EVENT_NAVIGATION_STARTED:
            self.navigationStarted.emit(message)
        elif event_type == NativeBackend.EVENT_NAVIGATION_FINISHED:
            self.navigationFinished.emit(message)
        elif event_type == NativeBackend.EVENT_NAVIGATION_FAILED:
            # Older Win32 builds also report startup failures as navigation
            # failures. Keep that signal for Widgets consumers.
            if self._native_ready or not self._quick_mode:
                self.navigationFailed.emit(message)
        elif event_type == NativeBackend.EVENT_URL_CHANGED:
            self._current_url = message
            self.sourceChanged.emit(message)
        elif event_type in {
            NativeBackend.EVENT_SITE_COOKIES_CLEARED,
            NativeBackend.EVENT_SITE_COOKIES_FAILED,
        }:
            if not (1 <= len(message) <= 10 and message.isascii() and message.isdecimal()):
                return
            request_id = int(message)
            if request_id not in self._site_cookie_requests:
                return
            self._site_cookie_requests.remove(request_id)
            if event_type == NativeBackend.EVENT_SITE_COOKIES_CLEARED:
                self.siteCookiesCleared.emit(request_id)
            else:
                self.siteCookiesFailed.emit(request_id, "Failed to clear site cookies.")
        elif event_type == NativeBackend.EVENT_RELOAD_REQUESTED:
            if message in {"reload", "clear-site"}:
                self.reloadRequested.emit(message == "clear-site")
        elif event_type == NativeBackend.EVENT_HISTORY_CHANGED:
            self.historyChanged.emit()
        elif event_type == NativeBackend.EVENT_LOAD_PROGRESS:
            if message.isdecimal():
                self.loadProgressChanged.emit(min(int(message), 100))
        elif event_type == NativeBackend.EVENT_INIT_FAILED:
            self.initializationFailed.emit(message)
        elif event_type == NativeBackend.EVENT_MOVE_FOCUS_REQUESTED:
            self.moveFocusRequested.emit(message)
        elif event_type == NativeBackend.EVENT_TITLE_CHANGED:
            self.titleChanged.emit(message)
        elif event_type == NativeBackend.EVENT_DOWNLOAD_REQUESTED:
            self.downloadRequested.emit(message)
        elif event_type == NativeBackend.EVENT_NEW_WINDOW_REQUESTED:
            self.newWindowRequested.emit(message)
        elif event_type == NativeBackend.EVENT_SCRIPT_MESSAGE:
            self.scriptMessageReceived.emit(message)
            self._handle_script_message(message)
        elif event_type == NativeBackend.EVENT_ZOOM_FACTOR_CHANGED:
            try:
                factor = self.validated_zoom_factor(message)
            except (TypeError, ValueError):
                return
            changed = not math.isclose(
                self._zoom_factor,
                factor,
                rel_tol=0.0,
                abs_tol=1e-6,
            )
            self._zoom_factor = factor
            if changed:
                self.zoomFactorChanged.emit(factor)
        elif event_type == NativeBackend.EVENT_ZOOM_FACTOR_REQUESTED:
            try:
                factor = self.validated_zoom_factor(message)
            except (TypeError, ValueError):
                return
            if not math.isclose(
                self._zoom_factor,
                factor,
                rel_tol=0.0,
                abs_tol=1e-6,
            ):
                (self.zoom_request_handler or self.set_zoom_factor)(factor)
            self.zoomFactorRequested.emit(factor)

    def _handle_policy_request(self, event_type: int, message: str) -> bool:
        if event_type == NativeBackend.EVENT_DOWNLOAD_REQUESTED:
            return bool(self._download_policy and self._download_policy(message))
        return False

    def _flush_pending_load(self) -> None:
        if self._pending_html is not None:
            html = self._pending_html
            base_url = self._pending_base_url
            self._pending_html = None
            self._pending_base_url = None
            if not self._backend.set_html(self._handle, html, base_url):
                self.navigationFailed.emit("Failed to set pending HTML content.")
        elif self._pending_url is not None:
            url = self._pending_url
            self._pending_url = None
            if not self._backend.navigate(self._handle, url):
                self.navigationFailed.emit(f"Failed to navigate to {url!r}.")

    def _flush_pending_cookies(self) -> None:
        pending = self._pending_cookies
        self._pending_cookies = []
        for cookie in pending:
            if not self._backend.set_cookie(self._handle, cookie):
                self.navigationFailed.emit(f"Failed to set pending cookie {cookie.name!r}.")

    def _flush_pending_clear_cookies(self) -> None:
        if not self._pending_clear_cookies:
            return
        self._pending_clear_cookies = False
        if not self._backend.clear_cookies(self._handle):
            self.navigationFailed.emit("Failed to clear pending cookies.")

    def _flush_pending_document_scripts(self) -> None:
        pending = (*self._document_scripts, *self._pending_document_scripts)
        self._pending_document_scripts = []
        for script in pending:
            if not self._backend.add_document_script(self._handle, script):
                self.navigationFailed.emit("Failed to add pending document script.")

    def _flush_pending_settings(self) -> None:
        if self._pending_default_context_menu_enabled is not None:
            enabled = self._pending_default_context_menu_enabled
            self._pending_default_context_menu_enabled = None
            if not self._backend.set_default_context_menu_enabled(self._handle, enabled):
                self.navigationFailed.emit("Failed to apply context menu setting.")
        if self._pending_devtools_enabled is not None:
            enabled = self._pending_devtools_enabled
            self._pending_devtools_enabled = None
            if not self._backend.set_devtools_enabled(self._handle, enabled):
                self.navigationFailed.emit("Failed to apply devtools setting.")
        if self._pending_zoom_factor is not None:
            factor = self._pending_zoom_factor
            self._pending_zoom_factor = None
            if not self._backend.set_zoom_factor(self._handle, factor):
                self.navigationFailed.emit("Failed to apply native zoom factor.")

    def _handle_script_message(self, message: str) -> None:
        try:
            payload = json.loads(message)
        except json.JSONDecodeError:
            return
        if isinstance(payload, dict) and payload.get("type") == "contextmenu":
            self.contextMenuRequested.emit(payload)

    @staticmethod
    def validated_zoom_factor(factor: float | str) -> float:
        factor = float(factor)
        if not math.isfinite(factor) or not MIN_ZOOM_FACTOR <= factor <= MAX_ZOOM_FACTOR:
            raise ValueError(
                f"Zoom factor must be between {MIN_ZOOM_FACTOR} and {MAX_ZOOM_FACTOR}."
            )
        return factor

    def _capture_png(self, x: int, y: int, width: int, height: int) -> int:
        self._require_created()
        if not self._native_ready:
            raise NativeWebViewError("Native webview is not ready for capture yet.")

        request_id = self._new_request_id()
        if not self._backend.capture_png(self._handle, request_id, x, y, width, height):
            raise NativeWebViewError("Failed to start native PNG capture.")
        return request_id

    def _handle_capture_event(
        self, request_id: int, success: bool, data: bytes, error: str
    ) -> None:
        if self._disposed or not self._created:
            return
        if request_id == 0:
            if success:
                self.frameStreamFrame.emit(data)
            else:
                self.frameStreamFailed.emit(error or "Native frame stream failed.")
            return

        if success:
            self.captureCompleted.emit(request_id, data)
        else:
            self.captureFailed.emit(request_id, error or "Native capture failed.")

    @staticmethod
    def _session_data_folder(session_id: str, session_data_root: str | Path | None) -> str:
        root = Path(session_data_root) if session_data_root else Path.home() / ".sideview"
        safe_session = "".join(
            ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in session_id
        )
        return str(root / "sessions" / safe_session)
