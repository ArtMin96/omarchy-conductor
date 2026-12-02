pragma ComponentBehavior: Bound

import QtQuick
import qs.Commons
import qs.Commons as Commons
import "../Details.js" as Details
import "../Model.js" as Model
import "."

// GPU detail: how busy the GPU is and at what clock (the last minute, kept
// only while this view is open), idle (RC6) share, busy per engine and the
// apps using the GPU. Per-app numbers come from DRM fdinfo, which only shows
// the user's own processes; a source that can't be read reads "n/a".
Column {
  id: view

  property var info: null              // normalized "gpu" details, or null while loading
  property var busySeries: []
  property var clockSeries: []
  property var strings: null
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family
  property color accent: Commons.Color.accent
  property color clockColor: Commons.Color.accent
  property color warnColor: Commons.Color.urgent

  spacing: Style.space(10)

  readonly property color dim: Util.alpha(foreground, 0.58)
  readonly property bool loaded: !!info
  readonly property bool available: loaded && info.available
  readonly property var freq: available ? info.freq : ({})
  readonly property real clockMax: available && (freq.max || freq.boost) ? (freq.max || freq.boost) : 1
  readonly property var procs: available ? info.procs : []
  readonly property string na: t("detail.na")

  function t(key) { return strings ? strings.t(key) : key }
  function fmt(n, d) { return Commons.I18n.formatNumber(n, d) }
  function glyph(cp) { return String.fromCodePoint(cp) }
  function orNa(ok, s) { return ok ? s : na }
  function engineLabel(name) {
    var k = Details.engineKey(name)
    return k ? t("detail.gpu.engine." + k) : name
  }
  function scaled(series, max) {
    var out = []
    for (var i = 0; i < series.length; i++) out.push(Details.frac(series[i], max))
    return out
  }

  Text {
    visible: view.loaded && !view.available
    width: parent.width
    horizontalAlignment: Text.AlignHCenter
    textFormat: Text.PlainText
    text: view.t("detail.gpu.none")
    color: view.dim
    font.family: view.fontFamily
    font.pixelSize: Style.font.caption
  }

  Grid {
    id: tiles
    visible: !view.loaded || view.available
    width: parent.width
    columns: 2
    spacing: Style.space(8)
    readonly property real tileWidth: (width - spacing) / 2

    MetricTile {
      width: tiles.tileWidth
      label: view.t("detail.gpu.busy")
      icon: view.glyph(0xF08AE)   // nf-md-expansion_card
      value: view.available && view.info.sources.fdinfo ? Details.pct(view.info.busy_pct) : (view.loaded ? view.na : "—")
      detail: view.available && view.info.name ? view.info.name.replace(/^Intel /, "") : ""
      series: view.scaled(view.busySeries, 100)
      lineColor: view.accent
      foreground: view.foreground
      fontFamily: view.fontFamily
    }

    MetricTile {
      width: tiles.tileWidth
      label: view.t("detail.gpu.clock")
      icon: view.glyph(0xF04C5)   // nf-md-speedometer
      value: view.available && view.info.sources.freq ? Details.mhz(view.freq.act) : (view.loaded ? view.na : "—")
      detail: view.available && view.freq.max ? view.strings.t("detail.gpu.ofMax").arg(view.freq.max) : ""
      series: view.scaled(view.clockSeries, view.clockMax)
      lineColor: view.clockColor
      foreground: view.foreground
      fontFamily: view.fontFamily
    }
  }

  Row {
    id: stats
    visible: view.available
    width: parent.width
    spacing: Style.space(8)
    readonly property real tileWidth: (width - spacing * 2) / 3

    StatTile {
      width: stats.tileWidth
      label: view.t("detail.gpu.idle")
      icon: view.glyph(0xF0904)   // nf-md-sleep
      value: view.available ? view.orNa(view.info.sources.rc6, Details.pct(view.info.rc6_pct)) : "—"
      sub: view.t("detail.gpu.idleSub")
      foreground: view.foreground
      fontFamily: view.fontFamily
    }

    StatTile {
      width: stats.tileWidth
      label: view.t("detail.gpu.requested")
      icon: view.glyph(0xF0E1B)   // nf-md-arrow_up_bold_circle_outline
      value: view.available ? view.orNa(view.info.sources.freq && view.freq.cur !== null, Details.mhz(view.freq.cur)) : "—"
      sub: view.available && view.freq.min !== null && view.freq.max !== null
        ? view.strings.t("detail.gpu.range").arg(view.freq.min).arg(view.freq.boost || view.freq.max) : ""
      foreground: view.foreground
      fontFamily: view.fontFamily
    }

    StatTile {
      width: stats.tileWidth
      label: view.t("detail.gpu.clients")
      icon: view.glyph(0xF0614)   // nf-md-application_outline
      value: view.available ? view.orNa(view.info.sources.fdinfo, String(view.procs.length)) : "—"
      sub: view.available && view.info.clients !== null ? view.strings.t("detail.gpu.contexts").arg(view.info.clients) : ""
      foreground: view.foreground
      fontFamily: view.fontFamily
    }
  }

  Card {
    width: parent.width
    visible: view.available
    title: view.t("detail.gpu.engines")
    icon: view.glyph(0xF0328)   // nf-md-layers
    meta: view.available ? (view.info.driver + (view.info.card ? " · " + view.info.card : "")) : ""
    foreground: view.foreground
    fontFamily: view.fontFamily

    Text {
      visible: view.available && view.info.engines.length === 0
      width: parent.width
      textFormat: Text.PlainText
      text: view.t("detail.gpu.noEngines")
      color: view.dim
      font.family: view.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.Wrap
    }

    Repeater {
      model: view.available ? view.info.engines : []
      ProcRow {
        required property var modelData
        width: parent ? parent.width : 0
        label: view.engineLabel(modelData.name)
        value: Details.pct(modelData.busy_pct)
        fraction: Details.frac(modelData.busy_pct, 100)
        barColor: modelData.busy_pct >= 90 ? view.warnColor : view.accent
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
    }
  }

  Card {
    width: parent.width
    visible: view.available
    title: view.t("detail.gpu.top")
    icon: view.glyph(0xF0128)
    foreground: view.foreground
    fontFamily: view.fontFamily

    Text {
      visible: view.procs.length === 0
      width: parent.width
      textFormat: Text.PlainText
      text: view.available && !view.info.sources.fdinfo ? view.t("detail.gpu.noFdinfo") : view.t("detail.noProcs")
      color: view.dim
      font.family: view.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.Wrap
    }

    Repeater {
      model: view.procs
      ProcRow {
        required property var modelData
        width: parent ? parent.width : 0
        label: modelData.label
        value: modelData.mem_mb !== null && modelData.mem_mb >= 1
          ? Details.pct(modelData.busy_pct) + " · " + Details.mb(modelData.mem_mb) : Details.pct(modelData.busy_pct)
        fraction: Details.frac(modelData.busy_pct, 100)
        barColor: view.accent
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
    }

    Text {
      width: parent.width
      textFormat: Text.PlainText
      text: view.t("detail.gpu.footnote")
      color: Util.alpha(view.foreground, 0.45)
      font.family: view.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.Wrap
    }
  }
}
