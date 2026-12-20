# SideView with Qt Quick

Qt Quick integration requires PySide6 6.8 or later. A Quick-only application
uses `QGuiApplication`. The [Qt Widgets API](../../README.md#python-usage)
continues to use `QApplication` and supports PySide6 6.5 or later.

## Add a browser

For a release that includes Qt Quick, run `python -m pip install "sideview[quick]"`.
On Windows, install the WebView2 Runtime.

For an unreleased build, install from the checkout root or an extracted source
distribution after setting up the platform's native toolchain and libraries.
[Native build requirements](../../README.md#building-from-source)

On Windows, pass the WebView2 SDK root to the package build. Use the directory
that contains `build/native/include/WebView2.h`.

```powershell
$sdkDir = (Resolve-Path 'path\to\Microsoft.Web.WebView2').Path
python -m pip install ".[quick]" "--config-settings=cmake.define.WEBVIEW2_SDK_DIR=$sdkDir"
```

On macOS and Linux, run `python -m pip install ".[quick]"`. On Linux, use Qt's
`xcb` platform plugin on X11 or XWayland for native hosting.

Call `register_types()` before loading any QML that imports `SideView`.
Registration is idempotent within the Python process.

```python
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from sideview.quick import register_types

app = QGuiApplication(sys.argv)
register_types()

engine = QQmlApplicationEngine()
engine.objectCreationFailed.connect(lambda _url: app.exit(1), Qt.ConnectionType.QueuedConnection)
qml = Path(__file__).resolve().with_name("Main.qml")
engine.load(QUrl.fromLocalFile(str(qml)))
sys.exit(app.exec())
```

```qml
import QtQuick
import QtQuick.Controls
import SideView

ApplicationWindow {
    width: 960
    height: 640
    visible: true

    SideView {
        anchors.fill: parent
        url: "https://example.com"
    }
}
```

Assign `url` to navigate. Use `title`, `canGoBack` and `canGoForward` to
update the surrounding UI, and call `goBack()`, `goForward()`, `reload()`
or `stop()` from its controls. While `loading` is true, `loadProgress` is
a percentage from 0 to 100 or `-1` for indeterminate progress.

Check `initializationState` for `idle`, `initializing`, `ready` or `error`.
Use `errorString` for backend errors and inspect `capabilities` for features
available on the current backend, such as `nativeHosting` and `capture`.
To select a profile, set `sessionId` and,
optionally, `sessionDataRoot` on the item before its first initialization.

`capabilities.tabTraversal` is true once the Windows browser is ready. With
the native browser visible, Tab and Shift+Tab move focus between QML controls
and the web page. On macOS and Linux, click the native web page to give it
keyboard focus.

## Zoom, reload and site cookies

`zoomFactor` is writable before and after initialization. It defaults to
`1.0` and accepts finite values from `0.25` to `5.0`. Observe
`zoomFactorChanged(factor)` for edits from QML and the browser. Invalid
writes keep the last value and set `errorString`.

Set `reloadShortcutsEnabled: true` to handle reload keys while the native
browser has focus. The default is `false`. On supported backends F5 emits
`reloadRequested(false)` and Ctrl+F5 emits `reloadRequested(true)`. The
argument is named `clearSite`. The host decides whether to clear cookies
and when to call `reload()`. If activation fails, the property reverts to
`false` and `errorString` describes the problem.

`clearSiteCookies()` targets cookies applicable to the current HTTP(S) URL
confirmed by the native view. Shared domain cookies can affect other pages
in the same session. The operation never falls back to a session-wide clear.
It returns `0` and sets `errorString` if the browser or URL is unavailable
or the backend rejects the request. Otherwise match the positive ID to
`siteCookiesCleared(requestId)` or `siteCookiesFailed(requestId, error)`.
Surface loss fails pending requests. Releasing the item cancels delivery.
Before reloading on success, check that the user is still on the same page.

## JavaScript and capture

Set `documentScript` before first initialization. SideView submits it after
the built-in message bridge and before the initial navigation on each new
surface. WebView2 registers scripts asynchronously, so use a page message
to confirm execution. Scripts can run in subframes and on later navigations.
Check the frame and origin in the script and treat incoming messages as
untrusted. The bridge passes strings through and JSON-encodes other values.

```qml
SideView {
    url: "https://example.com"
    documentScript: `
        if (window === window.top && location.origin === "https://example.com") {
            window.nativeWebView.postMessage({ type: "ready" })
        }
    `
    onScriptMessageReceived: message => console.log(message)
}
```

`runJavaScript(script)` and `captureFrame()` return positive request IDs
when the operation starts. A return value of `0` indicates a start failure.
Read `errorString` in that case. Match accepted IDs against the corresponding
`javaScriptFinished(id, result, error)` or `captureFinished(id, data, error)`
signal. Capture data is encoded image bytes in a `QByteArray`. Handle the
error argument before using either result. For consistent JavaScript results
across engines, return JSON-compatible values and convert dates or non-finite
numbers explicitly. On Windows, the WebView2 Runtime
must support `ExecuteScriptWithResult` to return structured script results
and exceptions. [WebView2 script results](https://learn.microsoft.com/en-us/microsoft-edge/webview2/reference/win32/icorewebview2_21#executescriptwithresult)

## Layout, projections and overlays

Give the native browser a rectangular, axis-aligned viewport. Keep toolbars
and other interactive QML controls outside that rectangle while the native
surface is visible. The child window draws above ordinary QML items in the
same window, so increasing an item's `z` cannot place it over the browser.
Use a projection for clipping, opacity, rotation or other scene-graph
effects. [Qt WindowContainer](https://doc.qt.io/qt-6.8/qml-qtquick-windowcontainer.html)

To keep the browser live under an overlay, the shell can put the overlay
in a Qt Quick child window hosted by a sibling `WindowContainer` with a
higher stacking order. The platform's windowing system handles the clipping
of child windows and determines whether they support translucency.

```qml
SideView {
    id: browser
    // Place this item and its projections in separate layout cells.
    url: "https://example.com"
    projectionMaxFps: 15
    projectionMaxWidth: 640
    projectionMaxHeight: 360
}

SideViewProjection {
    width: 320
    height: 180
    source: browser
}
```

Multiple `SideViewProjection` items can use the same `source`. They share
one producer and one decode per published frame. Each visible projection updates its
own Scene Graph texture. SideView applies the FPS limit before decoding and
keeps the latest pending repaint. WebView2 submits frames when the page
repaints, so skipping every Nth frame in the engine can lose the only update
of a mostly static page. `projectionMode` reports `native` for the engine's
frame stream, `snapshots` for asynchronous engine captures or `inactive` when
production is paused.
`projectionEnabled` defaults to `true`. Set it to `false` to pause live
projections. Projections are visual previews. Interact with the web page
in the source view.

For an encoder or other nonvisual consumer, create a `SideViewFrameOutput`
on the GUI thread. It shares the same decoded frames and limits as the visual
projections. The type is available in Python and in the SideView QML module.

```python
from sideview.quick import SideViewFrameOutput

output = SideViewFrameOutput(parent)
output.frameChanged.connect(consume_image)
output.source = browser
output.active = True
```

`frameChanged(QImage)` delivers the current image on activation if available.
A null image invalidates the previous frame. Keep the GUI-thread callback short.
Set `active = False` to stop deliveries. Replacing the source or destroying the
output releases its demand, and other consumers keep their subscriptions.

When `capabilities.hiddenCapture` is true, an active frame output or visible projection keeps the
initialized browser rendering while its native child is covered or its QML
item is hidden. This is supported by WebView2 on Windows, WKWebView on macOS,
and WebKitGTK on Linux with XCB. The source window must stay visible and the
source item must remain instantiated. If the capability is unavailable, the
output holds the last frame until the source is visible again.

Keep the browser item alive and leave its viewport in place when drawing a
QML drawer or menu over the browser.

1. Set `overlayRequested` to `true` before showing the overlay.
2. Wait while `overlayState` is `native` or `preparing`. Open the overlay
   once the state reaches `snapshot` or `placeholder`. The placeholder
   allows the UI to open when capture is unavailable.
3. Keep `overlayRequested` set during the closing animation. Clear it after
   drawing the overlay has finished to return to `native`. If the opening
   is canceled during preparation, clear the request immediately.

The snapshot remains fixed while the menu is open. Independent projections
can keep updating as described above. Keep the same `SideView` instance
during the transition to retain the page and session. If the platform
destroys the underlying surface, SideView recreates it using the same profile
and last confirmed URL.

Call `snapshotImage()` while `overlayState === "snapshot"` to get the
frozen `QImage` shown under the overlay. The image shares its pixels until
modified and stays fixed as live projections advance. All other states
return a null image. For cropping, map the selection to image pixels using
the centered, aspect-preserving fit within the browser item. The image
dimensions reflect the projection limits and can differ from the viewport.

## Run the examples

Run these commands from a checkout or an extracted source distribution with
the corresponding SideView build installed.

```bash
python examples/quick/run.py browser
python examples/quick/run.py projections
python examples/quick/run.py shell
python examples/simple_browser.py
```

- [Browser](../../examples/quick/Browser.qml) has an address bar, navigation
  controls, progress, a JavaScript console and capture to PNG.
- [Projections](../../examples/quick/Projections.qml) has two previews of an
  interactive page, shared FPS and size limits, and a streaming toggle.
- [App shell](../../examples/quick/Shell.qml) covers the browser while an
  animated sidebar is open. In **Browser**, change the counter, enter a
  note and scroll. Open the menu, then dismiss it with Escape or a click
  outside the drawer to check that the page retains those changes.

## Platform validation

| Qt platform | Qt Quick validation |
| --- | --- |
| Windows 11 | Installed wheel, native hosting, capture and overlays |
| Windows Server 2025 | Native smoke test with WebView2 at 150% scale |
| Windows 10 | Native Qt Quick integration pending |
| macOS | Native smoke test with WKWebView on macOS 15, Intel and Apple silicon |
| X11 | Native smoke test on Xvfb with Openbox |
| XWayland | Native smoke test on XWayland under headless Weston |
| Native Wayland | Native hosting unavailable |

Distribution CI uses `python scripts/validate_quick.py` with the Windows Qt
platform plugin on the installed wheel. The Linux and macOS distribution
jobs use `QT_QPA_PLATFORM=offscreen` and
`python scripts/validate_quick.py --expect-unavailable` to check QML loading
and fallback. The native smoke test covers browser hosting, navigation,
JavaScript, capture, and overlays. Desktop input methods, accessibility,
and mixed-DPI multi-monitor behavior require separate desktop validation.
Check `capabilities` before enabling platform-dependent features.

## Performance measurements

Run from a checkout or an extracted source distribution with the matching
Release build installed and `SIDEVIEW_NATIVE_LIB` unset so SideView uses the
bundled library. Keep the window exposed on the same display, run each command
to completion before starting the next, and record the build revision and
browser runtime version with the reports.

```bash
python -m pip install psutil
python scripts/benchmark_quick.py --consumers 1 --output quick-one.json
python scripts/benchmark_quick.py --consumers 2 --output quick-two.json
python -m json.tool quick-one.json
python -m json.tool quick-two.json
```

Each process warms up for three seconds, measures 12 seconds of streaming at a
15 FPS cap and a 480 × 360 size limit, then measures 40 serial PNG captures
with projections active. The JSON reports SideView and Qt versions, rendering
settings, per-projection FPS and swap timing, and PNG callback latency. Swap
timing ends when Qt queues a frame for presentation. JPEG deliveries count
controller callbacks after the mailbox. CPU is relative to one logical core.
Summed process working sets can count shared memory more than once. Use
`resources.tree_samples_complete` when comparing process-tree results.

A Windows 11 run with Qt 6.11.1, D3D11 and a 60 Hz display at 100% scale
used a 3-second warm-up, 10 seconds of streaming at a 15 FPS cap, a
480 × 360 size limit and 12 PNG samples per configuration.

| Projections | JPEG deliveries | FPS per projection | Synchronize-to-swap P50 / P95 | PNG callback P50 / P95 |
| --- | ---: | ---: | ---: | ---: |
| 1 | 597 | 14.8 | 0.45 / 0.65 ms | 172.6 / 179.5 ms |
| 2 | 600 | 14.8 | 0.58–0.66 / 0.76–0.84 ms | 205.7 / 219.3 ms |

To measure the Widgets native frame stream with the same animated page on a
backend that supports it, run the benchmark in a separate process.

```bash
python scripts/benchmark_frame_stream.py --every 1 2 --seconds 5 --width 1280 --height 720
```

On Windows 11 with Qt 6.11.1 and a 60 Hz display, the Widgets stream used
the same animation at 640 × 480. It delivered 58.3 → 59.0 FPS with stride 1
and 30.0 → 29.4 FPS with stride 2 before and after the lifecycle changes.
