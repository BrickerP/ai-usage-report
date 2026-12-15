  // Signature v1 works on the dense daily selection, even when the chart groups dates.
  function patternNote(rows) {
    const forming = 'History still forming.'
    if (!rows.length) return `${forming} No dates are available.`
    const missing = rows.filter((row) => !Number.isFinite(row?.tokens)).length
    if (missing) {
      return `${forming} ${missing} of ${rows.length} days ${missing === 1 ? 'has' : 'have'} no record.`
    }

    const days = rows.map((row) => row.tokens)
    const active = days.filter((n) => n > 0).sort((a, b) => b - a)
    if (!active.length) return `${forming} No tokens were recorded.`
    if (active.length < 6) {
      return `${forming} ${active.length} of the 6 required active days ${active.length === 1 ? 'is' : 'are'} recorded.`
    }
    const span = days.slice(days.findIndex((n) => n > 0), days.findLastIndex((n) => n > 0) + 1)
    if (span.length < 7) return `${forming} The first and last active days must span at least 7 calendar days.`

    const middle = Math.floor(active.length / 2)
    const median = active.length % 2 ? active[middle] : (active[middle - 1] + active[middle]) / 2
    const total = active.reduce((a, b) => a + b, 0)
    const density = active.length / span.length
    const percent = (share) => Math.round(share * 100) + '%'
    let runs = 0, streak = 0, longest = 0, bursts = 0, burstTokens = 0
    for (const [index, tokens] of span.entries()) {
      if (tokens > 0 && !streak) runs++
      streak = tokens > 0 ? streak + 1 : 0
      longest = Math.max(longest, streak)
      if (tokens >= 2 * median) {
        if (!index || span[index - 1] < 2 * median) bursts++
        burstTokens += tokens
      }
    }

    // Preserve the original precedence when more than one rule matches.
    if (bursts >= 3 && burstTokens >= total / 2) {
      return `Pulsar · ${bursts} bursts accounted for ${percent(burstTokens / total)} of tokens. Each day in a burst reached at least twice the median for active days.`
    }
    const topTwo = (active[0] + active[1]) / total
    if (topTwo >= 0.65) return `Sprinter · The two busiest days accounted for ${percent(topTwo)} of tokens.`
    const activity = `Usage occurred on ${active.length} of ${span.length} days. The longest streak lasted ${longest} ${longest === 1 ? 'day' : 'days'}.`
    if (density >= 0.7 && longest >= 7 && longest >= span.length / 2) return `Marathon · ${activity}`
    if (runs >= 3 && density <= 0.4) {
      return `Hopper · ${runs} separate runs of activity covered ${percent(density)} of the days between first and last use.`
    }
    const midpoint = Math.ceil(span.length / 2)
    const mean = (values) => values.reduce((a, b) => a + b, 0) / values.length
    const later = span.slice(midpoint)
    const growth = mean(later) / mean(span.slice(0, midpoint))
    if (growth >= 1.5 && later.filter((n) => n > 0).length >= 3) {
      return `Climber · Daily token use averaged ${Math.round(growth * 10) / 10}× as much in the second half as in the first.`
    }
    return `Trailblazer · ${activity}`
  }
