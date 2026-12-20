from __future__ import annotations

import ctypes
import os
import platform
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path


class NativeWebViewError(RuntimeError):
    """Raised when the native webview backend cannot be loaded or used."""


EventCallback = Callable[[int, str], None]
PolicyCallback = Callable[[int, str], bool]
CaptureCallback = Callable[[int, bool, bytes, str], None]
JavaScriptCallback = Callable[[int, bool, str], None]


@dataclass(slots=True)
class NativeOptions:
    user_data_folder: str | None = None
    runtime_path: str | None = None
    session_id: str | None = None
    transparent: bool = False


class _NativeOptionsW(ctypes.Structure):
    _fields_ = [
        ("user_data_folder", ctypes.c_void_p),
        ("runtime_path", ctypes.c_void_p),
        ("session_id", ctypes.c_void_p),
        ("transparent", ctypes.c_int),
    ]


class _NativeOptionsUtf8(ctypes.Structure):
    _fields_ = [
        ("user_data_folder", ctypes.c_void_p),
        ("runtime_path", ctypes.c_void_p),
        ("session_id", ctypes.c_void_p),
        ("transparent", ctypes.c_int),
    ]


class NativeCookie:
    def __init__(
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
        self.name = name
        self.value = value
        self.domain = domain
        self.path = path
        self.expires = expires
        self.secure = secure
        self.http_only = http_only
        self.same_site = same_site


class _NativeCookieW(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_void_p),
        ("value", ctypes.c_void_p),
        ("domain", ctypes.c_void_p),
        ("path", ctypes.c_void_p),
        ("expires", ctypes.c_double),
        ("secure", ctypes.c_int),
        ("http_only", ctypes.c_int),
        ("same_site", ctypes.c_int),
    ]


class _NativeCookieUtf8(ctypes.Structure):
    _fields_ = _NativeCookieW._fields_


