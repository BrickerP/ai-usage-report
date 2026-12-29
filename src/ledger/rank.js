  function ranking() {
    const mode = state.mode,
      all = total(current),
      byCost = mode === 'cost',
      t = all[mode],
      model = state.model
    const changes = !model && priorOK()
    $('rank').classList.toggle('no-change', !changes)
    const heading = model ? 'Model activity' : state.family ? 'Models' : 'Breakdown'
    $('btitle').textContent = heading
    let takeaway = ''
    if (model && t > 0) {
      const context = total(current, state.family, '')
      takeaway = `<b>${esc(visibleName(model))}</b> accounts for <b>${percent(t / context[mode])}</b> of ${esc(state.family)} ${byCost ? 'estimated cost' : 'tokens'}.`
    } else if (all.tokens && all.cost) {
      const spread = [...ranked].sort(
        (a, b) => b.cost / all.cost - b.tokens / all.tokens - (a.cost / all.cost - a.tokens / all.tokens),
      )[0]
      if (spread)
        takeaway = `<b>${esc(visibleName(spread.key))}</b> accounts for <b>${percent(spread.tokens / all.tokens)}</b> of tokens and <b>${percent(spread.cost / all.cost)}</b> of estimated cost.`
    }
    const drillCue =
      !model && ranked.length
        ? `<span class="drill-cue">Select a ${state.family ? 'model for daily activity' : 'row to inspect models'}</span>`
        : ''
    $('insight').innerHTML = takeaway
      ? icon('focus') + '<span>' + takeaway + (drillCue ? ' ' + drillCue : '') + '</span>'
      : drillCue
        ? icon('focus') + drillCue
        : ''
    const items = model
      ? rows
          .filter((r) => r && (r.tokens || r.cost))
          .sort((a, b) => b[mode] - a[mode])
          .map((v) => ({ ...v, key: v.date, color: series[0].color }))
      : ranked
    const amountHeading = (id, name) =>
      `<button data-mode="${id}" aria-pressed="${mode === id}">${name}${mode === id ? icon('drop') : ''}</button>`
    $('rank').innerHTML =
      `<div class="columns"><span class="left">${model ? 'Date' : state.family ? 'Model' : 'Tool / family'}</span><span class="left">${innerWidth < 600 ? '' : byCost ? 'Cost' : 'Token'} share</span>${amountHeading('tokens', 'Tokens')}${amountHeading('cost', 'Est. cost')}<span class="cachecell">Cache</span>${changes ? `<span class="changecell" title="Change versus the preceding period">${byCost ? 'Cost Δ' : 'Tokens Δ'}</span>` : ''}<span></span></div>` +
      items
        .slice(0, state.more ? items.length : 10)
        .map((r, i) => {
          const amount = byCost ? knownCost(r) : r.tokens
          const p = t && amount != null ? amount / t : null
          const source =
            !state.family &&
            affected.find(
              (s) =>
                s.id === sourceOf(r.key) ||
                (s.id === 'oneapi' &&
                  sourcesOf(r.key).includes('oneapi') &&
                  current.some((d) => d.models.some((m) => m.family === r.key && m.requests != null))),
            )
          const label = model ? date(r.date, true) : visibleName(r.key)
          const retained = source && source.last_success_at
            ? `<small class="retained" title="${esc(sourceNotice(source))} · Retained last good data">Retained</small>`
            : ''
          const target = model ? 'data-day="' + r.key + '"' : 'data-rank="' + i + '"'
          const rowHint = model
            ? 'Inspect ' + label
            : state.family
              ? 'Inspect ' + label + ' daily activity'
              : 'Inspect ' + label + ' models'
          return `<button class="row" ${target} title="${esc(rowHint)}">
            <span class="name">${dot(r.color)}<span>${esc(label)}${retained}</span></span>
            <span class="share"><span class="track"><i style="width:${p * 100}%;--c:${r.color}"></i></span><output>${percent(p)}</output></span>
            <span title="${number(r.tokens)}">${short(r.tokens)}</span>
            <span class="amount">${fee(r)}</span><span class="cachecell">${percent(r.ratio)}</span>
            ${changes ? delta(r.nowMatched, r.was, false, byCost && r.partialCost) : ''}${icon('right')}
          </button>`
        })
        .join('') +
      (!items.length ? '<p class="muted" style="padding:18px 0">No records for this selection.</p>' : '')
    $('more').hidden = items.length <= 10
    $('more').textContent = state.more ? 'Show fewer' : 'Show all ' + items.length
    syncActiveDay()
  }
