import QtQuick
import qs.Commons
import qs.Commons as Commons

// A rounded surface for one group of content, with an optional header
// (icon, title, count badge, meta text, a trailing slot) that can collapse
// the body. A "prominent" card is washed with its accent color.
Rectangle {
  id: card

  default property alias content: body.data
  property alias trailing: trailingSlot.data

  property string title: ""
  property string icon: ""
  property string meta: ""
  property int badge: -1
  property color accent: foreground
  property bool prominent: false
  property bool collapsible: false
  property bool expanded: true
  property int padding: Style.space(12)
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  readonly property bool hasHeader: title !== ""
  readonly property color dim: Util.alpha(foreground, 0.6)

  radius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(8)
  color: prominent ? Util.alpha(accent, 0.07) : Util.alpha(foreground, 0.035)
  border.width: 1
  border.color: prominent ? Util.alpha(accent, 0.32) : Util.alpha(foreground, 0.08)
  implicitHeight: column.implicitHeight + padding * 2

  Behavior on border.color { ColorAnimation { duration: Style.duration(180) } }

  onExpandedChanged: if (expanded) reveal.restart()

  NumberAnimation {
    id: reveal
    target: body
    property: "opacity"
    from: 0
    to: 1
    duration: Style.duration(180)
    easing.type: Easing.OutCubic
  }

  Column {
    id: column
    x: card.padding
    y: card.padding
    width: card.width - card.padding * 2
    spacing: Style.space(10)

    Item {
      id: header
      visible: card.hasHeader
      width: parent.width
      implicitHeight: Math.max(titleRow.implicitHeight, trailingRow.implicitHeight)

      MouseArea {
        anchors.fill: parent
        enabled: card.collapsible
        cursorShape: card.collapsible ? Qt.PointingHandCursor : Qt.ArrowCursor
        onClicked: card.expanded = !card.expanded
      }

      Row {
        id: titleRow
        anchors.left: parent.left
        anchors.verticalCenter: parent.verticalCenter
        spacing: Style.space(7)

        Text {
          visible: card.icon !== ""
          anchors.verticalCenter: parent.verticalCenter
          textFormat: Text.PlainText
          text: card.icon
          color: card.prominent ? card.accent : card.dim
          font.family: card.fontFamily
          font.pixelSize: Style.font.title
        }

        Text {
          anchors.verticalCenter: parent.verticalCenter
          textFormat: Text.PlainText
          text: card.title
          color: card.foreground
          font.family: card.fontFamily
          font.pixelSize: Style.font.body
          font.bold: true
        }

        Rectangle {
          visible: card.badge > 0
          anchors.verticalCenter: parent.verticalCenter
          height: badgeText.implicitHeight + Style.space(2)
          width: Math.max(height, badgeText.implicitWidth + Style.space(10))
          radius: height / 2
          color: Util.alpha(card.accent, 0.2)

          Text {
            id: badgeText
            anchors.centerIn: parent
            textFormat: Text.PlainText
            text: String(card.badge)
            color: card.accent
            font.family: card.fontFamily
            font.pixelSize: Style.font.caption
            font.bold: true
          }
        }
      }

      Row {
        id: trailingRow
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        spacing: Style.space(8)

        Text {
          visible: card.meta !== ""
          anchors.verticalCenter: parent.verticalCenter
          textFormat: Text.PlainText
          text: card.meta
          color: card.dim
          font.family: card.fontFamily
          font.pixelSize: Style.font.caption
        }

        Row {
          id: trailingSlot
          anchors.verticalCenter: parent.verticalCenter
          spacing: Style.space(6)
        }

        Text {
          visible: card.collapsible
          anchors.verticalCenter: parent.verticalCenter
          textFormat: Text.PlainText
          text: String.fromCodePoint(0xF0140)   // nf-md-chevron_down
          color: card.dim
          font.family: card.fontFamily
          font.pixelSize: Style.font.title
          rotation: card.expanded ? 180 : 0
          Behavior on rotation { NumberAnimation { duration: Style.duration(180); easing.type: Easing.OutCubic } }
        }
      }
    }

    Column {
      id: body
      visible: card.expanded
      width: parent.width
      spacing: Style.space(8)
    }
  }
}
