pragma ComponentBehavior: Bound

import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "../Details.js" as Details
import "."

// The panel body while a detail view is open: a back button and a CPU /
// Memory / GPU switcher over the chosen view. It drives the service's detail
// feed: the feed polls only while this is shown and the panel is open, and is
// told to stop the moment either ends (including when this is destroyed).
Column {
  id: host

  property var service: null
  property var strings: null
  property var snap: null
  property string kind: ""             // "cpu" | "memory" | "gpu"
  property bool shown: false
  property bool live: true             // false while the panel is closed
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family
  property color cpuColor: Commons.Color.accent
  property color memColor: Commons.Color.accent
  property color gpuColor: Commons.Color.accent
  property color tempColor: Commons.Color.urgent
  property color pressureColor: Commons.Color.accent
  property color warnColor: Commons.Color.urgent
  property color badColor: Commons.Color.urgent

  signal picked(string kind)
  signal backRequested()

  readonly property var feed: service && service.details ? service.details : null
  readonly property color dim: Util.alpha(foreground, 0.58)

  width: parent ? parent.width : 0
  spacing: Style.space(10)
  visible: shown

  function t(key) { return strings ? strings.t(key) : key }
  function glyph(cp) { return String.fromCodePoint(cp) }

  function sync() {
    if (!feed) return
    var want = shown && live && Details.validKind(kind) ? kind : ""
    if (feed.request !== want) feed.request = want
  }

  onShownChanged: { sync(); if (shown) enter.restart() }
  onKindChanged: { sync(); if (shown) swap.restart() }
  onLiveChanged: sync()
  onFeedChanged: sync()
  Component.onCompleted: sync()
  Component.onDestruction: if (feed && feed.request !== "") feed.request = ""

  // Drill-in: the view slides in from the right and fades up.
  ParallelAnimation {
    id: enter
    NumberAnimation { target: host; property: "opacity"; from: 0; to: 1; duration: Style.duration(220); easing.type: Easing.OutCubic }
    NumberAnimation { target: shift; property: "x"; from: Style.space(18); to: 0; duration: Style.duration(260); easing.type: Easing.Bezier; easing.bezierCurve: Style.easeOut }
  }
  transform: Translate { id: shift }

  // Switching kinds: a quick cross-fade of the content only.
  NumberAnimation {
    id: swap
    target: content
    property: "opacity"
    from: 0.25
    to: 1
    duration: Style.duration(200)
    easing.type: Easing.OutCubic
  }

  Item {
    width: parent.width
    implicitHeight: switcher.implicitHeight

    Rectangle {
      id: back
      readonly property bool hot: backMouse.containsMouse
      anchors.left: parent.left
      anchors.verticalCenter: parent.verticalCenter
      width: switcher.implicitHeight
      height: width
      radius: Style.cornerRadius > 0 ? Style.cornerRadius : Style.space(8)
      color: Util.alpha(host.foreground, hot ? 0.09 : 0.04)
      border.width: 1
      border.color: Util.alpha(host.foreground, hot ? 0.2 : 0.08)
      scale: backMouse.pressed ? 0.95 : 1
      Behavior on color { ColorAnimation { duration: Style.duration(120) } }
      Behavior on scale { NumberAnimation { duration: Style.duration(100); easing.type: Easing.OutCubic } }

      Text {
        anchors.centerIn: parent
        textFormat: Text.PlainText
        text: host.glyph(0xF0141)   // nf-md-chevron_left
        color: back.hot ? host.foreground : Util.alpha(host.foreground, 0.7)
        font.family: host.fontFamily
        font.pixelSize: Style.font.heading
      }

      MouseArea {
        id: backMouse
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: host.backRequested()
      }

      PanelToolTip {
        visible: backMouse.containsMouse
        text: host.t("detail.back")
        fontFamily: host.fontFamily
      }
    }

    Segmented {
      id: switcher
      anchors.left: back.right
      anchors.leftMargin: Style.space(8)
      anchors.right: parent.right
      anchors.verticalCenter: parent.verticalCenter
      value: host.kind
      foreground: host.foreground
      fontFamily: host.fontFamily
      options: [
        { value: "cpu", label: host.t("detail.tab.cpu"), icon: host.glyph(0xF061A), color: host.cpuColor },
        { value: "memory", label: host.t("detail.tab.memory"), icon: host.glyph(0xF035B), color: host.memColor },
        { value: "gpu", label: host.t("detail.tab.gpu"), icon: host.glyph(0xF08AE), color: host.gpuColor }
      ]
      onPicked: function(value) { host.picked(value) }
    }
  }

  Text {
    visible: !!host.feed && host.feed.failed
    width: parent.width
    horizontalAlignment: Text.AlignHCenter
    textFormat: Text.PlainText
    text: host.t("detail.failed")
    color: host.warnColor
    font.family: host.fontFamily
    font.pixelSize: Style.font.caption
    wrapMode: Text.Wrap
  }

  Item {
    id: content
    width: parent.width
    implicitHeight: host.kind === "cpu" ? cpuView.implicitHeight
      : host.kind === "memory" ? memView.implicitHeight : gpuView.implicitHeight

    CpuDetail {
      id: cpuView
      width: parent.width
      visible: host.kind === "cpu"
      info: host.feed ? host.feed.cpu : null
      snap: host.snap
      strings: host.strings
      foreground: host.foreground
      fontFamily: host.fontFamily
      accent: host.cpuColor
      tempColor: host.tempColor
      warnColor: host.warnColor
    }

    MemoryDetail {
      id: memView
      width: parent.width
      visible: host.kind === "memory"
      info: host.feed ? host.feed.memory : null
      snap: host.snap
      service: host.service
      strings: host.strings
      foreground: host.foreground
      fontFamily: host.fontFamily
      accent: host.memColor
      pressureColor: host.pressureColor
      warnColor: host.warnColor
      badColor: host.badColor
    }

    GpuDetail {
      id: gpuView
      width: parent.width
      visible: host.kind === "gpu"
      info: host.feed ? host.feed.gpu : null
      busySeries: host.feed ? host.feed.gpuBusy : []
      clockSeries: host.feed ? host.feed.gpuClock : []
      strings: host.strings
      foreground: host.foreground
      fontFamily: host.fontFamily
      accent: host.gpuColor
      clockColor: host.cpuColor
      warnColor: host.warnColor
    }
  }
}
