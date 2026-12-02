.pragma library

// Pure helpers for the Conductor plugin: state validation, command argv
// builders and formatting. No QML types, no side effects, so the same file is
// unit-tested under node (tests/test_plugin_model.py).
//
// Everything that arrives from the daemon is treated as untrusted: sizes are
// capped, numbers coerced to finite values, enums checked against allowlists,
// and identifiers validated before they ever reach an argv array.

var MODULES = ["recorder", "advisor", "focus_boost", "background_tamer",
               "thermal_guard", "memory_guard", "exit_watch", "scheduler"]
var MODES = ["monitor", "advise", "active"]
var SEVERITIES = ["info", "warning", "critical"]

var MAX_LINE = 262144        // one state line; anything larger is dropped
var MAX_TEXT = 240           // per displayed string
var MAX_PROCS = 8
var MAX_INTERVENTIONS = 40
var MAX_SUGGESTIONS = 20
var MAX_INCIDENTS = 5
var MAX_SPARK = 60
var MAX_QUEUE = 16
var ELLIPSIS = "…"
var DASH = "—"
var DEGREE = "°"

// Resolves the CLI once: PATH first, then ~/.local/bin. A fixed script with
// no interpolated values; its only output is the path it found.
var PROBE_SCRIPT = 'command -v conductor 2>/dev/null || { f="$HOME/.local/bin/conductor"; [ -x "$f" ] && printf "%s\\n" "$f"; }'

// The history view: run in a terminal and wait for Enter. The binary path is
// passed as $1, never spliced into the script text.
var HISTORY_SCRIPT = '"$1" top --since 1h; printf "\\nPress Enter to close"; read -r _'

function num(value, fallback) {
  var n = Number(value)
  return (value !== null && value !== "" && isFinite(n)) ? n : (fallback === undefined ? 0 : fallback)
}

function optNum(value) {
  if (value === null || value === undefined || value === "") return null
  var n = Number(value)
  return isFinite(n) ? n : null
}

function text(value, max) {
  if (value === null || value === undefined) return ""
  var s = String(value).replace(/[\x00-\x08\x0b-\x1f\x7f]/g, " ")
  var limit = max || MAX_TEXT
  return s.length > limit ? s.slice(0, limit - 1) + ELLIPSIS : s
}

function bool(value) { return value === true }

