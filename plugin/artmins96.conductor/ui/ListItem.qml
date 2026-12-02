import QtQuick
import qs.Commons
import qs.Commons as Commons
import "."

// One list row: an icon in a tinted circle, a title with a meta text on the
// right, a subtitle, and an optional compact action button.
Item {
  id: item

  property string icon: ""
  property color iconColor: foreground
  property string title: ""
  property string subtitle: ""
  property string meta: ""
  property string actionText: ""
  property string actionIcon: ""
  property string actionTip: ""
  property bool actionEnabled: true
  // Optional second, icon-only button left of the action (the "Never touch" pin).
  property string secondaryIcon: ""
  property string secondaryTip: ""
  property bool secondaryActive: false
  property color secondaryTone: Commons.Color.accent
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  signal actionClicked()
  signal secondaryClicked()

  implicitHeight: Math.max(badge.height, texts.implicitHeight) + Style.space(6)

  Rectangle {
    id: badge
    anchors.left: parent.left
    anchors.verticalCenter: parent.verticalCenter
    width: Style.space(28)
    height: width
    radius: width / 2
    color: Util.alpha(item.iconColor, 0.15)

    Text {
      anchors.centerIn: parent
      textFormat: Text.PlainText
      text: item.icon
      color: item.iconColor
      font.family: item.fontFamily
      font.pixelSize: Style.font.body
    }
  }

  Column {
    id: texts
    anchors.left: badge.right
    anchors.leftMargin: Style.space(10)
    anchors.right: secondary.visible ? secondary.left : (action.visible ? action.left : parent.right)
    anchors.rightMargin: secondary.visible || action.visible ? Style.space(8) : 0
    anchors.verticalCenter: parent.verticalCenter
    spacing: Style.space(1)

    Item {
      width: parent.width
      implicitHeight: titleText.implicitHeight

      Text {
        id: titleText
        anchors.left: parent.left
        anchors.right: metaText.left
        anchors.rightMargin: metaText.text !== "" ? Style.space(6) : 0
        textFormat: Text.PlainText
        text: item.title
        color: item.foreground
        font.family: item.fontFamily
        font.pixelSize: Style.font.body
        font.bold: true
        elide: Text.ElideRight
      }

      Text {
        id: metaText
        anchors.right: parent.right
        anchors.baseline: titleText.baseline
        textFormat: Text.PlainText
        text: item.meta
        color: Util.alpha(item.foreground, 0.5)
        font.family: item.fontFamily
        font.pixelSize: Style.font.caption
      }
    }

    Text {
      width: parent.width
      visible: text !== ""
      textFormat: Text.PlainText
      text: item.subtitle
      color: Util.alpha(item.foreground, 0.62)
      font.family: item.fontFamily
      font.pixelSize: Style.font.caption
      elide: Text.ElideRight
    }
  }

  ActionButton {
    id: secondary
    visible: item.secondaryIcon !== ""
    anchors.right: action.visible ? action.left : parent.right
    anchors.rightMargin: action.visible ? Style.space(4) : 0
    anchors.verticalCenter: parent.verticalCenter
    compact: true
    kind: item.secondaryActive ? "outline" : "ghost"
    icon: item.secondaryIcon
    tooltip: item.secondaryTip
    foreground: item.secondaryActive ? item.secondaryTone : item.foreground
    fontFamily: item.fontFamily
    onClicked: item.secondaryClicked()
  }

  ActionButton {
    id: action
    visible: item.actionText !== "" || item.actionIcon !== ""
    anchors.right: parent.right
    anchors.verticalCenter: parent.verticalCenter
    compact: true
    text: item.actionText
    icon: item.actionIcon
    tooltip: item.actionTip
    enabled: item.actionEnabled
    foreground: item.foreground
    fontFamily: item.fontFamily
    onClicked: item.actionClicked()
  }
}
