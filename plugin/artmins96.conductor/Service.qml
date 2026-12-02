import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import "Model.js" as Model

// Conductor's shell-side service: one per shell, shared by every bar instance.
//
// It holds a single long-running "conductor subscribe" process and keeps the
// latest state line the daemon pushes (one per daemon tick). Nothing here
// polls: when the daemon is down the stream is retried with a doubling
// backoff (1 s .. 30 s). Commands are short-lived "conductor <subcommand>"
// processes run one at a time from a small bounded queue, always as argv
// arrays built and validated by Model.js.
Item {
  id: root
  visible: false

  // Injected by the shell; unused but accepted so the host can set them.
  property var shell: null
  property var manifest: null

  // ------------------------------------------------------------------ state

  property string bin: ""               // resolved CLI path, "" when not found
  property bool probed: false           // the PATH probe ran at least once
  property bool needsProbe: true        // resolve the CLI again before the next stream
  readonly property bool installed: bin !== ""
  property bool online: false           // a state line arrived on the current stream
  property var latest: Model.emptyState()   // last normalized state dict
  property double updatedAt: 0          // ms of the last state line

  property string lastError: ""
  property bool starting: startProc.running
  readonly property bool busy: actionProc.running || queue.length > 0

  // Optimistic values for controls the user just changed, keyed "master",
  // "mode", "module:<name>", "freeze". Cleared by the first state line that
  // arrives after the command finished (or by a short timeout).
  property var overrides: ({})
  property bool clearOverridesOnNext: false
  property var queue: []

  // memory_guard.freeze_enabled is not part of the state dict, so it is read
  // from the config file the daemon persists (event-driven, inotify).
  property var freezeFromConfig: null

  // Theme hues for the bar tones.
  property var themeColors: ({})
  readonly property color goodColor: hue(["green"], Commons.Color.accent)
  readonly property color warnColor: hue(["orange", "yellow"], Commons.Color.urgent)
  readonly property color badColor: hue(["red"], Commons.Color.urgent)
  // Mode identities, so Monitor / Advise / Active never share a color.
  readonly property color monitorColor: hue(["blue", "cyan"], Commons.Color.accent)
  readonly property color adviseColor: Model.adviseHue(themeColors) || Commons.Color.accent
  readonly property color activeColor: goodColor

  // Pressure has no sparkline in the state dict; keep the last minute of the
  // highest PSI value from the stream itself (bounded, no extra polling).
  property var psiSpark: []

  // Automatic actions in the last 24 h. Taken from the state line when the
  // daemon reports it, else fetched once per panel open (see refreshActionsToday).
  property var fetchedActions: null
  readonly property var actionsToday: latest.actions24h || fetchedActions

  function hue(names, fallback) {
    for (var i = 0; i < names.length; i++)
      if (themeColors[names[i]]) return themeColors[names[i]]
    return fallback !== undefined ? fallback : "#888888"
  }

  readonly property string configPath: {
    var explicit = Quickshell.env("CONDUCTOR_CONFIG") || ""
    if (explicit.charAt(0) === "/") return explicit
    return (Quickshell.env("HOME") || "") + "/.config/conductor/config.toml"
  }

  // ------------------------------------------------------------ derived

  function overridden(key, fallback) {
    var o = root.overrides
    return o[key] !== undefined ? o[key] : fallback
  }

  readonly property bool masterOn: overridden("master", latest.enabled)
  readonly property string mode: overridden("mode", latest.mode)
  readonly property bool freezeEnabled: {
    var mg = latest.modules.memory_guard
    var fromState = mg && typeof mg.freeze_enabled === "boolean" ? mg.freeze_enabled : null
    var base = fromState !== null ? fromState : (freezeFromConfig === true)
    return overridden("freeze", base)
  }
  readonly property string tone: {
    var t = Model.tone(latest, online, installed)
    if (t === "offline") return t
    if (!masterOn) return "off"
    return (t === "monitor" || t === "advise" || t === "active") ? mode : t
  }

  function moduleEnabled(name) {
    var m = latest.modules[name]
    return overridden("module:" + name, m ? m.enabled : false)
  }

  function moduleInfo(name) {
    return latest.modules[name] || null
  }

  // ------------------------------------------------------------- actions

  function setMaster(on) { send(Model.masterArgv(bin, on), "master", !!on) }
  function setMode(mode) { send(Model.modeArgv(bin, mode), "mode", String(mode)) }
  function setModule(name, on) { send(Model.moduleArgv(bin, name, on), "module:" + name, !!on) }
  function setFreeze(on) { send(Model.freezeArgv(bin, on), "freeze", !!on) }
  function applySuggestion(id) { send(Model.applyArgv(bin, id), "", null) }
  function dismissSuggestion(id) { send(Model.dismissArgv(bin, id), "", null) }
  function revertModule(module) { if (module) send(Model.revertArgv(bin, module), "", null) }

  // Undo one intervention: its own cgroup when known, else its module's changes.
  function undo(intervention) {
    if (!intervention) return
    if (intervention.targetPath) send(Model.revertTargetArgv(bin, intervention.targetPath), "", null)
    else revertModule(intervention.module)
  }
  function revertAll() { send(Model.revertArgv(bin, null), "", null) }

  // "Never touch": pin adds a pattern for the row; unpin removes every pattern
  // that matches it (the daemon releases anything it held on that app).
  readonly property var userPatterns: latest.protect ? latest.protect.user_patterns : []
  function isPinned(row) { return Model.isPinned(userPatterns, row) }
  function togglePin(row) {
    var hits = Model.matchingPatterns(userPatterns, row)
    if (hits.length) {
      for (var i = 0; i < hits.length; i++) send(Model.protectArgv(bin, "remove", hits[i]), "", null)
    } else {
      var pat = Model.pinPattern(row)
      if (pat) send(Model.protectArgv(bin, "add", pat), "", null)
    }
  }

  function openHistory() {
    var argv = Model.historyArgv(bin)
    if (argv) Quickshell.execDetached(argv)
  }

  function startDaemon() {
    if (startProc.running) return
    lastError = ""
    startProc.running = true
  }

  function clearError() { lastError = "" }

  // Called by the panel when it opens: an older daemon has no actions_24h in
  // its state, so ask the CLI once (read-only). Never runs while closed.
  function refreshActionsToday() {
    if (latest.actions24h || !online || actionsProc.running) return
    var argv = Model.actionsArgv(bin)
    if (!argv) return
    actionsProc.command = argv
    actionsProc.running = true
  }

  function send(argv, key, value) {
    if (!argv) return
    if (queue.length >= Model.MAX_QUEUE) {
      lastError = "Too many pending commands"
      return
    }
    if (key) {
      const changed = Object.assign({}, overrides)
      changed[key] = value
      overrides = changed
      clearOverridesOnNext = false
      overrideTimeout.stop()
    }
    queue = queue.concat([argv])
    pump()
  }

  function pump() {
    if (actionProc.running || queue.length === 0) return
    var argv = queue[0]
    queue = queue.slice(1)
    actionProc.command = argv
    actionProc.running = true
  }

  // ------------------------------------------------------------- stream

  function ingest(line) {
    var next = Model.parseStateLine(line)
    if (!next) {
      if (Model.oversized(line)) console.warn("conductor: dropped an oversized state line (" + String(line).length + " bytes)")
      return
    }
    latest = next
    updatedAt = Date.now()
    if (next.enabled) {
      var sys = next.system
      var p = psiSpark.length >= Model.MAX_SPARK ? psiSpark.slice(1) : psiSpark.slice()
      p.push(Math.max(sys.psi_cpu, sys.psi_mem, sys.psi_io))
      psiSpark = p
    }
    if (!online) online = true
    backoff.interval = 1000
    if (clearOverridesOnNext && !actionProc.running && queue.length === 0) {
      clearOverridesOnNext = false
      overrideTimeout.stop()
      overrides = ({})
    }
  }

  function connect() {
    if (needsProbe || !bin) {
      if (!probe.running) probe.running = true
      return
    }
    if (!watcher.running) watcher.running = true
  }

  function reconnectSoon() {
    backoff.interval = 1000
    backoff.restart()
  }

  Process {
    id: probe
    command: ["/bin/sh", "-c", Model.PROBE_SCRIPT]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        root.bin = Model.probeResult(text)
        root.probed = true
        root.needsProbe = false
        if (root.bin) root.connect()
        else backoff.restart()
      }
    }
  }

  Process {
    id: watcher
    command: [root.bin, "subscribe"]
    // A long-running stream: stdout is parsed line by line and never
    // accumulated; stderr keeps only its latest line.
    stdout: SplitParser { onRead: function(line) { root.ingest(line) } }
    stderr: SplitParser {
      onRead: function(line) {
        var s = String(line || "").trim()
        if (s) watcher.lastStderr = Model.text(s, 200)
      }
    }
    property string lastStderr: ""
    onExited: function(exitCode) {
      // A stream that ended without a single state line may mean the CLI
      // moved or was removed: resolve it again before the next attempt.
      if (!root.online) root.needsProbe = true
      // Log once per outage, not on every retry.
      else if (lastStderr) console.warn("conductor subscribe ended:", lastStderr)
      root.online = false
      lastStderr = ""
      backoff.restart()
    }
  }

  // Reconnect with a doubling backoff; reset to 1 s whenever a line arrives.
  Timer {
    id: backoff
    interval: 1000
    repeat: false
    onTriggered: {
      interval = Math.min(interval * 2, 30000)
      root.connect()
    }
  }

  // Liveness net while offline: if a start failed without an exit signal,
  // nothing else would schedule the next attempt. Stops once a line arrives.
  Timer {
    id: watchdog
    interval: 30000
    repeat: true
    running: !root.online
    onTriggered: {
      if (!watcher.running && !probe.running && !backoff.running) root.connect()
    }
  }

  Process {
    id: actionProc
    stderr: StdioCollector { id: actionErr; waitForEnd: true }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        root.lastError = Model.errorText(actionErr.text, exitCode)
        // A failed change keeps no optimistic value.
        root.overrides = ({})
      } else {
        root.lastError = ""
      }
      if (root.queue.length === 0) {
        root.clearOverridesOnNext = true
        overrideTimeout.restart()
      }
      root.pump()
    }
  }

  // If no state line follows (daemon off or master off), drop the optimistic
  // values anyway so the UI never lies for long.
  Timer {
    id: overrideTimeout
    interval: 8000
    repeat: false
    onTriggered: {
      root.clearOverridesOnNext = false
      root.overrides = ({})
    }
  }

  Process {
    id: actionsProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.fetchedActions = Model.countActions(text)
    }
  }

  Process {
    id: startProc
    command: Model.startArgv()
    stderr: StdioCollector { id: startErr; waitForEnd: true }
    onExited: function(exitCode) {
      if (exitCode !== 0) root.lastError = Model.errorText(startErr.text, exitCode)
      root.reconnectSoon()
    }
  }

  FileView {
    id: configFile
    path: root.configPath
    watchChanges: true
    printErrors: false
    onLoaded: root.freezeFromConfig = Model.tomlBool(text(), "memory_guard", "freeze_enabled")
    onLoadFailed: root.freezeFromConfig = null
    onFileChanged: reload()
  }

  FileView {
    id: colorsFile
    path: Commons.Color.currentThemePath + "/colors.toml"
    watchChanges: true
    printErrors: false
    onLoaded: root.themeColors = Model.parseColors(text())
    onLoadFailed: root.themeColors = ({})
    onFileChanged: reload()
  }

  // Detail views (CPU cores, memory, GPU): polled only while one is open.
  property alias details: detailFeed
  DetailFeed { id: detailFeed; bin: root.bin }

  Component.onCompleted: connect()

  Component.onDestruction: {
    backoff.stop()
    watchdog.stop()
    overrideTimeout.stop()
    watcher.running = false
    probe.running = false
    actionsProc.running = false
  }
}
