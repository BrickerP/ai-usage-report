  // Use account totals when model attribution is incomplete (notably Cursor).
  function componentValues(days) {
    const fields = ['input', 'cacheRead', 'cacheWrite', 'output', 'reasoning']
    const items = []
    for (const day of days) {
      if (!state.family) {
        items.push(day)
        continue
      }
      const models = day.models.filter(m => match(m) && m.tokens > 0)
      if (!models.length) continue
      if (state.model) {
        items.push(...models)
        continue
      }
      const cache = day.byFamilyCache[state.family]
      const writes = day.byFamilyCacheWrite?.[state.family]
      const aggregate = state.family === 'Cursor' ? day.cursor : state.family === 'Claude' ? day.claude : null
      const values = combineComponents(models)
      if (aggregate) {
        values.input = aggregate.input
        values.output = aggregate.output
      }
      if (writes != null && cache != null) {
        values.cacheWrite = writes
        values.cacheRead = cache - writes
      }
      items.push(values)
    }

    function combineComponents(list) {
      const values = {}
      for (const key of fields) {
        const known = list.filter(m => Number.isFinite(m[key]))
        const complete = known.length === list.length
        values[key] = known.length && (complete || key === 'reasoning') ? sum(known, m => m[key]) : null
      }
      values.reasoningPartial = list.some(m =>
        m.reasoningPartial || (m.reasoning == null && m.output !== 0))
      return values
    }

    const values = combineComponents(items)
    const labels = ['Input', 'Cache read', 'Cache write', 'Output', 'Reasoning']
    return fields.map((key, i) => {
      const count = values[key]
      const partial = key === 'reasoning' && count != null && values.reasoningPartial
      const value = count == null ? '—' : (partial ? '≥ ' : '') + short(count)
      return [labels[i], value, count]
    })
  }

  function usageDetails() {
    const cells = componentValues(current)
    $('composition').innerHTML = cells.map(([label, value, count]) =>
      `<div><dt>${label}</dt><dd title="${count == null ? 'Unavailable' : number(count)}">${value}</dd></div>`
    ).join('')
    $('pattern-note').textContent = delayedScope()
      ? 'Pattern unavailable while this source is delayed.'
      : patternNote(rows)
  }
