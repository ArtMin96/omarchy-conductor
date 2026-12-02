import QtQuick
import Quickshell.Io
import "Details.js" as Details

// Data for the panel's detail views (CPU cores, memory, GPU). Owned by the
// service, driven by the panel: while a detail view is open the panel sets
// `request` to its kind, and this runs ONE long-lived
// "conductor details <kind> --stream" process (argv array) that prints a JSON
// line every 1.5 s. Switching kinds restarts it with the new kind; closing the
// view (request "") stops it and drops the last data. The daemon computes
// details on demand only, so a closed view costs nothing anywhere.
Item {
  id: feed
  visible: false

  property string bin: ""
  property string request: ""          // "cpu" | "memory" | "gpu" | ""

  property var cpu: null
  property var memory: null
  property var gpu: null
  property bool failed: false
  // The last minute of GPU busy % and clock, gathered only while the GPU view is open.
  property var gpuBusy: []
  property var gpuClock: []

  readonly property bool polling: Details.validKind(request) && bin !== ""
  // Signal handlers must not read `polling`: a handler of requestChanged can run
  // before that binding is re-evaluated and see the old value. Ask directly.
  function wanted() { return Details.validKind(request) && bin !== "" }
  property string asked: ""            // the kind the running stream was started for

  onRequestChanged: {
    if (!Details.validKind(request)) {
      cpu = null; memory = null; gpu = null
      gpuBusy = []; gpuClock = []
      failed = false
    }
    sync()
  }
  onBinChanged: sync()

  // Start, stop or switch the stream so it matches `request`.
  function sync() {
    if (proc.running) {
      if (!wanted() || asked !== request) proc.running = false   // onExited starts the new kind
      return
    }
    if (wanted()) start()
  }

  function start() {
    var argv = Details.streamArgv(bin, request)
    if (!argv || proc.running) return
    asked = request
    proc.command = argv
    proc.running = true
  }

  function ingest(line) {
    if (!wanted() || asked !== request) return
    var d = Details.parse(line)
    if (!d) {
      if (Details.isError(line)) failed = true
      return
    }
    failed = false
    retry.interval = 1000
    if (d.kind === "cpu") cpu = d
    else if (d.kind === "memory") memory = d
    else if (d.kind === "gpu") {
      gpu = d
      if (d.warm) {
        gpuBusy = Details.push(gpuBusy, d.busy_pct)
        gpuClock = Details.push(gpuClock, d.freq.act)
      }
    }
  }

  Process {
    id: proc
    // Line by line, never accumulated.
    stdout: SplitParser { onRead: function(line) { feed.ingest(line) } }
    onExited: function(exitCode) {
      if (!feed.wanted()) return
      if (feed.asked !== feed.request) {
        feed.start()                 // the view switched kinds: start the new one now
        return
      }
      // The stream ended on its own (CLI missing or crashed): retry with a backoff.
      feed.failed = true
      retry.restart()
    }
  }

  Timer {
    id: retry
    interval: 1000
    repeat: false
    onTriggered: {
      interval = Math.min(interval * 2, 30000)
      feed.sync()
    }
  }

  Component.onDestruction: {
    retry.stop()
    proc.running = false
  }
}
