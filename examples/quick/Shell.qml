import QtQuick
import QtQuick.Controls.Fusion
import QtQuick.Layouts
import SideView

ApplicationWindow {
    id: root
    visible: true
    width: 1120
    height: 740
    minimumWidth: 640
    minimumHeight: 420
    title: "SideView App Shell"
    color: "#f4f6fa"

    readonly property int railWidth: 64
    readonly property int drawerWidth: 232
    readonly property int browserPage: 1
    readonly property var destinations: [
        { title: "Overview", icon: "\u2302" },
        { title: "Browser", icon: "\u25CE" }
    ]
    property int currentPage: 0
    property int pendingPage: -1
    property bool menuRequested: false
    property real menuProgress: 0
    readonly property bool menuActive: menuRequested || menuProgress > 0
    readonly property bool leavingBrowser: currentPage === browserPage
                                          && pendingPage >= 0 && pendingPage !== browserPage
    readonly property bool canShowMenu: currentPage !== browserPage
                                        || browser.overlayState === "snapshot"
                                        || browser.overlayState === "placeholder"
    readonly property real menuTarget: menuRequested && canShowMenu ? 1 : 0

    onMenuTargetChanged: {
        menuAnimation.stop()
        if (menuProgress !== menuTarget) {
            menuAnimation.to = menuTarget
            menuAnimation.start()
        }
    }

    function openMenu() {
        pendingPage = -1
        hamburger.forceActiveFocus(Qt.OtherFocusReason)
        menuRequested = true
    }

    function closeMenu() {
        menuRequested = false
        hamburger.forceActiveFocus(Qt.OtherFocusReason)
        if (menuProgress === 0)
            applyPendingPage()
    }

    function navigate(index) {
        pendingPage = index
        if (menuActive)
            closeMenu()
        else
            applyPendingPage()
    }

    function applyPendingPage() {
        if (pendingPage >= 0) {
            currentPage = pendingPage
            pendingPage = -1
        }
    }

    // The same progress drives the drawer, scrim and lifetime of browser coverage.
    NumberAnimation {
        id: menuAnimation
        target: root
        property: "menuProgress"
        duration: 180
        easing.type: Easing.OutCubic
        onFinished: if (root.menuProgress === 0)
                        root.applyPendingPage()
    }

    Shortcut {
        sequence: "Escape"
        enabled: root.menuRequested
        onActivated: root.closeMenu()
    }

    header: Rectangle {
        height: 60
        color: "#172336"

        ToolButton {
            id: hamburger
            width: root.railWidth
            height: parent.height
            text: root.menuRequested ? "Close menu" : "Open menu"
            Accessible.name: text
            onClicked: root.menuRequested ? root.closeMenu() : root.openMenu()
            background: Rectangle {
                color: hamburger.hovered || root.menuRequested ? "#283c58" : "transparent"
                border.color: hamburger.visualFocus ? "#a4ccff" : "transparent"
            }
            contentItem: Label {
                text: "\u2630"
                color: "#f4f7ff"
                font.pixelSize: 22
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
            }
        }

        Item {
            id: sharedHeader
            anchors.fill: parent
            anchors.leftMargin: root.railWidth

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 16
                enabled: !root.menuActive

                Label {
                    Layout.fillWidth: true
                    text: root.destinations[root.currentPage].title
                    color: "#f4f7ff"
                    font.pixelSize: 18
                    font.bold: true
                }

                Button {
                    id: reload
                    visible: root.currentPage === root.browserPage
                    enabled: browser.initializationState === "ready"
                    text: "Reload page"
                    onClicked: browser.reload()
                    background: Rectangle {
                        color: reload.hovered && reload.enabled ? "#395574" : "#283c58"
                        border.color: reload.visualFocus ? "#a4ccff" : "transparent"
                        radius: 5
                    }
                    contentItem: Label {
                        text: reload.text
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        color: browser.initializationState === "ready" ? "#f4f7ff" : "#c3cedf"
                    }
                }
            }

            // Header clicks outside the hamburger dismiss the drawer without acting on controls.
            MouseArea {
                anchors.fill: parent
                enabled: root.menuActive
                acceptedButtons: Qt.AllButtons
                onClicked: root.closeMenu()
                onWheel: function(event) { event.accepted = true }
            }
        }
    }

    Item {
        anchors.fill: parent
        clip: true

        StackLayout {
            id: pages
            anchors.fill: parent
            anchors.leftMargin: root.railWidth
            // The native viewport has the same geometry throughout the animation.
            currentIndex: root.currentPage
            enabled: !root.menuActive

            Pane {
                padding: 32

                ColumnLayout {
                    width: Math.min(parent.width, 440)
                    spacing: 12

                    Label {
                        Layout.fillWidth: true
                        text: "Browser workspace"
                        font.pixelSize: 28
                        font.bold: true
                    }
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: "Open the browser, change the counter or scroll the page, then open and dismiss the menu."
                    }
                    Button {
                        text: "Open browser"
                        onClicked: root.navigate(root.browserPage)
                    }
                }
            }

            ColumnLayout {
                spacing: 0

                SideView {
                    id: browser
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    url: Qt.resolvedUrl("page.html")
                    sessionId: "quick-shell-example"
                    overlayRequested: root.currentPage === root.browserPage
                                      && (root.menuActive || root.leavingBrowser)
                }

                Label {
                    Layout.fillWidth: true
                    visible: browser.initializationState === "error"
                    padding: 12
                    text: browser.errorString || "The browser could not start."
                    wrapMode: Text.WordWrap
                }
            }
        }

        Rectangle {
            anchors.fill: pages
            z: 1
            color: "#99091426"
            opacity: root.menuProgress
            visible: opacity > 0
        }

        MouseArea {
            anchors.fill: pages
            z: 1
            enabled: root.menuActive
            acceptedButtons: Qt.AllButtons
            onClicked: root.closeMenu()
            onWheel: function(event) { event.accepted = true }
        }

        Rectangle {
            id: drawer
            z: 2
            width: root.railWidth + (root.drawerWidth - root.railWidth) * root.menuProgress
            height: parent.height
            color: "#172336"
            clip: true

            Column {
                width: parent.width
                topPadding: 8
                spacing: 4

                Repeater {
                    model: root.destinations

                    ItemDelegate {
                        id: destination
                        required property int index
                        required property var modelData
                        width: drawer.width
                        height: 48
                        text: modelData.title
                        highlighted: root.currentPage === index
                        enabled: !root.menuActive || root.menuRequested && root.menuProgress > 0
                        onClicked: root.navigate(index)
                        background: Rectangle {
                            color: destination.highlighted || destination.hovered ? "#283c58" : "transparent"
                            border.color: destination.visualFocus ? "#a4ccff" : "transparent"
                        }
                        contentItem: Row {
                            Label {
                                width: root.railWidth - destination.leftPadding
                                height: parent.height
                                text: destination.modelData.icon
                                color: "#f4f7ff"
                                font.pixelSize: 22
                                horizontalAlignment: Text.AlignHCenter
                                verticalAlignment: Text.AlignVCenter
                            }
                            Label {
                                height: parent.height
                                text: destination.text
                                color: "#f4f7ff"
                                opacity: root.menuProgress
                                verticalAlignment: Text.AlignVCenter
                            }
                        }
                    }
                }
            }
        }
    }
}
