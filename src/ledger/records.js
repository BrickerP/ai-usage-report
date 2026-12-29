  // The archive always lists calendar dates, independent of chart aggregation.
  const pageSize = 50
  let recordEntries = []
  let recordPage = Number(payload.dataset.page) || 0
  let previousFilter
  const archiveFilter = $('filter')
  const searchKey = (text) =>
    text
      .normalize('NFKC')
      .trim()
      .toLowerCase()
      .replace(/[\s_/-]+/g, '-')
  const recordScope = () =>
    [state.family, state.model && visibleName(state.model)].filter(Boolean).join(' / ') || 'All usage'

  function records() {
    const query = archiveFilter.value.trim()
    const filter = JSON.stringify([state.start, state.end, state.family, state.model, query])
    if (previousFilter !== undefined && previousFilter !== filter) recordPage = 0
    previousFilter = filter
    const terms = query.split(/\s+/)
    const dateTerms = terms.filter((t) => /^\d{4}([/-]\d{1,2}){0,2}$/.test(t))
    const needle = searchKey(terms.filter((t) => !dateTerms.includes(t)).join(' '))
    const familyTerm = !state.family && [...catalog.keys()].find((f) => searchKey(f) === needle)
    const dateKeys = dateTerms.map((t) =>
      t
        .split(/[/-]/)
        .map((v) => v.padStart(2, '0'))
        .join('-'),
    )
    recordEntries = []
    for (let i = span(state.start, state.end) - 1; i >= 0; i--) {
      const day = add(state.start, i)
      if (!dateKeys.every((t) => day.startsWith(t))) continue
      const filterModels = needle && !day.includes(needle) && !searchKey(date(day, true)).includes(needle)
      const d = dict.get(day)
      if (!available(d)) {
        if (!filterModels) recordEntries.push({ day, v: null, names: [] })
        continue
      }
      const models = d.models.filter(
        (m) =>
          match(m) &&
          (!filterModels ||
            (familyTerm
              ? familyTerm === m.family
              : searchKey(m.family).includes(needle) ||
                searchKey(m.name).includes(needle) ||
                searchKey(m.family + ' ' + m.name).includes(needle))),
      )
      if (filterModels && !models.length) continue
      // Only move the detail view to a scope that reproduces this exact subtotal.
      let focus
      if (filterModels) {
        const { family, name } = models[0]
        const matchesFamily = models.every((m) => m.family === family) &&
          models.length === d.models.filter((m) => m.family === family).length
        if (!state.model && matchesFamily && (models.length > 1 || searchKey(family) === needle)) {
          focus = { family, model: '' }
        } else if (models.length === 1) {
          focus = { family, model: name }
        }
      }
      let v
      if (!filterModels) v = total([d])
      else if (focus) v = total([d], focus.family, focus.model)
      else {
        const tokens = sum(models, (m) => m.tokens)
        const cache = models.some((m) => m.tokens && m.cache == null) ? null : sum(models, (m) => m.cache)
        v = {
          tokens,
          cost: sum(models, (m) => m.cost),
          cache,
          unpriced: models.some((m) => m.unpriced),
          ratio: tokens && cache != null ? cache / tokens : null,
        }
      }
      const amount = (field) => (models.some((m) => m[field] != null) ? sum(models, (m) => m[field]) : null)
      const names = filterModels ? models.map((m) => m.name) : []
      recordEntries.push({ day, v, names, focus, gateway: amount('gateway'), external: amount('external') })
    }

    const n = recordEntries.length
    const missing = recordEntries.filter((entry) => !entry.v).length
    $('count').textContent = query
      ? n + ' matching ' + (n === 1 ? 'date' : 'dates')
      : n - missing + ' / ' + n + ' days'
    $('recdates').textContent = query
      ? n + ' matching ' + (n === 1 ? 'date' : 'dates') + ' · ' + recordScope()
      : periodText(state.start, state.end)
    document.querySelector('#history [data-action="csv"]').disabled = !n
    renderPage(recordPage)
  }

  function renderPage(page) {
    const n = recordEntries.length
    const pages = Math.max(1, Math.ceil(n / pageSize))
    recordPage = Math.max(0, Math.min(page, pages - 1))
    const offset = pageSize * recordPage
    $('record-pages').hidden = pages <= 1
    $('record-page').textContent = 'Page ' + (recordPage + 1) + ' of ' + pages
    document.querySelector('[data-action="prev-page"]').disabled = recordPage === 0
    document.querySelector('[data-action="next-page"]').disabled = recordPage === pages - 1
    $('records').scrollTop = 0
    $('records').innerHTML = n
      ? '<div class="rec kicker"><span>Date</span><span>Tokens</span><span>Est. cost</span><span>Cache</span></div>' +
        recordEntries
          .slice(offset, offset + pageSize)
          .map(({ day, v, names, focus }) => {
            const target = focus
              ? ` data-record-family="${esc(focus.family)}" data-record-model="${esc(focus.model)}"`
              : names.length ? ' data-full-day' : ''
            const note = !v
              ? 'No record'
              : focus
                ? visibleName(focus.model || focus.family)
                : names.length
                  ? names.length + ' matching models · opens full day'
                  : partialDay(day)
                    ? 'Partial day'
                    : ''
            return `<button class="rec" data-day="${day}"${target}><span>${day}${note ? '<small class="matchLabel">' + esc(note) + '</small>' : ''}</span><span>${v ? number(v.tokens) : '—'}</span><span>${v ? fee(v) : '—'}</span><span>${v ? percent(v.ratio) : '—'}</span>${icon('right')}</button>`
          })
          .join('')
      : '<p class="recEmpty" role="status">No matching records. Try another date, family or model.</p>'
    syncActiveDay()
  }
  archiveFilter.addEventListener('input', records)

  function downloadLedger(content, type, extension) {
    const slug = (state.model || state.family || 'all').replace(/[^\p{L}\d.\-_]+/gu, '-').slice(0, 90)
    const a = document.createElement('a')
    a.download = extension === 'html'
      ? 'ledger-' + first + '-to-' + last + '.html'
      : 'usage-' + slug + '-' + state.start + '-' + state.end + '.csv'
    const url = URL.createObjectURL(new Blob([content], { type: type + ';charset=utf-8' }))
    a.href = url
    document.body.append(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 30000)
  }

  function exportCSV() {
    if (!recordEntries.length) return
    const field = (value) => {
      if (value == null) return ''
      if (typeof value !== 'string') return String(value)
      const text = value.replace(/[\r\n\t]/g, ' ')
      const safe = /^[\s\u200B-\u200F]*[=+@-]/.test(text.normalize('NFKC')) ? "'" + text : text
      return '"' + safe.replaceAll('"', '""') + '"'
    }
    const lines = [
      'date,status,family,model,matching_models,tokens,estimated_usd,unpriced_usage,cache_tokens,cache_share_pct,oneapi_metered_cny,external_keys_estimated_cny',
    ]
    for (const { day, v, names, gateway, external } of recordEntries) {
      lines.push(
        [
          day,
          !v ? 'missing' : partialDay(day) ? 'partial' : 'recorded',
          state.family,
          state.model,
          names.join(' | '),
          v?.tokens,
          v && (!v.unpriced || v.cost) ? v.cost.toFixed(8) : null,
          v?.unpriced,
          v?.ratio != null ? v.cache : null,
          v?.ratio != null ? (100 * v.ratio).toFixed(6) : null,
          gateway?.toFixed(6),
          external?.toFixed(6),
        ]
          .map(field)
          .join(','),
      )
    }
    downloadLedger('\uFEFF' + lines.join('\r\n') + '\r\n', 'text/csv', 'csv')
  }

  function openExport() {
    const n = recordEntries.length
    openBox(
      'Export',
      `<p>${esc(recordScope())} · ${periodText(state.start, state.end)}</p>
    <button class="option" data-action="csv" ${n ? '' : 'disabled'}>${icon('table')}<span>Download CSV</span><small class="push">${n} ${n === 1 ? 'date' : 'dates'}</small>${icon('download')}</button>
    <p>${archiveFilter.value.trim() ? 'Only matching daily records are included.' : 'One row per calendar date.'} Blank values indicate missing or unavailable data.</p>
    <button class="option" id="download-html">${icon('download')}<span>Download HTML</span><small class="push">Interactive · offline</small></button>
    <p>Includes the full ledger (${periodText(first, last)}). Opens in the current view unless the link specifies another one.</p>`,
    )
    $('dlg')
      .querySelector('[data-action="csv"]')
      .addEventListener('click', () => modal.close())
    $('download-html').addEventListener('click', () => {
      const copy = pristine.cloneNode(true)
      copy.dataset.themeChoice = document.documentElement.dataset.themeChoice
      copy.querySelector('#usage-details').open = $('usage-details').open
      copy.querySelector('#ledger-loader')?.remove()
      const payload = copy.querySelector('#payload')
      payload.textContent = JSON.stringify(db).replaceAll('<', '\\u003c')
      payload.dataset.view = viewParams().toString()
      payload.dataset.page = String(recordPage)
      payload.dataset.more = String(state.more)
      copy.querySelector('#filter').setAttribute('value', archiveFilter.value)
      copy.querySelector('#history').open = $('history').open
      downloadLedger('<!doctype html>\n' + copy.outerHTML, 'text/html', 'html')
      modal.close()
    })
  }
