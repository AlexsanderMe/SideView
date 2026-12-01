import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6 import QtCore, QtGui, QtQml, QtTest

import sideview.quick as quick
from sideview import NativeWebViewError
from sideview._backend import NativeBackend
from sideview.quick import _browser
from sideview.quick._browser import QuickBrowser
from sideview.quick._projection import SideViewProjection

requires_quick_qml = pytest.mark.skipif(
    QtCore.QLibraryInfo.version() < QtCore.QVersionNumber(6, 8),
    reason="The QML module requires Qt 6.8",
)


class _QuickBackend:
    uses_foreign_window = False
    uses_native_stream = False
    reports_load_progress = False
    supports_hidden_projection = False
    supports_focus_traversal = False

    def __init__(self):
        self.parents = []
        self.destroyed = []
        self.snapshots = []
        self.captures = []
        self.scripts = {}

    def create_for_quick(self, parent, _options, callback):
        self.parents.append(parent)
        callback(NativeBackend.EVENT_READY, "")
        return len(self.parents)

    def set_policy_callback(self, _handle, _callback):
        pass

    def set_capture_callback(self, _handle, callback):
        self.finish_capture = callback

    def add_document_script(self, _handle, _script):
        return True

    def quick_parent_moved(self, _handle):
        pass

    def quick_set_visible(self, _handle, _visible):
        pass

    def resize(self, _handle, _width, _height):
        pass

    def can_go_back(self, _handle):
        return False

    def can_go_forward(self, _handle):
        return False

    def capture_jpeg(self, _handle, request):
        self.snapshots.append(request)
        return True

    def capture_png(self, _handle, request, *_region):
        self.captures.append(request)
        return True

    def quick_eval_js(self, _handle, request, _script, callback):
        self.scripts[request] = callback
        return True

    def stop_frame_stream(self, _handle):
        pass

    def destroy(self, handle):
        self.destroyed.append(handle)


def _wait_for(condition):
    deadline = QtCore.QDeadlineTimer(3000)
    while not condition() and not deadline.hasExpired():
        QtTest.QTest.qWait(1)
    assert condition()


def _encoded_frame(format_):
    image = QtGui.QImage(8, 8, QtGui.QImage.Format.Format_RGB32)
    image.fill(QtGui.QColor("blue"))
    buffer = QtCore.QBuffer()
    assert buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, format_)
    return bytes(buffer.data())


def _use_backend(monkeypatch, backend):
    qt_platform = "xcb" if backend.uses_foreign_window else "windows"
    monkeypatch.setattr(QtGui.QGuiApplication, "platformName", lambda: qt_platform)
    monkeypatch.setattr(_browser, "NativeBackend", lambda: backend)


@pytest.fixture
def load_browser(app):
    quick.register_types()
    engine = QtQml.QQmlApplicationEngine()

    def load():
        engine.loadData(b"""
            import QtQuick
            import SideView
            Window {
                visible: true
                width: 200
                height: 150
                SideView { objectName: "browser"; anchors.fill: parent }
            }
        """)
        assert engine.rootObjects()
        window = engine.rootObjects()[0]
        browser = window.findChild(QuickBrowser, "browser")
        assert browser is not None
        return window, browser

    try:
        yield load
    finally:
        for window in engine.rootObjects():
            window.close()
        shiboken6.delete(engine)


def test_registration_requires_supported_qt(app, monkeypatch):
    monkeypatch.setattr(quick, "_registered", False)
    monkeypatch.setattr(QtCore.QLibraryInfo, "version", lambda: QtCore.QVersionNumber(6, 5))
    with pytest.raises(NativeWebViewError, match="6.8"):
        quick.register_types()


@requires_quick_qml
def test_registration_requires_app_thread_even_after_registration(app):
    quick.register_types()
    quick.register_types()
    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(quick.register_types)
        with pytest.raises(NativeWebViewError, match="QGuiApplication thread"):
            result.result(timeout=5)


@requires_quick_qml
def test_qml_reports_unavailable_host_and_recovers_from_overlay(load_browser, monkeypatch):
    def unexpected_backend():
        pytest.fail("An unsupported Qt platform must not load a native backend")

    monkeypatch.setattr(_browser, "NativeBackend", unexpected_backend)
    _, browser = load_browser()
    _wait_for(lambda: browser.initializationState == "error")
    assert browser.errorString
    assert not browser.capabilities["nativeHosting"]
    assert browser.hostWindow is None
    assert browser.runJavaScript("42") == 0
    assert browser.captureFrame() == 0

    browser.overlayRequested = True
    assert browser.overlayState == "placeholder"
    browser.overlayRequested = False
    assert browser.overlayState == "native"


