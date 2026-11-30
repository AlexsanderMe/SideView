import QtQuick
import SideView.Internal

BrowserItem {
    id: browser
    snapshotItem: snapshot

    Rectangle {
        anchors.fill: parent
        visible: browser.overlayState === "placeholder"
        color: "#202124"
    }

    FrameItem {
        id: snapshot
        anchors.fill: parent
        // The snapshot stays behind the native child until it is invalidated.
        visible: browser.overlayState !== "placeholder"
    }

    WindowContainer {
        anchors.fill: parent
        // BrowserItem handles traversal into and out of the native page.
        activeFocusOnTab: false
        visible: browser.nativeHostVisible && browser.hostWindow !== null
        window: browser.hostWindow
    }

    Component.onDestruction: browser.release()
}
