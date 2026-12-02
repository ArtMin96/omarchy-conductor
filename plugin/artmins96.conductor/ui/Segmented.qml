import QtQuick
import qs.Commons
import qs.Commons as Commons

// A segmented control: one track, a highlight that slides to the chosen
// option. options: [{ value, label, icon, color }].
Item {
  id: seg

  property var options: []
  property string value: ""
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family

  signal picked(string value)

  readonly property int pad: Style.space(3)
  readonly property real segWidth: options.length > 0 ? (width - pad * 2) / options.length : 0
  readonly property int selected: {
    for (var i = 0; i < options.length; i++) if (options[i].value === value) return i
    return -1
  }
  readonly property color selectedColor: selected >= 0 && options[selected].color ? options[selected].color : foreground
  readonly property int trackRadius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(8)

  implicitHeight: Style.space(36)
  opacity: enabled ? 1 : 0.45

  Rectangle {
    anchors.fill: parent
    radius: seg.trackRadius
    color: Util.alpha(seg.foreground, 0.04)
    border.width: 1
    border.color: Util.alpha(seg.foreground, 0.08)
  }

  Rectangle {
    visible: seg.selected >= 0
    x: seg.pad + seg.selected * seg.segWidth
    y: seg.pad
    width: seg.segWidth
    height: seg.height - seg.pad * 2
    radius: Math.max(0, seg.trackRadius - seg.pad)
    color: Util.alpha(seg.selectedColor, 0.18)
    border.width: 1
    border.color: Util.alpha(seg.selectedColor, 0.5)

    Behavior on x { NumberAnimation { duration: Style.duration(220); easing.type: Easing.Bezier; easing.bezierCurve: Style.easeOut } }
    Behavior on color { ColorAnimation { duration: Style.duration(220) } }
    Behavior on border.color { ColorAnimation { duration: Style.duration(220) } }
  }

  Row {
    x: seg.pad
    y: seg.pad
    height: seg.height - seg.pad * 2

    Repeater {
      model: seg.options

      Item {
        id: option
        required property var modelData
        required property int index
        readonly property bool chosen: index === seg.selected
        width: seg.segWidth
        height: parent.height

        Row {
          anchors.centerIn: parent
          spacing: Style.space(6)

          Text {
            anchors.verticalCenter: parent.verticalCenter
            textFormat: Text.PlainText
            text: option.modelData.icon || ""
            color: option.chosen ? seg.selectedColor : Util.alpha(seg.foreground, hit.containsMouse ? 0.85 : 0.55)
            font.family: seg.fontFamily
            font.pixelSize: Style.font.title
            Behavior on color { ColorAnimation { duration: Style.duration(160) } }
          }

          Text {
            anchors.verticalCenter: parent.verticalCenter
            textFormat: Text.PlainText
            text: option.modelData.label || ""
            color: option.chosen ? seg.foreground : Util.alpha(seg.foreground, hit.containsMouse ? 0.85 : 0.6)
            font.family: seg.fontFamily
            font.pixelSize: Style.font.body
            font.bold: option.chosen
            Behavior on color { ColorAnimation { duration: Style.duration(160) } }
          }
        }

        MouseArea {
          id: hit
          anchors.fill: parent
          hoverEnabled: true
          cursorShape: Qt.PointingHandCursor
          onClicked: if (!option.chosen) seg.picked(option.modelData.value)
        }
      }
    }
  }
}
