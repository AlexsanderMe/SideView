"""Check fresh WebKit frames while the native Quick browser is covered."""

from __future__ import annotations

import json
import os
import sys
import traceback
from argparse import ArgumentParser
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

import shiboken6
from PySide6.QtCore import QByteArray, QObject, QPoint, QTimer, QUrl
from PySide6.QtGui import QColor, QGuiApplication, QImage, QWindow
from PySide6.QtQml import QQmlApplicationEngine
from validate_quick import _QuietHandler, wait_until

from sideview.quick import SideViewFrameOutput, register_types

QML = b"""
import QtQuick
import SideView

Window {
    id: root
    visible: true
    width: 480
    height: 320
    required property url home
    required property string profileRoot
    SideView {
        id: browser
        objectName: "browser"
        anchors.fill: parent
        url: root.home
        sessionId: "covered-capture"
        sessionDataRoot: root.profileRoot
        projectionMaxFps: 15
    }
    Rectangle {
        anchors.fill: parent
        visible: browser.overlayState === "snapshot" || browser.overlayState === "placeholder"
        color: "#e6b831"
    }
}
"""

PAGE = """<!doctype html><meta charset="utf-8"><title>Covered capture</title>
<style>html, body { margin: 0; height: 100%; background: #d94838 }</style>
<script>
window.repaints = 0;
window.repaint = (color) => requestAnimationFrame(() => {
    document.body.style.backgroundColor = color;
    window.repaints++;
});
</script>
"""


def matches(image: QImage, x: int, y: int, color: str) -> bool:
    if image.isNull():
        return False
    return all(
        abs(actual - expected) <= 10
        for actual, expected in zip(
            image.pixelColor(x, y).getRgb(), QColor(color).getRgb(), strict=True
        )
    )