@requires_quick_qml
def test_overlay_cancellation_and_capture_timeout_keep_browser_reusable(load_browser, monkeypatch):
    backend = _QuickBackend()
    _use_backend(monkeypatch, backend)
    _, browser = load_browser()
    _wait_for(lambda: browser.initializationState == "ready")
    host = browser.hostWindow
    _wait_for(host.isVisible)

    browser.overlayRequested = True
    assert browser.overlayState == "preparing"
    _wait_for(lambda: len(backend.snapshots) == 1)
    browser.overlayRequested = False
    assert browser.overlayState == "native"
    assert host.isVisible()
    frame = _encoded_frame("JPEG")
    backend.finish_capture(backend.snapshots[-1], True, frame, "")

    browser.overlayRequested = True
    _wait_for(lambda: len(backend.snapshots) == 2)
    assert browser.overlayState == "preparing"
    assert host.isVisible()
    _wait_for(lambda: browser.overlayState == "placeholder")
    assert not host.isVisible()
    browser.overlayRequested = False
    _wait_for(host.isVisible)

    backend.finish_capture(backend.snapshots[-1], True, frame, "")
    browser.overlayRequested = True
    assert browser.overlayState == "preparing"
    _wait_for(lambda: len(backend.snapshots) == 3)
    backend.finish_capture(backend.snapshots[-1], True, frame, "")
    _wait_for(lambda: browser.overlayState == "snapshot")
    assert not host.isVisible()
    browser.overlayRequested = False
    _wait_for(lambda: browser.overlayState == "native" and host.isVisible())
    assert browser.hostWindow is host
    assert backend.destroyed == []


@requires_quick_qml
def test_quick_requests_finish_once_when_surface_is_destroyed(app, load_browser, monkeypatch):
    backend = _QuickBackend()
    _use_backend(monkeypatch, backend)
    _, browser = load_browser()
    _wait_for(lambda: browser.initializationState == "ready")
    captures, scripts = [], []
    browser.captureFinished.connect(
        lambda request, data, error: captures.append((request, data, error))
    )
    browser.javaScriptFinished.connect(lambda *result: scripts.append(result))

    capture = browser.captureFrame()
    script = browser.runJavaScript("({value: 42})")
    assert capture > 0 and script > 0
    assert backend.captures == [capture]
    png = _encoded_frame("PNG")
    backend.finish_capture(capture, True, png, "")
    backend.scripts[script](script, True, '{"value":42}')
    _wait_for(lambda: bool(captures and scripts))
    assert captures == [(capture, QtCore.QByteArray(png), "")]
    assert scripts == [(script, {"value": 42}, "")]

    abandoned_capture = browser.captureFrame()
    abandoned_script = browser.runJavaScript("43")
    assert abandoned_capture > 0 and abandoned_script > 0
    finish_capture = backend.finish_capture
    finish_capture(abandoned_capture, True, png, "")
    browser.hostWindow.destroy()
    _wait_for(lambda: len(captures) == len(scripts) == 2)
    request, data, capture_error = captures[-1]
    assert request == abandoned_capture and data.isEmpty() and capture_error
    request, value, script_error = scripts[-1]
    assert request == abandoned_script and value is None and script_error

    backend.scripts[abandoned_script](abandoned_script, True, "43")
    app.processEvents()
    assert len(captures) == len(scripts) == 2


@requires_quick_qml
def test_foreign_window_wrapper_is_detached_before_backend_destruction(load_browser, monkeypatch):
    class ForeignBackend(_QuickBackend):
        uses_foreign_window = True

        def native_view(self, _handle):
            return 123

        def destroy(self, handle):
            events.append("backend")
            super().destroy(handle)

    backend = ForeignBackend()
    events = []
    wrapped_ids = []
    _use_backend(monkeypatch, backend)

    def wrap(native_id):
        wrapped_ids.append(native_id)
        window = QtGui.QWindow()
        window.destroyed.connect(lambda: events.append("wrapper"))
        return window

    monkeypatch.setattr(QtGui.QWindow, "fromWinId", wrap)
    window, browser = load_browser()
    _wait_for(lambda: browser.initializationState == "ready")
    assert backend.parents == [0]
    assert wrapped_ids == [123]
    assert browser.hostWindow.parent() is window
    browser.release()
    assert browser.hostWindow is None
    assert events == ["wrapper", "backend"]
    assert backend.destroyed == [1]


def test_destroyed_projection_source_is_cleared(app):
    browser = QuickBrowser()
    projection = SideViewProjection()
    projection.source = browser
    try:
        shiboken6.delete(browser)
        assert projection.source is None
    finally:
        shiboken6.delete(projection)


