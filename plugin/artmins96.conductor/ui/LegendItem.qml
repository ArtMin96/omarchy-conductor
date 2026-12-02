import QtQuick
import qs.Commons
import qs.Commons as Commons

// One "label  value" pair for detail views, with an optional color dot that
// keys it to a bar segment.
Item {
  id: item

  property string label: ""
  property string value: ""
  property color dotColor: "transparent"
  property bool dot: false
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  implicitHeight: Math.max(labelText.implicitHeight, valueText.implicitHeight)

  Rectangle {
    id: swatch
    visible: item.dot
    anchors.left: parent.left
    anchors.verticalCenter: parent.verticalCenter
    width: Style.space(7)
    height: width
    radius: width / 2
    color: item.dotColor
    border.width: 1
    border.color: Util.alpha(item.foreground, 0.12)
  }

  Text {
    id: labelText
    anchors.left: item.dot ? swatch.right : parent.left
    anchors.leftMargin: item.dot ? Style.space(6) : 0
    anchors.right: valueText.left
    anchors.rightMargin: Style.space(6)
    anchors.verticalCenter: parent.verticalCenter
    textFormat: Text.PlainText
    text: item.label
    color: Util.alpha(item.foreground, 0.62)
    font.family: item.fontFamily
    font.pixelSize: Style.font.caption
    elide: Text.ElideRight
  }

  Text {
    id: valueText
    anchors.right: parent.right
    anchors.verticalCenter: parent.verticalCenter
    textFormat: Text.PlainText
    text: item.value
    color: item.foreground
    font.family: item.fontFamily
    font.pixelSize: Style.font.bodySmall
  }
}
