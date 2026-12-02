pragma ComponentBehavior: Bound

import QtQuick
import qs.Commons
import qs.Commons as Commons
import "../Details.js" as Details
import "../Model.js" as Model
import "."

// Memory detail: what RAM holds (apps, cache, free), swap and zram (how well
// zram compresses), memory pressure against systemd-oomd's kill line, and the
// apps using the most memory.
Column {
  id: view

  property var info: null              // normalized "memory" details, or null while loading
  property var snap: null
  property var service: null           // for the pressure sparkline
  property var strings: null
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family
  property color accent: Commons.Color.accent
  property color pressureColor: Commons.Color.accent
  property color warnColor: Commons.Color.urgent
  property color badColor: Commons.Color.urgent

  spacing: Style.space(10)

  readonly property color dim: Util.alpha(foreground, 0.58)
  readonly property var sys: snap ? snap.system : ({})
  readonly property real total: info && info.total ? info.total : 0
  readonly property real usedPct: total > 0 ? 100 * info.used / total : (sys.mem_pct || 0)
  readonly property var oomd: info ? info.oomd : null
  readonly property var topProcs: info ? info.top : []
  readonly property real memTotalMb: Math.max(1, total > 0 ? total / 1048576 : (sys.mem_total_gb || 1) * 1024)
  readonly property var plainSwaps: info ? info.swaps.filter(function(s) { return s.kind !== "zram" }) : []
  readonly property real pressure: info && info.psi.some10 !== null ? info.psi.some10 : (sys.psi_mem || 0)

  function t(key) { return strings ? strings.t(key) : key }
  function fmt(n, d) { return Commons.I18n.formatNumber(n, d) }
  function glyph(cp) { return String.fromCodePoint(cp) }
  function baseName(p) { var s = String(p || ""); var i = s.lastIndexOf("/"); return i >= 0 ? s.slice(i + 1) : s }
  function zramSwap(name) {
    if (!info) return null
    for (var i = 0; i < info.swaps.length; i++) if (info.swaps[i].name === "/dev/" + name) return info.swaps[i]
    return null
  }
  // How close a value is to its limit: calm, then warning, then danger.
  function riskColor(value, limit) {
    if (value === null || limit === null || limit <= 0) return pressureColor
    var r = value / limit
    return r >= 0.6 ? badColor : (r >= 0.25 ? warnColor : pressureColor)
  }

  Grid {
    id: tiles
    width: parent.width
    columns: 2
    spacing: Style.space(8)
    readonly property real tileWidth: (width - spacing) / 2

    MetricTile {
      width: tiles.tileWidth
      label: view.t("metric.memory")
      icon: view.glyph(0xF035B)
      value: Math.round(view.usedPct) + "%"
      detail: view.total > 0 ? view.strings.t("detail.mem.ofTotal").arg(Details.bytes(view.info.used)).arg(Details.bytes(view.total))
        : view.strings.t("metric.memValue").arg(view.fmt(view.sys.mem_used_gb || 0, 1)).arg(view.fmt(view.sys.mem_total_gb || 0, 0))
      series: Model.scale(view.snap ? view.snap.spark.mem : [], 0, 100)
      lineColor: view.accent
      foreground: view.foreground
      fontFamily: view.fontFamily
    }

    MetricTile {
      width: tiles.tileWidth
      label: view.t("detail.mem.pressure")
      icon: view.glyph(0xF029A)
      value: view.fmt(view.pressure, 1) + "%"
      detail: view.info && view.info.psi.full10 !== null ? view.strings.t("detail.mem.fullShort").arg(view.fmt(view.info.psi.full10, 1)) : ""
      series: Model.scale(view.service ? view.service.psiSpark : [], 0, 20)
      lineColor: view.pressureColor
      foreground: view.foreground
      fontFamily: view.fontFamily
    }
  }

  Card {
    width: parent.width
    title: view.t("detail.mem.ram")
    icon: view.glyph(0xF035B)
    meta: view.total > 0 ? Details.bytes(view.total) : ""
    foreground: view.foreground
    fontFamily: view.fontFamily

    // Stacked bar: apps, then cache and buffers, the rest is free.
    Item {
      id: stack
      width: parent.width
      implicitHeight: Style.space(12)
      readonly property real appsF: view.info ? Details.frac(view.info.apps, view.total) : 0
      readonly property real cacheF: view.info ? Details.frac(view.info.apps + view.info.cached + view.info.buffers, view.total) : 0

      Rectangle {
        anchors.fill: parent
        radius: height / 2
        color: Util.alpha(view.foreground, 0.07)
      }
      Rectangle {
        height: parent.height
        radius: height / 2
        width: Math.max(stack.cacheF > 0 ? height : 0, parent.width * stack.cacheF)
        color: Util.alpha(view.accent, 0.38)
        Behavior on width { NumberAnimation { duration: Style.duration(320); easing.type: Easing.OutCubic } }
      }
      Rectangle {
        height: parent.height
        radius: height / 2
        width: Math.max(stack.appsF > 0 ? height : 0, parent.width * stack.appsF)
        color: Util.alpha(view.accent, 0.9)
        Behavior on width { NumberAnimation { duration: Style.duration(320); easing.type: Easing.OutCubic } }
      }
    }

    Grid {
      id: legend
      width: parent.width
      columns: 2
      columnSpacing: Style.space(18)
      rowSpacing: Style.space(6)
      readonly property real cell: (width - columnSpacing) / 2

      LegendItem {
        width: legend.cell
        dot: true
        dotColor: Util.alpha(view.accent, 0.9)
        label: view.t("detail.mem.apps")
        value: view.info ? Details.bytes(view.info.apps) : "—"
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
      LegendItem {
        width: legend.cell
        label: view.t("detail.mem.available")
        value: view.info ? Details.bytes(view.info.available) : "—"
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
      LegendItem {
        width: legend.cell
        dot: true
        dotColor: Util.alpha(view.accent, 0.38)
        label: view.t("detail.mem.cached")
        value: view.info ? Details.bytes(view.info.cached + view.info.buffers) : "—"
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
      LegendItem {
        width: legend.cell
        label: view.t("detail.mem.shared")
        value: view.info ? Details.bytes(view.info.shared) : "—"
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
      LegendItem {
        width: legend.cell
        dot: true
        dotColor: Util.alpha(view.foreground, 0.07)
        label: view.t("detail.mem.free")
        value: view.info ? Details.bytes(view.info.free) : "—"
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
      LegendItem {
        width: legend.cell
        label: view.t("detail.mem.buffers")
        value: view.info ? Details.bytes(view.info.buffers) : "—"
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
    }
  }

  Card {
    width: parent.width
    title: view.t("detail.mem.swap")
    icon: view.glyph(0xF04E1)   // nf-md-swap_horizontal
    meta: view.info && view.info.swap.total ? view.strings.t("detail.mem.ofTotal").arg(Details.bytes(view.info.swap.used)).arg(Details.bytes(view.info.swap.total)) : ""
    foreground: view.foreground
    fontFamily: view.fontFamily

    Text {
      visible: !!view.info && view.info.zram.length === 0 && view.plainSwaps.length === 0
      width: parent.width
      textFormat: Text.PlainText
      text: view.t("detail.mem.noSwap")
      color: view.dim
      font.family: view.fontFamily
      font.pixelSize: Style.font.caption
    }

    Repeater {
      model: view.info ? view.info.zram : []

      Column {
        id: zram
        required property var modelData
        readonly property var swapRow: view.zramSwap(modelData.name)
        width: parent ? parent.width : 0
        spacing: Style.space(5)

        Item {
          width: parent.width
          implicitHeight: zramTitle.implicitHeight

          Text {
            id: zramTitle
            anchors.left: parent.left
            textFormat: Text.PlainText
            text: zram.modelData.algorithm ? view.strings.t("detail.mem.zramTitle").arg(zram.modelData.name).arg(zram.modelData.algorithm) : zram.modelData.name
            color: view.foreground
            font.family: view.fontFamily
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            anchors.right: parent.right
            anchors.baseline: zramTitle.baseline
            textFormat: Text.PlainText
            text: zram.modelData.ratio !== null ? view.strings.t("detail.mem.ratio").arg(view.fmt(zram.modelData.ratio, 1)) : ""
            color: view.accent
            font.family: view.fontFamily
            font.pixelSize: Style.font.caption
            font.bold: true
          }
        }

        Meter {
          width: parent.width
          fraction: Details.frac(zram.modelData.orig, zram.modelData.disksize)
          barColor: view.accent
          foreground: view.foreground
        }

        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: view.strings.t("detail.mem.zramBody").arg(Details.bytes(zram.modelData.orig)).arg(Details.bytes(zram.modelData.compr))
            .arg(Details.bytes(zram.modelData.mem_used)).arg(Details.bytes(zram.modelData.disksize))
          color: view.dim
          font.family: view.fontFamily
          font.pixelSize: Style.font.caption
          wrapMode: Text.Wrap
        }
      }
    }

    Repeater {
      model: view.plainSwaps

      Column {
        id: swapItem
        required property var modelData
        width: parent ? parent.width : 0
        spacing: Style.space(5)

        Item {
          width: parent.width
          implicitHeight: swapTitle.implicitHeight

          Text {
            id: swapTitle
            anchors.left: parent.left
            anchors.right: swapValue.left
            anchors.rightMargin: Style.space(8)
            textFormat: Text.PlainText
            text: view.strings.t(swapItem.modelData.kind === "file" ? "detail.mem.swapFile" : "detail.mem.swapPartition").arg(swapItem.modelData.name)
            color: view.foreground
            font.family: view.fontFamily
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideMiddle
          }

          Text {
            id: swapValue
            anchors.right: parent.right
            anchors.baseline: swapTitle.baseline
            textFormat: Text.PlainText
            text: view.strings.t("detail.mem.ofTotal").arg(Details.bytes(swapItem.modelData.used)).arg(Details.bytes(swapItem.modelData.size))
            color: Util.alpha(view.foreground, 0.65)
            font.family: view.fontFamily
            font.pixelSize: Style.font.caption
          }
        }

        Meter {
          width: parent.width
          fraction: Details.frac(swapItem.modelData.used, swapItem.modelData.size)
          barColor: view.accent
          foreground: view.foreground
        }
      }
    }
  }

  Card {
    width: parent.width
    visible: !!view.oomd
    title: view.t("detail.mem.oomd")
    icon: view.glyph(0xF068C)   // nf-md-skull
    meta: view.oomd ? (view.oomd.running ? view.t("detail.mem.oomdOn") : view.t("detail.mem.oomdOff")) : ""
    foreground: view.foreground
    fontFamily: view.fontFamily

    Column {
      width: parent.width
      spacing: Style.space(5)

      Item {
        width: parent.width
        implicitHeight: psiTitle.implicitHeight

        Text {
          id: psiTitle
          anchors.left: parent.left
          textFormat: Text.PlainText
          text: view.t("detail.mem.stall")
          color: view.foreground
          font.family: view.fontFamily
          font.pixelSize: Style.font.bodySmall
        }

        Text {
          anchors.right: parent.right
          anchors.baseline: psiTitle.baseline
          textFormat: Text.PlainText
          text: view.oomd ? view.strings.t("detail.mem.vsLimit").arg(Details.pct1(view.oomd.pressure_full10)).arg(Details.pct(view.oomd.limit_pct)) : ""
          color: view.riskColor(view.oomd ? view.oomd.pressure_full10 : null, view.oomd ? view.oomd.limit_pct : null)
          font.family: view.fontFamily
          font.pixelSize: Style.font.caption
          font.bold: true
        }
      }

      Meter {
        width: parent.width
        fraction: view.oomd && view.oomd.pressure_full10 !== null ? view.oomd.pressure_full10 / 100 : 0
        marker: view.oomd && view.oomd.limit_pct !== null ? view.oomd.limit_pct / 100 : -1
        barColor: view.riskColor(view.oomd ? view.oomd.pressure_full10 : null, view.oomd ? view.oomd.limit_pct : null)
        markerColor: view.badColor
        foreground: view.foreground
      }
    }

    Column {
      width: parent.width
      spacing: Style.space(5)
      visible: !!view.oomd && view.oomd.swap_used_pct !== null

      Item {
        width: parent.width
        implicitHeight: swapLimitTitle.implicitHeight

        Text {
          id: swapLimitTitle
          anchors.left: parent.left
          textFormat: Text.PlainText
          text: view.t("detail.mem.swapUse")
          color: view.foreground
          font.family: view.fontFamily
          font.pixelSize: Style.font.bodySmall
        }

        Text {
          anchors.right: parent.right
          anchors.baseline: swapLimitTitle.baseline
          textFormat: Text.PlainText
          text: view.oomd ? view.strings.t("detail.mem.vsLimit").arg(Details.pct(view.oomd.swap_used_pct)).arg(Details.pct(view.oomd.swap_limit_pct)) : ""
          color: view.riskColor(view.oomd ? view.oomd.swap_used_pct : null, view.oomd ? view.oomd.swap_limit_pct : null)
          font.family: view.fontFamily
          font.pixelSize: Style.font.caption
          font.bold: true
        }
      }

      Meter {
        width: parent.width
        fraction: view.oomd && view.oomd.swap_used_pct !== null ? view.oomd.swap_used_pct / 100 : 0
        marker: view.oomd && view.oomd.swap_limit_pct !== null ? view.oomd.swap_limit_pct / 100 : -1
        barColor: view.riskColor(view.oomd ? view.oomd.swap_used_pct : null, view.oomd ? view.oomd.swap_limit_pct : null)
        markerColor: view.badColor
        foreground: view.foreground
      }
    }

    Text {
      width: parent.width
      textFormat: Text.PlainText
      text: !view.oomd ? "" : (view.oomd.running
        ? view.strings.t("detail.mem.oomdBody").arg(Details.pct(view.oomd.limit_pct)).arg(view.fmt(view.oomd.duration_s || 0, 0))
            .arg(view.oomd.headroom_pct !== null ? view.fmt(Math.max(0, view.oomd.headroom_pct), 0) : "—")
        : view.t("detail.mem.oomdOffBody"))
      color: view.dim
      font.family: view.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.Wrap
    }
  }

  Card {
    width: parent.width
    title: view.t("detail.mem.top")
    icon: view.glyph(0xF0128)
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
        value: Model.mb(modelData.rss_mb)
        fraction: Model.fraction(modelData.rss_mb, view.memTotalMb)
        barColor: view.accent
        foreground: view.foreground
        fontFamily: view.fontFamily
      }
    }
  }
}
