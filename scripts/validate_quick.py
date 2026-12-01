"""Exercise the installed SideView Qt Quick module with a real native backend."""

from __future__ import annotations

import sys
import traceback
from argparse import ArgumentParser
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic

import shiboken6
from PySide6.QtCore import QByteArray, QEventLoop, QObject, QTimer, QUrl
from PySide6.QtGui import QColor, QGuiApplication, QImage, QWindow
from PySide6.QtQml import QQmlApplicationEngine

from sideview.quick import SideViewFrameOutput, register_types

QML = b"""
import QtQuick
import QtQuick.Controls
import SideView

ApplicationWindow {
    id: root
    visible: true
    width: 850
    height: 530
    required property url home
    required property string profileRoot
    property bool showPreviews: true
    property bool showBrowser: true
    property real browserWidth: 620

    TextInput {
        objectName: "beforeBrowser"
        x: 12; y: 8; width: 140; height: 24
        text: "Before the browser"
        activeFocusOnTab: true
    }
    SideView {
        id: browser
        visible: root.showBrowser
        objectName: "browser"
        x: 12; y: 40; width: root.browserWidth; height: 460
        url: root.home
        sessionId: "quick-smoke"
        sessionDataRoot: root.profileRoot
    }
    TextInput {
        objectName: "afterBrowser"
        x: 12; y: 504; width: 140; height: 24
        text: "After the browser"
        activeFocusOnTab: true
    }
    SideViewProjection {
        objectName: "first"
        x: 643; y: 40; width: 190; height: 106
        source: browser
        visible: root.showPreviews
    }
    SideViewProjection {
        objectName: "second"
        x: 663; y: 160; width: 160; height: 90
        source: browser
        visible: root.showPreviews
        opacity: 0.7
        SequentialAnimation on rotation {
            loops: Animation.Infinite
            NumberAnimation { from: -8; to: 8; duration: 900 }
            NumberAnimation { from: 8; to: -8; duration: 900 }
        }
    }
}
"""

PAGE = """<!doctype html><meta charset="UTF-8">
<title>SideView integration</title>
<style>body{height:2500px;background:#d68139} input{font-size:22px}</style>
<input id="input" value="SideView"><a id="next" href="next.html">Next</a>
<script>
window.marker = {count: 41};
window.animate = () => {
    requestAnimationFrame(function repaint(now) {
        document.body.style.background = 'hsl(' + Math.floor(now/20)%360 + ',70%,55%)';
        requestAnimationFrame(repaint);
    });
};
</script>"""


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass


def wait_until(predicate, description: str, timeout: float = 12) -> None:
    deadline = monotonic() + timeout
    loop = QEventLoop()
    while not predicate():
        if monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for {description}")
        QTimer.singleShot(15, loop.quit)
        loop.exec()


