pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model
import "Details.js" as Details
import "ui"

// Conductor's bar icon and popup panel. All data comes from the plugin's own
// service (Service.qml), which owns the single "conductor subscribe" stream;
// this widget only renders it and forwards clicks as service actions.
//
// Lightweight by construction: the panel content is created on first open,
// and while the panel is closed its lists are frozen on the last snapshot
// (shownState), so the 2-5 s state ticks only touch the bar icon.
Panel {
  id: root
  moduleName: "artmins96.conductor"
  manageIpc: false

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  // ------------------------------------------------------------- service

  property var service: null
  property int lookups: 0

  function lookupService() {
    lookups += 1
    service = bar && bar.shell ? bar.shell.serviceFor("artmins96.conductor") : null
  }

  // The service may register after the bar builds this widget (or be
  // recreated on a plugin reload); look again once a second until found.
  Timer {
    interval: 1000
    repeat: true
    running: !root.service && root.lookups < 120
    onTriggered: root.lookupService()
  }

  onBarChanged: lookupService()
  Component.onCompleted: lookupService()

  // ------------------------------------------------------------- ipc

  // qs ipc call artmins96.conductor open|close|toggle|detail <cpu|memory|gpu>
  // (keybindings, scripts). The kind is validated; nothing else is accepted.
  property string ipcDetail: ""
  IpcHandler {
    target: "artmins96.conductor"
    function open(): void { root.open() }
    function close(): void { root.close() }
    function show(): void { root.open() }
    function hide(): void { root.close() }
    function toggle(): void { root.toggle() }
    function detail(kind: string): void {
      if (!Details.validKind(kind)) return
      root.ipcDetail = ""
      root.ipcDetail = kind
      root.open()
    }
  }

  // ------------------------------------------------------------- state

  readonly property var liveState: service ? service.latest : Model.emptyState()
  readonly property string tone: service ? service.tone : "offline"
  readonly property bool installed: !service || !service.probed || service.installed
  readonly property bool online: !!service && service.online
  readonly property bool masterOn: !!service && service.masterOn

  property var shownState: Model.emptyState()
  property double shownAt: Date.now()
  Binding {
    target: root
    property: "shownState"
    value: root.liveState
    when: root.opened
    restoreMode: Binding.RestoreNone
  }
  onShownStateChanged: shownAt = Date.now()

  readonly property bool vertical: bar ? bar.vertical : false
  readonly property int barSize: bar ? bar.barSize : Style.bar.sizeHorizontal
  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color dim: Qt.darker(foreground, 1.55)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property color goodColor: service ? service.goodColor : Commons.Color.accent
  readonly property color warnColor: service ? service.warnColor : Commons.Color.urgent
  readonly property color badColor: service ? service.badColor : Commons.Color.urgent
  readonly property color adviseColor: service ? service.adviseColor : Commons.Color.accent
  readonly property string glyph: String.fromCodePoint(0xF04C5)   // nf-md-speedometer

  function toneColor(t, base) {
    if (t === "offline" || t === "off") return Qt.darker(base, 1.55)
    if (t === "advise") return adviseColor
    if (t === "active") return goodColor
    if (t === "intervening" || t === "chronic") return warnColor
    if (t === "critical") return badColor
    return base
  }

  readonly property string tooltip: {
    if (!installed) return strings.t("bar.tooltipMissing")
    if (!online) return strings.t("bar.tooltipOffline")
    var sys = liveState.system
    return strings.t("bar.tooltip")
      .arg(strings.t("tone." + tone))
      .arg(Model.pct(sys.cpu_pct))
      .arg(Model.pct(sys.mem_pct))
      .arg(Model.temp(sys.temp_c))
  }

  implicitWidth: button.implicitWidth + (barSpark.visible ? barSpark.width + Style.space(4) : 0)
  implicitHeight: button.implicitHeight

  // ------------------------------------------------------------- bar

  BarIconButton {
    id: button
    anchors.left: parent.left
    anchors.top: parent.top
    anchors.bottom: parent.bottom
    width: implicitWidth
    bar: root.bar
    text: root.glyph
    foreground: root.toneColor(root.tone, root.barForeground)
    tooltipText: root.opened ? "" : root.tooltip
    onPressed: function(buttonCode) { root.toggle() }
  }

  Sparkline {
    id: barSpark
    anchors.left: button.right
    anchors.verticalCenter: parent.verticalCenter
    width: Style.space(26)
    height: Math.max(8, Math.round(root.barSize * 0.48))
    visible: !root.vertical && root.online && root.masterOn
    capacity: 30
    lineWidth: 1.3
    fill: true
    fillAlpha: 0.3
    series: [Model.scale(root.liveState.spark.cpu, 0, 100)]
    colors: [root.toneColor(root.tone, root.barForeground)]

    MouseArea {
      anchors.fill: parent
      cursorShape: Qt.PointingHandCursor
      onClicked: root.toggle()
    }
  }

  // ------------------------------------------------------------- panel

  // An older daemon has no actions_24h in its state: fetch it once per open.
  onOpenedChanged: if (opened && service) service.refreshActionsToday()

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(440))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight, Style.space(780))

    content: PanelKeyCatcher {
      id: keys
      anchors.fill: parent
      implicitHeight: panelBody.implicitHeight
      // Esc leaves a detail view first, then closes the panel.
      onCloseRequested: if (!panelBody.closeDetail()) root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onMoveRequested: function(dx, dy) {
        if (dy === 0) return
        var max = Math.max(0, flick.contentHeight - flick.height)
        flick.contentY = Math.max(0, Math.min(max, flick.contentY + dy * Style.space(60)))
      }
      onTextKey: function(t) {
        var k = String(t).toLowerCase()
        if (k === "h" && root.service) root.service.openHistory()
      }

      Flickable {
        id: flick
        anchors.fill: parent
        contentWidth: width
        contentHeight: panelBody.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        flickableDirection: Flickable.VerticalFlick
        interactive: contentHeight > height
        ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

        PanelBody {
          id: panelBody
          width: flick.width
          service: root.service
          strings: strings
          snap: root.shownState
          panelOpen: root.opened
          onDetailChanged: flick.contentY = 0
          Component.onCompleted: if (root.ipcDetail) openDetail(root.ipcDetail)
          Connections {
            target: root
            function onIpcDetailChanged() { if (root.ipcDetail) panelBody.openDetail(root.ipcDetail) }
          }
          now: root.shownAt
          foreground: root.foreground
          fontFamily: root.fontFamily
          goodColor: root.goodColor
          warnColor: root.warnColor
          badColor: root.badColor
          monitorColor: root.service ? root.service.monitorColor : Commons.Color.accent
          adviseColor: root.adviseColor
          onHistoryRequested: {
            if (root.service) root.service.openHistory()
            root.close()
          }
        }
      }
    }
  }
}
