pragma ComponentBehavior: Bound

import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "../Model.js" as Model
import "."

// Everything inside the Conductor popup. It only renders the service's state
// and forwards clicks as service actions; it owns no processes or timers.
//
// The three modes lead with different things, so the panel says what each
// one does by what it shows first:
//   Monitor - live metrics, top processes, incidents and history.
//   Advise  - recommendations ("would do" changes and advisor tips) to apply.
//   Active  - what Conductor changed on its own, with Undo, and today's count.
Column {
  id: root

  property var service: null
  property var strings: null
  property var snap: Model.emptyState()     // the displayed state
  property double now: Date.now()
  property color foreground: Commons.Color.foreground
  property string fontFamily: Style.font.family
  property color goodColor: Commons.Color.accent
  property color warnColor: Commons.Color.urgent
  property color badColor: Commons.Color.urgent
  property color monitorColor: Commons.Color.accent
  property color adviseColor: Commons.Color.accent

  // Initial state of the collapsible Features card.
  property bool featuresOpen: false

  // A detail view (CPU cores, memory, GPU) shown instead of the mode's
  // content; "" is the overview. panelOpen stops its polling while closed.
  property string detail: ""
  property bool panelOpen: true
  readonly property color gpuColor: service ? service.hue(["cyan", "teal"], monitorColor) : monitorColor
  function openDetail(kind) { detail = kind }
  function closeDetail() { if (detail === "") return false; detail = ""; return true }

  signal historyRequested()

  spacing: Style.space(12)

  // ------------------------------------------------------------- derived

  readonly property bool online: !!service && service.online
  readonly property bool installed: !service || !service.probed || service.installed
  readonly property bool masterOn: !!service && service.masterOn
  readonly property bool busy: !!service && service.busy
  readonly property string mode: service ? service.mode : "monitor"
  readonly property string tone: service ? service.tone : "offline"
  readonly property string view: !online ? "offline" : (!masterOn ? "off" : mode)
  readonly property color dim: Util.alpha(foreground, 0.58)
  readonly property color modeColor: modeColorOf(mode)

  // "Would do" suggestions come from the governing features (advise mode
  // only); everything else is an advisor tip.
  readonly property var wouldDo: snap.suggestions.filter(function(s) { return isGoverning(s.module) })
  readonly property var tips: snap.suggestions.filter(function(s) { return !isGoverning(s.module) })
  readonly property var recommendations: wouldDo.concat(tips)
  readonly property var actionsToday: service ? service.actionsToday : null

  function isGoverning(m) { return Model.validModule(m) && ["recorder", "advisor", "exit_watch"].indexOf(m) < 0 }
  function t(key) { return strings ? strings.t(key) : key }
  function tn(key, n) { return strings ? strings.tn(key, n) : key }
  function glyph(cp) { return String.fromCodePoint(cp) }

  function modeColorOf(m) {
    if (m === "advise") return adviseColor
    if (m === "active") return goodColor
    return monitorColor
  }

  function toneColor(tn) {
    if (tn === "offline" || tn === "off") return Util.alpha(foreground, 0.45)
    if (tn === "critical") return badColor
    if (tn === "intervening" || tn === "chronic") return warnColor
    return modeColorOf(tn)
  }

  function pillText() {
    if (tone === "intervening") return mode === "active" ? t("pill.acting") : t("pill.applied")
    return t("pill." + tone)
  }

  function severityColor(sev) {
    if (sev === "critical") return badColor
    if (sev === "warning") return warnColor
    return adviseColor
  }

  function severityIcon(sev) {
    if (sev === "critical") return glyph(0xF0028)   // nf-md-alert_circle
    if (sev === "warning") return glyph(0xF002A)    // nf-md-alert_outline
    return glyph(0xF0335)                            // nf-md-lightbulb_on_outline
  }

  readonly property var moduleIcons: ({
    recorder: 0xF044A, advisor: 0xF0335, focus_boost: 0xF14DE, background_tamer: 0xF04B2,
    thermal_guard: 0xF050F, memory_guard: 0xF035B, exit_watch: 0xF0343, scheduler: 0xF062E
  })
  function moduleIcon(m) { return glyph(moduleIcons[m] || 0xF0493) }
  function moduleLabel(m) { return t("module." + m) }

  function suggestionSource(s) {
    return isGoverning(s.module) ? strings.t("source.wouldDo").arg(moduleLabel(s.module)) : t("source.advisor")
  }

  function featureStatus(name) {
    var info = service ? service.moduleInfo(name) : null
    if (!info || !info.enabled || !info.text) return ""
    return info.active ? strings.t("feature.active").arg(info.text) : info.text
  }

  function incidentPeak(incident) {
    return incident.kind === "thermal" ? Model.temp(incident.peak) : Model.pct(incident.peak)
  }

  function fmt(n, d) { return Commons.I18n.formatNumber(n, d) }

  readonly property var sys: snap.system
  readonly property real psiMax: Math.max(sys.psi_cpu, sys.psi_mem, sys.psi_io)
  readonly property real cpuScale: Math.max(100, snap.top.length > 0 ? snap.top[0].cpu_pct : 0)
  readonly property real memTotalMb: Math.max(1, sys.mem_total_gb * 1024)

  readonly property var enabledFeatures: {
    var n = 0
    for (var i = 0; i < Model.MODULES.length; i++)
      if (service && service.moduleEnabled(Model.MODULES[i])) n++
    return n
  }

  readonly property int restrictiveCount: snap.interventions.filter(function(i) { return i.module !== "focus_boost" }).length

  readonly property var tallyRows: {
    var by = actionsToday ? actionsToday.by_module : {}
    var out = []
    for (var k in by) out.push({ module: k, count: by[k] })
    out.sort(function(a, b) { return b.count - a.count })
    return out
  }

  // ------------------------------------------------------------- header

  Item {
    width: parent.width
    implicitHeight: Math.max(heroIcon.height, heroText.implicitHeight, master.implicitHeight)

    Rectangle {
      id: heroIcon
      anchors.left: parent.left
      anchors.verticalCenter: parent.verticalCenter
      width: Style.space(40)
      height: width
      radius: width / 2
      color: Util.alpha(root.toneColor(root.tone), 0.16)
      border.width: 1
      border.color: Util.alpha(root.toneColor(root.tone), 0.35)
      Behavior on color { ColorAnimation { duration: Style.duration(220) } }

      Text {
        anchors.centerIn: parent
        textFormat: Text.PlainText
        text: root.glyph(0xF04C5)   // nf-md-speedometer
        color: root.toneColor(root.tone)
        font.family: root.fontFamily
        font.pixelSize: Style.font.heading + Style.space(2)
        Behavior on color { ColorAnimation { duration: Style.duration(220) } }
      }
    }

    Column {
      id: heroText
      anchors.left: heroIcon.right
      anchors.leftMargin: Style.space(12)
      anchors.right: master.left
      anchors.rightMargin: Style.space(8)
      anchors.verticalCenter: parent.verticalCenter
      spacing: Style.space(4)

      Text {
        textFormat: Text.PlainText
        text: root.t("title")
        color: root.foreground
        font.family: root.fontFamily
        font.pixelSize: Style.font.heading
        font.bold: true
      }

      Rectangle {
        id: pill
        readonly property color tint: root.toneColor(root.tone)
        height: pillRow.implicitHeight + Style.space(4)
        width: pillRow.implicitWidth + Style.space(16)
        radius: height / 2
        color: Util.alpha(tint, 0.14)
        border.width: 1
        border.color: Util.alpha(tint, 0.32)
        Behavior on color { ColorAnimation { duration: Style.duration(220) } }

        Row {
          id: pillRow
          anchors.centerIn: parent
          spacing: Style.space(6)

          Rectangle {
            anchors.verticalCenter: parent.verticalCenter
            width: Style.space(6)
            height: width
            radius: width / 2
            color: pill.tint
          }

          Text {
            anchors.verticalCenter: parent.verticalCenter
            textFormat: Text.PlainText
            text: root.pillText()
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            font.bold: true
          }
        }
      }
    }

    ToggleSwitch {
      id: master
      anchors.right: parent.right
      anchors.verticalCenter: parent.verticalCenter
      visible: root.online
      checked: root.masterOn
      busy: root.busy
      rounded: true
      foreground: root.foreground
      accent: root.modeColor
      onToggled: if (root.service) root.service.setMaster(!root.masterOn)

      PanelToolTip {
        visible: master.containsMouse
        text: root.masterOn ? root.t("master.turnOff") : root.t("master.turnOn")
        fontFamily: root.fontFamily
      }
    }
  }

  // ------------------------------------------------------------- error

  Card {
    width: parent.width
    visible: !!root.service && root.service.lastError !== ""
    prominent: true
    accent: root.badColor
    padding: Style.space(10)
    foreground: root.foreground
    fontFamily: root.fontFamily

    Item {
      width: parent.width
      implicitHeight: Math.max(errText.implicitHeight, errClose.implicitHeight)

      Text {
        id: errText
        anchors.left: parent.left
        anchors.right: errClose.left
        anchors.rightMargin: Style.space(8)
        anchors.verticalCenter: parent.verticalCenter
        textFormat: Text.PlainText
        text: root.strings ? root.strings.t("error.title").arg(root.service ? root.service.lastError : "") : ""
        color: root.foreground
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.Wrap
        maximumLineCount: 3
        elide: Text.ElideRight
      }

      ActionButton {
        id: errClose
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        kind: "ghost"
        compact: true
        icon: root.glyph(0xF0156)   // nf-md-close
        tooltip: root.t("action.dismiss")
        foreground: root.foreground
        fontFamily: root.fontFamily
        onClicked: root.service.clearError()
      }
    }
  }

  // ------------------------------------------------------------- chronic heat

  Card {
    width: parent.width
    visible: root.view !== "offline" && root.view !== "off" && root.snap.heat.state === "chronic"
    prominent: true
    accent: root.warnColor
    padding: Style.space(10)
    foreground: root.foreground
    fontFamily: root.fontFamily

    Item {
      width: parent.width
      implicitHeight: Math.max(heatIcon.implicitHeight, heatText.implicitHeight)

      Text {
        id: heatIcon
        anchors.left: parent.left
        anchors.top: parent.top
        textFormat: Text.PlainText
        text: root.glyph(0xF0238)   // nf-md-fire
        color: root.warnColor
        font.family: root.fontFamily
        font.pixelSize: Style.font.heading
      }

      Column {
        id: heatText
        anchors.left: heatIcon.right
        anchors.leftMargin: Style.space(10)
        anchors.right: parent.right
        spacing: Style.space(2)

        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: root.t("heat.title")
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          font.bold: true
        }

        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: root.t("heat.body")
          color: Util.alpha(root.foreground, 0.66)
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          wrapMode: Text.Wrap
        }
      }
    }
  }

  // ------------------------------------------------------------- offline / off

  Card {
    width: parent.width
    visible: root.view === "offline"
    foreground: root.foreground
    fontFamily: root.fontFamily
    padding: Style.space(18)

    EmptyState {
      width: parent.width
      icon: root.installed ? root.glyph(0xF0425) : root.glyph(0xF0026)   // power / alert
      iconColor: root.dim
      title: root.installed ? root.t("offline.title") : root.t("missing.title")
      body: root.installed ? root.t("offline.body") : root.t("missing.body")
      foreground: root.foreground
      fontFamily: root.fontFamily
    }

    Item {
      visible: root.installed
      width: parent.width
      implicitHeight: startButton.implicitHeight

      ActionButton {
        id: startButton
        anchors.horizontalCenter: parent.horizontalCenter
        kind: "primary"
        tone: root.goodColor
        icon: root.glyph(0xF040A)   // nf-md-play
        text: root.service && root.service.starting ? root.t("action.starting") : root.t("action.start")
        enabled: !!root.service && !root.service.starting
        foreground: root.foreground
        fontFamily: root.fontFamily
        onClicked: root.service.startDaemon()
      }
    }
  }

  Card {
    width: parent.width
    visible: root.view === "off"
    foreground: root.foreground
    fontFamily: root.fontFamily
    padding: Style.space(18)

    EmptyState {
      width: parent.width
      icon: root.glyph(0xF0425)   // nf-md-power
      iconColor: root.dim
      title: root.t("off.title")
      body: root.t("off.body")
      foreground: root.foreground
      fontFamily: root.fontFamily
    }

    Item {
      width: parent.width
      implicitHeight: onButton.implicitHeight

      ActionButton {
        id: onButton
        anchors.horizontalCenter: parent.horizontalCenter
        kind: "primary"
        tone: root.modeColor
        icon: root.glyph(0xF0425)
        text: root.t("master.turnOn")
        enabled: !root.busy
        foreground: root.foreground
        fontFamily: root.fontFamily
        onClicked: root.service.setMaster(true)
      }
    }
  }

  // ------------------------------------------------------------- mode

  Column {
    width: parent.width
    visible: root.view !== "offline" && root.view !== "off" && root.detail === ""
    spacing: Style.space(7)

    Segmented {
      width: parent.width
      value: root.mode
      enabled: root.masterOn
      foreground: root.foreground
      fontFamily: root.fontFamily
      options: [
        { value: "monitor", label: root.t("mode.monitor"), icon: root.glyph(0xF06D0), color: root.monitorColor },
        { value: "advise", label: root.t("mode.advise"), icon: root.glyph(0xF0335), color: root.adviseColor },
        { value: "active", label: root.t("mode.active"), icon: root.glyph(0xF0565), color: root.goodColor }
      ]
      onPicked: function(value) { if (root.service) root.service.setMode(value) }
    }

    Text {
      width: parent.width
      horizontalAlignment: Text.AlignHCenter
      textFormat: Text.PlainText
      text: root.t("mode.hint." + root.mode)
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.Wrap
    }
  }

  // ------------------------------------------------------------- per-mode views

  // MONITOR: metrics first, big.
  ModeView {
    shown: root.view === "monitor" && root.detail === ""

    Grid {
      id: bigTiles
      width: parent.width
      columns: 2
      spacing: Style.space(8)
      readonly property real tileWidth: (width - spacing) / 2

      MetricTile {
        width: bigTiles.tileWidth
        clickable: true
        onClicked: root.openDetail("cpu")
        label: root.t("metric.cpu")
        icon: root.glyph(0xF061A)
        value: Model.pct(root.sys.cpu_pct)
        detail: root.sys.freq_mhz > 0 ? root.strings.t("metric.freq").arg(root.fmt(root.sys.freq_mhz / 1000, 1)) : ""
        series: Model.scale(root.snap.spark.cpu, 0, 100)
        lineColor: root.monitorColor
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      MetricTile {
        width: bigTiles.tileWidth
        clickable: true
        onClicked: root.openDetail("memory")
        label: root.t("metric.memory")
        icon: root.glyph(0xF035B)
        value: Model.pct(root.sys.mem_pct)
        detail: root.strings.t("metric.memValue").arg(root.fmt(root.sys.mem_used_gb, 1)).arg(root.fmt(root.sys.mem_total_gb, 0))
        series: Model.scale(root.snap.spark.mem, 0, 100)
        lineColor: root.adviseColor
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      MetricTile {
        width: bigTiles.tileWidth
        clickable: true
        onClicked: root.openDetail("cpu")
        label: root.t("metric.temp")
        icon: root.glyph(0xF050F)
        value: Model.temp(root.sys.temp_c)
        valueColor: root.sys.temp_c !== null && root.sys.temp_c >= 90 ? root.warnColor : root.foreground
        detail: root.sys.throttling ? root.t("metric.throttling") : root.sys.power_profile
        detailColor: root.sys.throttling ? root.warnColor : root.dim
        series: Model.scale(root.snap.spark.temp, 30, 100)
        lineColor: root.warnColor
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      MetricTile {
        width: bigTiles.tileWidth
        clickable: true
        onClicked: root.openDetail("memory")
        label: root.t("metric.pressureShort")
        icon: root.glyph(0xF029A)
        value: root.fmt(root.psiMax, 1) + "%"
        detail: root.strings.t("metric.swap").arg(root.fmt(root.sys.swap_used_gb, 1))
        series: Model.scale(root.service ? root.service.psiSpark : [], 0, 20)
        lineColor: root.goodColor
        foreground: root.foreground
        fontFamily: root.fontFamily
      }
    }

    Text {
      width: parent.width
      textFormat: Text.PlainText
      text: root.strings.t("metric.pressure")
        .arg(root.fmt(root.sys.psi_cpu, 1)).arg(root.fmt(root.sys.psi_mem, 1)).arg(root.fmt(root.sys.psi_io, 1))
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
      horizontalAlignment: Text.AlignHCenter
    }

    LinkTile {
      width: parent.width
      label: root.t("detail.tab.gpu")
      icon: root.glyph(0xF08AE)   // nf-md-expansion_card
      hint: root.t("detail.gpu.link")
      lineColor: root.gpuColor
      foreground: root.foreground
      fontFamily: root.fontFamily
      onClicked: root.openDetail("gpu")
    }

    TopProcesses { width: parent.width }

    Card {
      width: parent.width
      title: root.t("section.incidents")
      icon: root.glyph(0xF02DA)   // nf-md-history
      foreground: root.foreground
      fontFamily: root.fontFamily

      EmptyState {
        width: parent.width
        visible: root.snap.incidents.length === 0
        icon: root.glyph(0xF05E1)   // nf-md-check_circle_outline
        iconColor: root.goodColor
        title: root.t("empty.incidents")
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      Repeater {
        model: root.snap.incidents
        ListItem {
          required property var modelData
          width: parent ? parent.width : 0
          icon: root.glyph(modelData.kind === "thermal" ? 0xF050F : (modelData.kind === "memory" ? 0xF035B : (modelData.kind === "io" ? 0xF02CA : 0xF061A)))
          iconColor: modelData.end === null && !modelData.chronic ? root.badColor : (modelData.chronic ? root.warnColor : root.dim)
          title: root.strings.t("incident.title").arg(root.t("incident." + modelData.kind)).arg(modelData.culprit)
          subtitle: root.strings.t("incident.peak").arg(root.incidentPeak(modelData))
          meta: modelData.end === null ? root.t("incident.ongoing") : Model.ago(modelData.start, root.now)
          foreground: root.foreground
          fontFamily: root.fontFamily
        }
      }

      Item {
        width: parent.width
        implicitHeight: historyButton.implicitHeight

        ActionButton {
          id: historyButton
          anchors.right: parent.right
          compact: true
          icon: root.glyph(0xF02DA)
          text: root.t("action.history")
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.historyRequested()
        }
      }
    }

    // Advisor tips exist in every mode; Monitor only points at them.
    Card {
      width: parent.width
      visible: root.tips.length > 0
      prominent: true
      accent: root.adviseColor
      padding: Style.space(10)
      foreground: root.foreground
      fontFamily: root.fontFamily

      Item {
        width: parent.width
        implicitHeight: Math.max(tipText.implicitHeight, tipButton.implicitHeight)

        Text {
          id: tipText
          anchors.left: parent.left
          anchors.right: tipButton.left
          anchors.rightMargin: Style.space(8)
          anchors.verticalCenter: parent.verticalCenter
          textFormat: Text.PlainText
          text: root.strings.tn("monitor.tips", root.tips.length).arg(root.tips.length)
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.Wrap
        }

        ActionButton {
          id: tipButton
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          compact: true
          text: root.t("monitor.review")
          enabled: !root.busy
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.service.setMode("advise")
        }
      }
    }
  }

  // ADVISE: the recommendations lead.
  ModeView {
    shown: root.view === "advise" && root.detail === ""

    Card {
      width: parent.width
      title: root.t("section.recommendations")
      icon: root.glyph(0xF0335)
      badge: root.recommendations.length
      prominent: true
      accent: root.adviseColor
      foreground: root.foreground
      fontFamily: root.fontFamily

      EmptyState {
        width: parent.width
        visible: root.recommendations.length === 0
        icon: root.glyph(0xF05E1)
        iconColor: root.adviseColor
        title: root.t("empty.recommendations")
        body: root.t("empty.recommendationsBody")
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      Repeater {
        model: root.recommendations
        SuggestionItem {
          required property var modelData
          width: parent ? parent.width : 0
          title: modelData.title
          body: modelData.body
          source: root.suggestionSource(modelData)
          icon: root.severityIcon(modelData.severity)
          severityColor: root.severityColor(modelData.severity)
          tone: root.adviseColor
          applyText: modelData.hasAction ? (modelData.actionLabel || root.t("action.apply")) : ""
          dismissText: modelData.id !== "" ? root.t("action.dismiss") : ""
          actionsEnabled: !root.busy
          foreground: root.foreground
          fontFamily: root.fontFamily
          onApplyClicked: root.service.applySuggestion(modelData.id)
          onDismissClicked: root.service.dismissSuggestion(modelData.id)
        }
      }
    }

    Interventions {
      width: parent.width
      visible: root.snap.interventions.length > 0
      title: root.t("section.applied")
    }

    CompactTiles { width: parent.width }

    TopProcesses { width: parent.width; collapsible: true; expanded: false }
  }

  // ACTIVE: what Conductor did on its own.
  ModeView {
    shown: root.view === "active" && root.detail === ""

    Card {
      width: parent.width
      prominent: true
      accent: root.goodColor
      foreground: root.foreground
      fontFamily: root.fontFamily

      Item {
        width: parent.width
        implicitHeight: Math.max(todayCol.implicitHeight, liveCol.implicitHeight)

        Column {
          id: todayCol
          anchors.left: parent.left
          spacing: Style.space(1)

          Text {
            textFormat: Text.PlainText
            text: root.t("active.today")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }

          Text {
            textFormat: Text.PlainText
            text: root.actionsToday ? root.fmt(root.actionsToday.total, 0) : "–"
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.displayLarge
            font.bold: true
          }
        }

        Column {
          id: liveCol
          anchors.right: parent.right
          spacing: Style.space(1)

          Text {
            anchors.right: parent.right
            textFormat: Text.PlainText
            text: root.t("active.liveNow")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }

          Text {
            anchors.right: parent.right
            textFormat: Text.PlainText
            text: root.fmt(root.snap.interventions.length, 0)
            color: root.restrictiveCount > 0 ? root.warnColor : (root.snap.interventions.length > 0 ? root.goodColor : root.foreground)
            font.family: root.fontFamily
            font.pixelSize: Style.font.displayLarge
            font.bold: true
          }
        }
      }

      Flow {
        width: parent.width
        visible: root.tallyRows.length > 0
        spacing: Style.space(6)

        Repeater {
          model: root.tallyRows
          Rectangle {
            id: chip
            required property var modelData
            height: chipRow.implicitHeight + Style.space(6)
            width: chipRow.implicitWidth + Style.space(14)
            radius: height / 2
            color: Util.alpha(root.foreground, 0.06)

            Row {
              id: chipRow
              anchors.centerIn: parent
              spacing: Style.space(5)

              Text {
                anchors.verticalCenter: parent.verticalCenter
                textFormat: Text.PlainText
                text: root.moduleIcon(chip.modelData.module)
                color: root.goodColor
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }

              Text {
                anchors.verticalCenter: parent.verticalCenter
                textFormat: Text.PlainText
                text: root.strings.tn("auto." + chip.modelData.module, chip.modelData.count).arg(root.fmt(chip.modelData.count, 0))
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
            }
          }
        }
      }

      Text {
        width: parent.width
        visible: !!root.actionsToday && root.actionsToday.total === 0
        textFormat: Text.PlainText
        text: root.t("active.noneToday")
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        wrapMode: Text.Wrap
      }
    }

    Interventions {
      width: parent.width
      title: root.t("section.interventions")
    }

    CompactTiles { width: parent.width }

    Card {
      width: parent.width
      visible: root.tips.length > 0
      title: root.t("section.tips")
      icon: root.glyph(0xF0335)
      badge: root.tips.length
      accent: root.adviseColor
      collapsible: true
      expanded: false
      foreground: root.foreground
      fontFamily: root.fontFamily

      Repeater {
        model: root.tips
        SuggestionItem {
          required property var modelData
          width: parent ? parent.width : 0
          title: modelData.title
          body: modelData.body
          icon: root.severityIcon(modelData.severity)
          severityColor: root.severityColor(modelData.severity)
          tone: root.adviseColor
          applyText: modelData.hasAction ? (modelData.actionLabel || root.t("action.apply")) : ""
          dismissText: modelData.id !== "" ? root.t("action.dismiss") : ""
          actionsEnabled: !root.busy
          foreground: root.foreground
          fontFamily: root.fontFamily
          onApplyClicked: root.service.applySuggestion(modelData.id)
          onDismissClicked: root.service.dismissSuggestion(modelData.id)
        }
      }
    }

    TopProcesses { width: parent.width; collapsible: true; expanded: false }
  }

  // ------------------------------------------------------------- details

  DetailHost {
    shown: root.detail !== "" && root.view !== "offline" && root.view !== "off"
    live: root.panelOpen
    kind: root.detail
    service: root.service
    strings: root.strings
    snap: root.snap
    foreground: root.foreground
    fontFamily: root.fontFamily
    cpuColor: root.monitorColor
    memColor: root.adviseColor
    gpuColor: root.gpuColor
    tempColor: root.warnColor
    pressureColor: root.goodColor
    warnColor: root.warnColor
    badColor: root.badColor
    onPicked: function(kind) { root.detail = kind }
    onBackRequested: root.detail = ""
  }

  // ------------------------------------------------------------- features

  Card {
    width: parent.width
    visible: root.view !== "offline" && root.view !== "off" && root.detail === ""
    title: root.t("section.features")
    icon: root.glyph(0xF062E)   // nf-md-tune
    meta: root.strings.t("features.count").arg(root.enabledFeatures).arg(Model.MODULES.length)
    collapsible: true
    expanded: root.featuresOpen
    foreground: root.foreground
    fontFamily: root.fontFamily

    Repeater {
      model: Model.MODULES
      Column {
        id: feature
        required property string modelData
        width: parent ? parent.width : 0

        FeatureRow {
          width: parent.width
          icon: root.moduleIcon(feature.modelData)
          label: root.moduleLabel(feature.modelData)
          description: root.t("feature.desc." + feature.modelData)
          status: root.featureStatus(feature.modelData)
          checked: !!root.service && root.service.moduleEnabled(feature.modelData)
          busy: root.busy
          enabled: root.masterOn
          tone: root.modeColor
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.service.setModule(feature.modelData, !checked)
        }

        FeatureRow {
          x: Style.space(26)
          width: parent.width - x
          visible: feature.modelData === "memory_guard"
          label: root.t("feature.freeze")
          description: root.t("feature.freezeHint")
          checked: !!root.service && root.service.freezeEnabled
          busy: root.busy
          enabled: root.masterOn && !!root.service && root.service.moduleEnabled("memory_guard")
          tone: root.modeColor
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.service.setFreeze(!checked)
        }
      }
    }
  }

  // ------------------------------------------------------------- footer

  Item {
    width: parent.width
    visible: root.online
    implicitHeight: footerHistory.implicitHeight

    ActionButton {
      id: footerHistory
      anchors.left: parent.left
      kind: "ghost"
      compact: true
      icon: root.glyph(0xF018D)   // nf-md-console
      text: root.t("action.historyTerminal")
      foreground: root.foreground
      fontFamily: root.fontFamily
      onClicked: root.historyRequested()
    }

    Text {
      anchors.right: parent.right
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: root.snap.version !== "" ? "v" + root.snap.version : ""
      color: Util.alpha(root.foreground, 0.35)
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
    }
  }

  // ------------------------------------------------------------- pieces

  // A mode's own content: fades and settles in when the mode is picked.
  component ModeView: Column {
    id: view
    property bool shown: false
    width: root.width
    spacing: Style.space(10)
    visible: shown
    onShownChanged: if (shown) enter.restart()

    ParallelAnimation {
      id: enter
      NumberAnimation { target: view; property: "opacity"; from: 0; to: 1; duration: Style.duration(200); easing.type: Easing.OutCubic }
      NumberAnimation { target: shift; property: "y"; from: Style.space(6); to: 0; duration: Style.duration(200); easing.type: Easing.Bezier; easing.bezierCurve: Style.easeOut }
    }
    transform: Translate { id: shift }
  }

  component CompactTiles: Row {
    id: compact
    spacing: Style.space(6)
    readonly property real tileWidth: (width - spacing * 3) / 4

    MetricTile {
      width: compact.tileWidth
      compact: true
      clickable: true
      onClicked: root.openDetail("cpu")
      label: root.t("metric.cpu")
      value: Model.pct(root.sys.cpu_pct)
      series: Model.scale(root.snap.spark.cpu, 0, 100)
      lineColor: root.monitorColor
      foreground: root.foreground
      fontFamily: root.fontFamily
    }
    MetricTile {
      width: compact.tileWidth
      compact: true
      clickable: true
      onClicked: root.openDetail("memory")
      label: root.t("metric.memoryShort")
      value: Model.pct(root.sys.mem_pct)
      series: Model.scale(root.snap.spark.mem, 0, 100)
      lineColor: root.adviseColor
      foreground: root.foreground
      fontFamily: root.fontFamily
    }
    MetricTile {
      width: compact.tileWidth
      compact: true
      clickable: true
      onClicked: root.openDetail("cpu")
      label: root.t("metric.tempShort")
      value: Model.temp(root.sys.temp_c)
      valueColor: root.sys.temp_c !== null && root.sys.temp_c >= 90 ? root.warnColor : root.foreground
      series: Model.scale(root.snap.spark.temp, 30, 100)
      lineColor: root.warnColor
      foreground: root.foreground
      fontFamily: root.fontFamily
    }
    MetricTile {
      width: compact.tileWidth
      compact: true
      clickable: true
      onClicked: root.openDetail("memory")
      label: root.t("metric.pressureShort")
      value: root.fmt(root.psiMax, 1) + "%"
      series: Model.scale(root.service ? root.service.psiSpark : [], 0, 20)
      lineColor: root.goodColor
      foreground: root.foreground
      fontFamily: root.fontFamily
    }
  }

  component TopProcesses: Card {
    id: tops
    title: root.t("section.top")
    icon: root.glyph(0xF0128)   // nf-md-chart_bar
    foreground: root.foreground
    fontFamily: root.fontFamily

    Row {
      id: topRow
      width: parent.width
      spacing: Style.space(14)
      readonly property real half: (width - spacing) / 2

      Column {
        width: topRow.half
        spacing: Style.space(3)

        Text {
          textFormat: Text.PlainText
          text: root.t("section.topCpu")
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
        }

        Repeater {
          model: root.snap.top.slice(0, 5)
          ProcRow {
            required property var modelData
            width: topRow.half
            label: modelData.label || modelData.unit
            value: Model.pct(modelData.cpu_pct)
            fraction: Model.fraction(modelData.cpu_pct, root.cpuScale)
            barColor: root.monitorColor
            foreground: root.foreground
            fontFamily: root.fontFamily
            pinnable: !!root.service
            pinned: Model.isPinned(root.service ? root.service.userPatterns : [], modelData)
            pinColor: root.goodColor
            pinTip: pinned ? root.strings.t("action.unpinTip").arg(Model.pinPattern(modelData))
              : root.strings.t("action.pinTip").arg(Model.pinPattern(modelData))
            onPinClicked: root.service.togglePin(modelData)
          }
        }
      }

      Column {
        width: topRow.half
        spacing: Style.space(3)

        Text {
          textFormat: Text.PlainText
          text: root.t("section.topMem")
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
        }

        Repeater {
          model: root.snap.top_mem.slice(0, 5)
          ProcRow {
            required property var modelData
            width: topRow.half
            label: modelData.label || modelData.unit
            value: Model.mb(modelData.rss_mb)
            fraction: Model.fraction(modelData.rss_mb, root.memTotalMb)
            barColor: root.adviseColor
            foreground: root.foreground
            fontFamily: root.fontFamily
            pinnable: !!root.service
            pinned: Model.isPinned(root.service ? root.service.userPatterns : [], modelData)
            pinColor: root.goodColor
            pinTip: pinned ? root.strings.t("action.unpinTip").arg(Model.pinPattern(modelData))
              : root.strings.t("action.pinTip").arg(Model.pinPattern(modelData))
            onPinClicked: root.service.togglePin(modelData)
          }
        }
      }
    }
  }

  component Interventions: Card {
    id: changes
    icon: root.glyph(0xF0565)   // nf-md-shield_check
    badge: root.snap.interventions.length
    accent: root.warnColor
    foreground: root.foreground
    fontFamily: root.fontFamily

    trailing: ActionButton {
      visible: root.snap.interventions.length > 1
      kind: "ghost"
      compact: true
      icon: root.glyph(0xF054D)   // nf-md-undo_variant
      text: root.t("action.revertAll")
      enabled: !root.busy
      foreground: root.foreground
      fontFamily: root.fontFamily
      onClicked: root.service.revertAll()
    }

    EmptyState {
      width: parent.width
      visible: root.snap.interventions.length === 0
      icon: root.glyph(0xF0565)
      iconColor: root.goodColor
      title: root.t("empty.interventions")
      body: root.t("empty.interventionsBody")
      foreground: root.foreground
      fontFamily: root.fontFamily
    }

    Repeater {
      model: root.snap.interventions
      ListItem {
        required property var modelData
        width: parent ? parent.width : 0
        icon: root.moduleIcon(modelData.module)
        iconColor: modelData.module === "focus_boost" ? root.goodColor : root.warnColor
        title: modelData.label || modelData.target
        subtitle: modelData.module !== "" ? root.moduleLabel(modelData.module) + " · " + modelData.what : modelData.what
        meta: Model.ago(modelData.since, root.now)
        actionText: modelData.targetPath !== "" || modelData.module !== "" ? root.t("action.undo") : ""
        actionIcon: actionText !== "" ? root.glyph(0xF054C) : ""
        actionTip: modelData.targetPath !== "" ? root.t("action.undoOne")
          : root.strings.t("action.undoTip").arg(root.moduleLabel(modelData.module))
        actionEnabled: !root.busy
        secondaryIcon: root.glyph(0xF0403)   // nf-md-pin: "Never touch"
        secondaryActive: Model.isPinned(root.service ? root.service.userPatterns : [], modelData)
        secondaryTone: root.goodColor
        secondaryTip: secondaryActive ? root.strings.t("action.unpinTip").arg(Model.pinPattern(modelData))
          : root.strings.t("action.pinTip").arg(Model.pinPattern(modelData))
        foreground: root.foreground
        fontFamily: root.fontFamily
        onActionClicked: root.service.undo(modelData)
        onSecondaryClicked: root.service.togglePin(modelData)
      }
    }
  }
}
