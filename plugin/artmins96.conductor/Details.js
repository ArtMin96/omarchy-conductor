.pragma library

// Conductor's detail views (CPU cores, memory, GPU): argv for the CLI call and
// a defensive normalizer for its JSON. Everything shown is data from the
// daemon, so strings are capped and stripped of control characters, numbers
// are checked, and lists are bounded. Text sinks are PlainText regardless.

var KINDS = ["cpu", "memory", "gpu"]
var MAX_OUTPUT = 262144
var MAX_TEXT = 120
var MAX_CORES = 256
var MAX_TOP = 8
var MAX_ENGINES = 16
var MAX_SPARK = 60
var DASH = "—"

function validKind(kind) { return KINDS.indexOf(String(kind)) !== -1 }

// conductor details <kind> --json: an argv array, never a shell string.
function argv(bin, kind) {
  return bin && validKind(kind) ? [bin, "details", String(kind), "--json"] : null
}

// conductor details <kind> --stream: ONE long-lived process for as long as a detail
// view is open (one JSON line every 1.5 s), instead of a new CLI per refresh.
function streamArgv(bin, kind) {
  return bin && validKind(kind) ? [bin, "details", String(kind), "--stream"] : null
}

// A stream line that reports a daemon error ({"ok": false, ...}).
function isError(line) {
  var s = String(line || "")
  if (!s || s.length > MAX_OUTPUT) return false
  try { var r = JSON.parse(s); return !!r && typeof r === "object" && r.ok === false } catch (e) { return false }
}

function num(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return null
  var n = Number(value)
  return isFinite(n) ? n : null
}

function text(value, max) {
  if (value === null || value === undefined) return ""
  var s = String(value).replace(/[\x00-\x1f\x7f]/g, " ")
  var limit = max || MAX_TEXT
  return s.length > limit ? s.slice(0, limit - 1) + "…" : s
}

function obj(value) { return value !== null && typeof value === "object" && !Array.isArray(value) ? value : {} }
function arr(value, max) { return Array.isArray(value) ? value.slice(0, max) : [] }

function proc(raw) {
  var r = obj(raw)
  return { pid: num(r.pid), label: text(r.label), cpu_pct: num(r.cpu_pct), rss_mb: num(r.rss_mb) }
}

function normalizeCpu(r) {
  var load = obj(r.load)
  var pol = obj(r.policy)
  return {
    kind: "cpu", warm: r.warm === true,
    usage: num(r.usage), freq_mhz: num(r.freq_mhz), temp_c: num(r.temp_c),
    throttle_per_s: num(r.throttle_per_s), throttled_pct: num(r.throttled_pct),
    load: { load1: num(load.load1), load5: num(load.load5), load15: num(load.load15),
            running: num(load.running), tasks: num(load.tasks) },
    policy: { driver: text(pol.driver, 40), governor: text(pol.governor, 40), epp: text(pol.epp, 40),
              min_mhz: num(pol.min_mhz), max_mhz: num(pol.max_mhz), base_mhz: num(pol.base_mhz) },
    power_profile: text(r.power_profile, 40),
    cores: arr(r.cores, MAX_CORES).map(function(c) {
      c = obj(c)
      return { cpu: num(c.cpu), usage: num(c.usage), iowait: num(c.iowait), freq_mhz: num(c.freq_mhz),
               core: num(c.core), temp_c: num(c.temp_c) }
    }).filter(function(c) { return c.cpu !== null }),
    top: arr(r.top, MAX_TOP).map(proc)
  }
}

function normalizeMemory(r) {
  var swap = obj(r.swap)
  var psi = obj(r.psi)
  var o = obj(r.oomd)
  return {
    kind: "memory", warm: true,
    total: num(r.total), used: num(r.used), available: num(r.available), free: num(r.free),
    apps: num(r.apps), cached: num(r.cached), buffers: num(r.buffers), shared: num(r.shared),
    dirty: num(r.dirty), swap_cached: num(r.swap_cached),
    swap: { total: num(swap.total), used: num(swap.used) },
    zram: arr(r.zram, 8).map(function(z) {
      z = obj(z)
      return { name: text(z.name, 32), algorithm: text(z.algorithm, 32), disksize: num(z.disksize),
               orig: num(z.orig), compr: num(z.compr), mem_used: num(z.mem_used), ratio: num(z.ratio) }
    }),
    swaps: arr(r.swaps, 16).map(function(s) {
      s = obj(s)
      var kind = ["zram", "file", "partition"].indexOf(String(s.kind)) !== -1 ? String(s.kind) : "partition"
      return { name: text(s.name, 80), kind: kind, size: num(s.size), used: num(s.used), priority: num(s.priority) }
    }),
    psi: { some10: num(psi.some10), some60: num(psi.some60), full10: num(psi.full10), full60: num(psi.full60) },
    oomd: { running: o.running === true, watched: o.watched === true, limit_pct: num(o.limit_pct),
            duration_s: num(o.duration_s), swap_limit_pct: num(o.swap_limit_pct),
            pressure_full10: num(o.pressure_full10), headroom_pct: num(o.headroom_pct),
            swap_used_pct: num(o.swap_used_pct) },
    top: arr(r.top, MAX_TOP).map(proc)
  }
}

