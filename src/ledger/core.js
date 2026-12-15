  const glyphs = {
    peak: '<path d="m2 19 7-12 4 6 3-5 6 11Z"/>',
    line: '<path d="m2 16 6-7 6 6 8-10"/><path d="M16 5h6v6"/>',
    probe: '<circle cx="12" cy="12" r="7"/><path d="M12 1v5m0 12v5M1 12h5m12 0h5"/>',

    grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    book: '<path d="M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14"/>',
    down: '<path d="m6 9 6 6 6-6"/>',
    left: '<path d="m15 5-7 7 7 7"/>',
    right: '<path d="m9 5 7 7-7 7"/>',
    calendar: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M7 3v4m10-4v4M3 11h18"/>',
    close: '<path d="m6 6 12 12M18 6 6 18"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.5v.2"/>',
    bars: '<path stroke-width="2.5" d="M4 19v-6m5 6V4m5 15V9m5 10V6"/>',
    dollar: '<path d="M12 2v20m5-16c-2-2-10-2-10 2s10 3 10 8c0 4-8 4-11 1"/>',
    drop: '<path d="M12 4v16m-6-6 6 6 6-6"/>',
    up: '<path d="M5 18 18 5M6 5h12v12"/>',
    fall: '<path d="m5 5 13 13M6 18h12V6"/>',
    table: '<rect x="3" y="4" width="18" height="16" rx="1.5"/><path d="M3 10h18M3 15h18M10 10v10"/>',
    download: '<path d="M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5"/>',
    focus:
      '<circle cx="12" cy="12" r="7"/><path d="M12 1v5m0 12v5M1 12h5m12 0h5"/><circle cx="12" cy="12" r="1.6" fill="currentColor"/>',
  }
  const icon = (k) =>
    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="icon">${glyphs[k]}</svg>`
  document.querySelectorAll('[data-icon]').forEach((el) => (el.outerHTML = icon(el.dataset.icon)))
  $('seal').innerHTML =
    Array.from(
      { length: 24 },
      (_, i) =>
        `<path fill="currentColor" transform="rotate(${i * 15})" d="M-1.2-6.2 -2-23 1.35-23 .64-6.2Z"/>`,
    ).join('') + '<circle r="3.25" fill="currentColor"/>'
  const esc = (s) =>
    String(s)
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;')
      .replaceAll("'", '&#39;')
  const sum = (list, fn) => list.reduce((n, x) => n + (fn(x) ?? 0), 0)
  const number = (n, p = 0) =>
    n.toLocaleString('en-US', { minimumFractionDigits: p, maximumFractionDigits: p })
  const short = (n) => {
    for (const [power, letter] of [
      [1e9, 'B'],
      [1e6, 'M'],
      [1e3, 'K'],
    ])
      if (n >= power) return number(n / power, n / power >= 1000 ? 1 : 2).replace(/\.?0+$/, '') + letter
    return number(n)
  }
  const money = (n, sign = '$', p = 2) =>
    n == null ? '—' : n > 0 && n < 0.01 ? '&lt;' + sign + '0.01' : sign + number(n, p)
  const percent = (n) => (n == null ? '—' : n > 0 && n < 0.001 ? '&lt;0.1%' : number(n * 100, 1) + '%')
  const dayms = 86400000,
    asDate = (k) => new Date(k + 'T00:00:00Z'),
    iso = (x) => new Date(x).toISOString().slice(0, 10),
    add = (k, n) => iso(+asDate(k) + n * dayms),
    span = (a, b) => Math.round((asDate(b) - asDate(a)) / dayms) + 1
  const date = (d, year = false) =>
    asDate(d).toLocaleDateString('en-US', {
      month: 'short',
      day: 'numeric',
      year: year ? 'numeric' : undefined,
      timeZone: 'UTC',
    })
  const periodText = (a, b) =>
    a === b ? date(a, true) : date(a, a.slice(0, 4) !== b.slice(0, 4)) + ' – ' + date(b, true)
  const dict = new Map(db.days.map((x) => [x.date, x])),
    first = db.days[0].date,
    last = db.days.at(-1).date
  const catalog = new Map()
  for (const r of db.days)
    for (const m of r.models) {
      if (!catalog.has(m.family)) catalog.set(m.family, new Set())
      catalog.get(m.family).add(m.name)
    }
  const palette = [
    '#254f64',
    '#bd5636',
    '#c69a44',
    '#71927f',
    '#7b7197',
    '#5f8e9c',
    '#ce8872',
    '#8d834f',
    '#a8a6a0',
  ]
  const shades = {
    Codex: palette[0],
    Claude: palette[1],
    MiniMax: palette[2],
    Kimi: palette[3],
    DeepSeek: palette[4],
    Gemini: '#477e90',
    ERNIE: '#a4744c',
    GLM: '#827f57',
    Grok: '#654e43',
    Cursor: '#577c5f',
  }
  const dot = (c) => `<i class="dot" style="--c:${c}"></i>`
  const visibleName = (k) =>
    k.startsWith('gemini-')
      ? k
          .split('-')
          .map((x) => x.charAt(0).toUpperCase() + x.slice(1))
          .join(' ')
      : k
  const daysFor = (a, b) => db.days.filter((r) => r.date >= a && r.date <= b)
  const match = (m) =>
    (!state.family || m.family === state.family) && (!state.model || m.name === state.model)
  function total(list, family = state.family, model = state.model) {
    let tokens = 0,
      cost = 0,
      cache = 0,
      unknown = false,
      unpriced = false
    for (const d of list) {
      if (!model) {
        const value = family ? d.byFamilyCache?.[family] : d.cache
        if (value == null && d.models.some((m) => (!family || family === m.family) && m.tokens > 0))
          unknown = true
        else cache += value ?? 0
      }
      for (const m of d.models) {
        if ((family && family !== m.family) || (model && m.name !== model)) continue
        tokens += m.tokens
        cost += m.cost
        unpriced ||= m.unpriced
        if (model) {
          if (m.cache == null && m.tokens > 0) unknown = true
          else cache += m.cache || 0
        }
      }
    }
    return { tokens, cost, cache, unpriced, ratio: unknown || !tokens ? null : cache / tokens }
  }
  function group(list, byModel = !!state.family) {
    const map = new Map()
    for (const d of list)
      for (const m of d.models) {
        if (!match(m)) continue
        const key = byModel ? m.name : m.family
        if (!map.has(key)) map.set(key, { key, tokens: 0, cost: 0, unpriced: false })
        const entry = map.get(key)
        entry.tokens += m.tokens
        entry.cost += m.cost
        entry.unpriced ||= m.unpriced
      }
    return map
  }
  const val = (n, k = state.mode) => (k === 'tokens' ? short(n) : money(n, '$', n >= 100 ? 0 : 2))
  // A positive subtotal can be compared even when some calls lack a rate.
  // An unpriced-only period has no dollar baseline, unlike a measured zero.
  const knownCost = (usage) => usage.unpriced && !usage.cost ? null : usage.cost
  function delta(n, old, pp = false, partial = false, showMark = true) {
    if (n == null || old == null) return '<span class="delta">—</span>'
    const change = (pp ? n - old : old ? n / old - 1 : 0) * 100
    const flat = Math.abs(change) < 0.05
    const direction = flat ? '' : change > 0 ? 'up' : 'down'
    let value = flat ? 'Flat' : number(Math.abs(change), 1) + (pp ? ' pp' : '%')
    let title = ''
    if (!old && !pp) value = n ? 'New' : '—'
    else if (!pp && change >= 999) {
      value = (n / old >= 1000 ? short(n / old) : number(n / old, 1)) + '×'
      title = number(change, 1) + '% vs prior period'
    }
    if (partial)
      title = 'Partial cost · known amounts only · ' + money(n) + ' vs ' + money(old)
    const mark = partial && showMark ? '<sup class="hot" aria-label="Partial cost">*</sup>' : ''
    const arrow = flat ? '' : icon(change > 0 ? 'up' : 'fall')
    return `<span class="delta ${direction}"${title ? ' title="' + title + '"' : ''}>${arrow}${value}${mark}</span>`
  }
  const styleToken = (n) => short(n).replace(/([BMK])$/, '<span class="unit">$1</span>')
  const styleMoney = (n, char = '$') =>
    n == null
      ? '—'
      : n > 0 && n < 0.01
        ? money(n, char)
        : `<span class="symbol">${char}</span>${number(n, n < 1000 ? 2 : 0)}`
  function fee(d) {
    return knownCost(d) == null
      ? 'Unpriced'
      : money(d.cost) + (d.unpriced ? '<sup class="hot">*</sup>' : '')
  }