function oneOf(value, allowed, fallback) {
  var s = String(value)
  return allowed.indexOf(s) !== -1 ? s : fallback
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function list(value, max) {
  return Array.isArray(value) ? value.slice(0, max) : []
}

// Ids the daemon hands us (suggestions) go back as CLI arguments. Argv arrays
// already rule out shell injection; this also rules out option injection
// (a leading "-") and oversized or exotic values.
// Backslash is allowed: suggestion ids embed cgroup paths, and systemd escapes
// ("app-flatpak\x2dfoo.scope") are common for Flatpak/Electron app ids.
function validId(id) {
  return typeof id === "string" && id.length > 0 && id.length <= 200
    && /^[A-Za-z0-9_.:@=+\/\\][A-Za-z0-9_.:@=+\/\\-]*$/.test(id)
}

// A cgroup path relative to the cgroup root, as the ledger records targets.
// systemd escapes ("\x2d") are allowed; parent references are not.
function validTarget(path) {
  return typeof path === "string" && path.length > 1 && path.length <= 1024
    && /^\/[A-Za-z0-9_.@:+=,~\\\/-]+$/.test(path) && !/(^|\/)\.\.(\/|$)/.test(path)
}

function validModule(name) { return MODULES.indexOf(String(name)) !== -1 }
function validMode(mode) { return MODES.indexOf(String(mode)) !== -1 }

function emptyState() {
  return {
    ts: 0, version: "", enabled: false, mode: "monitor", modules: ({}),
    system: normalizeSystem({}), top: [], top_mem: [], interventions: [],
    suggestions: [], incidents: [], heat: normalizeHeat({}), actions24h: null,
    protect: { user_patterns: [] },
    spark: { cpu: [], mem: [], temp: [] }
  }
}

// Automatic actions in the last 24 h: {total, by_module} with known modules
// only, or null when the daemon does not report it (older daemons).
function normalizeTally(raw) {
  if (!isObject(raw)) return null
  var by = isObject(raw.by_module) ? raw.by_module : {}
  var out = {}
  var total = 0
  for (var i = 0; i < MODULES.length; i++) {
    var n = Math.max(0, Math.floor(num(by[MODULES[i]])))
    if (n > 0) { out[MODULES[i]] = n; total += n }
  }
  return { total: Math.max(total, Math.floor(num(raw.total))), by_module: out }
}

// "conductor actions --since 24h --json" output -> the same tally shape.
// The CLI caps its list, so this is a lower bound on a very busy day.
function countActions(output) {
  var s = String(output || "")
  if (s.length === 0 || s.length > 8 * MAX_LINE) return null
  var data
  try { data = JSON.parse(s) } catch (e) { return null }
  if (isObject(data) && data.ok === true) data = data.data
  if (!Array.isArray(data)) return null
  var by = {}
  for (var i = 0; i < data.length && i < 5000; i++) {
    var m = isObject(data[i]) ? String(data[i].module) : ""
    if (validModule(m)) by[m] = (by[m] || 0) + 1
  }
  return normalizeTally({ total: 0, by_module: by })
}

var HEAT_STATES = ["ok", "hot", "chronic"]

function normalizeHeat(raw) {
  var h = isObject(raw) ? raw : {}
  return { state: oneOf(h.state, HEAT_STATES, "ok"), idle_hot: bool(h.idle_hot), since: optNum(h.since) }
}

function normalizeSystem(raw) {
  var s = isObject(raw) ? raw : {}
  return {
    cpu_pct: num(s.cpu_pct), mem_pct: num(s.mem_pct),
    mem_used_gb: num(s.mem_used_gb), mem_total_gb: num(s.mem_total_gb),
    swap_used_gb: num(s.swap_used_gb),
    psi_cpu: num(s.psi_cpu), psi_mem: num(s.psi_mem), psi_io: num(s.psi_io),
    temp_c: optNum(s.temp_c), throttling: bool(s.throttling),
    freq_mhz: num(s.freq_mhz), power_profile: text(s.power_profile, 32)
  }
}

function normalizeProc(raw) {
  var p = isObject(raw) ? raw : {}
  return {
    pid: Math.max(0, Math.floor(num(p.pid))),
    label: text(p.label, 120),
    cpu_pct: Math.max(0, num(p.cpu_pct)),
    rss_mb: Math.max(0, num(p.rss_mb)),
    unit: text(p.unit, 120)
  }
}

function normalizeModules(raw) {
  var out = {}
  var m = isObject(raw) ? raw : {}
  for (var i = 0; i < MODULES.length; i++) {
    var name = MODULES[i]
    var entry = isObject(m[name]) ? m[name] : null
    if (!entry) continue
    var item = { enabled: bool(entry.enabled), active: bool(entry.active), text: text(entry.text, 160) }
    // Optional extra a feature may expose (memory_guard's freeze switch).
    if (typeof entry.freeze_enabled === "boolean") item.freeze_enabled = entry.freeze_enabled
    out[name] = item
  }
  return out
}

function normalizeSuggestion(raw) {
  var s = isObject(raw) ? raw : {}
  var id = typeof s.id === "string" ? s.id : ""
  var action = isObject(s.action) ? s.action : null
  return {
    id: validId(id) ? id : "",
    severity: oneOf(s.severity, SEVERITIES, "info"),
    title: text(s.title, 160),
    body: text(s.body, 480),
    module: text(s.module, 32),
    actionLabel: action ? text(action.label, 32) : "",
    hasAction: !!action && validId(id)
  }
}

function normalizeIntervention(raw) {
  var a = isObject(raw) ? raw : {}
  return {
    module: validModule(a.module) ? String(a.module) : "",
    target: text(a.target, 300),
    targetPath: validTarget(a.target) ? a.target : "",
    label: text(a.label, 120),
    what: text(a.what, 160),
    since: num(a.since)
  }
}

function normalizeIncident(raw) {
  var i = isObject(raw) ? raw : {}
  return {
    kind: oneOf(i.kind, ["cpu", "memory", "io", "thermal"], "cpu"),
    start: num(i.start),
    end: optNum(i.end),
    peak: num(i.peak),
    culprit: text(i.culprit, 120),
    chronic: isObject(i.details) && bool(i.details.chronic)
  }
}

function spark(value) {
  var src = Array.isArray(value) ? value : []
  var from = Math.max(0, src.length - MAX_SPARK)
  var out = []
  for (var i = from; i < src.length; i++) out.push(num(src[i]))
  return out
}

function mapList(arr, max, fn) {
  var src = list(arr, max)
  var out = []
  for (var i = 0; i < src.length; i++) out.push(fn(src[i]))
  return out
}

function normalizeState(raw) {
  if (!isObject(raw)) return null
  var sp = isObject(raw.spark) ? raw.spark : {}
  return {
    ts: num(raw.ts),
    version: text(raw.version, 32),
    enabled: bool(raw.enabled),
    mode: oneOf(raw.mode, MODES, "monitor"),
    modules: normalizeModules(raw.modules),
    system: normalizeSystem(raw.system),
    top: mapList(raw.top, MAX_PROCS, normalizeProc),
    top_mem: mapList(raw.top_mem, MAX_PROCS, normalizeProc),
    interventions: mapList(raw.interventions, MAX_INTERVENTIONS, normalizeIntervention),
    suggestions: mapList(raw.suggestions, MAX_SUGGESTIONS, normalizeSuggestion),
    incidents: mapList(raw.incidents, MAX_INCIDENTS, normalizeIncident),
    heat: normalizeHeat(raw.heat),
    actions24h: normalizeTally(raw.actions_24h),
    protect: normalizeProtect(raw.protect),
    spark: { cpu: spark(sp.cpu), mem: spark(sp.mem), temp: spark(sp.temp) }
  }
}

// ---------------------------------------------------------------- "Never touch"
// protect.user_patterns: case-insensitive substrings of a process label/comm or a
// unit name. The daemon does the real matching; these helpers only decide which
// rows show a pin and what a pin click adds or removes.
var MAX_PATTERNS = 64

function validPattern(p) {
  if (typeof p !== "string") return false
  var s = p.trim()
  return s.length >= 2 && s.length <= 120 && s.charAt(0) !== "-" && !/[\x00-\x1f\x7f]/.test(s)
}

function normalizeProtect(raw) {
  var p = isObject(raw) ? raw : {}
  var pats = Array.isArray(p.user_patterns) ? p.user_patterns : []
  var out = []
  for (var i = 0; i < pats.length && out.length < MAX_PATTERNS; i++) {
    if (validPattern(pats[i])) out.push(String(pats[i]).trim())
  }
  return { user_patterns: out }
}

// What a pin click on a row protects: its label up to " (" or " · " (so
// "Claude Code · my-api" pins every Claude Code session and
// "quickshell (wayland-wm@hyprland.desktop.service)" pins quickshell), else the
// unit or the last path component of the target.
function pinPattern(row) {
  if (!isObject(row)) return ""
  var label = String(row.label || "")
  var cut = label.length
  var a = label.indexOf(" ("), b = label.indexOf(" · ")
  if (a > 0) cut = Math.min(cut, a)
  if (b > 0) cut = Math.min(cut, b)
  var s = label.slice(0, cut).trim()
  if (!validPattern(s)) s = String(row.unit || "").trim()
  if (!validPattern(s)) s = String(row.target || "").split("/").pop().trim()
  return validPattern(s) ? s.slice(0, 120) : ""
}

function matchingPatterns(patterns, row) {
  if (!Array.isArray(patterns) || !isObject(row)) return []
  var hay = [row.label, row.unit, row.target ? String(row.target).split("/").pop() : ""]
    .map(function(h) { return String(h || "").toLowerCase() })
  return patterns.filter(function(p) {
    var q = String(p).trim().toLowerCase()
    return q.length >= 2 && hay.some(function(h) { return h !== "" && h.indexOf(q) !== -1 })
  })
}

function isPinned(patterns, row) { return matchingPatterns(patterns, row).length > 0 }

function protectArgv(bin, action, pattern) {
  if (!bin || (action !== "add" && action !== "remove") || !validPattern(pattern)) return null
  return [bin, "protect", action, String(pattern).trim()]
}

// One line of "conductor subscribe" output -> normalized state, or null for
// blank, oversized, non-JSON or error lines.
function parseStateLine(line) {
  var s = String(line || "")
  if (s.length === 0 || s.length > MAX_LINE) return null
  var data
  try { data = JSON.parse(s) } catch (e) { return null }
  if (!isObject(data)) return null
  // Tolerate the request/response wrapper if the stream ever carries one.
  if (data.ok === false) return null
  if (data.ok === true && isObject(data.data)) data = data.data
  return normalizeState(data)
}

function probeResult(output) {
  var first = String(output || "").split("\n")[0].trim()
  return first.charAt(0) === "/" && first.length < 4096 ? first : ""
}

// ---------------------------------------------------------------- commands
// Each builder returns an argv array, or null when an argument is invalid.

function masterArgv(bin, on) { return bin ? [bin, on ? "on" : "off"] : null }

function modeArgv(bin, mode) {
  return bin && validMode(mode) ? [bin, "mode", String(mode)] : null
}

function moduleArgv(bin, name, on) {
  return bin && validModule(name) ? [bin, on ? "enable" : "disable", String(name)] : null
}

function freezeArgv(bin, on) {
  return bin ? [bin, "set", "memory_guard.freeze_enabled", on ? "true" : "false"] : null
}

function applyArgv(bin, id) { return bin && validId(id) ? [bin, "apply", id] : null }
function dismissArgv(bin, id) { return bin && validId(id) ? [bin, "dismiss", id] : null }

// Revert one module's changes, or every change when no module is given.
function revertArgv(bin, module) {
  if (!bin) return null
  if (module === undefined || module === null || module === "") return [bin, "revert"]
  return validModule(module) ? [bin, "revert", "--module", String(module)] : null
}

// Undo one intervention: just its cgroup when the path is valid.
function revertTargetArgv(bin, target) {
  return bin && validTarget(target) ? [bin, "revert", "--target", target] : null
}

function historyArgv(bin) {
  if (!bin) return null
  return ["omarchy-launch-tui", "--app-id=org.omarchy.conductor",
          "/bin/bash", "-c", HISTORY_SCRIPT, "conductor-history", bin]
}

// Read-only: the automatic actions of the last day, for "auto-actions today".
function actionsArgv(bin) { return bin ? [bin, "actions", "--since", "24h", "--json"] : null }

function startArgv() { return ["systemctl", "--user", "start", "conductor.service"] }

function errorText(stderr, code) {
  var lines = String(stderr || "").trim().split("\n")
  var last = lines[lines.length - 1] || ""
  return text(last || ("exit " + code), 200)
}

// --------------------------------------------------------------- presentation

// The bar icon's tone, most urgent first. Chronic heat (a cooling problem that
// lasts for hours) is a warning, never the red "incident in progress".
function tone(state, online, installed) {
  if (!installed || !online || !state) return "offline"
  if (!state.enabled) return "off"
  for (var i = 0; i < state.incidents.length; i++)
    if (state.incidents[i].end === null && !state.incidents[i].chronic) return "critical"
  // A focus boost helps the app in use; only restrictive changes (demote,
  // cap, squeeze, freeze) count as Conductor intervening.
  for (var j = 0; j < state.interventions.length; j++)
    if (state.interventions[j].module !== "focus_boost") return "intervening"
  if (state.heat && state.heat.state === "chronic") return "chronic"
  return state.mode
}

// Oversized state lines are dropped by parseStateLine; callers can say why.
function oversized(line) { return String(line || "").length > MAX_LINE }

function pct(value) { return Math.round(num(value)) + "%" }
function temp(value) { return value === null || value === undefined ? DASH : Math.round(num(value)) + DEGREE + "C" }
function gb(value) { return num(value).toFixed(1) }

function mb(value) {
  var n = num(value)
  return n >= 1024 ? (n / 1024).toFixed(1) + " GB" : Math.round(n) + " MB"
}

// Compact "how long ago": 45s, 12m, 3h, 2d.
function ago(epochSeconds, nowMs) {
  var t = num(epochSeconds)
  if (t <= 0) return ""
  var s = Math.max(0, Math.floor(num(nowMs) / 1000 - t))
  if (s < 60) return s + "s"
  if (s < 3600) return Math.floor(s / 60) + "m"
  if (s < 86400) return Math.floor(s / 3600) + "h"
  return Math.floor(s / 86400) + "d"
}

// A [section] key = true|false lookup in the conductor config.toml, enough
// for the one flag the state dict does not carry. Returns null if absent.
function tomlBool(raw, section, key) {
  var lines = String(raw || "").split("\n")
  var current = ""
  for (var i = 0; i < lines.length; i++) {
    var line = lines[i].replace(/#.*$/, "").trim()
    if (!line) continue
    var head = /^\[\s*([A-Za-z0-9_.-]+)\s*\]$/.exec(line)
    if (head) { current = head[1]; continue }
    if (current !== section) continue
    var kv = /^([A-Za-z0-9_-]+)\s*=\s*(true|false)$/.exec(line)
    if (kv && kv[1] === key) return kv[2] === "true"
  }
  return null
}

// Theme hues by name from the Omarchy theme's colors.toml.
function parseColors(raw) {
  var out = {}
  var lines = String(raw || "").split("\n")
  for (var i = 0; i < lines.length && i < 400; i++) {
    var m = /^\s*([a-z_]+)\s*=\s*"(#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?)"/.exec(lines[i])
    if (m) out[m[1]] = m[2]
  }
  return out
}

// 0..1 share of value in max, for the small bars beside process rows.
function fraction(value, max) {
  var m = num(max)
  if (m <= 0) return 0
  var f = num(value) / m
  return f < 0 ? 0 : (f > 1 ? 1 : f)
}

// Rough distance between two "#rrggbb" colors, 0..1.
function hexDistance(a, b) {
  var pa = /^#([0-9A-Fa-f]{6})/.exec(String(a || ""))
  var pb = /^#([0-9A-Fa-f]{6})/.exec(String(b || ""))
  if (!pa || !pb) return 1
  var d = 0
  for (var i = 0; i < 3; i++) {
    d += Math.abs(parseInt(pa[1].substr(i * 2, 2), 16) - parseInt(pb[1].substr(i * 2, 2), 16))
  }
  return d / (3 * 255)
}

// Advise mode's color: the theme accent, unless the accent is (nearly) the
// theme green that Active uses, in which case a distinct theme hue.
function adviseHue(colors) {
  var c = isObject(colors) ? colors : {}
  if (c.accent && hexDistance(c.accent, c.green) > 0.12) return c.accent
  return c.magenta || c.blue || c.yellow || c.accent || ""
}

// Values -> 0..1 for a sparkline with a fixed range, clamped.
function scale(values, lo, hi) {
  var out = []
  var span = hi - lo
  var src = Array.isArray(values) ? values : []
  for (var i = 0; i < src.length; i++) {
    var v = (num(src[i]) - lo) / (span > 0 ? span : 1)
    out.push(v < 0 ? 0 : (v > 1 ? 1 : v))
  }
  return out
}
