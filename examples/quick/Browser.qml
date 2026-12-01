import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import SideView

ApplicationWindow {
    id: root
    visible: true
    width: 1120
    height: 760
    minimumWidth: 720
    minimumHeight: 420
    title: browser.title || "SideView Browser"

    required property QtObject captureWriter
    property int scriptRequest: 0
    property int captureRequest: 0
    property var capturedFrame: null
    property string operationStatus: ""
    readonly property bool ready: browser.initializationState === "ready"

    function navigate() {
        const value = address.text.trim()
        if (value.length === 0)
            return
        const location = (/^(https?:\/\/|file:\/\/|about:)/i).test(value)
                         ? value : "https://" + value
        address.text = location
        address.modified = false
        browser.url = location
    }

    function executeScript() {
        if (!ready || scriptRequest > 0 || script.text.trim().length === 0)
            return
        operationStatus = "Running JavaScript…"
        scriptRequest = browser.runJavaScript(script.text)
        if (scriptRequest === 0)
            operationStatus = browser.errorString || "Could not start JavaScript."
    }

    header: ColumnLayout {
        spacing: 0

        ToolBar {
            Layout.fillWidth: true
            implicitHeight: navigation.implicitHeight + 16

            RowLayout {
                id: navigation
                anchors.fill: parent
                anchors.margins: 8

                ToolButton {
                    text: "Back"
                    enabled: root.ready && browser.canGoBack
                    onClicked: browser.goBack()
                }
                ToolButton {
                    text: "Forward"
                    enabled: root.ready && browser.canGoForward
                    onClicked: browser.goForward()
                }
                ToolButton {
                    Layout.preferredWidth: 64
                    text: browser.loading ? "Stop" : "Reload"
                    enabled: root.ready
                    onClicked: browser.loading ? browser.stop() : browser.reload()
                }
                TextField {
                    id: address
                    Layout.fillWidth: true
                    Accessible.name: "Address"
                    placeholderText: "Enter a web address"
                    selectByMouse: true
                    property bool modified: false
                    Component.onCompleted: text = browser.url.toString()
                    onTextEdited: modified = true
                    onAccepted: root.navigate()
                    Keys.onEscapePressed: {
                        modified = false
                        text = browser.url.toString()
                    }
                }
                Button {
                    text: "Go"
                    enabled: address.text.trim().length > 0
                    onClicked: root.navigate()
                }
            }
        }

        // Reserve the same space while idle to keep the native viewport stable.
        ProgressBar {
            Layout.fillWidth: true
            opacity: browser.loading ? 1 : 0
            from: 0
            to: 100
            value: Math.max(0, browser.loadProgress)
            indeterminate: browser.loading && browser.loadProgress < 0
            Accessible.ignored: !browser.loading
            Accessible.name: "Page loading"
        }
    }

    SideView {
        id: browser
        anchors.fill: parent
        url: Qt.resolvedUrl("page.html")
        sessionId: "quick-browser-example"

        onUrlChanged: if (!address.modified) address.text = browser.url.toString()
        onErrorStringChanged: if (browser.errorString)
                                  root.operationStatus = browser.errorString
        onJavaScriptFinished: function(requestId, result, error) {
            if (requestId !== root.scriptRequest)
                return
            root.scriptRequest = 0
            root.operationStatus = error || (typeof result === "string" ? result : JSON.stringify(result))
        }
        onCaptureFinished: function(requestId, data, error) {
            if (requestId !== root.captureRequest)
                return
            root.captureRequest = 0
            if (error) {
                root.operationStatus = error
                return
            }
            root.capturedFrame = data
            saveDialog.open()
        }
    }

    footer: ToolBar {
        implicitHeight: tools.implicitHeight + 16

        ColumnLayout {
            id: tools
            anchors.fill: parent
            anchors.margins: 8

            RowLayout {
                Layout.fillWidth: true

                TextField {
                    id: script
                    Layout.fillWidth: true
                    Accessible.name: "JavaScript"
                    placeholderText: "Enter JavaScript"
                    text: "document.title"
                    selectByMouse: true
                    onAccepted: root.executeScript()
                }
                Button {
                    text: "Run JavaScript"
                    enabled: root.ready && root.scriptRequest === 0 && script.text.trim().length > 0
                    onClicked: root.executeScript()
                }
                Button {
                    text: "Save capture…"
                    enabled: root.ready && browser.capabilities.capture
                             && root.captureRequest === 0 && !saveDialog.visible
                    onClicked: {
                        root.operationStatus = "Capturing browser…"
                        root.captureRequest = browser.captureFrame()
                        if (root.captureRequest === 0)
                            root.operationStatus = browser.errorString || "Could not start capture."
                    }
                }
            }

            Label {
                id: status
                Layout.fillWidth: true
                Layout.preferredHeight: statusMetrics.height
                text: root.ready ? root.operationStatus
                                 : browser.errorString
                                   || (browser.initializationState === "error"
                                       ? "The browser could not start."
                                       : "Starting browser…")
                elide: Text.ElideRight
            }
            FontMetrics { id: statusMetrics; font: status.font }
        }
    }

    FileDialog {
        id: saveDialog
        title: "Save browser capture"
        fileMode: FileDialog.SaveFile
        nameFilters: ["PNG images (*.png)"]
        defaultSuffix: "png"
        onAccepted: {
            const error = root.captureWriter.save(selectedFile, root.capturedFrame)
            root.capturedFrame = null
            root.operationStatus = error || "Capture saved."
        }
        onRejected: {
            root.capturedFrame = null
            root.operationStatus = "Save canceled."
        }
    }
}