@requires_quick_qml
def test_nonvisual_outputs_share_capture_and_release_independently(load_browser, monkeypatch):
    backend = _QuickBackend()
    backend.supports_hidden_projection = True
    _use_backend(monkeypatch, backend)
    window, browser = load_browser()
    outputs = [quick.SideViewFrameOutput(window) for _ in range(2)]
    received = [[], []]
    for output, frames in zip(outputs, received, strict=True):
        output.frameChanged.connect(lambda frame, frames=frames: frames.append(frame.cacheKey()))
        output.source = browser
        output.active = True
    _wait_for(lambda: len(backend.snapshots) == 1)
    image = _encoded_frame("JPEG")
    backend.finish_capture(backend.snapshots[-1], True, image, "")
    _wait_for(lambda: all(any(frames) for frames in received))
    assert received[0][-1] == received[1][-1]

    outputs[0].active = False
    count = len(received[0])
    browser.overlayRequested = True
    _wait_for(lambda: browser.overlayState in {"snapshot", "placeholder"})
    assert not browser.nativeHostVisible
    _wait_for(lambda: len(backend.snapshots) >= 2)
    second_count = len(received[1])
    backend.finish_capture(backend.snapshots[-1], True, image, "")
    _wait_for(lambda: len(received[1]) > second_count)
    assert len(received[0]) == count
    shiboken6.delete(outputs[1])
    _wait_for(lambda: browser.projectionMode == "inactive")


@requires_quick_qml
def test_validation_closes_window_and_engine_before_profile_cleanup(app, monkeypatch):
    from scripts import validate_quick

    events = []

    class TrackedDirectory(TemporaryDirectory):
        def __exit__(self, *args):
            events.append("cleanup")
            super().__exit__(*args)

    def fail_verification(window):
        def closed(visibility):
            if visibility == QtGui.QWindow.Visibility.Hidden:
                events.append("closed")

        window.visibilityChanged.connect(closed)
        window.destroyed.connect(lambda: events.append("destroyed"))
        raise AssertionError("Injected validation failure")

    monkeypatch.setattr(validate_quick, "TemporaryDirectory", TrackedDirectory)
    monkeypatch.setattr(validate_quick, "verify_unavailable", fail_verification)
    quick.register_types()
    assert validate_quick.validate(app, expect_unavailable=True) == 1
    assert events == ["closed", "destroyed", "cleanup"]


@requires_quick_qml
@pytest.mark.parametrize("fail_measurement", [False, True])
def test_benchmark_probe_observes_frames_only_during_streaming(app, monkeypatch, fail_measurement):
    from PySide6.QtQuick import QQuickWindow

    from scripts import benchmark_quick
    from sideview.quick._frames import FrameItem

    class FrameSignals(QtCore.QObject):
        frameChanged = QtCore.Signal(QtGui.QImage)
        frameStreamFrame = QtCore.Signal(bytes)

    window = QQuickWindow()
    projection = FrameItem(window.contentItem())
    frames = FrameSignals()
    browser = SimpleNamespace(_producer=frames, _controller=frames)

    def receiver_counts():
        return (
            window.receivers("2beforeSynchronizing()"),
            window.receivers("2frameSwapped()"),
            projection.receivers("2_framePrepared(int)"),
            frames.receivers("2frameChanged(QImage)"),
            frames.receivers("2frameStreamFrame(PyObject)"),
        )

    baseline = receiver_counts()

    def supply_frames(_seconds):
        if fail_measurement:
            raise RuntimeError("Injected measurement failure")
        frames.frameChanged.emit(QtGui.QImage())
        frames.frameChanged.emit(QtGui.QImage(8, 6, QtGui.QImage.Format.Format_RGB32))
        frames.frameStreamFrame.emit(b"jpeg")
        window.beforeSynchronizing.emit()
        projection._framePrepared.emit(1)
        window.frameSwapped.emit()

    monkeypatch.setattr(benchmark_quick, "event_loop_delay", supply_frames)
    try:
        probe = benchmark_quick.SceneGraphProbe(browser, window, [projection])
        if fail_measurement:
            with pytest.raises(RuntimeError, match="Injected measurement failure"):
                probe.measure(2)
        else:
            streaming = probe.measure(2)
            assert streaming["publications"] == 1
            assert streaming["published_size_px"] == [8, 6]
            assert streaming["projections"][0]["presented"] == 1
        assert receiver_counts() == baseline
    finally:
        shiboken6.delete(window)


@requires_quick_qml
def test_benchmark_exits_cleanly_when_native_hosting_is_unavailable():
    # Reuse the test interpreter's imports without activating another editable install.
    launch = (
        "import runpy, sys\n"
        f"sys.path[:] = {sys.path!r}\n"
        "runpy.run_module('scripts.benchmark_quick', run_name='__main__', alter_sys=True)\n"
    )
    result = subprocess.run(
        [sys.executable, "-S", "-X", "faulthandler", "-c", launch, "--consumers", "1"],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 1, result.stderr
    assert "cannot embed a native browser" in result.stderr
