import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// A compact pill button. "primary" is filled with its color, "outline" has a
// hairline border, "ghost" is bare until hovered.
Rectangle {
  id: button

  property string text: ""
  property string icon: ""
  property string tooltip: ""
  property string kind: "outline"
  property color tone: Commons.Color.accent
  property color foreground: Commons.Color.foreground
  property color onTone: Commons.Color.background
  property string fontFamily: Style.font.family
  property bool compact: false

  signal clicked()

  readonly property bool primary: kind === "primary"
  readonly property bool hot: mouse.containsMouse

  implicitHeight: Style.space(compact ? 24 : 28)
  implicitWidth: row.implicitWidth + Style.space(compact ? 18 : 22)
  radius: height / 2
  opacity: enabled ? 1 : 0.45
  scale: mouse.pressed ? 0.97 : 1
  color: primary ? (hot ? Qt.lighter(tone, 1.1) : tone)
    : (hot ? Util.alpha(foreground, 0.1) : (kind === "outline" ? Util.alpha(foreground, 0.03) : "transparent"))
  border.width: kind === "outline" ? 1 : 0
  border.color: Util.alpha(foreground, hot ? 0.3 : 0.16)

  Behavior on color { ColorAnimation { duration: Style.duration(120) } }
  Behavior on scale { NumberAnimation { duration: Style.duration(100); easing.type: Easing.OutCubic } }

  Row {
    id: row
    anchors.centerIn: parent
    spacing: Style.space(5)

    Text {
      visible: button.icon !== ""
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: button.icon
      color: button.primary ? button.onTone : button.foreground
      font.family: button.fontFamily
      font.pixelSize: button.compact ? Style.font.bodySmall : Style.font.body
    }

    Text {
      visible: button.text !== ""
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: button.text
      color: button.primary ? button.onTone : button.foreground
      font.family: button.fontFamily
      font.pixelSize: button.compact ? Style.font.caption : Style.font.bodySmall
      font.bold: button.primary
    }
  }

  MouseArea {
    id: mouse
    anchors.fill: parent
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor
    onClicked: button.clicked()
  }

  PanelToolTip {
    visible: button.tooltip !== "" && mouse.containsMouse
    text: button.tooltip
    fontFamily: button.fontFamily
  }
}
