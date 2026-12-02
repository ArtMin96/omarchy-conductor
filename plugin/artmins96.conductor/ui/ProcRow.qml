import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// A process (or app group) line: label and value, over a thin bar showing
// its share. Optional pin ("Never touch"): always shown when pinned, on hover
// otherwise.
Item {
  id: row

  property bool pinnable: false
  property bool pinned: false
  property string pinTip: ""
  property color pinColor: Commons.Color.accent
  signal pinClicked()

  property string label: ""
  property string value: ""
  property real fraction: 0
  property color barColor: Commons.Color.accent
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  implicitHeight: labelText.implicitHeight + Style.space(7)

  Text {
    id: labelText
    anchors.left: parent.left
    anchors.right: valueText.left
    anchors.rightMargin: Style.space(8)
    anchors.top: parent.top
    textFormat: Text.PlainText
    text: row.label
    color: row.foreground
    font.family: row.fontFamily
    font.pixelSize: Style.font.bodySmall
    elide: Text.ElideRight
  }

  HoverHandler { id: rowHover }

  Text {
    id: pinIcon
    visible: row.pinnable && (row.pinned || rowHover.hovered)
    anchors.right: parent.right
    anchors.baseline: labelText.baseline
    textFormat: Text.PlainText
    text: String.fromCodePoint(row.pinned ? 0xF0403 : 0xF0931)   // nf-md-pin / pin_outline
    color: row.pinned ? row.pinColor : Util.alpha(row.foreground, pinMouse.containsMouse ? 0.9 : 0.5)
    font.family: row.fontFamily
    font.pixelSize: Style.font.caption

    MouseArea {
      id: pinMouse
      anchors.fill: parent
      anchors.margins: -Style.space(3)
      hoverEnabled: true
      cursorShape: Qt.PointingHandCursor
      onClicked: row.pinClicked()
    }

    PanelToolTip {
      visible: row.pinTip !== "" && pinMouse.containsMouse
      text: row.pinTip
      fontFamily: row.fontFamily
    }
  }

  Text {
    id: valueText
    anchors.right: pinIcon.visible ? pinIcon.left : parent.right
    anchors.rightMargin: pinIcon.visible ? Style.space(5) : 0
    anchors.baseline: labelText.baseline
    textFormat: Text.PlainText
    text: row.value
    color: Util.alpha(row.foreground, 0.65)
    font.family: row.fontFamily
    font.pixelSize: Style.font.caption
  }

  Rectangle {
    id: track
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.bottom: parent.bottom
    anchors.bottomMargin: Style.space(1)
    height: Math.max(2, Style.space(3))
    radius: height / 2
    color: Util.alpha(row.foreground, 0.07)

    Rectangle {
      height: parent.height
      radius: parent.radius
      width: Math.max(row.fraction > 0 ? height : 0, parent.width * row.fraction)
      color: Util.alpha(row.barColor, 0.85)
      Behavior on width { NumberAnimation { duration: Style.duration(240); easing.type: Easing.OutCubic } }
    }
  }
}