def verify(root: QWindow, *, expect_unsupported: bool, check_screen: bool) -> None:
    browser = root.findChild(QObject, "browser")

    def ready() -> bool:
        assert browser.property("initializationState") != "error", browser.property("errorString")
        return browser.property("title") == "Covered capture"

    wait_until(ready, "initial document", timeout=35)
    host = browser.property("hostWindow")
    host_id = host.winId()
    output = SideViewFrameOutput(root)
    frames = 0
    latest = QImage()
    scripts = {}
    failures = []

    def receive(image: QImage) -> None:
        nonlocal frames, latest
        if not image.isNull():
            frames += 1
            latest = image

    output.frameChanged.connect(receive)
    browser.javaScriptFinished.connect(
        lambda id_, result, error: scripts.update({id_: (result, error)})
    )
    browser.projectionFailed.connect(failures.append)

    def evaluate(script: str):
        request = browser.runJavaScript(script)
        assert request, browser.property("errorString")
        wait_until(lambda: request in scripts, "JavaScript response")
        result, error = scripts.pop(request)
        assert not error, error
        return result

    def frame_is(color: str) -> bool:
        return matches(latest, latest.width() // 2, latest.height() // 2, color)

    def screen_is(color: str) -> bool:
        if not check_screen:
            return True
        screen = root.screen()
        center = root.mapToGlobal(QPoint(root.width() // 2, root.height() // 2))
        offset = center - screen.geometry().topLeft()
        image = screen.grabWindow(0, offset.x(), offset.y(), 1, 1).toImage()
        return matches(image, 0, 0, color)

    def covered() -> bool:
        return (
            browser.property("overlayState") == "snapshot"
            and not browser.property("nativeHostVisible")
            and not host.isVisible()
        )

    def repaint(color: str, repaint_count: int) -> None:
        before = frames
        evaluate(f"window.repaint({json.dumps(color)}); true")
        try:
            wait_until(
                lambda: frames > before and frame_is(color),
                f"new {color} frame under cover" if covered() else f"new {color} frame",
            )
        except AssertionError as error:
            visibility, count = evaluate("[document.visibilityState, window.repaints]")
            raise AssertionError(
                f"{error}. Page visibility={visibility}, rAF repaints={count}, "
                f"frames={frames - before}, projection errors={failures!r}"
            ) from error
        assert evaluate("window.repaints") == repaint_count

    output.source = browser
    output.active = True
    wait_until(lambda: frame_is("#d94838"), "original output pixels")
    wait_until(lambda: screen_is("#d94838"), "original screen pixels")
    supported = browser.property("capabilities")["hiddenCapture"]
    expected = not expect_unsupported
    assert supported == expected, (
        f"{QGuiApplication.platformName()} advertised hiddenCapture={supported}; "
        f"expected {expected}"
    )

    counts = 0
    for iteration in range(2):
        browser.setProperty("overlayRequested", True)
        wait_until(covered, "snapshot and hidden native child")
        assert root.isVisible() and host.winId() == host_id
        wait_until(lambda: screen_is("#e6b831"), "operator overlay pixels")
        if supported:
            for color in ("#295cc5", "#45a857", "#b73583"):
                counts += 1
                repaint(color, counts)
                assert covered() and root.isVisible() and host.winId() == host_id
                assert screen_is("#e6b831"), "native browser leaked through the overlay"
            output.active = False
            wait_until(
                lambda: browser.property("projectionMode") == "inactive",
                "last output disconnected under cover",
            )
            assert covered()
            output.active = True
            counts += 1
            repaint("#245a56", counts)
            assert covered()
        else:
            assert browser.property("projectionMode") == "inactive"

        browser.setProperty("overlayRequested", False)
        wait_until(
            lambda: host.isVisible() and browser.property("overlayState") == "native",
            "restored native browser",
        )
        assert host.winId() == host_id
        color = "#ce642a" if iteration == 0 else "#97369d"
        counts += 1
        repaint(color, counts)
        wait_until(partial(screen_is, color), "restored page pixels")

    output.active = False
    wait_until(lambda: browser.property("projectionMode") == "inactive", "output stopped")


def main() -> int:
    app = QGuiApplication(sys.argv)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--expect-unsupported", action="store_true")
    parser.add_argument(
        "--check-screen",
        action="store_true",
        help="also sample the real screen, which must show the test window unobstructed",
    )
    args = parser.parse_args(app.arguments()[1:])
    if app.platformName() == "cocoa":
        # Exercise the Cocoa candidate in this process while the production
        # capability remains gated on native qualification.
        os.environ["SIDEVIEW_EXPERIMENTAL_COCOA_HIDDEN_CAPTURE"] = (
            "0" if args.expect_unsupported else "1"
        )
    app.setQuitOnLastWindowClosed(False)
    register_types()
    with TemporaryDirectory(prefix="sideview-covered-", ignore_cleanup_errors=True) as directory:
        folder = Path(directory)
        (folder / "index.html").write_text(PAGE, encoding="utf-8")
        handler = partial(_QuietHandler, directory=str(folder))
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            engine = QQmlApplicationEngine()
            try:
                engine.setInitialProperties(
                    {
                        "home": QUrl(f"http://127.0.0.1:{server.server_port}/index.html"),
                        "profileRoot": str(folder / "profile"),
                    }
                )
                engine.loadData(QByteArray(QML), QUrl.fromLocalFile(str(folder / "Capture.qml")))
                if not engine.rootObjects():
                    return 1
                root = engine.rootObjects()[0]

                def run() -> None:
                    try:
                        verify(
                            root,
                            expect_unsupported=args.expect_unsupported,
                            check_screen=args.check_screen,
                        )
                    except Exception:
                        traceback.print_exc()
                        app.exit(1)
                    else:
                        app.quit()

                QTimer.singleShot(0, run)
                result = app.exec()
                if shiboken6.isValid(root):
                    root.close()
            finally:
                shiboken6.delete(engine)
                app.processEvents()
                server.shutdown()
                thread.join()
    if result == 0:
        print(
            f"SideView covered frame validation passed ({app.platformName()}, {app.applicationVersion() or 'local build'})"
        )
    return result


if __name__ == "__main__":
    raise SystemExit(main())
