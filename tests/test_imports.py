def test_public_imports():
    import sideview

    assert sideview.NativeWebView is not None
    assert sideview.NativeWebViewError is not None
    assert sideview.__version__
    assert hasattr(sideview.NativeWebView, "capture_frame")
    assert hasattr(sideview.NativeWebView, "capture_region")
    assert hasattr(sideview.NativeWebView, "set_zoom_factor")
    assert hasattr(sideview.NativeWebView, "zoom_factor")


def test_zoom_factor_validation():
    import pytest

    from sideview._controller import BrowserController

    assert BrowserController._validated_zoom_factor(1.25) == 1.25
    with pytest.raises(ValueError):
        BrowserController._validated_zoom_factor(0.1)
    with pytest.raises(ValueError):
        BrowserController._validated_zoom_factor(float("nan"))


def test_platform_library_resolution(monkeypatch, tmp_path):
    import sideview._backend as backend_module

    monkeypatch.delenv("SIDEVIEW_NATIVE_LIB", raising=False)
    monkeypatch.setattr(backend_module, "__file__", str(tmp_path / "_backend.py"))

    for system, filename in (
        ("Windows", "sideview_native.dll"),
        ("Darwin", "libsideview_native.dylib"),
        ("Linux", "libsideview_native.so"),
    ):
        library = tmp_path / filename
        library.touch()
        backend = backend_module.NativeBackend.__new__(backend_module.NativeBackend)
        backend._system = system

        assert backend._resolve_library() == library


def test_library_override(monkeypatch, tmp_path):
    import sideview._backend as backend_module

    library = tmp_path / "custom-native-library"
    library.touch()
    monkeypatch.setenv("SIDEVIEW_NATIVE_LIB", str(library))

    backend = backend_module.NativeBackend.__new__(backend_module.NativeBackend)
    backend._system = "unsupported"

    assert backend._resolve_library() == library


def test_editable_install_library_resolution(monkeypatch, tmp_path):
    import sideview._backend as backend_module

    source_dir = tmp_path / "source"
    installed_dir = tmp_path / "site-packages" / "sideview"
    installed_dir.mkdir(parents=True)
    library = installed_dir / "sideview_native.dll"
    library.touch()

    class FakeDistribution:
        def locate_file(self, path):
            assert path == "sideview"
            return installed_dir

    monkeypatch.delenv("SIDEVIEW_NATIVE_LIB", raising=False)
    monkeypatch.setattr(backend_module, "__file__", str(source_dir / "_backend.py"))
    monkeypatch.setattr(backend_module, "distribution", lambda _name: FakeDistribution())

    backend = backend_module.NativeBackend.__new__(backend_module.NativeBackend)
    backend._system = "Windows"

    assert backend._resolve_library() == library


def test_dispose_is_terminal_and_idempotent(app, monkeypatch):
    import pytest

    import sideview.widget as widget_module

    calls: list[tuple[str, int]] = []

    class FakeBackend:
        uses_foreign_window = False

        def stop_frame_stream(self, handle):
            calls.append(("stop", handle))

        def destroy(self, handle):
            calls.append(("destroy", handle))

    monkeypatch.setattr(widget_module, "NativeBackend", FakeBackend)
    view = widget_module.NativeWebView()
    view._browser._lifetime.handle = 7
    view._browser._created = True

    view.dispose()
    view.dispose()

    assert calls == [("stop", 7), ("destroy", 7)]
    with pytest.raises(widget_module.NativeWebViewError, match="disposed"):
        view._ensure_created()
    app.processEvents()


def test_parent_destruction_disposes_native_handle(app, monkeypatch):
    import shiboken6
    from PySide6 import QtWidgets

    import sideview.widget as widget_module

    destroyed_handles: list[int] = []

    class FakeBackend:
        uses_foreign_window = False

        def stop_frame_stream(self, _handle):
            pass

        def destroy(self, handle):
            destroyed_handles.append(handle)

    monkeypatch.setattr(widget_module, "NativeBackend", FakeBackend)
    parent = QtWidgets.QWidget()
    view = widget_module.NativeWebView(parent)
    view._browser._lifetime.handle = 11
    view._browser._created = True

    shiboken6.delete(parent)

    assert destroyed_handles == [11]
    app.processEvents()


