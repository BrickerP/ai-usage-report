  const graph = $('graph')
  let bins = [],
    geometry,
    hoverDay = -1,
    peaks = {}
  const startWeek = (k) => add(k, -((asDate(k).getUTCDay() + 6) % 7))
  const monthText = (k) => asDate(k).toLocaleDateString('en-US', { month: 'short', timeZone: 'UTC' })
  function bucketize() {
    const grain = state.grain
    const map = new Map()
    dates.forEach((day, i) => {
      const k = grain === 'day' ? day : grain === 'week' ? startWeek(day) : day.slice(0, 7)
      if (!map.has(k))
        map.set(k, {
          start: day,
          end: day,
          count: 0,
          slots: 0,
          tokens: 0,
          cost: 0,
          cache: 0,
          hasCache: true,
          unpriced: false,
          parts: series.map(() => 0),
        })
      const b = map.get(k),
        r = rows[i]
      b.end = day
      b.slots++
      if (!r) return
      b.count++
      b.tokens += r.tokens
      b.cost += r.cost
      b.cache += r.cache
      if (r.ratio == null && r.tokens) b.hasCache = false
      b.unpriced ||= r.unpriced
      b.parts.forEach((_, j) => (b.parts[j] += r.parts[j]))
    })
    bins = [...map.values()]
    for (const b of bins) {
      b.label = grain === 'month' ? monthText(b.start) : date(b.start)
      b.name = grain === 'day' ? date(b.start, true) : periodText(b.start, b.end)
      b.ratio = b.tokens && b.hasCache ? b.cache / b.tokens : null
      b.missing = b.slots - b.count
      b.incomplete = b.missing || partialDay(b.end)
      b.noPrice = b.unpriced && b.cost === 0
    }
  }
  function axis(max, divisions) {
    const raw = (max || 1) / divisions,
      unit = 10 ** Math.floor(Math.log10(raw))
    const step = ([1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 7.5, 8, 10].find((x) => x * unit >= raw) || 10) * unit
    const n = Math.max(1, Math.ceil(max / step))
    return { n, step, limit: step * n }
  }
  function dateTicks(plotWidth, tickX) {
    const n = bins.length
    if (state.grain === 'day' && n > 35 && state.start.slice(0, 7) !== state.end.slice(0, 7)) {
      // Reserve the range boundaries first. Check the actual clamped positions
      // so a month label near an edge cannot collide with the last date.
      const labels = [0, n - 1]
      const spacing = plotWidth < 550 ? 40 : 48
      for (const day of ['01', '15']) {
        for (let i = 1; i < n - 1; i++) {
          if (bins[i].start.slice(-2) !== day) continue
          if (labels.every((j) => Math.abs(tickX(i) - tickX(j)) >= spacing)) labels.push(i)
        }
      }
      return labels.sort((a, b) => a - b)
    }
    const count = Math.max(
      1,
      Math.min(n, Math.floor(plotWidth / (state.grain === 'month' ? 49 : plotWidth < 550 ? 56 : 81))),
    )
    return Array.from({ length: count }, (_, i) => Math.round((i * (n - 1)) / Math.max(1, count - 1)))
  }
  function draw() {
    bucketize()
    const W = graph.clientWidth,
      H = graph.clientHeight,
      small = W < 600,
      n = bins.length
    const l = small ? 41 : 57,
      r = small ? 10 : 15,
      plotW = W - l - r,
      step = plotW / n,
      barW = Math.min(72, step * (n > 110 ? 0.9 : n > 40 ? 0.76 : 0.67))
    const t0 = 19,
      t1 = Math.floor(H * 0.53),
      c0 = t1 + (small ? 39 : 42),
      c1 = H - 26,
      mid = l + plotW / 2
    const x = (i) => l + (i + 0.5) * step,
      amount = bins.map((b) => b.tokens),
      expense = bins.map((b) => b.cost)
    const high = Math.max(...amount),
      highC = Math.max(...expense),
      it = amount.indexOf(high),
      ic = expense.indexOf(highC)
    const tokenScale = axis(high, small ? 3 : 4),
      costScale = axis(highC, 2)
    const yT = (v) => t1 - (v / tokenScale.limit) * (t1 - t0),
      yC = (v) => c1 - (v / costScale.limit) * (c1 - c0)
    geometry = { l, r, W, t0, c1, step, x, yC }
    const labelVal = (v) =>
      v >= 1e3 ? short(v) : number(v, v === 0 || Number.isInteger(v) ? 0 : v < 0.01 ? 4 : v < 1 ? 2 : 1)
    function guides(guide, y, moneyAxis) {
      let svg = ''
      for (let k = 0; k <= guide.n; k++) {
        const yy = y(k * guide.step)
        svg += `<line x1="${l}" x2="${W - r}" y1="${yy}" y2="${yy}" stroke="${k ? '#d9d6cb' : '#aaa99e'}" stroke-width="1" ${k ? 'stroke-dasharray="3 3"' : ''}/><text x="${l - 9}" y="${yy + 3.5}" text-anchor="end">${moneyAxis ? '$' : ''}${labelVal(k * guide.step)}</text>`
      }
      return svg
    }
    let marks = guides(tokenScale, yT, false) + guides(costScale, yC, true)
    marks += `<text class="scale-name" x="${l}" y="${t0 - 8}">TOKENS</text><path d="M${l} ${c0 - 20}h16" stroke="#b7442c" stroke-width="2"/><text class="scale-name" x="${l + 22}" y="${c0 - 17}">EST. COST · USD</text>`
    const tickX = (i) => Math.max(l + 4, Math.min(W - (small ? 18 : 21), x(i)))
    for (const i of dateTicks(plotW, tickX)) {
      marks += `<text class="date-tick" data-date="${bins[i].start}" x="${tickX(i)}" y="${H - 5}" text-anchor="middle">${bins[i].label}</text>`
    }
    const active = bins.findIndex((b) => b.start <= state.day && b.end >= state.day)
    let paths = [],
      runs = [],
      run = []
    bins.forEach((b, i) => {
      const left = x(i) - barW / 2
      if (b.missing) {
        marks += `<rect class="gap-marker" x="${left}" width="${barW}" y="${t1 + 2}" height="4" rx="1"/>`
      }
      if (b.count) {
        let base = 0
        marks += `<g opacity="${active < 0 || active === i ? 1 : 0.59}">`
        b.parts.forEach((v, j) => {
          if (v > 0)
            marks += `<rect x="${left}" y="${yT(base + v)}" width="${barW}" height="${yT(base) - yT(base + v)}" fill="${series[j].color}"/>`
          base += v
        })
        marks += '</g>'
      }
      if (b.count && !b.noPrice) run.push([x(i), yC(b.cost), i])
      else if (run.length) {
        runs.push(run)
        run = []
      }
    })
    if (run.length) runs.push(run)
    for (const points of runs) {
      const path = points.map(([x, y], i) => (i ? 'L' : 'M') + x + ' ' + y).join(' ')
      paths.push(
        `<path d="${path} L${points.at(-1)[0]} ${c1} L${points[0][0]} ${c1} Z" fill="url(#costshade)"/><path d="${path}" stroke="#b44a32" stroke-width="${small ? 1.45 : 1.8}" stroke-linejoin="round" stroke-linecap="round" fill="none"/>`,
      )
      for (const [px, py, j] of points) {
        if (points.length === 1 || n <= 30 || j === active || j === ic)
          paths.push(
            `<circle cx="${px}" cy="${py}" r="${j === ic && highC > 0 ? 3.6 : small ? 1.7 : 2.35}" fill="#b44a32" stroke="#f8f5ec" stroke-width="1"/>`,
          )
      }
    }
    marks += paths.join('')
    if (active >= 0)
      marks += `<path d="M${x(active)} ${t0}V${c1}" stroke="#252724" stroke-dasharray="3 3" opacity=".65"/>`
    function flag(i, y, txt, color) {
      const cx = x(i),
        atLeft = cx < l + 63,
        atRight = cx > W - r - 65
      const anchor = atLeft ? 'start' : atRight ? 'end' : 'middle'
      let tx = cx
      if (y - 9 < t0 && cx < l + 63) tx = l + 67
      if (y - 9 > t1 && y - 9 < c0 - 9 && tx < l + 130) tx = l + 135
      return `<text class="peak" x="${tx}" y="${y - 8}" text-anchor="${anchor}" style="fill:${color}" stroke="#f8f5ec" stroke-width="4" paint-order="stroke">${txt}</text>`
    }
    if (high) marks += flag(it, yT(high), short(high), '#20211e')
    else
      marks += `<text text-anchor="middle" x="${mid}" y="${(t0 + t1) / 2}">${current.length ? 'No usage in this period' : 'No records available'}</text>`
    if (highC) marks += flag(ic, yC(highC), val(highC, 'cost'), '#a43824')
    else if (bins.some((b) => b.noPrice))
      marks += `<text text-anchor="middle" x="${mid}" y="${(c0 + c1) / 2}">Price unavailable</text>`
    graph.innerHTML = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Tokens and estimated cost by ${state.grain}. ${high ? 'Token peak ' + short(high) + ' for ' + bins[it].name : ''}">
 <defs><linearGradient id="costshade" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#c05537" stop-opacity=".16"/><stop offset="100%" stop-color="#c05537" stop-opacity=".015"/></linearGradient></defs>
 <rect id="band" opacity="0" fill="#24221d" y="${t0}" height="${c1 - t0}"/>
 ${marks}
 <g id="probe" opacity="0"><path d="M0 ${t0}V${c1}" stroke="#302e29" stroke-dasharray="3 3" opacity=".6"/><circle id="costdot" r="3.6" fill="#b44a32" stroke="#f8f5ec" stroke-width="1.6"/></g></svg>`
    $('legend').innerHTML =
      series
        .map(
          (r) =>
            `<button ${r.other ? 'data-action="remaining"' : state.model ? 'data-action="family"' : 'data-rank="' + ranked.indexOf(r) + '"'} title="${esc(r.other ? 'See all entries' : state.model ? 'Back to ' + state.family : 'View ' + r.key)}">${dot(r.color)}${esc(visibleName(r.key))}</button>`,
        )
        .join('') +
      (current.length < dates.length
        ? '<button data-action="sources" class="muted"><i class="gapmark"></i>' +
          (dates.length - current.length) +
          ' missing ' +
          (dates.length - current.length === 1 ? 'day' : 'days') +
          '</button>'
        : '')
    peaks = { peak: it, expense: ic }
    for (const [id, key, name] of [
      ['peak', 'tokens', 'Token peak'],
      ['expense', 'cost', 'Cost peak'],
    ]) {
      const b = bins[peaks[id]]
      $(id).hidden = !b[key]
      $(id).innerHTML =
        `${icon(id === 'peak' ? 'peak' : 'line')} <span>${name}</span><strong>${state.grain === 'week' ? 'Week of ' : ''}${b.label}</strong>`
      $(id).title = b.name + ' · ' + val(b[key], key)
    }
    const probeName =
      state.grain === 'day' ? (state.day ? 'Close day' : 'Inspect day') : 'Explore ' + state.grain
    $('inspectBtn').setAttribute('aria-label', probeName)
    $('inspectBtn').innerHTML = icon('probe') + probeName
  }
  function hideTip() {
    hoverDay = -1
    $('tip').hidden = true
    if ($('band')) $('band').setAttribute('opacity', 0)
    if ($('probe')) $('probe').setAttribute('opacity', 0)
  }
  function indexAt(e) {
    return Math.max(
      0,
      Math.min(
        bins.length - 1,
        Math.floor((e.clientX - graph.getBoundingClientRect().left - geometry.l) / geometry.step),
      ),
    )
  }
  function tip(i) {
    const b = bins[i]
    if (!b) return
    hoverDay = i
    const box = $('tip'),
      band = $('band'),
      rect = graph.getBoundingClientRect(),
      { x, step, yC } = geometry
    band.setAttribute('x', x(i) - step * 0.48)
    band.setAttribute('width', step * 0.96)
    band.setAttribute('opacity', 0.065)
    $('probe').setAttribute('transform', 'translate(' + x(i) + ' 0)')
    $('probe').setAttribute('opacity', 1)
    $('costdot').setAttribute('cy', yC(b.cost))
    $('costdot').setAttribute('visibility', b.count && !b.noPrice ? 'visible' : 'hidden')
    const breakdown = series
      .map((s, k) =>
        b.parts[k]
          ? `<div class="tt">${dot(s.color)}<span>${esc(visibleName(s.key))}</span><span>${short(b.parts[k])}</span></div>`
          : '',
      )
      .join('')
    box.innerHTML = `<div>${b.name}${partialDay(b.end) ? ' · partial' : ''}</div>${b.count ? `<strong>${number(b.tokens)} tokens</strong><div class="sub">${fee(b)} · ${percent(b.ratio)} cache</div>${breakdown}${b.slots > 1 ? '<div class="tt">' + b.count + ' / ' + b.slots + ' days · Click to explore</div>' : ''}` : '<strong>No record</strong>'}`
    box.hidden = false
    const left = rect.left + x(i),
      tw = box.offsetWidth,
      th = box.offsetHeight
    box.style.left =
      Math.max(8, Math.min(innerWidth - tw - 8, left + tw + 20 > innerWidth ? left - tw - 16 : left + 16)) +
      'px'
    box.style.top =
      Math.max(8, Math.min(innerHeight - th - 8, rect.top + rect.height * 0.45 - th / 2)) + 'px'
  }
  function dive(i, day = null) {
    const b = bins[i]
    if (!b) return
    hideTip()
    if (state.grain === 'day') {
      pickDay(b.start)
      return
    }
    backRange = { start: state.start, end: state.end, grain: state.grain, period: state.period }
    Object.assign(state, { start: b.start, end: b.end, grain: 'day', period: 'custom', day, more: false })
    render()
  }
  graph.addEventListener('pointermove', (e) => {
    if (e.pointerType !== 'touch') tip(indexAt(e))
  })
  graph.addEventListener('pointerleave', hideTip)
  graph.addEventListener('blur', hideTip)
  window.addEventListener('scroll', hideTip, { passive: true })
  graph.addEventListener('click', (e) => dive(indexAt(e)))
  graph.addEventListener('keydown', (e) => {
    let i =
      hoverDay < 0
        ? state.day
          ? bins.findIndex((b) => b.start <= state.day && b.end >= state.day)
          : bins.length - 1
        : hoverDay
    if (e.key === 'ArrowLeft') i--
    else if (e.key === 'ArrowRight') i++
    else if (e.key === 'Home') i = 0
    else if (e.key === 'End') i = bins.length - 1
    else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      dive(i)
      return
    } else if (e.key === 'Escape') {
      hideTip()
      pickDay(null)
      return
    } else return
    e.preventDefault()
    tip(Math.max(0, Math.min(bins.length - 1, i)))
  })
  function pickDay(day) {
    if (day && state.grain !== 'day')
      return dive(
        bins.findIndex((b) => b.start <= day && day <= b.end),
        day,
      )
    hideTip()
    state.day = day === state.day ? null : day
    draw()
    showDay()
    saveView()
  }
  function syncActiveDay() {
    for (const el of document.querySelectorAll('button[data-day]')) {
      const active = Boolean(
        state.day &&
          el.dataset.day === state.day &&
          !el.dataset.recordFamily &&
          el.dataset.fullDay == null,
      )
      el.classList.toggle('active-day', active)
      if (active) el.setAttribute('aria-current', 'date')
      else el.removeAttribute('aria-current')
    }
  }
  function showDay(scrubbing = false) {
    const view = $('inspect'),
      i = dates.indexOf(state.day)
    view.hidden = i < 0
    syncActiveDay()
    if (i < 0) {
      view.innerHTML = ''
      return
    }
    const r = rows[i]
    const info = r
      ? [
          ['Tokens', number(r.tokens)],
          ['Est. cost', fee(r)],
          ['Cache share', percent(r.ratio)],
          ...componentValues([dict.get(state.day)]),
        ]
      : []
    const top = r ? [...r.each.values()].sort((a, b) => b.tokens - a.tokens)[0] : null
    const panel = `<div class="flex"><h3 id="inspectDate">${date(state.day, true)}</h3><div class="push"></div><button class="mini" data-action="yesterday" aria-label="Previous day" ${i === 0 ? 'disabled' : ''}>${icon('left')}</button><button class="mini" aria-label="Next day" data-action="tomorrow" ${i === dates.length - 1 ? 'disabled' : ''}>${icon('right')}</button><button class="mini" data-action="deselect" aria-label="Clear date">${icon('close')}</button></div>
 <div class="parts" id="dayValues">${r ? info.map(([a, b]) => `<div><span>${a}</span><b>${b}</b></div>`).join('') : 'No record for this date.'}${top && !state.model && top.tokens ? `<div><span>Top</span><b>${esc(top.key)} · ${short(top.tokens)}</b></div>` : ''}</div>
 `
    if (scrubbing) {
      $('inspectorContent').innerHTML = panel
      $('scrub').setAttribute('aria-valuetext', date(state.day, true))
      return
    }
    view.innerHTML = `<div id="inspectorContent">${panel}</div><input type="range" min="0" max="${dates.length - 1}" value="${i}" id="scrub" aria-label="Inspect date" aria-valuetext="${date(state.day, true)}">`
    $('scrub').oninput = (e) => {
      const bar = e.currentTarget
      state.day = dates[Number(bar.value)]
      draw()
      saveView()
      showDay(true)
    }
  }
