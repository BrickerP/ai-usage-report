  function account(list) {
    const pool = state.family ? list.flatMap((d) => d.models.filter(match)) : list
    const a = pool.filter((r) => r.gateway != null),
      b = pool.filter((r) => r.external != null)
    return {
      amt: a.length ? sum(a, (x) => x.gateway) : null,
      other: b.length ? sum(b, (x) => x.external) : null,
      since: list.find((x) => x.gateway != null)?.date,
      count: list.filter((x) => x.gateway != null).length,
    }
  }
  const sourceNames = {
    codex: 'Codex',
    antigravity: 'Antigravity',
    claude: 'Claude',
    cursor: 'Cursor',
    oneapi: 'One API',
  }
  const timezone = db.timezone || 'UTC'
  const clock = new Intl.DateTimeFormat('sv-SE', {
    timeZone: timezone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  })
  function localTime(value) {
    if (!value) return ''
    // An ISO timestamp without an offset is already in the ledger timezone.
    if (
      typeof value === 'string' &&
      /^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?$/.test(value)
    ) {
      return validDate(value.slice(0, 10)) ? value.slice(0, 16).replace('T', ' ') : ''
    }
    const instant = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value)
    return Number.isFinite(+instant) ? clock.format(instant) : ''
  }
  const captured = localTime(db.generatedAt)
  const captureDate = captured.slice(0, 10)
  const today = clock.format(new Date()).slice(0, 10)
  const partialDay = (day) => day === last && day === captureDate
  const ageing = captureDate ? Math.max(0, span(captureDate, today) - 1) : 0
  const freshness = Object.entries(db.sources).map(([id, source]) => {
    const end = validDate(source?.window_end) ? source.window_end : null
    const status =
      source?.status === 'failed'
        ? 'Failed'
        : source?.status !== 'fresh' || !end || end < last
          ? 'Delayed'
          : 'Current'
    return { ...source, id, label: sourceNames[id] || id, window_end: end, status }
  })
  const affected = freshness.filter((s) => s.status !== 'Current')
  const sourceOf = (family) =>
    ({ Codex: 'codex', Claude: 'claude', Cursor: 'cursor' }[family] ||
      (family === 'Gemini' && db.sources.antigravity ? 'antigravity' : 'oneapi'))
  const sourcesOf = (family) =>
    family === 'Codex'
      ? ['codex', 'oneapi']
      : family === 'Gemini' && db.sources.antigravity
        ? ['antigravity', 'oneapi']
        : [sourceOf(family)]
  function sourceNotice(source) {
    const success = localTime(source.last_success_at)
    const when = success && success.slice(0, 10) === captureDate ? success.slice(11) : success
    return source.label + ' ' + source.status.toLowerCase() +
      (when ? ' · last success ' + when : ' · no successful refresh')
  }
  function scopeAffected(source) {
    if (state.family) return sourcesOf(state.family).includes(source.id)
    // No recorded usage in this window: the global stamp still reports the outage.
    return current.some(day => day.models.some(m =>
      (m.tokens || m.cost) && (sourceOf(m.family) === source.id ||
        (source.id === 'oneapi' && m.requests != null))))
  }
  function available(day, f = state.family) {
    if (!day) return false
    if (!f || f === 'Codex') return true
    if (day.models.some((m) => m.family === f && (m.tokens || m.cost))) return true
    const source = sourceOf(f)
    if (source === 'oneapi' && validDate(db.gatewayStart) && day.date < db.gatewayStart) return false
    const src = db.sources[source]
    if (!src || (validDate(src.window_end) && src.window_end >= day.date)) return true
    return !src.window_end && src.status === 'fresh'
  }
  const dayLimit = 180
  const automatic = (a, b) => (span(a, b) <= 90 ? 'day' : span(a, b) <= dayLimit ? 'week' : 'month')
  function normalizeGrain() {
    const tooLong = span(state.start, state.end) > dayLimit
    if (tooLong && state.grain === 'day') state.grain = 'month'
    if (state.grain !== 'day') state.day = null
    const button = document.querySelector('[data-grain=day]')
    button.disabled = tooLong
    button.title = tooLong ? 'Select 180 days or fewer to see daily bars' : ''
  }
  const defaults = () => ({
    start: add(last, -89) < first ? first : add(last, -89),
    end: last,
    period: '90',
    family: '',
    model: '',
    mode: 'tokens',
    day: null,
    more: false,
    grain: 'day',
  })
  let state = defaults(),
    current,
    prev,
    rows = [],
    series = [],
    ranked = [],
    dates = [],
    priorStart,
    priorEnd,
    paired = [],
    pairPrev = [],
    backRange = null
  function loadView() {
    state = defaults()
    backRange = null
    const h = new URLSearchParams(location.hash.slice(1) || payload.dataset.view || location.search)
    state.more = payload.dataset.more === 'true'
    const p = h.get('p') || h.get('range')
    if (['7', '30', '90', 'all'].includes(p)) {
      state.period = p
      state.start = p === 'all' ? first : add(last, 1 - Number(p))
      if (state.start < first) state.start = first
    }
    const a = h.get('a') || h.get('from'),
      b = h.get('b') || h.get('to')
    if (validDate(a) && validDate(b) && a >= first && b <= last && a <= b) {
      state.start = a
      state.end = b
      state.period = 'custom'
    }
    const fam = h.get('family') || h.get('tool') || ''
    const name = [...catalog.keys()].find((k) => k.toLowerCase() === fam.toLowerCase())
    if (name) {
      state.family = name
      if (catalog.get(name).has(h.get('model'))) state.model = h.get('model')
    }
    if (h.get('by') === 'cost') state.mode = 'cost'
    if (validDate(h.get('day')) && h.get('day') >= state.start && h.get('day') <= state.end)
      state.day = h.get('day')
    state.grain = ['day', 'week', 'month'].includes(h.get('g'))
      ? h.get('g')
      : automatic(state.start, state.end)
  }
  function viewParams() {
    const h = new URLSearchParams()
    if (state.period === 'custom') {
      h.set('a', state.start)
      h.set('b', state.end)
    } else h.set('p', state.period)
    for (const [k, v] of [
      ['g', state.grain !== automatic(state.start, state.end) ? state.grain : ''],
      ['family', state.family],
      ['model', state.model],
      ['by', state.mode === 'cost' ? 'cost' : ''],
      ['day', state.day],
    ])
      if (v) h.set(k, v)
    return h
  }
  function saveView() {
    const hash = viewParams().toString()
    const url = new URL(location.href)
    for (const key of ['range', 'p', 'a', 'b', 'from', 'to', 'family', 'tool', 'model', 'g', 'by', 'day'])
      url.searchParams.delete(key)
    url.hash = hash
    try {
      history.replaceState(null, '', url.href)
    } catch {
      if (location.hash.slice(1) !== hash) location.hash = hash
    }
  }
  function pairDays() {
    const offset = dates.length
    priorStart = add(state.start, -offset)
    priorEnd = add(state.start, -1)
    current = daysFor(state.start, state.end).filter((d) => available(d))
    prev = daysFor(priorStart, priorEnd).filter((d) => available(d))
    paired = []
    pairPrev = []
    if (priorStart < first) return
    const previous = new Map(prev.map((d) => [d.date, d]))
    for (const d of current) {
      const p = previous.get(add(d.date, -offset))
      if (p) {
        paired.push(d)
        pairPrev.push(p)
      }
    }
  }
  function delayedScope() {
    return state.family && affected.some(scopeAffected)
  }
  function priorOK() {
    return !delayedScope() && paired.length > 0 && paired.length === current.length && priorStart >= first
  }
  function dayCount() {
    return current.length === dates.length
      ? current.length + (current.length === 1 ? ' day recorded' : ' days recorded')
      : current.length + ' of ' + dates.length + ' days recorded'
  }
  function rangeSummary() {
    const now = total(current),
      old = total(pairPrev),
      main = account(current),
      len = dates.length
    const incompletePrice = now.unpriced || (priorOK() && old.unpriced)
    const compare = (n, p, pp, what, fallback) => {
      if (!priorOK()) return fallback
      if (n == null) return 'No rates available'
      if (p == null) return what === 'cost' ? 'Prior pricing incomplete' : 'No prior data'
      if (p === 0 && !pp) return n ? 'New this period' : 'No change'
      const before = pp ? percent(p) : what === 'cost' ? money(p, '$', p < 100 ? 2 : 0) : short(p)
      return (
        '<span class="flex" title="Compared with ' +
        paired.length +
        ' matched days in ' +
        periodText(priorStart, priorEnd) +
        '">' +
        delta(n, p, pp, what === 'cost' && (now.unpriced || old.unpriced), false) +
        '<span class="secondary">vs ' +
        before +
        '</span></span>'
      )
    }
    const metric = (a, b, c, d, raw, button = false) =>
      `<div class="metric"><div class="kicker">${esc(a)}${button ? '<button data-action="about" aria-label="About ' + esc(a) + '">' + icon('info') + '</button>' : ''}</div><div class="value" data-value="${Number.isFinite(raw) ? raw : ''}" title="${esc(d)}">${b}</div><div class="meta">${c}</div></div>`
    const t = !!current.length,
      avg = now.tokens / (current.length || 1)
    const metered = main.amt != null || main.other != null || !state.family
    const amount = main.amt == null ? '—' : styleMoney(main.amt, '¥')
    const gatewayMeta =
      main.other > 0
        ? `<span class="extra">+ ${money(main.other, '¥', 0)} est. on other keys</span>`
        : main.amt == null
          ? 'No gateway records'
          : 'Main account only'
    const title =
      main.since && validDate(db.gatewayStart) && db.gatewayStart > state.start
        ? 'One API · since ' + date(db.gatewayStart)
        : 'One API · metered'
    $('metrics').innerHTML =
      metric(
        'Total tokens',
        t ? styleToken(now.tokens) : '—',
        compare(
          now.tokens,
          old.tokens,
          false,
          'tokens',
          t ? number(now.tokens) + ' recorded' : 'No records',
        ),
        t ? number(now.tokens) + ' recorded tokens' : 'No records',
        t ? now.tokens : null,
      ) +
      metric(
        'API value · estimated',
        !t
          ? '—'
          : knownCost(now) == null
            ? '<small>Unpriced</small>'
            : styleMoney(now.cost) +
              (incompletePrice ? '<sup class="star" title="Partial cost · known amounts only" aria-label="Partial cost">*</sup>' : ''),
        !t
          ? 'No records'
          : compare(knownCost(now), knownCost(old), false, 'cost',
              now.unpriced ? 'Some usage is unpriced' : 'Based on recorded rates'),
        t ? money(now.cost) + ' in known costs. Open Methodology for pricing.' : 'No records',
        t ? knownCost(now) : null,
        true,
      ) +
      (metered
        ? metric(
            title,
            amount,
            gatewayMeta,
            main.amt == null ? '' : money(main.amt, '¥') + ' in gateway quota. Excludes external keys.',
            main.amt,
            true,
          )
        : metric(
            'Daily average',
            t ? styleToken(avg) : '—',
            compare(avg, old.tokens / (paired.length || 1), false, 'tokens', 'Per recorded day'),
            t ? number(avg) + ' tokens per recorded day' : 'No records',
            t ? avg : null,
          )) +
      metric(
        'Cache share',
        t ? percent(now.ratio).replace('%', '<span class="unit">%</span>') : '—',
        now.ratio == null
          ? 'No cache breakdown'
          : compare(now.ratio, old.ratio, true, 'cache', short(now.cache) + ' cached tokens'),
        'Cache reads and writes as a share of tokens',
        now.ratio,
      )
    $('average').textContent = t ? short(avg) + ' tokens per recorded day' : 'No records for these dates'
    $('pick').innerHTML =
      `${state.family ? dot(shades[state.family] || palette[0]) : icon('grid')}<span>${esc(state.model ? visibleName(state.model) : state.family || 'All usage')}</span>${icon('down')}`
    $('pick').title = state.family
      ? state.family + (state.model ? ' / ' + state.model : '')
      : 'Choose a family or model'
    $('clear').hidden = !state.family
    $('clear').title = state.model ? 'Back to ' + state.family : 'Clear filter'
    $('clear').setAttribute('aria-label', $('clear').title)
    $('comparison').innerHTML =
      `<span>${dayCount()}</span>${priorOK() ? '<span class="vs"> · vs prior ' + len + (len === 1 ? ' day' : ' days') + '</span>' : ''}`
    $('comparison').innerHTML +=
      '<span class="phone-count">' + current.length + '/' + dates.length + ' days</span>'
    $('comparison').title = 'View source coverage and comparison dates'
    $('comparison').classList.toggle('has-family', !!state.family)
    $('dates').textContent = periodText(state.start, state.end)
    for (const [key, field] of [
      ['period', 'period'],
      ['mode', 'mode'],
      ['grain', 'grain'],
    ])
      for (const b of document.querySelectorAll('[data-' + key + ']'))
        b.setAttribute('aria-pressed', b.dataset[key] === state[field])
    $('custom-btn').setAttribute('aria-pressed', state.period === 'custom')
    document.querySelector('[data-action=prior]').disabled = first === state.start
    document.querySelector('[data-action=next]').disabled = last === state.end
    $('backrange').hidden = !backRange
    $('note').textContent =
      (incompletePrice ? '* Some usage is unpriced  ·  ' : '') +
      (partialDay(state.end) ? date(last) + ' is a partial day' : 'Pricing notes')
    const failures = affected.filter((s) => s.status === 'Failed').length
    const late = affected.length - failures
    const issues = [failures && failures + ' failed', late && late + ' delayed'].filter(Boolean).join(' · ')
    const label = issues || (ageing ? ageing + 'd old' : embedded ? 'Snapshot' : 'All sources current')
    const stamp = captured ? captured + ' ' + timezone : 'Unknown capture time'
    const button = $('stamp')
    button.classList.toggle('stale', !!(issues || ageing))
    button.innerHTML = '<span>' + esc(label) + '</span><small>' + esc(stamp) + '</small>'
    button.title = stamp + ' · View data sources'
    button.setAttribute('aria-label', 'Source freshness · ' + label + ' · ' + stamp)
    $('footstamp').textContent = (embedded ? 'Offline snapshot' : 'Published data') + ' · ' + stamp
    const msg = affected.filter(scopeAffected).map(sourceNotice)
    if (delayedScope()) {
      const retained = affected.some((s) => scopeAffected(s) && s.last_success_at)
      msg.push(retained ? 'Retained data · comparisons paused' : 'Comparisons paused')
    }
    if (ageing) msg.push('Snapshot from ' + date(captureDate, true))
    $('warnings').hidden = !msg.length
    $('warnings').innerHTML = msg.length
      ? '<button data-action="sources">' + icon('info') + esc(msg.join(' · ')) + '</button>'
      : ''
  }
  function makeSeries() {
    const previous = group(pairPrev),
      map = group(current),
      mode = state.mode
    ranked = [...map.values()]
      .filter((v) => v.tokens || v.cost)
      .sort((a, b) => b[mode] - a[mode] || b.tokens - a.tokens)
    const fcolors = [
      shades[state.family] || palette[0],
      ...palette.filter((v) => v !== (shades[state.family] || palette[0])),
    ]
    const byVolume = [...ranked].sort((a, b) => b.tokens - a.tokens)
    for (const r of ranked) {
      r.color = state.family ? fcolors[byVolume.indexOf(r) % fcolors.length] : shades[r.key] || palette[6]
      const prior = previous.get(r.key)
      r.was = mode === 'cost' && prior ? knownCost(prior) : (prior?.[mode] ?? 0)
      r.partialCost = r.unpriced || prior?.unpriced
      r.ratio = total(current, state.family || r.key, state.family ? r.key : '').ratio
    }
    const limit = window.innerWidth < 600 ? 4 : 6
    series = byVolume.length <= limit + 1 ? byVolume : byVolume.slice(0, limit)
    if (series.length < ranked.length)
      series.push({ key: 'Other (' + (ranked.length - limit) + ')', color: '#b4b4a9', other: true })
    rows = dates.map((day) => {
      const d = dict.get(day)
      if (!available(d)) return null
      const each = group([d]),
        s = total([d])
      const parts = series.map((k) =>
        k.other ? sum(byVolume.slice(limit), (e) => each.get(e.key)?.tokens) : each.get(k.key)?.tokens || 0,
      )
      return { ...s, parts, each, date: day }
    })
  }
  function render() {
    hideTip()
    normalizeGrain()
    dates = Array.from({ length: span(state.start, state.end) }, (_, i) => add(state.start, i))
    pairDays()
    rangeSummary()
    makeSeries()
    draw()
    ranking()
    usageDetails()
    showDay()
    records()
    saveView()
  }