def run(root: QWindow) -> None:
    started_at = monotonic()
    browser = root.findChild(QObject, "browser")
    first = root.findChild(QObject, "first")
    second = root.findChild(QObject, "second")
    captures = {}
    scripts = {}
    projections = {"first": [], "second": []}
    projection_errors = set()

    def projection_failed(error: str) -> None:
        if error not in projection_errors:
            projection_errors.add(error)
            print(f"Projection failure: {error}", flush=True)

    browser.projectionFailed.connect(projection_failed)
    browser.captureFinished.connect(lambda id_, data, error: captures.update({id_: (data, error)}))
    browser.javaScriptFinished.connect(
        lambda id_, result, error: scripts.update({id_: (result, error)})
    )
    first.frameSynchronized.connect(projections["first"].append)
    second.frameSynchronized.connect(projections["second"].append)

    def evaluate(script: str, *, expect_error: bool = False):
        request = browser.runJavaScript(script)
        assert request, browser.property("errorString")
        wait_until(lambda: request in scripts, "JavaScript result")
        value, error = scripts.pop(request)
        assert bool(error) == expect_error, error
        return value

    def ready():
        state = browser.property("initializationState")
        assert state != "error", browser.property("errorString")
        return state == "ready" and browser.property("title") == "SideView integration"

    def preserved_page():
        count, offset = evaluate("[window.marker.count, window.scrollY]")
        return count == 42 and isclose(offset, 275, abs_tol=1)

    def matches_color(image: QImage, color: str) -> bool:
        if image.isNull():
            return False
        pixel = image.pixelColor(image.width() // 2, image.height() // 2)
        return all(
            abs(actual - expected) <= 8
            for actual, expected in zip(pixel.getRgb(), QColor(color).getRgb(), strict=True)
        )

    def preview_has_color(color: str) -> bool:
        grab = first.grabToImage()
        result = grab.data()
        assert result is not None, "could not sample the projection"
        wait_until(lambda: not result.image().isNull(), "projection readback", timeout=3)
        return matches_color(result.image(), color)

    try:
        wait_until(ready, "native browser and document", timeout=35)
    except AssertionError as exc:
        host = browser.property("hostWindow")
        raise AssertionError(
            f"{exc}. State={browser.property('initializationState')}, "
            f"error={browser.property('errorString')}, title={browser.property('title')}, "
            f"host={host!r}, nativeVisible={browser.property('nativeHostVisible')}"
        ) from exc
    host = browser.property("hostWindow")
    print(
        f"Browser ready after {monotonic() - started_at:.2f}s with native host {host!r}", flush=True
    )
    assert host is not None and host.parent() is root
    host_id = host.winId()
    request = browser.captureFrame()
    assert request, browser.property("errorString")
    wait_until(lambda: request in captures, "first PNG snapshot")
    data, error = captures.pop(request)
    assert not error, error
    assert matches_color(QImage.fromData(data), "#d68139"), "first PNG lacks the page pixels"
    print("First PNG contains the expected page pixels.", flush=True)
    wait_until(lambda: preview_has_color("#d68139"), "first projection pixels")
    print("First QML projection contains the expected page pixels.", flush=True)
    if sys.platform == "darwin":
        evaluate(r"throw '\u0000detail'", expect_error=True)
        print("WKWebView reported a nonempty diagnostic for an exception with a leading NUL.")
    evaluate("window.animate()")
    assert (host.x(), host.y(), host.width(), host.height()) == (12, 40, 620, 460)
    assert host not in QGuiApplication.topLevelWindows()
    if browser.property("capabilities")["tabTraversal"]:
        assert browser.nextItemInFocusChain(False) is root.findChild(QObject, "beforeBrowser")
        assert browser.nextItemInFocusChain(True) is root.findChild(QObject, "afterBrowser")
    wait_until(lambda: all(projections.values()), "two rendered projections")
    wait_until(lambda: browser.property("projectionMode") != "inactive", "active frame producer")
    assert browser.property("canGoBack") is False
    root.setProperty("browserWidth", 580)
    wait_until(lambda: host.width() == 580, "resized child window")
    assert browser.property("hostWindow").winId() == host_id
    for fps, width in [(10, 480), (30, 640), (15, 560)]:
        browser.setProperty("projectionMaxFps", fps)
        browser.setProperty("projectionMaxWidth", width)
        wait_until(lambda: browser.property("projectionMode") != "inactive", "restarted producer")
    previous = {name: len(frames) for name, frames in projections.items()}
    wait_until(
        lambda: all(len(frames) >= previous[name] + 4 for name, frames in projections.items()),
        "both projections to resume after several stream changes",
    )

    request = browser.captureFrame()
    assert request, browser.property("errorString")
    wait_until(lambda: request in captures, "PNG snapshot")
    data, error = captures.pop(request)
    assert not error and QImage.fromData(data).width() > 0
    evaluate("throw new Error('expected failure')", expect_error=True)
    assert evaluate("window.scrollTo(0, 275); window.marker.count += 1; window.marker.count") == 42
    wait_until(preserved_page, "page scroll")
    assert (
        evaluate("document.cookie = 'quickTest=preserved; path=/'; document.cookie")
        == "quickTest=preserved"
    )

    root.setProperty("showPreviews", False)
    wait_until(lambda: browser.property("projectionMode") == "inactive", "idle frame producer")
    browser.setProperty("overlayRequested", True)
    browser.setProperty("overlayRequested", False)
    browser.setProperty("overlayRequested", True)
    wait_until(
        lambda: browser.property("overlayState") in {"snapshot", "placeholder"},
        "overlay transition",
    )
    assert browser.property("overlayState") == "snapshot", "overlay fell back to a placeholder"
    wait_until(lambda: not host.isVisible(), "covered native child")
    assert browser.property("projectionMode") == "inactive"
    assert preserved_page()
    hidden_capture = browser.property("capabilities")["hiddenCapture"]
    if hidden_capture:
        root.setProperty("showPreviews", True)
        previous = len(projections["first"])
        wait_until(
            lambda: len(projections["first"]) >= previous + 3,
            "projection frames after the browser is covered",
        )
        assert not host.isVisible()
    browser.setProperty("overlayRequested", False)
    wait_until(
        lambda: host.isVisible() and browser.property("overlayState") == "native",
        "restored native child and overlay state",
    )
    assert browser.property("hostWindow").winId() == host_id
    assert preserved_page()
    assert evaluate("document.cookie") == "quickTest=preserved"

    root.setProperty("showBrowser", False)
    wait_until(lambda: not host.isVisible(), "inactive page")
    if hidden_capture:
        previous = len(projections["first"])
        wait_until(
            lambda: len(projections["first"]) >= previous + 3,
            "projection frames after switching away from the browser",
        )
        root.setProperty("showPreviews", False)
        wait_until(lambda: browser.property("projectionMode") == "inactive", "idle frame producer")
    browser.setProperty("overlayRequested", True)
    assert browser.property("overlayState") == "placeholder"
    browser.setProperty("overlayRequested", False)
    assert browser.property("overlayState") == "native"
    root.setProperty("showBrowser", True)
    wait_until(lambda: host.isVisible(), "reactivated page")
    assert browser.property("hostWindow").winId() == host_id
    assert preserved_page()

    evaluate("document.querySelector('#next').click()")
    wait_until(lambda: browser.property("title") == "Second page", "second page")
    assert browser.property("canGoBack")
    browser.goBack()
    wait_until(lambda: browser.property("title") == "SideView integration", "back navigation")
    assert browser.property("canGoForward")

    if QGuiApplication.platformName() == "windows":
        navigations = []
        browser.navigationFinished.connect(navigations.append)
        pending = browser.runJavaScript("42")
        assert pending
        host.destroy()
        assert pending in scripts and scripts.pop(pending)[1]
        wait_until(lambda: ready() and navigations, "recreated native browser")
        assert evaluate("location.pathname") == "/index.html"

    navigations = []
    browser.navigationFinished.connect(navigations.append)
    static_url = browser.property("url")
    static_url.setQuery("static")
    root.setProperty("showPreviews", hidden_capture)
    browser.setProperty("url", static_url)
    wait_until(lambda: static_url in navigations, "navigation to static test page")

    if hidden_capture:
        wait_until(lambda: preview_has_color("#d68139"), "initial static frame")
        root.setProperty("showBrowser", False)
        wait_until(lambda: not browser.property("hostWindow").isVisible(), "hidden static page")
        for color in ["#3044e0", "#a04030"]:
            evaluate(f'document.body.style.background = "{color}"')
            wait_until(partial(preview_has_color, color), "single repaint of the hidden page")
        root.setProperty("showBrowser", True)
        wait_until(lambda: browser.property("hostWindow").isVisible(), "restored static page")

    # A nonvisual consumer has its own lifetime and needs no projection window.
    root.setProperty("showPreviews", False)
    output = SideViewFrameOutput(root)
    latest = QImage()

    def receive(image: QImage) -> None:
        nonlocal latest
        latest = image

    output.frameChanged.connect(receive)
    output.source = browser
    output.active = True
    evaluate('document.body.style.background = "#2470ce"')
    wait_until(lambda: matches_color(latest, "#2470ce"), "external consumer pixels")
    if hidden_capture:
        browser.setProperty("overlayRequested", True)
        wait_until(lambda: not browser.property("nativeHostVisible"), "covered operator view")
        evaluate('document.body.style.background = "#a5326e"')
        wait_until(lambda: matches_color(latest, "#a5326e"), "new external pixels under overlay")
        browser.setProperty("overlayRequested", False)
        wait_until(lambda: browser.property("nativeHostVisible"), "restored operator view")
    output.active = False
    wait_until(lambda: browser.property("projectionMode") == "inactive", "external output stopped")

    # Closing immediately after request submission exercises callback invalidation.
    assert browser.runJavaScript("1 + 2")
    assert browser.captureFrame()


def verify_unavailable(root: QWindow) -> None:
    browser = root.findChild(QObject, "browser")
    wait_until(lambda: browser.property("initializationState") == "error", "hosting failure")
    assert browser.property("errorString")
    assert not browser.property("capabilities")["nativeHosting"]
    assert browser.property("hostWindow") is None
    assert browser.runJavaScript("42") == 0
    browser.setProperty("overlayRequested", True)
    assert browser.property("overlayState") == "placeholder"


def validate(app: QGuiApplication, *, expect_unavailable: bool) -> int:
    with TemporaryDirectory(prefix="sideview-quick-", ignore_cleanup_errors=True) as directory:
        folder = Path(directory)
        web = folder / "web"
        web.mkdir()
        (web / "index.html").write_text(PAGE, encoding="utf-8")
        (web / "next.html").write_text("<title>Second page</title>", encoding="utf-8")
        handler = partial(_QuietHandler, directory=str(web))
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                engine = QQmlApplicationEngine()
                try:
                    home_url = QUrl(f"http://127.0.0.1:{server.server_port}/index.html")
                    engine.setInitialProperties(
                        {"home": home_url, "profileRoot": str(folder / "profile")}
                    )
                    engine.loadData(QByteArray(QML), QUrl.fromLocalFile(str(folder / "Smoke.qml")))
                    roots = engine.rootObjects()
                    if not roots:
                        return 1
                    root = roots[0]
                    verified = False

                    def verify() -> None:
                        nonlocal verified
                        try:
                            if expect_unavailable:
                                verify_unavailable(root)
                            else:
                                run(root)
                        except Exception:
                            traceback.print_exc()
                            app.exit(1)
                        else:
                            verified = True
                            app.quit()

                    QTimer.singleShot(0, verify)
                    try:
                        result = app.exec() or int(not verified)
                    finally:
                        if shiboken6.isValid(root):
                            root.close()
                finally:
                    shiboken6.delete(engine)
                    app.processEvents()
            finally:
                server.shutdown()
                thread.join()
    mode = "unavailable hosting" if expect_unavailable else "native hosting"
    if result == 0:
        print(f"SideView Qt Quick integration passed ({app.platformName()}, {mode})")
    return result


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--expect-unavailable", action="store_true")
    app = QGuiApplication(sys.argv)
    options = parser.parse_args(app.arguments()[1:])
    app.setQuitOnLastWindowClosed(False)
    register_types()
    register_types()
    assert "PySide6.QtWidgets" not in sys.modules
    return validate(app, expect_unavailable=options.expect_unavailable)


if __name__ == "__main__":
    raise SystemExit(main())
