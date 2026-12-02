pragma ComponentBehavior: Bound

import QtQuick
import qs.Commons
import qs.Commons as Commons
import "../Details.js" as Details
import "../Model.js" as Model
import "."

// CPU detail: usage and heat over the last minute, per-core bars grouped by
// physical core (usage, clock, core temperature), throttling and load, and
// the top CPU processes. Rates arrive after the second sample ("warm").
Column {
  id: view

  property var info: null              // normalized "cpu" details, or null while loading
  property var snap: null              // the panel's state snapshot (sparklines, fallbacks)
  property var strings: null
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family
  property color accent: Commons.Color.accent
  property color tempColor: Commons.Color.urgent
  property color warnColor: Commons.Color.urgent

  spacing: Style.space(10)

  readonly property color dim: Util.alpha(foreground, 0.58)
  readonly property var sys: snap ? snap.system : ({})
  readonly property var groups: Details.coreGroups(info ? info.cores : [])
  readonly property int threads: info ? info.cores.length : 0
  readonly property real usage: info && info.usage !== null ? info.usage : (sys.cpu_pct || 0)
  readonly property var temp: info && info.temp_c !== null ? info.temp_c : sys.temp_c
  readonly property bool hot: temp !== null && temp !== undefined && temp >= 90
  readonly property var topProcs: info ? info.top : []
  readonly property real cpuScale: Math.max(100, topProcs.length > 0 ? (topProcs[0].cpu_pct || 0) : 0)

  function t(key) { return strings ? strings.t(key) : key }
  function fmt(n, d) { return Commons.I18n.formatNumber(n, d) }
  function glyph(cp) { return String.fromCodePoint(cp) }
  function heatColor(c) { return c !== null && c !== undefined && c >= 90 ? warnColor : dim }

  readonly property string policyLine: {
    if (!info) return ""
    var p = info.policy
    var parts = []
    if (p.driver) parts.push(p.driver)
    if (p.governor) parts.push(p.governor)
    if (p.epp) parts.push(p.epp.replace(/_/g, " "))
    if (p.min_mhz !== null && p.max_mhz !== null)
      parts.push(strings.t("detail.cpu.range").arg(Details.ghz(p.min_mhz)).arg(Details.ghz(p.max_mhz)))
    return parts.join(" · ")
  }

  Grid {
    id: tiles
    width: parent.width
    columns: 2
    spacing: Style.space(8)
    readonly property real tileWidth: (width - spacing) / 2

    MetricTile {
      width: tiles.tileWidth
      label: view.t("metric.cpu")
      icon: view.glyph(0xF061A)
      value: Math.round(view.usage) + "%"
      detail: view.info && view.info.freq_mhz !== null ? view.strings.t("metric.freq").arg(Details.ghz(view.info.freq_mhz)) : ""
      series: Model.scale(view.snap ? view.snap.spark.cpu : [], 0, 100)
      lineColor: view.accent
      foreground: view.foreground
      fontFamily: view.fontFamily
    }

    MetricTile {
      width: tiles.tileWidth
      label: view.t("detail.cpu.package")
      icon: view.glyph(0xF050F)
      value: Model.temp(view.temp)
      valueColor: view.hot ? view.warnColor : view.foreground
      detail: view.info && view.info.throttled_pct !== null && view.info.throttled_pct >= 1
        ? view.strings.t("detail.cpu.throttledShort").arg(Details.pct(view.info.throttled_pct)) : (view.sys.power_profile || "")
      detailColor: view.info && view.info.throttled_pct !== null && view.info.throttled_pct >= 1 ? view.warnColor : view.dim
      series: Model.scale(view.snap ? view.snap.spark.temp : [], 30, 100)
      lineColor: view.tempColor
      foreground: view.foreground
      fontFamily: view.fontFamily
    }
  }

  Card {
    id: coresCard
    width: parent.width
    title: view.t("detail.cpu.cores")
    icon: view.glyph(0xF061A)
    meta: view.threads > 0 ? view.strings.t("detail.cpu.threads").arg(view.threads).arg(view.groups.length) : ""
    foreground: view.foreground
    fontFamily: view.fontFamily

    Item {
      id: chart
      width: parent.width
      readonly property int groupGap: Style.space(10)
      readonly property int barGap: Style.space(4)
      readonly property real barWidth: view.threads > 0
        ? Math.max(4, (width - (view.groups.length - 1) * groupGap - (view.threads - view.groups.length) * barGap) / view.threads)
        : 0
      readonly property int barHeight: Style.space(74)
      implicitHeight: view.threads > 0 ? groupRow.implicitHeight : loading.implicitHeight

      Text {
        id: loading
        visible: view.threads === 0
        width: parent.width
        horizontalAlignment: Text.AlignHCenter
        textFormat: Text.PlainText
        text: view.t("detail.loading")
        color: view.dim
        font.family: view.fontFamily
        font.pixelSize: Style.font.caption
      }

      Row {
        id: groupRow
        spacing: chart.groupGap

        Repeater {
          model: view.groups

          Column {
            id: group
            required property var modelData
            spacing: Style.space(5)

            Row {
              id: bars
              spacing: chart.barGap

              Repeater {
                model: group.modelData.cpus

                Column {
                  id: bar
                  required property var modelData
                  readonly property bool known: modelData.usage !== null
                  readonly property real level: known ? Math.max(0, Math.min(1, modelData.usage / 100)) : 0
                  readonly property color tint: known && modelData.usage >= 90 ? view.warnColor : view.accent
                  width: chart.barWidth
                  spacing: Style.space(3)

                  Text {
                    width: parent.width
                    horizontalAlignment: Text.AlignHCenter
                    textFormat: Text.PlainText
                    text: Details.pct(bar.modelData.usage)
                    color: bar.known && bar.modelData.usage >= 90 ? view.warnColor : view.foreground
                    font.family: view.fontFamily
                    font.pixelSize: Style.font.caption
                    font.bold: true
                  }

                  Rectangle {
                    width: parent.width
                    height: chart.barHeight
                    radius: Math.min(Style.space(5), width / 2)
                    color: Util.alpha(view.foreground, 0.06)

                    Rectangle {
                      anchors.left: parent.left
                      anchors.right: parent.right
                      anchors.bottom: parent.bottom
                      height: bar.level > 0 ? Math.max(radius * 2, parent.height * bar.level) : 0
                      radius: parent.radius
                      gradient: Gradient {
                        GradientStop { position: 0; color: Util.alpha(bar.tint, 0.95) }
                        GradientStop { position: 1; color: Util.alpha(bar.tint, 0.45) }
                      }
                      Behavior on height { NumberAnimation { duration: Style.duration(320); easing.type: Easing.OutCubic } }
                    }
                  }

                  Text {
                    width: parent.width
                    horizontalAlignment: Text.AlignHCenter
                    textFormat: Text.PlainText
                    text: Details.ghz(bar.modelData.freq_mhz)
                    color: view.dim
                    font.family: view.fontFamily
                    font.pixelSize: Style.font.caption
                  }
                }
              }
            }

            Rectangle {
              width: bars.width
              height: 1
              color: Util.alpha(view.foreground, 0.14)
            }

            Item {
              width: bars.width
              implicitHeight: coreLabel.implicitHeight

              Row {
                anchors.horizontalCenter: parent.horizontalCenter
                spacing: Style.space(5)

                Text {
                  id: coreLabel
                  textFormat: Text.PlainText
                  text: group.modelData.core !== null ? view.strings.t("detail.cpu.core").arg(group.modelData.core) : ""
                  color: view.dim
                  font.family: view.fontFamily
                  font.pixelSize: Style.font.caption
                }

                Text {
                  visible: group.modelData.temp_c !== null && group.modelData.temp_c !== undefined
                  textFormat: Text.PlainText
                  text: Model.temp(group.modelData.temp_c)
                  color: view.heatColor(group.modelData.temp_c)
                  font.family: view.fontFamily
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }
            }
          }
        }
      }
    }

    Text {
      width: parent.width
      visible: view.policyLine !== ""
      textFormat: Text.PlainText
      text: view.strings.t("detail.cpu.legend").arg(view.policyLine)
      color: view.dim
      font.family: view.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.Wrap
    }
  }

  Row {
    id: stats
    width: parent.width
    spacing: Style.space(8)
    readonly property real tileWidth: (width - spacing * 2) / 3

    StatTile {
      width: stats.tileWidth
      label: view.t("detail.cpu.throttled")
      icon: view.glyph(0xF0238)   // nf-md-fire
      iconColor: view.info && view.info.throttled_pct >= 1 ? view.warnColor : view.dim
      value: view.info ? Details.pct(view.info.throttled_pct) : "—"
      valueColor: view.info && view.info.throttled_pct >= 10 ? view.warnColor : view.foreground
      sub: view.info && view.info.throttle_per_s !== null ? view.strings.t("detail.cpu.events").arg(view.fmt(view.info.throttle_per_s, 0)) : view.t("detail.cpu.ofTime")
      foreground: view.foreground
      fontFamily: view.fontFamily
    }

    StatTile {
      width: stats.tileWidth
      label: view.t("detail.cpu.load")
      icon: view.glyph(0xF029A)   // nf-md-gauge
      value: view.info && view.info.load.load1 !== null ? view.fmt(view.info.load.load1, 1) : "—"
      valueColor: view.info && view.threads > 0 && view.info.load.load1 > view.threads ? view.warnColor : view.foreground
      sub: view.info && view.info.load.load5 !== null
        ? view.strings.t("detail.cpu.loadSub").arg(view.fmt(view.info.load.load5, 1)).arg(view.fmt(view.info.load.load15, 1)) : ""
      foreground: view.foreground
      fontFamily: view.fontFamily
    }

    StatTile {
      width: stats.tileWidth
      label: view.t("detail.cpu.tasks")
      icon: view.glyph(0xF0BB6)   // nf-md-run
      value: view.info && view.info.load.running !== null ? String(view.info.load.running) : "—"
      sub: view.info && view.info.load.tasks !== null ? view.strings.t("detail.cpu.tasksSub").arg(view.info.load.tasks) : ""
      foreground: view.foreground
      fontFamily: view.fontFamily
    }
  }

  Card {
    width: parent.width
    title: view.t("detail.cpu.top")
    icon: view.glyph(0xF0128)   // nf-md-chart_bar
    foreground: view.foreground
    fontFamily: view.fontFamily

    Text {
      visible: view.topProcs.length === 0
      width: parent.width
      textFormat: Text.PlainText
      text: view.t("detail.noProcs")
      color: view.dim
      font.family: view.fontFamily
      font.pixelSize: Style.font.caption
    }

    Repeater {
      model: view.topProcs
      ProcRow {
        required property var modelData
        width: parent ? parent.width : 0
        label: modelData.label
        value: Model.pct(modelData.cpu_pct)
        fraction: Model.fraction(modelData.cpu_pct, view.cpuScale)
        barColor: view.accent
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
    }
  }
}
