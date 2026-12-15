  function choose() {
    const all = groupAll()
    openBox(
      'Explore usage',
      `<input id="search" placeholder="Find a family or model…" aria-label="Search families and models" type="search" autocomplete="off"><div id="options"></div>`,
    )
    const search = $('search')
    search.focus()
    function update() {
      const q = search.value.trim().toLowerCase().replaceAll(' ', '-')
      let list = ''
      const option = (f, n = '', meta = '') =>
        `<button data-family="${esc(f)}" data-model="${esc(n)}" class="option ${state.family === f && state.model === n ? 'selected' : ''}">${f ? dot(shades[f] || palette[0]) : icon('grid')}<span>${esc(visibleName(n) || f || 'All usage')}</span><small class="push">${esc(meta)}</small>${icon('right')}</button>`
      if (!q) list += option('', '', 'Reset scope')
      if (!q && state.family) {
        list += option(state.family, '', 'Family total')
        for (const m of all.find((x) => x.f === state.family).models)
          list += option(state.family, m.name, m.tokens == null ? '—' : short(m.tokens))
      }
      for (const { f, t, models } of all) {
        if (!q && state.family === f) continue
        if (!q || f.toLowerCase().includes(q)) list += option(f, '', t == null ? '—' : short(t))
        if (q)
          for (const m of models)
            if (m.name.toLowerCase().replaceAll(' ', '-').includes(q)) list += option(f, m.name, f)
      }
      $('options').innerHTML = list || '<p>No matching models</p>'
    }
    search.addEventListener('input', update)
    search.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault()
        e.stopPropagation()
        const next = $('options').querySelector('button')
        if (next) next.click()
      }
    })
    update()
  }
  function groupAll() {
    const catalogRows = []
    const windowDays = daysFor(state.start, state.end)
    for (const [f, names] of catalog) {
      const covered = windowDays.filter((d) => available(d, f))
      const models = [...names]
        .map((name) => ({ name, tokens: covered.length ? total(covered, f, name).tokens : null }))
        .sort((a, b) => b.tokens - a.tokens)
      catalogRows.push({ f, t: covered.length ? sum(models, (x) => x.tokens) : null, models })
    }
    return catalogRows.sort((a, b) => b.t - a.t)
  }
  function custom() {
    openBox(
      'Choose dates',
      `<p>Available from ${date(first, true)} to ${date(last, true)}</p>
 <form id="dates-form" class="dateform"><label>From<input required id="from" type="date" min="${first}" max="${last}" value="${state.start}"></label><label>Through<input required id="to" type="date" min="${first}" max="${last}" value="${state.end}"></label><button class="solid">Apply dates</button></form>`,
    )
    $('from').oninput = () => {
      $('to').min = $('from').value || first
    }
    $('dates-form').onsubmit = (e) => {
      e.preventDefault()
      const a = $('from').value,
        b = $('to').value
      if (a > b) {
        $('to').min = a
        $('to').reportValidity()
        return
      }
      modal.close()
      changeRange(a, b, 'custom')
    }
  }
