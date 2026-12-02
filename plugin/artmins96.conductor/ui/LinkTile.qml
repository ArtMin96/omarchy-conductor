import QtQuick
import qs.Commons
import qs.Commons as Commons

// A slim tile that opens a detail view: icon, caption, a hint and a chevron.
Rectangle {
  id: link

  property string label: ""
  property string icon: ""
  property string hint: ""
  property color lineColor: Commons.Color.accent
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  signal clicked()

  readonly property bool hot: mouse.containsMouse

  radius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(8)
  color: Util.alpha(foreground, hot ? 0.06 : 0.035)
  border.width: 1
  border.color: hot ? Util.alpha(lineColor, 0.45) : Util.alpha(foreground, 0.08)
  implicitHeight: Style.space(36)
  scale: mouse.pressed ? 0.99 : 1

  Behavior on color { ColorAnimation { duration: Style.duration(140) } }
  Behavior on border.color { ColorAnimation { duration: Style.duration(140) } }
  Behavior on scale { NumberAnimation { duration: Style.duration(100); easing.type: Easing.OutCubic } }

  Row {
    anchors.left: parent.left
    anchors.leftMargin: Style.space(12)
    anchors.verticalCenter: parent.verticalCenter
    spacing: Style.space(6)

    Text {
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: link.icon
      color: link.lineColor
      font.family: link.fontFamily
      font.pixelSize: Style.font.bodySmall
    }

    Text {
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: link.label
      color: Util.alpha(link.foreground, 0.58)
      font.family: link.fontFamily
      font.pixelSize: Style.font.caption
    }
  }

  Row {
    anchors.right: parent.right
    anchors.rightMargin: Style.space(10)
    anchors.verticalCenter: parent.verticalCenter
    spacing: Style.space(4)

    Text {
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: link.hint
      color: Util.alpha(link.foreground, link.hot ? 0.8 : 0.5)
      font.family: link.fontFamily
      font.pixelSize: Style.font.caption
      Behavior on color { ColorAnimation { duration: Style.duration(140) } }
    }

    Text {
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: String.fromCodePoint(0xF0142)   // nf-md-chevron_right
      color: link.hot ? link.lineColor : Util.alpha(link.foreground, 0.45)
      font.family: link.fontFamily
      font.pixelSize: Style.font.title
      Behavior on color { ColorAnimation { duration: Style.duration(140) } }
    }
  }

  MouseArea {
    id: mouse
    anchors.fill: parent
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor
    onClicked: link.clicked()
  }
}