function normalizeGpu(r) {
  var f = obj(r.freq)
  var src = obj(r.sources)
  return {
    kind: "gpu", warm: r.warm === true, available: r.available === true,
    name: text(r.name, 60), driver: text(r.driver, 32), card: text(r.card, 16),
    freq: { act: num(f.act), cur: num(f.cur), min: num(f.min), max: num(f.max), boost: num(f.boost) },
    rc6_pct: num(r.rc6_pct), busy_pct: num(r.busy_pct), clients: num(r.clients),
    engines: arr(r.engines, MAX_ENGINES).map(function(e) {
      e = obj(e)
      return { name: text(e.name, 32), busy_pct: num(e.busy_pct) }
    }).filter(function(e) { return e.name !== "" }),
    procs: arr(r.procs, MAX_TOP).map(function(p) {
      p = obj(p)
      return { pid: num(p.pid), label: text(p.label), busy_pct: num(p.busy_pct), mem_mb: num(p.mem_mb),
               clients: num(p.clients) }
    }),
    sources: { freq: src.freq === true, rc6: src.rc6 === true, fdinfo: src.fdinfo === true }
  }
}

// CLI output (pretty JSON, or a {ok,data} wrapper) -> normalized object, or
// null for garbage, oversized output, or an unknown kind.
function parse(output) {
  var s = String(output || "")
  if (!s || s.length > MAX_OUTPUT) return null
  var raw
  try { raw = JSON.parse(s) } catch (e) { return null }
  if (raw && typeof raw === "object" && raw.data && typeof raw.data === "object" && "ok" in raw) raw = raw.data
  var r = obj(raw)
  if (r.kind === "cpu") return normalizeCpu(r)
  if (r.kind === "memory") return normalizeMemory(r)
  if (r.kind === "gpu") return normalizeGpu(r)
  return null
}

// Append to a bounded series (a new array, so bindings update).
function push(series, value, max) {
  var out = Array.isArray(series) ? series.slice(Math.max(0, series.length - (max || MAX_SPARK) + 1)) : []
  out.push(num(value) === null ? 0 : num(value))
  return out
}

// ------------------------------------------------------------ formatting

function pct(value) { return num(value) === null ? DASH : Math.round(value) + "%" }
function pct1(value) { return num(value) === null ? DASH : Number(value).toFixed(1) + "%" }
function temp(value) { return num(value) === null ? DASH : Math.round(value) + "°C" }
function mhz(value) { return num(value) === null ? DASH : Math.round(value) + " MHz" }
function ghz(value) { return num(value) === null ? DASH : (value / 1000).toFixed(1) }

function bytes(value) {
  var n = num(value)
  if (n === null) return DASH
  if (n >= 1073741824) return (n / 1073741824).toFixed(1) + " GB"
  if (n >= 1048576) return Math.round(n / 1048576) + " MB"
  if (n >= 1024) return Math.round(n / 1024) + " KB"
  return Math.round(n) + " B"
}

function mb(value) {
  var n = num(value)
  if (n === null) return DASH
  return n >= 1024 ? (n / 1024).toFixed(1) + " GB" : Math.round(n) + " MB"
}

function frac(value, max) {
  var v = num(value), m = num(max)
  if (v === null || m === null || m <= 0) return 0
  var f = v / m
  return f < 0 ? 0 : (f > 1 ? 1 : f)
}

// Logical CPUs grouped by physical core: [{core, temp_c, cpus: [core rows]}].
function coreGroups(cores) {
  var groups = []
  var byCore = {}
  var list = Array.isArray(cores) ? cores : []
  for (var i = 0; i < list.length; i++) {
    var c = list[i]
    var key = c.core === null ? "cpu" + c.cpu : "core" + c.core
    if (!byCore[key]) {
      byCore[key] = { core: c.core, temp_c: c.temp_c, cpus: [] }
      groups.push(byCore[key])
    }
    byCore[key].cpus.push(c)
  }
  groups.sort(function(a, b) { return (a.core === null ? 1e9 : a.core) - (b.core === null ? 1e9 : b.core) })
  return groups
}

var ENGINE_KEYS = ["render", "video", "video-enhance", "copy", "compute"]
function engineKey(name) {
  var k = String(name)
  return ENGINE_KEYS.indexOf(k) !== -1 ? k.replace("-", "") : ""
}
