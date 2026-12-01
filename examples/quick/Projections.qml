import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import SideView

ApplicationWindow {
    id: root
    visible: true
    width: 1260
    height: 760
    minimumWidth: 740
    minimumHeight: 620
    title: "SideView Live Projections"

    RowLayout {
        anchors.fill: parent
        spacing: 0

        SideView {
            id: browser
            Layout.fillWidth: true
            Layout.fillHeight: true
            url: Qt.resolvedUrl("page.html")
            sessionId: "quick-projections-example"
            projectionEnabled: streaming.checked
            projectionMaxFps: fps.value
            projectionMaxWidth: resolution.currentValue.width
            projectionMaxHeight: resolution.currentValue.height
        }

        Pane {
            Layout.preferredWidth: 330
            Layout.fillHeight: true
            padding: 16

            ColumnLayout {
                anchors.fill: parent
                spacing: 10

                Label {
                    text: "Live previews"
                    font.pixelSize: 22
                    font.bold: true
                }
                Label {
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: browser.errorString || "Interact with the page and watch both previews."
                }
                Switch {
                    id: streaming
                    text: "Live streaming"
                    checked: true
                }
                RowLayout {
                    Label { text: "Max FPS" }
                    SpinBox {
                        id: fps
                        from: 1
                        to: 30
                        value: 15
                        Accessible.name: "Maximum frames per second"
                    }
                }
                RowLayout {
                    Label { text: "Max size" }
                    ComboBox {
                        id: resolution
                        Layout.fillWidth: true
                        Accessible.name: "Maximum projection resolution"
                        textRole: "label"
                        valueRole: "size"
                        model: [
                            { label: "320 × 180", size: Qt.size(320, 180) },
                            { label: "640 × 360", size: Qt.size(640, 360) },
                            { label: "960 × 540", size: Qt.size(960, 540) }
                        ]
                        currentIndex: 1
                    }
                }

                Rectangle {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumHeight: 128
                    color: "#182334"
                    clip: true

                    SideViewProjection {
                        anchors.fill: parent
                        source: browser
                    }

                    Label {
                        anchors.left: parent.left
                        anchors.bottom: parent.bottom
                        anchors.margins: 8
                        padding: 6
                        text: streaming.checked ? "Live preview" : "Streaming paused"
                        color: "white"
                        background: Rectangle { color: "#182334"; radius: 4 }
                    }
                }

                Rectangle {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumHeight: 128
                    color: "#182334"
                    clip: true

                    SideViewProjection {
                        id: transformedPreview
                        anchors.fill: parent
                        source: browser
                        scale: 1.12
                        opacity: 0.7

                        SequentialAnimation on rotation {
                            running: animate.checked && root.visible
                            loops: Animation.Infinite
                            NumberAnimation { from: -8; to: 8; duration: 1400; easing.type: Easing.InOutSine }
                            NumberAnimation { from: 8; to: -8; duration: 1400; easing.type: Easing.InOutSine }
                            onStopped: transformedPreview.rotation = 0
                        }
                    }

                    Label {
                        anchors.left: parent.left
                        anchors.bottom: parent.bottom
                        anchors.margins: 8
                        padding: 6
                        text: "Clipped, 70% opacity"
                        color: "white"
                        background: Rectangle { color: "#182334"; radius: 4 }
                    }
                }

                Switch {
                    id: animate
                    text: "Animate second preview"
                }
            }
        }
    }
}
