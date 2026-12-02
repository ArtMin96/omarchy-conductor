import QtQuick

// Small smooth line chart of pre-scaled (0..1) series, newest sample at the
// right edge, with an optional soft gradient under the first series and a dot
// on its latest value. It repaints only when its data or size changes, and
// only while visible; a hidden chart just remembers that it is stale.
// Cooperative canvas rendering as in crmne/omastats ui/HistoryGraph.qml (MIT).
Canvas {
  id: root

  property var series: []        // array of arrays of 0..1 values
  property var colors: []        // one color per series
  property int capacity: 60      // samples spanning the full width
  property real lineWidth: 1.5
  property bool fill: false      // shade the area under the first series
  property bool dot: false       // mark the latest value of the first series
  property real fillAlpha: 0.22
  property bool stale: false

  antialiasing: true
  renderStrategy: Canvas.Cooperative

  function schedule() {
    if (visible && width > 0 && height > 0) requestPaint()
    else stale = true
  }

  onSeriesChanged: schedule()
  onColorsChanged: schedule()
  onWidthChanged: schedule()
  onHeightChanged: schedule()
  onVisibleChanged: if (visible && stale) { stale = false; requestPaint() }

  function rgba(c, a) {
    var q = Qt.color(c || "white")
    return Qt.rgba(q.r, q.g, q.b, a)
  }

  onPaint: {
    var ctx = getContext("2d")
    ctx.reset()
    var all = Array.isArray(root.series) ? root.series : []
    var n = Math.max(2, root.capacity)
    var step = width / (n - 1)
    var pad = root.lineWidth / 2 + (root.dot ? 2 : 0)
    var usable = Math.max(1, height - pad * 2)

    // Draw the first series last so it sits on top.
    for (var s = all.length - 1; s >= 0; s--) {
      var values = Array.isArray(all[s]) ? all[s] : []
      var len = values.length
      if (len < 2) continue
      var start = Math.max(0, len - n)
      var pts = []
      for (var i = start; i < len; i++) {
        var v = Math.max(0, Math.min(1, Number(values[i]) || 0))
        pts.push({ x: width - (len - 1 - i) * step - (root.dot ? 3 : 0), y: pad + (1 - v) * usable })
      }
      var color = root.colors[s] || "white"

      // Smooth path through the midpoints between samples.
      ctx.beginPath()
      ctx.moveTo(pts[0].x, pts[0].y)
      for (var k = 1; k < pts.length - 1; k++) {
        var mx = (pts[k].x + pts[k + 1].x) / 2
        var my = (pts[k].y + pts[k + 1].y) / 2
        ctx.quadraticCurveTo(pts[k].x, pts[k].y, mx, my)
      }
      var last = pts[pts.length - 1]
      ctx.lineTo(last.x, last.y)

      if (root.fill && s === 0) {
        ctx.save()
        ctx.lineTo(last.x, height)
        ctx.lineTo(pts[0].x, height)
        ctx.closePath()
        var grad = ctx.createLinearGradient(0, 0, 0, height)
        grad.addColorStop(0, root.rgba(color, root.fillAlpha))
        grad.addColorStop(1, root.rgba(color, 0))
        ctx.fillStyle = grad
        ctx.fill()
        ctx.restore()
        // Re-trace the line on its own (the fill closed the path).
        ctx.beginPath()
        ctx.moveTo(pts[0].x, pts[0].y)
        for (var j = 1; j < pts.length - 1; j++) {
          ctx.quadraticCurveTo(pts[j].x, pts[j].y, (pts[j].x + pts[j + 1].x) / 2, (pts[j].y + pts[j + 1].y) / 2)
        }
        ctx.lineTo(last.x, last.y)
      }

      ctx.strokeStyle = s === 0 ? color : root.rgba(color, 0.7)
      ctx.lineWidth = root.lineWidth
      ctx.lineJoin = "round"
      ctx.lineCap = "round"
      ctx.stroke()

      if (root.dot && s === 0) {
        ctx.beginPath()
        ctx.arc(last.x, last.y, root.lineWidth + 1, 0, Math.PI * 2)
        ctx.fillStyle = color
        ctx.fill()
      }
    }
  }
}
