import QtQuick
import qs.Commons
import qs.Commons as Commons

// A small number in the metric-tile style, for detail views: caption, value
// and a short line under it. No chart.
Rectangle {
  id: tile

  property string label: ""
  property string icon: ""
  property string value: ""
  property string sub: ""
  property color valueColor: foreground
  property color iconColor: Util.alpha(foreground, 0.58)
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  readonly property color dim: Util.alpha(foreground, 0.58)
  readonly property int pad: Style.space(10)

  radius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(8)
  color: Util.alpha(foreground, 0.035)
  border.width: 1
  border.color: Util.alpha(foreground, 0.08)
  implicitHeight: column.implicitHeight + pad * 2

  Column {
    id: column
    x: tile.pad
    y: tile.pad
    width: tile.width - tile.pad * 2
    spacing: Style.space(3)

    Row {
      width: parent.width
      spacing: Style.space(5)
      clip: true

      Text {
        visible: tile.icon !== ""
        anchors.verticalCenter: parent.verticalCenter
        textFormat: Text.PlainText
        text: tile.icon
        color: tile.iconColor
        font.family: tile.fontFamily
        font.pixelSize: Style.font.bodySmall
      }

      Text {
        anchors.verticalCenter: parent.verticalCenter
        textFormat: Text.PlainText
        text: tile.label
        color: tile.dim
        font.family: tile.fontFamily
        font.pixelSize: Style.font.caption
      }
    }

    Text {
      width: parent.width
      textFormat: Text.PlainText
      text: tile.value
      color: tile.valueColor
      font.family: tile.fontFamily
      font.pixelSize: Style.font.heading
      font.bold: true
      elide: Text.ElideRight
      Behavior on color { ColorAnimation { duration: Style.duration(180) } }
    }

    Text {
      width: parent.width
      visible: tile.sub !== ""
      textFormat: Text.PlainText
      text: tile.sub
      color: tile.dim
      font.family: tile.fontFamily
      font.pixelSize: Style.font.caption
      elide: Text.ElideRight
    }
  }
}
