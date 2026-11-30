from concurrent.futures import ThreadPoolExecutor

import pytest
import shiboken6
from PySide6 import QtCore, QtQml, QtTest

import sideview.quick as quick
from sideview import NativeWebViewError


def test_registration_requires_supported_qt(app, monkeypatch):
    monkeypatch.setattr(quick, "_registered", False)
    monkeypatch.setattr(QtCore.QLibraryInfo, "version", lambda: QtCore.QVersionNumber(6, 5))
    with pytest.raises(NativeWebViewError, match="6.8"):
        quick.register_types()


@pytest.mark.skipif(
    QtCore.QLibraryInfo.version() < QtCore.QVersionNumber(6, 8),
    reason="The QML module requires Qt 6.8",
)
def test_registration_requires_app_thread_even_after_registration(app):
    quick.register_types()
    quick.register_types()
    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(quick.register_types)
        with pytest.raises(NativeWebViewError, match="QGuiApplication thread"):
            result.result(timeout=5)


@pytest.mark.skipif(
    QtCore.QLibraryInfo.version() < QtCore.QVersionNumber(6, 8),
    reason="The QML module requires Qt 6.8",
)
def test_qml_reports_unavailable_host_and_recovers_from_overlay(app, monkeypatch):
    from sideview.quick import _browser

    def unexpected_backend():
        pytest.fail("An unsupported Qt platform must not load a native backend")

    monkeypatch.setattr(_browser, "NativeBackend", unexpected_backend)
    quick.register_types()
    engine = QtQml.QQmlApplicationEngine()
    try:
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
        browser = window.findChild(QtCore.QObject, "browser")
        assert browser is not None
        state_changed = QtTest.QSignalSpy(browser.initializationStateChanged)
        if browser.property("initializationState") != "error":
            assert state_changed.wait(3000)
        assert browser.property("initializationState") == "error"
        assert browser.property("errorString")
        assert not browser.property("capabilities")["nativeHosting"]
        assert browser.property("hostWindow") is None

        browser.setProperty("overlayRequested", True)
        assert browser.property("overlayState") == "placeholder"
        browser.setProperty("overlayRequested", False)
        assert browser.property("overlayState") == "native"
        window.close()
    finally:
        shiboken6.delete(engine)


def test_destroyed_projection_source_is_cleared(app):
    from sideview.quick._browser import QuickBrowser
    from sideview.quick._projection import SideViewProjection

    browser = QuickBrowser()
    projection = SideViewProjection()
    projection.source = browser
    try:
        shiboken6.delete(browser)
        assert projection.source is None
    finally:
        shiboken6.delete(projection)