def test_destroy_foreign_window_tolerates_qt_owned_container_teardown(app):
    import shiboken6
    from PySide6 import QtWidgets

    import sideview.widget as widget_module

    container = QtWidgets.QWidget()
    shiboken6.delete(container)

    widget_module.NativeWebView._destroy_foreign_window(container, None)
    app.processEvents()


def test_linux_backend_handles_native_zoom_inputs():
    from pathlib import Path

    source = (Path(__file__).parents[1] / "native" / "linux" / "webview_host.cpp").read_text(
        encoding="utf-8"
    )

    assert '"scroll-event"' in source
    assert '"key-press-event"' in source
    assert "GDK_CONTROL_MASK" in source
    assert "GDK_KEY_KP_Add" in source
    assert "GDK_KEY_KP_Subtract" in source
    assert "GDK_KEY_KP_0" in source
    assert "NWV_EVENT_ZOOM_FACTOR_REQUESTED" in source
    assert "webkit_web_view_set_zoom_level(host->webview" in source


def test_native_zoom_request_is_observable_and_applied(app, monkeypatch):
    import sideview.widget as widget_module

    applied: list[float] = []

    class FakeBackend:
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
        uses_foreign_window = True
        zoom_supported = True

        def set_zoom_factor(self, _handle, factor):
            applied.append(factor)
            return True

        def get_zoom_factor(self, _handle):
            return applied[-1]

        def stop_frame_stream(self, _handle):
            return True

        def destroy(self, _handle):
            return None

    monkeypatch.setattr(widget_module, "NativeBackend", FakeBackend)
    view = widget_module.NativeWebView()
    view._browser._lifetime.handle = 7
    view._browser._created = True
    view._browser._native_ready = True
    requested: list[tuple[float, float]] = []
    view.zoomFactorRequested.connect(lambda factor: requested.append((factor, view.zoom_factor())))

    view._browser._emit_native_event(FakeBackend.EVENT_ZOOM_FACTOR_REQUESTED, "1.25")

    assert requested == [(1.25, 1.25)]
    assert applied == [1.25]
    assert view.zoom_factor() == 1.25
    view.dispose()
    app.processEvents()


def test_native_surface_visibility_does_not_dispose_backend(app, monkeypatch):
    from PySide6 import QtWidgets

    import sideview.widget as widget_module

    class FakeBackend:
        uses_foreign_window = False

    monkeypatch.setattr(widget_module, "NativeBackend", FakeBackend)
    view = widget_module.NativeWebView()
    container = QtWidgets.QWidget(view)
    container.show()
    view._native_container = container

    view.set_native_surface_visible(False)
    assert container.isHidden()
    assert not view._browser.disposed

    view.set_native_surface_visible(True)
    assert not container.isHidden()
    assert not view._browser.disposed
    view.dispose()
    app.processEvents()


def test_install_context_menu_uses_widget_subclass_hooks(app, monkeypatch):
    import sideview.widget as widget_module

    class View(widget_module.NativeWebView):
        def set_default_context_menu_enabled(self, enabled):
            calls.append(("menu", enabled))

        def install_script_bridge(self):
            calls.append(("bridge",))
            super().install_script_bridge()

        def add_document_script(self, script):
            calls.append(("document", script))

    calls = []
    monkeypatch.setattr(widget_module, "NativeBackend", object)
    view = View()
    try:
        view.install_context_menu_bridge()
        assert [kind for kind, *_ in calls] == ["menu", "bridge", "document", "document"]
        assert calls[0] == ("menu", False)
        assert "postMessage" in calls[2][1]
        assert "contextmenu" in calls[3][1]
    finally:
        view.dispose()
        app.processEvents()


def test_widget_subclass_can_read_applied_zoom_while_native_view_is_pending(app, monkeypatch):
    import sideview.widget as widget_module

    class View(widget_module.NativeWebView):
        def __init__(self):
            super().__init__()
            self.set_zoom_factor(1.25)

        def set_zoom_factor(self, factor):
            super().set_zoom_factor(factor)
            self.shared_zoom_factor = self._zoom_factor

    monkeypatch.setattr(widget_module, "NativeBackend", object)
    view = View()
    try:
        assert view.shared_zoom_factor == view.zoom_factor() == 1.25
    finally:
        view.dispose()
        app.processEvents()
