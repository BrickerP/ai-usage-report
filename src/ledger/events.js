  const modal = $('modal')
  function openBox(title, html) {
    hideTip()
    $('dlg-title').textContent = title
    $('dlg').innerHTML = html
    modal.showModal()
    modal.scrollTop = 0
  }
  function comparisonNote() {
    if (delayedScope()) return 'Comparisons are paused because this source has not refreshed successfully.'
    if (!priorOK()) return 'There is no complete preceding date range for comparison.'
    return `We compare ${paired.length} matching dates against ${periodText(priorStart, priorEnd)}. A missing date removes its counterpart from the comparison.${partialDay(state.end) ? ' The latest date is still in progress.' : ''}`
  }
  function about() {
    const a = account(current),
      whole = total(current),
      names = [
        ...new Set(
          current.flatMap((r) => r.models.filter((m) => match(m) && m.unpriced).map((m) => m.name)),
        ),
      ]
    openBox(
      'Methodology',
      `<p>${esc(recordScope())} · ${periodText(state.start, state.end)}</p>
 <h3>Estimated API value · USD</h3><p>Codex, Claude, and Gemini use published API rates where available. Older records may retain estimates. Cursor uses dashboard charges. Other models use gateway quota and external key estimates, converted at $0.14 per yuan. This value does not measure personal spending.</p>
 <div class="flex"><span>Known value</span><b>${current.length ? fee(whole) : '—'}</b></div>
 ${names.length ? `<p class="hot">* Incomplete pricing for ${names.map(esc).join(', ')}. Calls without a price still count toward tokens.</p>` : ''}
 <h3>One API quota · CNY</h3><p>Only traffic routed through One API counts here. The main account reports metered quota. Additional keys use observed rates for the same model. Repricing a rolling window can lower the estimate even as usage grows. These amounts overlap with the estimate above.</p>
 ${a.amt == null && a.other == null ? '<p>No gateway rows for this selection.</p>' : `<div class="flex"><span>Main account</span><b>${money(a.amt, '¥')}</b></div><div class="flex"><span>Other keys · estimated</span><b>${money(a.other, '¥')}</b></div><div class="flex"><span>Combined known estimate</span><b>${money((a.amt || 0) + (a.other || 0), '¥')}</b></div><p>${gatewayNote()} One yuan equals 250,000 units of quota. Unpriced external calls are excluded.</p>`}
 <h3>Coverage and changes</h3><p>${comparisonNote()} An asterisk marks incomplete pricing. Comparisons use only known amounts. A missing price for an entire period prevents a cost comparison. Daily averages use recorded dates only. Weeks begin on Monday. Week and month totals stay within your selected dates.</p>
 <h3>Cache share</h3><p>Cache reads and writes divided by total tokens for the selected scope. Reasoning is already included in output. A dash means the data lacks a complete breakdown or the token total is zero.</p>`,
    )
  }
  function gatewayNote() {
    return validDate(db.gatewayStart) ? 'One API history starts ' + date(db.gatewayStart, true) + '.' : ''
  }
  function sources() {
    const missing = dates.filter((_, i) => rows[i] == null)
    const sourceRow = (source) => {
      const end = source.window_end
        ? 'Coverage window end · ' + date(source.window_end, true)
        : 'No coverage date'
      const event = validDate(source.last_event_day)
        ? ' · Last activity ' + date(source.last_event_day, true)
        : ''
      return `<section class="source-status">
      <div class="flex"><b>${esc(source.label)}</b><span class="${source.status === 'Current' ? 'fine' : 'hot'}">${source.status}</span></div>
      <p>Last success · ${esc(localTime(source.last_success_at) || '—')}${event}
      <br>Last attempt · ${esc(localTime(source.attempted_at) || '—')}<br>${end}
      ${source.error ? '<br><span class="hot">Error · ' + esc(source.error) + '</span>' : ''}</p>
    </section>`
    }
    openBox(
      'Data coverage',
      `<p>${embedded ? 'Offline snapshot' : 'Published data'} · ${esc(captured || 'Time unavailable')} · ${esc(timezone)}</p>
    <h3>${dayCount()}</h3><p>${periodText(state.start, state.end)} · ${esc(recordScope())}</p>
    ${missing.length ? `<details class="missing-dates"><summary>${missing.length} missing ${missing.length === 1 ? 'date' : 'dates'}${icon('down')}</summary><p>${missing.join(', ')}</p></details>` : ''}
    <p>${comparisonNote()}</p>
    <h3>Source status at capture</h3>
    ${freshness.map(sourceRow).join('')}
    <p>${gatewayNote()}${partialDay(last) ? ' The last day may still change.' : ''}${ageing ? ' This snapshot is ' + ageing + (ageing === 1 ? ' day' : ' days') + ' old.' : ''}</p>
    ${embedded ? '' : '<button class="solid repeat" data-action="refresh">Reload data</button>'}`,
    )
  }
  function changeScope(f, m = '') {
    if (modal.open) modal.close()
    state.family = f
    state.model = m
    state.more = false
    archiveFilter.value = ''
    render()
    window.scrollTo({ top: 0, behavior: 'instant' })
  }
  function changeRange(a, b, p) {
    backRange = null
    state.start = a < first ? first : a
    state.end = b
    state.period = p
    state.grain = automatic(state.start, b)
    state.more = false
    if (state.day < a || state.day > b) state.day = null
    render()
  }
  function move(n) {
    const length = span(state.start, state.end)
    let start = add(state.start, n * length),
      end = add(state.end, n * length)
    if (start < first) {
      start = first
      end = add(start, length - 1)
    }
    if (end > last) {
      end = last
      start = add(last, 1 - length)
    }
    changeRange(start, end, end === last && [7, 30, 90].includes(length) ? String(length) : 'custom')
  }
  function changeGrain(grain) {
    state.grain = grain
    hideTip()
    normalizeGrain()
    rangeSummary()
    draw()
    showDay()
    saveView()
  }
  modal.addEventListener('click', (e) => {
    if (e.target === modal) {
      const r = modal.getBoundingClientRect()
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
        modal.close()
    }
  })
  document.addEventListener('click', (e) => {
    const el = e.target.closest('button')
    if (!el || el.disabled) return
    const d = el.dataset
    if (d.period)
      return changeRange(d.period === 'all' ? first : add(last, 1 - Number(d.period)), last, d.period)
    if (d.grain) return changeGrain(d.grain)
    if (d.mode) {
      state.mode = d.mode
      makeSeries()
      draw()
      ranking()
      saveView()
      for (const button of document.querySelectorAll('[data-mode]'))
        button.setAttribute('aria-pressed', button.dataset.mode === state.mode)
      return
    }
    if (d.rank != null) {
      const key = ranked[Number(d.rank)].key
      return state.family ? changeScope(state.family, key) : changeScope(key)
    }
    if (d.family != null) return changeScope(d.family, d.model || '')
    if (d.day) {
      if (d.recordFamily) changeScope(d.recordFamily, d.recordModel)
      else if (d.fullDay != null) {
        archiveFilter.value = ''
        records()
      }
      if (state.day !== d.day) pickDay(d.day)
      $('inspect').scrollIntoView({ block: 'center' })
      return
    }
    switch (d.action) {
      case 'about':
        about()
        break
      case 'choose':
        choose()
        break
      case 'sources':
        sources()
        break
      case 'export':
        openExport()
        break
      case 'refresh':
        location.reload()
        break
      case 'family':
        changeScope(state.family)
        break
      case 'resetScope':
        changeScope(state.model ? state.family : '')
        break
      case 'custom':
        custom()
        break
      case 'prior':
        move(-1)
        break
      case 'next':
        move(1)
        break
      case 'backrange':
        if (backRange) {
          Object.assign(state, backRange, { day: null })
          backRange = null
          render()
        }
        break
      case 'close':
        modal.close()
        break
      case 'deselect':
        pickDay(null)
        break
      case 'peak':
      case 'expense':
        dive(peaks[d.action])
        break
      case 'inspect':
        dive(
          state.day ? bins.findIndex((b) => b.start <= state.day && b.end >= state.day) : bins.length - 1,
        )
        break
      case 'yesterday':
        pickDay(add(state.day, -1))
        break
      case 'tomorrow':
        pickDay(add(state.day, 1))
        break
      case 'remaining':
        state.more = true
        ranking()
        $('btitle').scrollIntoView({ block: 'start' })
        break
      case 'more':
        state.more = !state.more
        ranking()
        break
      case 'prev-page':
        renderPage(recordPage - 1)
        break
      case 'next-page':
        renderPage(recordPage + 1)
        break
      case 'csv':
        exportCSV()
        break
    }
  })
  let resizeTimer
  window.addEventListener('resize', () => {
    cancelAnimationFrame(resizeTimer)
    resizeTimer = requestAnimationFrame(() => {
      makeSeries()
      draw()
      ranking()
      hideTip()
    })
  })
  window.addEventListener('hashchange', () => {
    loadView()
    render()
  })
  loadView()
  render()
})().catch((err) => {
  console.error(err)
  const errorBox = document.createElement('p')
  errorBox.id = 'notice'
  errorBox.setAttribute('role', 'alert')
  errorBox.textContent = 'Unable to display this ledger. Please reload the report.'
  document.body.replaceChildren(errorBox)
})