class NativeBackend:
    EVENT_READY = 1
    EVENT_NAVIGATION_STARTED = 2
    EVENT_NAVIGATION_FINISHED = 3
    EVENT_NAVIGATION_FAILED = 4
    EVENT_TITLE_CHANGED = 5
    EVENT_DOWNLOAD_REQUESTED = 6
    EVENT_NEW_WINDOW_REQUESTED = 7
    EVENT_SCRIPT_MESSAGE = 8
    EVENT_ZOOM_FACTOR_CHANGED = 9
    EVENT_ZOOM_FACTOR_REQUESTED = 10
    EVENT_URL_CHANGED = 11
    EVENT_HISTORY_CHANGED = 12
    EVENT_LOAD_PROGRESS = 13
    EVENT_INIT_FAILED = 14
    EVENT_MOVE_FOCUS_REQUESTED = 15
    EVENT_SITE_COOKIES_CLEARED = 16
    EVENT_SITE_COOKIES_FAILED = 17
    EVENT_RELOAD_REQUESTED = 18

    def __init__(self) -> None:
        self._system = platform.system()
        library_path = self._resolve_library()
        try:
            self._lib = ctypes.CDLL(str(library_path))
        except OSError as exc:
            hint = ""
            if self._system == "Linux":
                hint = (
                    " Install the WebKitGTK 4.1 and GTK 3 runtime libraries for your distribution."
                )
            raise NativeWebViewError(
                f"Failed to load native webview library {library_path}: {exc}.{hint}"
            ) from exc
        self._callback_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
        self._policy_callback_type = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p
        )
        self._capture_callback_type = ctypes.CFUNCTYPE(
            None,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.c_size_t,
            ctypes.c_void_p,
        )
        self._javascript_callback_type = ctypes.CFUNCTYPE(
            None, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p
        )
        self._javascript_callbacks: dict[tuple[int, int], ctypes._CFuncPtr] = {}
        self._callbacks: dict[int, ctypes._CFuncPtr] = {}
        self._policy_callbacks: dict[int, PolicyCallback] = {}
        # A synchronous policy may destroy its own handle. The native
        # trampoline belongs to the backend so removing the policy is safe.
        self._policy_trampoline = self._policy_callback_type(self._dispatch_policy)
        self._capture_callbacks: dict[int, ctypes._CFuncPtr] = {}
        self._configure_signatures()

    @property
    def uses_foreign_window(self) -> bool:
        return self._system == "Linux"

    @property
    def uses_native_stream(self) -> bool:
        return self._system == "Windows"

    @property
    def reports_load_progress(self) -> bool:
        return self._system in {"Darwin", "Linux"}

    @property
    def supports_hidden_projection(self) -> bool:
        return self.uses_native_stream or (
            self._quick_supports_hidden_projection is not None
            and bool(self._quick_supports_hidden_projection())
        )

    @property
    def supports_focus_traversal(self) -> bool:
        return self._system == "Windows"

    @property
    def quick_supported(self) -> bool:
        return (
            self._quick_eval_js is not None
            and self._quick_stop is not None
            and self._quick_set_visible is not None
            and self._quick_parent_moved is not None
            and self._quick_focus is not None
            and (not self.uses_foreign_window or self._quick_create is not None)
        )

    def create(self, parent_handle: int, options: NativeOptions, callback: EventCallback) -> int:
        return self._create(self._lib.nwv_create, parent_handle, options, callback)

    def create_for_quick(
        self, parent_handle: int, options: NativeOptions, callback: EventCallback
    ) -> int:
        if not self.quick_supported:
            raise NativeWebViewError(
                "The installed SideView native library does not support Qt Quick."
            )
        if self.uses_foreign_window:

            def create_unmapped(_parent, native_options):
                return self._quick_create(native_options)

            return self._create(create_unmapped, parent_handle, options, callback)
        return self.create(parent_handle, options, callback)

    def _create(
        self, create: Callable, parent_handle: int, options: NativeOptions, callback: EventCallback
    ) -> int:
        native_options, keepalive = self._build_options(options)
        handle = create(ctypes.c_void_p(parent_handle), ctypes.byref(native_options))
        if not handle:
            raise NativeWebViewError("Native webview creation failed.")

        def trampoline(_user_data: int, event_type: int, message_ptr: int) -> None:
            callback(event_type, self._decode_message(message_ptr))

        c_callback = self._callback_type(trampoline)
        self._callbacks[int(handle)] = c_callback
        self._lib.nwv_set_event_callback(handle, c_callback, None)
        self._keepalive = keepalive
        return int(handle)

    def set_policy_callback(self, handle: int, callback: PolicyCallback | None) -> None:
        if not handle:
            return

        native_handle = ctypes.c_void_p(handle)
        if callback is None:
            self._policy_callbacks.pop(handle, None)
            self._lib.nwv_set_policy_callback(native_handle, self._policy_callback_type(), None)
            return

        self._policy_callbacks[handle] = callback
        self._lib.nwv_set_policy_callback(native_handle, self._policy_trampoline, native_handle)

    def _dispatch_policy(self, handle: int, event_type: int, message_ptr: int) -> int:
        callback = self._policy_callbacks.get(handle)
        return int(bool(callback and callback(event_type, self._decode_message(message_ptr))))

    def set_capture_callback(self, handle: int, callback: CaptureCallback | None) -> None:
        if not handle:
            return

        if callback is None:
            self._capture_callbacks.pop(int(handle), None)
            self._lib.nwv_set_capture_callback(
                ctypes.c_void_p(handle), self._capture_callback_type(), None
            )
            return

        def trampoline(
            _user_data: int,
            request_id: int,
            success: int,
            data_ptr: ctypes.POINTER(ctypes.c_uint8),
            size: int,
            error_ptr: int,
        ) -> None:
            data = ctypes.string_at(data_ptr, size) if data_ptr and size else b""
            callback(request_id, bool(success), data, self._decode_message(error_ptr))

        c_callback = self._capture_callback_type(trampoline)
        self._capture_callbacks[int(handle)] = c_callback
        self._lib.nwv_set_capture_callback(ctypes.c_void_p(handle), c_callback, None)

    def destroy(self, handle: int) -> None:
        if not handle:
            return
        try:
            self._lib.nwv_destroy(ctypes.c_void_p(handle))
        finally:
            self._callbacks.pop(handle, None)
            self._policy_callbacks.pop(handle, None)
            self._capture_callbacks.pop(handle, None)
            for key in tuple(self._javascript_callbacks):
                if key[0] == handle:
                    self._javascript_callbacks.pop(key, None)

    def native_view(self, handle: int) -> int:
        if not self.uses_foreign_window or not handle:
            return 0
        return int(self._lib.nwv_get_native_view(ctypes.c_void_p(handle)))

    def resize(self, handle: int, width: int, height: int) -> None:
        if handle:
            self._lib.nwv_resize(ctypes.c_void_p(handle), int(width), int(height))

    def navigate(self, handle: int, url: str) -> bool:
        return self._call_text("nwv_navigate", handle, url)

    def set_html(self, handle: int, html: str, base_url: str | None = None) -> bool:
        if self._system == "Windows":
            html_value = ctypes.c_wchar_p(html)
            base_value = ctypes.c_wchar_p(base_url) if base_url else None
        else:
            html_value = ctypes.c_char_p(html.encode("utf-8"))
            base_value = ctypes.c_char_p(base_url.encode("utf-8")) if base_url else None
        result = self._lib.nwv_set_html(
            ctypes.c_void_p(handle),
            ctypes.cast(html_value, ctypes.c_void_p),
            ctypes.cast(base_value, ctypes.c_void_p) if base_value else None,
        )
        return bool(result)

    def reload(self, handle: int) -> bool:
        return bool(self._lib.nwv_reload(ctypes.c_void_p(handle)))

    def set_reload_shortcuts_enabled(self, handle: int, enabled: bool) -> bool:
        return bool(
            self._set_reload_shortcuts_enabled
            and self._set_reload_shortcuts_enabled(handle, int(enabled))
        )

    def go_back(self, handle: int) -> bool:
        return bool(self._lib.nwv_go_back(ctypes.c_void_p(handle)))

    def go_forward(self, handle: int) -> bool:
        return bool(self._lib.nwv_go_forward(ctypes.c_void_p(handle)))

    def eval_js(self, handle: int, script: str) -> bool:
        return self._call_text("nwv_eval_js", handle, script)

    def quick_stop(self, handle: int) -> bool:
        return bool(self._quick_stop and self._quick_stop(handle))

    def quick_set_visible(self, handle: int, visible: bool) -> None:
        if self._quick_set_visible:
            self._quick_set_visible(handle, int(visible))

    def quick_parent_moved(self, handle: int) -> None:
        if self._quick_parent_moved:
            self._quick_parent_moved(handle)

    def quick_focus(self, handle: int, reason: int) -> bool:
        return bool(self._quick_focus and self._quick_focus(handle, reason))

    def quick_eval_js(
        self, handle: int, request_id: int, script: str, callback: JavaScriptCallback
    ) -> bool:
        if self._quick_eval_js is None:
            return False
        key = (handle, request_id)

        def complete(_user_data: int, result_id: int, success: int, message_ptr: int) -> None:
            c_callback = self._javascript_callbacks.pop(key, None)
            if c_callback is not None:
                callback(result_id, bool(success), self._decode_message(message_ptr))

        value = self._text_pointer(script)
        c_callback = self._javascript_callback_type(complete)
        self._javascript_callbacks[key] = c_callback
        if self._quick_eval_js(handle, request_id, value, c_callback, None):
            return True
        self._javascript_callbacks.pop(key, None)
        return False

    def add_document_script(self, handle: int, script: str) -> bool:
        return self._call_text("nwv_add_document_script", handle, script)

    def set_default_context_menu_enabled(self, handle: int, enabled: bool) -> bool:
        result = self._lib.nwv_set_default_context_menu_enabled(
            ctypes.c_void_p(handle), int(enabled)
        )
        return bool(result)

    def set_devtools_enabled(self, handle: int, enabled: bool) -> bool:
        result = self._lib.nwv_set_devtools_enabled(ctypes.c_void_p(handle), int(enabled))
        return bool(result)

    def capture_png(
        self, handle: int, request_id: int, x: int, y: int, width: int, height: int
    ) -> bool:
        result = self._lib.nwv_capture_png(
            ctypes.c_void_p(handle),
            int(request_id),
            int(x),
            int(y),
            int(width),
            int(height),
        )
        return bool(result)

    def capture_jpeg(self, handle: int, request_id: int) -> bool:
        result = self._lib.nwv_capture_jpeg(ctypes.c_void_p(handle), int(request_id))
        return bool(result)

    def start_frame_stream(
        self,
        handle: int,
        quality: int,
        max_width: int,
        max_height: int,
        every_nth_frame: int,
    ) -> bool:
        result = self._lib.nwv_start_frame_stream(
            ctypes.c_void_p(handle),
            int(quality),
            int(max_width),
            int(max_height),
            int(every_nth_frame),
        )
        return bool(result)

    def stop_frame_stream(self, handle: int) -> bool:
        result = self._lib.nwv_stop_frame_stream(ctypes.c_void_p(handle))
        return bool(result)

    def set_cookie(self, handle: int, cookie: NativeCookie) -> bool:
        native_cookie, _keepalive = self._build_cookie(cookie)
        result = self._lib.nwv_set_cookie(ctypes.c_void_p(handle), ctypes.byref(native_cookie))
        return bool(result)

    def clear_cookies(self, handle: int) -> bool:
        return bool(self._lib.nwv_clear_cookies(ctypes.c_void_p(handle)))

    def clear_site_cookies(self, handle: int, url: str, request_id: int) -> bool:
        return bool(
            self._clear_site_cookies
            and self._clear_site_cookies(handle, self._text_pointer(url), request_id)
        )

    def can_go_back(self, handle: int) -> bool:
        return bool(self._lib.nwv_can_go_back(ctypes.c_void_p(handle)))

    def can_go_forward(self, handle: int) -> bool:
        return bool(self._lib.nwv_can_go_forward(ctypes.c_void_p(handle)))

    def set_zoom_factor(self, handle: int, factor: float) -> bool:
        return bool(
            self._lib.nwv_set_zoom_factor(
                ctypes.c_void_p(handle),
                ctypes.c_double(factor),
            )
        )

    def get_zoom_factor(self, handle: int) -> float:
        return float(self._lib.nwv_get_zoom_factor(ctypes.c_void_p(handle)))

    def _configure_signatures(self) -> None:
        self._lib.nwv_create.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._lib.nwv_create.restype = ctypes.c_void_p
        if self.uses_foreign_window:
            self._lib.nwv_get_native_view.argtypes = [ctypes.c_void_p]
            self._lib.nwv_get_native_view.restype = ctypes.c_size_t
        self._lib.nwv_destroy.argtypes = [ctypes.c_void_p]
        self._lib.nwv_set_event_callback.argtypes = [
            ctypes.c_void_p,
            self._callback_type,
            ctypes.c_void_p,
        ]
        self._lib.nwv_set_policy_callback.argtypes = [
            ctypes.c_void_p,
            self._policy_callback_type,
            ctypes.c_void_p,
        ]
        self._lib.nwv_set_capture_callback.argtypes = [
            ctypes.c_void_p,
            self._capture_callback_type,
            ctypes.c_void_p,
        ]
        self._lib.nwv_resize.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        self._lib.nwv_navigate.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._lib.nwv_set_html.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        self._lib.nwv_eval_js.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._lib.nwv_add_document_script.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._lib.nwv_set_default_context_menu_enabled.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._lib.nwv_set_devtools_enabled.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._lib.nwv_capture_png.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        self._lib.nwv_capture_jpeg.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._lib.nwv_start_frame_stream.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        self._lib.nwv_stop_frame_stream.argtypes = [ctypes.c_void_p]
        self._lib.nwv_set_cookie.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._lib.nwv_set_zoom_factor.argtypes = [ctypes.c_void_p, ctypes.c_double]
        self._lib.nwv_get_zoom_factor.argtypes = [ctypes.c_void_p]
        self._lib.nwv_get_zoom_factor.restype = ctypes.c_double

        for name in (
            "nwv_navigate",
            "nwv_set_html",
            "nwv_reload",
            "nwv_go_back",
            "nwv_go_forward",
            "nwv_eval_js",
            "nwv_add_document_script",
            "nwv_set_default_context_menu_enabled",
            "nwv_set_devtools_enabled",
            "nwv_capture_png",
            "nwv_capture_jpeg",
            "nwv_start_frame_stream",
            "nwv_stop_frame_stream",
            "nwv_set_cookie",
            "nwv_clear_cookies",
            "nwv_can_go_back",
            "nwv_can_go_forward",
            "nwv_set_zoom_factor",
        ):
            getattr(self._lib, name).restype = ctypes.c_int

        pointer = ctypes.c_void_p
        integer = ctypes.c_int
        self._clear_site_cookies = self._optional(
            "nwv_clear_site_cookies", [pointer, pointer, integer], integer
        )
        self._set_reload_shortcuts_enabled = self._optional(
            "nwv_set_reload_shortcuts_enabled", [pointer, integer], integer
        )
        self._quick_create = self._optional("nwv_quick_create", [pointer], pointer)
        self._quick_eval_js = self._optional(
            "nwv_quick_eval_js",
            [pointer, integer, pointer, self._javascript_callback_type, pointer],
            integer,
        )
        self._quick_supports_hidden_projection = self._optional(
            "nwv_quick_supports_hidden_projection", [], integer
        )
        self._quick_stop = self._optional("nwv_quick_stop", [pointer], integer)
        self._quick_set_visible = self._optional("nwv_quick_set_visible", [pointer, integer], None)
        self._quick_parent_moved = self._optional("nwv_quick_parent_moved", [pointer], None)
        self._quick_focus = self._optional("nwv_quick_focus", [pointer, integer], integer)

    def _optional(self, name: str, arguments: list, result):
        function = getattr(self._lib, name, None)
        if function is not None:
            function.argtypes = arguments
            function.restype = result
        return function

    def _resolve_library(self) -> Path:
        configured = os.environ.get("SIDEVIEW_NATIVE_LIB")
        if configured:
            path = Path(configured)
            if path.exists():
                return path
            raise NativeWebViewError(f"SIDEVIEW_NATIVE_LIB points to a missing file: {path}")

        package_dirs = [Path(__file__).resolve().parent]
        try:
            installed_package_dir = Path(distribution("sideview").locate_file("sideview"))
        except PackageNotFoundError:
            pass
        else:
            if installed_package_dir not in package_dirs:
                package_dirs.append(installed_package_dir)

        if self._system == "Windows":
            library_names = ["sideview_native.dll"]
        elif self._system == "Darwin":
            library_names = ["libsideview_native.dylib", "sideview_native.dylib"]
        elif self._system == "Linux":
            library_names = ["libsideview_native.so", "sideview_native.so"]
        else:
            raise NativeWebViewError("SideView supports Windows, macOS, and Linux only.")

        candidates = [
            package_dir / library_name
            for package_dir in package_dirs
            for library_name in library_names
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate

        names = ", ".join(str(candidate) for candidate in candidates)
        raise NativeWebViewError(
            "Native webview library was not found. Expected one of "
            f"{names}, or set SIDEVIEW_NATIVE_LIB."
        )

    def _build_options(self, options: NativeOptions) -> tuple[ctypes.Structure, list[object]]:
        keepalive: list[object] = []
        if self._system == "Windows":
            user_data = (
                ctypes.c_wchar_p(options.user_data_folder) if options.user_data_folder else None
            )
            runtime_path = ctypes.c_wchar_p(options.runtime_path) if options.runtime_path else None
            session_id = ctypes.c_wchar_p(options.session_id) if options.session_id else None
            keepalive.extend(
                value for value in (user_data, runtime_path, session_id) if value is not None
            )
            native = _NativeOptionsW(
                ctypes.cast(user_data, ctypes.c_void_p).value if user_data else None,
                ctypes.cast(runtime_path, ctypes.c_void_p).value if runtime_path else None,
                ctypes.cast(session_id, ctypes.c_void_p).value if session_id else None,
                int(options.transparent),
            )
        else:
            user_data = (
                ctypes.c_char_p(options.user_data_folder.encode("utf-8"))
                if options.user_data_folder
                else None
            )
            runtime_path = (
                ctypes.c_char_p(options.runtime_path.encode("utf-8"))
                if options.runtime_path
                else None
            )
            session_id = (
                ctypes.c_char_p(options.session_id.encode("utf-8")) if options.session_id else None
            )
            keepalive.extend(
                value for value in (user_data, runtime_path, session_id) if value is not None
            )
            native = _NativeOptionsUtf8(
                ctypes.cast(user_data, ctypes.c_void_p).value if user_data else None,
                ctypes.cast(runtime_path, ctypes.c_void_p).value if runtime_path else None,
                ctypes.cast(session_id, ctypes.c_void_p).value if session_id else None,
                int(options.transparent),
            )
        return native, keepalive

    def _build_cookie(self, cookie: NativeCookie) -> tuple[ctypes.Structure, list[object]]:
        same_site_map = {"none": 0, "lax": 1, "strict": 2}
        same_site = same_site_map.get(cookie.same_site.lower(), 1)
        keepalive: list[object] = []

        if self._system == "Windows":
            values = [
                ctypes.c_wchar_p(cookie.name),
                ctypes.c_wchar_p(cookie.value),
                ctypes.c_wchar_p(cookie.domain),
                ctypes.c_wchar_p(cookie.path or "/"),
            ]
            keepalive.extend(values)
            args = [ctypes.cast(value, ctypes.c_void_p).value for value in values]
            args.extend(
                [float(cookie.expires or 0), int(cookie.secure), int(cookie.http_only), same_site]
            )
            native = _NativeCookieW(*args)
        else:
            values = [
                ctypes.c_char_p(cookie.name.encode("utf-8")),
                ctypes.c_char_p(cookie.value.encode("utf-8")),
                ctypes.c_char_p(cookie.domain.encode("utf-8")),
                ctypes.c_char_p((cookie.path or "/").encode("utf-8")),
            ]
            keepalive.extend(values)
            args = [ctypes.cast(value, ctypes.c_void_p).value for value in values]
            args.extend(
                [float(cookie.expires or 0), int(cookie.secure), int(cookie.http_only), same_site]
            )
            native = _NativeCookieUtf8(*args)

        return native, keepalive

    def _decode_message(self, message_ptr: int) -> str:
        if not message_ptr:
            return ""
        if self._system == "Windows":
            return ctypes.wstring_at(message_ptr)
        return ctypes.string_at(message_ptr).decode("utf-8", errors="replace")

    def _text_pointer(self, text: str) -> ctypes.c_wchar_p | ctypes.c_char_p:
        if self._system == "Windows":
            return ctypes.c_wchar_p(text)
        return ctypes.c_char_p(text.encode("utf-8"))

    def _call_text(self, function_name: str, handle: int, text: str) -> bool:
        return bool(getattr(self._lib, function_name)(handle, self._text_pointer(text)))
