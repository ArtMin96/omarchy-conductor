import QtQuick
import qs.Commons
import qs.Commons as Commons

// A thin horizontal gauge: a pill track, a fill for the value and an optional
// marker line for a limit (e.g. systemd-oomd's kill line), all 0..1.
Item {
  id: meter

  property real fraction: 0
  property real marker: -1          // < 0: no marker
  property color barColor: Commons.Color.accent
  property color markerColor: Commons.Color.urgent
  property color foreground: Commons.Color.foreground
  property int thickness: Math.max(4, Style.space(6))

  readonly property real clamped: Math.max(0, Math.min(1, fraction))

  implicitHeight: thickness + (marker >= 0 ? Style.space(6) : 0)

  Rectangle {
    id: track
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.verticalCenter: parent.verticalCenter
    height: meter.thickness
    radius: height / 2
    color: Util.alpha(meter.foreground, 0.07)

    Rectangle {
      height: parent.height
      radius: parent.radius
      width: Math.max(meter.clamped > 0 ? height : 0, parent.width * meter.clamped)
      color: Util.alpha(meter.barColor, 0.85)
      Behavior on width { NumberAnimation { duration: Style.duration(260); easing.type: Easing.OutCubic } }
      Behavior on color { ColorAnimation { duration: Style.duration(180) } }
    }
  }

  Rectangle {
    visible: meter.marker >= 0
    x: Math.round(track.width * Math.max(0, Math.min(1, meter.marker))) - width / 2
    anchors.verticalCenter: parent.verticalCenter
    width: Math.max(2, Style.space(2))
    height: meter.height
    radius: width / 2
    color: meter.markerColor
  }
}
