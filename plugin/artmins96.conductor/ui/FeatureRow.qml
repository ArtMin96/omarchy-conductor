import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// A feature switch: icon, name, a short description, its live status when it
// is acting, and an on/off switch. The whole row is the click target.
Item {
  id: row

  property string icon: ""
  property string label: ""
  property string description: ""
  property string status: ""
  property bool checked: false
  property bool busy: false
  property color tone: Commons.Color.accent
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  signal clicked()

  implicitHeight: Math.max(texts.implicitHeight, toggle.implicitHeight) + Style.space(10)
  opacity: enabled ? 1 : 0.45

  Rectangle {
    anchors.fill: parent
    anchors.leftMargin: -Style.space(6)
    anchors.rightMargin: -Style.space(6)
    radius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(6)
    color: mouse.containsMouse ? Util.alpha(row.foreground, 0.05) : "transparent"
    Behavior on color { ColorAnimation { duration: Style.duration(100) } }
  }

  Text {
    id: glyph
    anchors.left: parent.left
    anchors.top: texts.top
    width: Style.space(20)
    textFormat: Text.PlainText
    text: row.icon
    color: row.checked ? row.tone : Util.alpha(row.foreground, 0.4)
    font.family: row.fontFamily
    font.pixelSize: Style.font.title
    Behavior on color { ColorAnimation { duration: Style.duration(160) } }
  }

  Column {
    id: texts
    anchors.left: glyph.right
    anchors.leftMargin: Style.space(6)
    anchors.right: toggle.left
    anchors.rightMargin: Style.space(8)
    anchors.verticalCenter: parent.verticalCenter
    spacing: Style.space(1)

    Text {
      width: parent.width
      textFormat: Text.PlainText
      text: row.label
      color: row.foreground
      font.family: row.fontFamily
      font.pixelSize: Style.font.body
      elide: Text.ElideRight
    }

    Text {
      width: parent.width
      visible: text !== ""
      textFormat: Text.PlainText
      text: row.description
      color: Util.alpha(row.foreground, 0.55)
      font.family: row.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.Wrap
    }

    Text {
      width: parent.width
      visible: text !== ""
      textFormat: Text.PlainText
      text: row.status
      color: row.tone
      font.family: row.fontFamily
      font.pixelSize: Style.font.caption
      elide: Text.ElideRight
    }
  }

  ToggleSwitch {
    id: toggle
    anchors.right: parent.right
    anchors.verticalCenter: parent.verticalCenter
    checked: row.checked
    busy: row.busy
    interactive: false
    rounded: true
    foreground: row.foreground
    accent: row.tone
  }

  MouseArea {
    id: mouse
    anchors.fill: parent
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor
    onClicked: if (!row.busy) row.clicked()
  }
}
