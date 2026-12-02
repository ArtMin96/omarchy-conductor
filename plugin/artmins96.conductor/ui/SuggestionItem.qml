import QtQuick
import qs.Commons
import qs.Commons as Commons
import "."

// One recommendation: severity icon, title, where it comes from, the
// explanation, and Apply / Dismiss.
Rectangle {
  id: card

  property string title: ""
  property string body: ""
  property string source: ""
  property string icon: ""
  property color severityColor: foreground
  property string applyText: ""
  property string dismissText: ""
  property color tone: Commons.Color.accent
  property bool actionsEnabled: true
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  signal applyClicked()
  signal dismissClicked()

  readonly property int pad: Style.space(10)

  radius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(7)
  color: Util.alpha(foreground, 0.04)
  border.width: 1
  border.color: Util.alpha(foreground, 0.08)
  implicitHeight: column.implicitHeight + pad * 2

  Column {
    id: column
    x: card.pad
    y: card.pad
    width: card.width - card.pad * 2
    spacing: Style.space(6)

    Item {
      width: parent.width
      implicitHeight: Math.max(sevIcon.implicitHeight, heading.implicitHeight)

      Text {
        id: sevIcon
        anchors.left: parent.left
        anchors.top: parent.top
        textFormat: Text.PlainText
        text: card.icon
        color: card.severityColor
        font.family: card.fontFamily
        font.pixelSize: Style.font.title
      }

      Column {
        id: heading
        anchors.left: sevIcon.right
        anchors.leftMargin: Style.space(8)
        anchors.right: parent.right
        spacing: Style.space(1)

        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: card.title
          color: card.foreground
          font.family: card.fontFamily
          font.pixelSize: Style.font.body
          font.bold: true
          wrapMode: Text.Wrap
          maximumLineCount: 2
          elide: Text.ElideRight
        }

        Text {
          width: parent.width
          visible: text !== ""
          textFormat: Text.PlainText
          text: card.source
          color: Util.alpha(card.tone, 0.9)
          font.family: card.fontFamily
          font.pixelSize: Style.font.caption
          elide: Text.ElideRight
        }
      }
    }

    Text {
      width: parent.width
      visible: text !== ""
      leftPadding: sevIcon.implicitWidth + Style.space(8)
      textFormat: Text.PlainText
      text: card.body
      color: Util.alpha(card.foreground, 0.66)
      font.family: card.fontFamily
      font.pixelSize: Style.font.bodySmall
      wrapMode: Text.Wrap
      maximumLineCount: 3
      elide: Text.ElideRight
      lineHeight: 1.1
    }

    Item {
      visible: card.applyText !== "" || card.dismissText !== ""
      width: parent.width
      implicitHeight: buttons.implicitHeight

      Row {
        id: buttons
        anchors.right: parent.right
        spacing: Style.space(6)

        ActionButton {
          visible: card.dismissText !== ""
          kind: "ghost"
          compact: true
          text: card.dismissText
          enabled: card.actionsEnabled
          foreground: card.foreground
          fontFamily: card.fontFamily
          onClicked: card.dismissClicked()
        }

        ActionButton {
          visible: card.applyText !== ""
          kind: "primary"
          compact: true
          text: card.applyText
          tone: card.tone
          enabled: card.actionsEnabled
          foreground: card.foreground
          fontFamily: card.fontFamily
          onClicked: card.applyClicked()
        }
      }
    }
  }
}
