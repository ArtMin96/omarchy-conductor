import QtQuick
import qs.Commons
import qs.Commons as Commons

// A calm "nothing here" message: icon, one line, an optional explanation.
Column {
  id: empty

  property string icon: ""
  property color iconColor: foreground
  property string title: ""
  property string body: ""
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  spacing: Style.space(4)
  topPadding: Style.space(4)
  bottomPadding: Style.space(4)

  Text {
    width: parent.width
    visible: empty.icon !== ""
    horizontalAlignment: Text.AlignHCenter
    textFormat: Text.PlainText
    text: empty.icon
    color: Util.alpha(empty.iconColor, 0.8)
    font.family: empty.fontFamily
    font.pixelSize: Style.font.display
  }

  Text {
    width: parent.width
    horizontalAlignment: Text.AlignHCenter
    textFormat: Text.PlainText
    text: empty.title
    color: empty.foreground
    font.family: empty.fontFamily
    font.pixelSize: Style.font.body
    font.bold: true
    wrapMode: Text.Wrap
  }

  Text {
    width: parent.width
    visible: text !== ""
    horizontalAlignment: Text.AlignHCenter
    textFormat: Text.PlainText
    text: empty.body
    color: Util.alpha(empty.foreground, 0.58)
    font.family: empty.fontFamily
    font.pixelSize: Style.font.caption
    wrapMode: Text.Wrap
  }
}
