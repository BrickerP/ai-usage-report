'use strict'
;(async function () {
  const $ = (id) => document.getElementById(id)
  const pristine = document.documentElement.cloneNode(true)
  const payload = $('payload'),
    embedded = !!payload.textContent.trim()
  const validDate = (value) =>
    /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    Number.isFinite(Date.parse(value)) &&
    new Date(value).toISOString().slice(0, 10) === value
  let db
  try {
    db = embedded ? JSON.parse(payload.textContent) : await loadPublishedLedger()
    if (
      !Array.isArray(db?.days) ||
      !db.days.length ||
      !db.sources ||
      !db.generatedAt ||
      db.days.some(
        (d, i) =>
          !validDate(d?.date) ||
          (i && d.date <= db.days[i - 1].date) ||
          !Array.isArray(d.models) ||
          d.models.some(
            (m) =>
              typeof m?.name !== 'string' ||
              typeof m.family !== 'string' ||
              !Number.isFinite(m.tokens) ||
              !Number.isFinite(m.cost),
          ),
      )
    ) {
      throw Error('Invalid ledger')
    }
  } catch {
    $('notice').innerHTML = 'The ledger could not load. <button class="method">Try again</button>'
    $('notice').querySelector('button').onclick = () => location.reload()
    return
  }
  $('notice').remove()
  document.querySelector('main').hidden = false
