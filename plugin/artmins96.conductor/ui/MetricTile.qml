import QtQuick
import qs.Commons
import qs.Commons as Commons
import "."

// One live metric as a small card: caption, value, an optional detail and a
// smooth sparkline. "compact" drops the detail and shrinks the value.
Rectangle {
  id: tile

  property string label: ""
  property string icon: ""
  property string value: ""
  property string detail: ""
  property color detailColor: dim
  property color valueColor: foreground
  property var series: []          // 0..1 values
  property color lineColor: Commons.Color.accent
  property bool compact: false
  // A clickable tile opens a detail view: hover lights its border in the
  // line color and shows a chevron after the caption.
  property bool clickable: false
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  readonly property color dim: Util.alpha(foreground, 0.58)
  readonly property int pad: Style.space(compact ? 9 : 12)
  readonly property bool hot: clickable && hover.containsMouse

  signal clicked()

  radius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(8)
  color: Util.alpha(foreground, hot ? 0.06 : 0.035)
  border.width: 1
  border.color: hot ? Util.alpha(lineColor, 0.45) : Util.alpha(foreground, 0.08)
  implicitHeight: column.implicitHeight + pad * 2
  scale: clickable && hover.pressed ? 0.985 : 1

  Behavior on color { ColorAnimation { duration: Style.duration(140) } }
  Behavior on border.color { ColorAnimation { duration: Style.duration(140) } }
  Behavior on scale { NumberAnimation { duration: Style.duration(100); easing.type: Easing.OutCubic } }

  Column {
    id: column
    x: tile.pad
    y: tile.pad
    width: tile.width - tile.pad * 2
    spacing: Style.space(tile.compact ? 2 : 4)

    Item {
      width: parent.width
      implicitHeight: captionRow.implicitHeight

      Row {
        id: captionRow
        spacing: Style.space(5)
        width: parent.width - (detailText.visible ? detailText.implicitWidth + Style.space(6) : 0)
        clip: true

        Text {
          visible: tile.icon !== ""
          anchors.verticalCenter: parent.verticalCenter
          textFormat: Text.PlainText
          text: tile.icon
          color: tile.lineColor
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

        Text {
          visible: tile.clickable
          anchors.verticalCenter: parent.verticalCenter
          textFormat: Text.PlainText
          text: String.fromCodePoint(0xF0142)   // nf-md-chevron_right
          color: tile.lineColor
          opacity: tile.hot ? 1 : 0
          font.family: tile.fontFamily
          font.pixelSize: Style.font.caption
          Behavior on opacity { NumberAnimation { duration: Style.duration(140) } }
        }
      }

      Text {
        id: detailText
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        visible: !tile.compact && text !== ""
        textFormat: Text.PlainText
        text: tile.detail
        color: tile.detailColor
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
      font.pixelSize: tile.compact ? Style.font.heading : Style.font.display
      font.bold: true
      elide: Text.ElideRight
    }

    Sparkline {
      width: parent.width
      height: Style.space(tile.compact ? 18 : 30)
      series: [tile.series]
      colors: [tile.lineColor]
      fill: true
      dot: !tile.compact
      lineWidth: tile.compact ? 1.4 : 1.8
    }
  }

  MouseArea {
    id: hover
    anchors.fill: parent
    enabled: tile.clickable
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor
    onClicked: tile.clicked()
  }
}
