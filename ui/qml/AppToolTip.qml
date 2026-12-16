import QtQuick
import QtQuick.Window

// Embedded Quick surfaces can be only one control high. A Popup.Item is
// clamped into that surface, covering the control and consuming its clicks.
// A ToolTip window can sit outside the surface and never takes pointer input.
// Callers activate the loader on hover. Until then even the delay and
// timeout timers are absent, including on each numeric stepper button.
Loader {
    id: root
    property Item target: parent
    property string text: ""
    property int delay: 600
    property int timeout: 5000
    sourceComponent: active && text.length > 0 && target && target.visible ? delayedHint : null

    Component {
        id: delayedHint
        Loader {
            id: hint
            active: false
            Connections {
                target: root
                function onTextChanged() {
                    hint.active = false
                    wakeup.restart()
                }
            }
            Timer {
                id: wakeup
                interval: root.delay
                running: true
                onTriggered: hint.active = true
            }
            Timer {
                interval: root.timeout
                running: hint.active && interval > 0
                onTriggered: hint.active = false
            }
            sourceComponent: Window {
                id: tip
                objectName: "AppToolTipWindow"
                flags: Qt.ToolTip | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
                visible: true
                color: "transparent"
                width: Math.min(360, label.implicitWidth + 20)
                height: label.implicitHeight + 14
                // The platform may choose a default position when creating
                // the native handle. Position after that first show completes.
                Component.onCompleted: Qt.callLater(positionTip)
                function positionTip() {
                    if (!root.target) return
                    const below = root.target.mapToGlobal(0, root.target.height)
                    const above = root.target.mapToGlobal(0, 0)
                    // QQuickWidget's render-control window is not a normal
                    // visible Window. Choose the screen from global geometry.
                    const screens = Qt.application.screens
                    for (let i = 0; i < screens.length; ++i) {
                        const candidate = screens[i]
                        if (above.x >= candidate.virtualX && above.x < candidate.virtualX + candidate.width
                                && above.y >= candidate.virtualY && above.y < candidate.virtualY + candidate.height) {
                            screen = candidate
                            break
                        }
                    }
                    x = Math.max(screen.virtualX + 4,
                                 Math.min(below.x, screen.virtualX + screen.width - width - 4))
                    // Prefer above footer actions, clear of the taskbar.
                    y = above.y - height - 8 >= screen.virtualY + 4
                        ? above.y - height - 8 : below.y + 8
                }
                Rectangle {
                    anchors.fill: parent
                    color: Theme.surface
                    border.color: Theme.inputBorder
                    radius: Theme.radius
                    Text {
                        id: label
                        x: 10
                        y: 7
                        width: tip.width - 20
                        text: root.text
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        color: Theme.text
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.bodySize
                    }
                }
            }
        }
    }
}
