import assert from 'node:assert/strict'
import { createReadStream, existsSync, mkdirSync, readFileSync, statSync } from 'node:fs'
import { createServer } from 'node:http'
import { extname, join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { chromium } from 'playwright'

const root = resolve(import.meta.dirname, '..')
const site = join(root, 'docs')
const evidence = join(root, 'test-results/editorial')
const published = readFileSync(join(site, 'usage.json'))
const ledger = JSON.parse(published)
const desktop = { width: 1440, height: 960 }
const mobile = { width: 390, height: 844 }
const day = (iso, offset) => new Date(Date.parse(iso) + offset * 86400000).toISOString().slice(0, 10)
const sum = (rows, key) => rows.reduce((n, row) => n + row[key], 0)
const view = page => new URLSearchParams(new URL(page.url()).hash.slice(1))
const cases = []
const test = (name, run) => cases.push({ name, run })

function serve(req, res) {
  const path = new URL(req.url, 'http://localhost').pathname
  const file = resolve(site, '.' + (path === '/' ? '/index.html' : path))
  if (!file.startsWith(site + '/') || !existsSync(file) || !statSync(file).isFile()) {
    res.writeHead(path === '/favicon.ico' ? 204 : 404).end()
    return
  }
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
    '.json': 'application/json', '.svg': 'image/svg+xml' }
  res.writeHead(200, { 'content-type': mime[extname(file)] || 'application/octet-stream', 'cache-control': 'no-store' })
  createReadStream(file).pipe(res)
}

// Keep test dates independent of the rolling production ledger. The missing
// day has a very large counterpart 90 days earlier to expose unpaired deltas.
const end = '2026-12-15'
const gap = day(end, -12)
const fixture = {
  generatedAt: end + 'T12:00:00+08:00',
  timezone: 'Asia/Shanghai',
  gatewayStart: day(end, -239),
  gatewayEnd: end,
  sources: Object.fromEntries(['codex', 'claude', 'oneapi', 'cursor'].map(id => [id, {
    status: 'fresh', window_end: end, last_success_at: end + 'T12:00:00+08:00',
    attempted_at: end + 'T12:00:00+08:00', error: '', lag_days: 0,
  }])),
  days: Array.from({ length: 240 }, (_, i) => {
    const date = day(end, i - 239)
    const multiplier = date === day(gap, -90) ? 1000 : i < 150 ? 1 : 2
    const model = (family, name, tokens, cost, cache) => ({
      family, name, tokens: tokens * multiplier, cost: cost * multiplier,
      cache: cache === null ? null : cache * multiplier,
      input: cache === null ? null : (tokens - cache) * multiplier, output: cache === null ? null : 0,
      unpriced: false, gateway: null, external: null,
    })
    const models = [
      model('Codex', 'astra', 600, 2, 300),
      model('Gemini', 'gemini-4-neon', 200, 5, 180),
      model('Gemini', 'gemini-4-carbon', 100, 3, 0),
      model('Cursor', 'unknown-cache', 100, 1, null),
    ]
    models[1].gateway = 2
    models[1].external = 1
    return {
      date, models, gateway: 2, external: 1, cache: 500 * multiplier,
      byFamilyCache: { Codex: 300 * multiplier, Gemini: 180 * multiplier, Cursor: 20 * multiplier },
    }
  }).filter(row => row.date !== gap),
}

async function open(page, query = '', data = fixture) {
  if (data) await page.route('**/usage.json', route => route.fulfill({ json: data }))
  await page.goto(origin + '/' + query)
  await page.locator('#metrics .value').first().waitFor()
}

async function metric(page, index, expected) {
  const node = page.locator('#metrics .value').nth(index)
  const raw = await node.getAttribute('data-value')
  if (expected == null) {
    assert.ok(raw == null || raw === '', 'missing metric must not become a recorded zero')
    return
  }
  assert.ok(raw !== null && raw !== '', 'missing metric data-value')
  assert.ok(Math.abs(Number(raw) - expected) <= 1e-7, 'metric ' + index + ' expected ' + expected + ', got ' + raw)
}

async function noOverflow(page) {
  const bad = await page.evaluate(() => {
    const width = document.documentElement.clientWidth
    const failures = []
    for (const el of document.querySelectorAll('main, header, #metrics, #graph, #rank, #history, #records, dialog[open]')) {
      if (el.clientWidth && (el.scrollWidth > el.clientWidth + 2 || el.getBoundingClientRect().right > width + 2)) {
        failures.push([el.id || el.tagName, el.clientWidth, el.scrollWidth])
      }
    }
    if (document.documentElement.scrollWidth > width + 1) failures.push(['page', width, document.documentElement.scrollWidth])
    return failures
  })
  assert.deepEqual(bad, [], 'horizontal overflow at ' + page.viewportSize().width + 'px: ' + JSON.stringify(bad))
}

async function download(page, button, extension) {
  const pending = page.waitForEvent('download')
  await button.click()
  const file = await pending
  assert.ok(file.suggestedFilename().endsWith('.' + extension))
  if (extension === 'html') {
    assert.equal(file.suggestedFilename(), 'ledger-' + fixture.days[0].date + '-to-' + end + '.html')
  }
  const dest = join(evidence, 'export.' + extension)
  await file.saveAs(dest)
  return dest
}

test('the production ledger matches the published daily amounts across presets', async page => {
  await open(page, '', null)
  assert.equal(view(page).get('p'), '90')
  assert.ok(readFileSync(join(site, 'usage.json')).equals(published), 'published ledger bytes changed during build')
  const latest = ledger.days.at(-1).date
  for (const period of ['90', '7', '30', 'all']) {
    await page.locator('[data-period="' + period + '"]').click()
    const rows = ledger.days.filter(r => period === 'all' || r.date >= day(latest, 1 - Number(period)))
    const models = rows.flatMap(r => r.models)
    const tokens = sum(models, 'tokens')
    await metric(page, 0, tokens)
    await metric(page, 1, sum(models, 'cost'))
    await metric(page, 2, rows.length ? tokens / rows.length : null)
    await metric(page, -1, tokens ? sum(rows, 'cache') / tokens : null)
  }
  assert.equal(await page.locator('[data-grain=month]').getAttribute('aria-pressed'), 'true')
  await noOverflow(page)
})

test('the cover story animates while data is pending and hands off to the report', async page => {
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  let unblock
  const gate = new Promise(resolve => { unblock = resolve })
  await page.route('**/usage.json', async route => {
    await gate
    await route.fulfill({ json: fixture })
  })
  await page.goto(origin + '/', { waitUntil: 'domcontentloaded' })
  const cover = page.locator('#ledger-cover')
  await cover.waitFor()
  assert.equal(await cover.getAttribute('data-state'), 'loading')
  assert.equal(await cover.getAttribute('aria-busy'), 'true')
  assert.equal(await page.locator('main').isVisible(), false)
  const title = cover.locator('.ledger-cover__panel--loading .ledger-cover__title')
  assert.equal((await title.innerText()).replace(/\s+/g, ' ').trim(), 'Reading between the lines.')
  assert.match(await title.evaluate(el => getComputedStyle(el).fontFamily), /^Georgia,/)
  assert.equal(await title.evaluate(el => getComputedStyle(el.querySelector('em')).fontStyle), 'italic')
  const readMotion = () => page.evaluate(() => {
    const root = document.getElementById('ledger-cover')
    const style = selector => getComputedStyle(root.querySelector(selector))
    return {
      lineAnimation: style('.ledger-cover__panel--loading .ledger-cover__line-ink').animationName,
      star: style('.ledger-cover__star').transform,
      track: style('.ledger-cover__track').transform,
      tickerAnimation: style('.ledger-cover__track').animationName,
    }
  })
  const first = await readMotion()
  assert.equal(first.lineAnimation, 'lc-line-in')
  assert.equal(first.tickerAnimation, 'lc-marquee')
  await page.waitForTimeout(320)
  const second = await readMotion()
  assert.notEqual(second.star, first.star, 'footnote star should turn while data is pending')
  assert.notEqual(second.track, first.track, 'editorial ribbon should travel while data is pending')
  unblock()
  await page.locator('#metrics .value').first().waitFor()
  // The report is already live underneath while every cover layer is still exiting.
  const exit = await page.evaluate(() => {
    const root = document.getElementById('ledger-cover')
    const style = (selector, pseudo) => getComputedStyle(root.querySelector(selector), pseudo)
    return {
      state: root.dataset.state,
      hidden: root.hidden,
      mainHidden: document.querySelector('main').hidden,
      rootAnimation: getComputedStyle(root).animationName,
      rootDuration: getComputedStyle(root).animationDuration,
      paperAnimation: getComputedStyle(root, '::before').animationName,
      mastheadAnimation: style('.ledger-cover__masthead').animationName,
      eyebrowAnimation: style('.ledger-cover__eyebrow').animationName,
      lineAnimation: style('.ledger-cover__panel--loading .ledger-cover__line-ink').animationName,
      starAnimations: style('.ledger-cover__star').animationName,
      footerAnimation: style('.ledger-cover__footer').animationName,
      ribbonAnimation: style('.ledger-cover__band').animationName,
      tickerExitAnimation: style('.ledger-cover__ticker').animationName,
    }
  })
  assert.equal(exit.state, 'leaving')
  assert.equal(exit.hidden, false)
  assert.equal(exit.mainHidden, false, 'report should be revealed before the cover leaves')
  assert.equal(exit.rootAnimation, 'lc-cover-exit')
  assert.equal(exit.rootDuration, '0.9s')
  assert.equal(exit.paperAnimation, 'lc-paper-exit')
  assert.equal(exit.mastheadAnimation, 'lc-masthead-exit')
  assert.equal(exit.eyebrowAnimation, 'lc-eyebrow-exit')
  assert.equal(exit.lineAnimation, 'lc-line-out')
  assert.match(exit.starAnimations, /lc-turn/)
  assert.match(exit.starAnimations, /lc-star-exit/)
  assert.equal(exit.footerAnimation, 'lc-footer-exit')
  assert.equal(exit.ribbonAnimation, 'lc-band-exit')
  assert.equal(exit.tickerExitAnimation, 'lc-ticker-exit')
  await page.waitForFunction(() => document.getElementById('ledger-cover').hidden)
  assert.equal(await cover.getAttribute('data-state'), 'hidden')
  assert.equal(await page.locator('main').isVisible(), true)
  assert.equal(await page.locator('#notice').count(), 0)
  await noOverflow(page)
})

test('a failed fetch turns the cover into a focused retry action', async page => {
  let attempts = 0
  await page.route('**/usage.json', async route => {
    attempts++
    if (attempts === 1) await route.fulfill({ status: 503, body: 'unavailable' })
    else await route.fulfill({ json: fixture })
  })
  await page.goto(origin + '/', { waitUntil: 'domcontentloaded' })
  const cover = page.locator('#ledger-cover')
  await page.waitForFunction(() => document.getElementById('ledger-cover')?.dataset.state === 'error')
  const retry = page.getByRole('button', { name: /try again/i })
  await retry.waitFor()
  assert.equal(await cover.getAttribute('aria-busy'), 'false')
  assert.equal(await page.locator('main').isVisible(), false)
  assert.equal(await retry.evaluate(el => document.activeElement === el), true)
  assert.equal((await cover.locator('.ledger-cover__panel--error .ledger-cover__title').innerText()).replace(/\s+/g, ' ').trim(), 'We lost the thread.')
  assert.equal(await cover.locator('.ledger-cover__ticker').isVisible(), false)
  assert.equal(await cover.locator('[data-lc-announcer]').getAttribute('aria-live'), 'assertive')
  await retry.click()
  await page.locator('#metrics .value').first().waitFor()
  await page.waitForFunction(() => document.getElementById('ledger-cover').hidden)
  assert.equal(await page.locator('main').isVisible(), true)
  assert.equal(attempts, 2)
})

test('an empty ledger offers a retry on mobile without showing fabricated totals', async page => {
  await page.setViewportSize(mobile)
  let attempts = 0
  await page.route('**/usage.json', route => route.fulfill({
    json: attempts++ === 0 ? { ...fixture, days: [] } : fixture,
  }))
  await page.goto(origin + '/')
  const retry = page.getByRole('button', { name: /try again/i })
  await retry.waitFor()
  assert.equal(await page.locator('main').isVisible(), false)
  assert.equal(await page.locator('#metrics .value').count(), 0)
  await noOverflow(page)
  await retry.click()
  await page.locator('#metrics .value').first().waitFor()
  await metric(page, 0, 89 * 2000)
  assert.equal(attempts, 2)
})

test('90-day metrics and chart share a paired calendar with unobtrusive gaps', async page => {
  await open(page)
  await metric(page, 0, 89 * 2000)
  await metric(page, 1, 89 * 22)
  await metric(page, 2, 2000)
  await metric(page, -1, .5)
  assert.match(await page.locator('#metrics .metric').first().innerText(), /100(?:\.0)?%/)
  assert.match(await page.locator('#metrics .metric').nth(2).innerText(), /Daily average[\s\S]*100(?:\.0)?%/i)
  assert.equal(await page.locator('#average').innerText(), 'Est. $22.00 per recorded day')
  assert.match(await page.locator('.byline').innerText(), /@BrickerP.*Lean 4/i)
  await page.locator('header [data-action=about]').click()
  assert.match(await page.locator('#modal').innerText(), /Estimated API value · USD/)
  assert.match(await page.locator('#modal').innerText(), /Lean 4–verified accounting core/)
  assert.doesNotMatch(await page.locator('#modal').innerText(), /One API quota/)
  await page.keyboard.press('Escape')
  assert.match(await page.locator('#comparison').innerText(), /89.*90/)
  const graph = page.locator('#graph')
  assert.equal(await graph.getAttribute('tabindex'), '0')
  assert.ok(await graph.getAttribute('aria-label'))
  const svg = graph.locator('svg[role=img]')
  assert.ok(await svg.getAttribute('aria-label'))
  const ticks = await svg.locator('text.date-tick').evaluateAll(nodes => nodes.map(node => node.dataset.date))
  assert.equal(ticks[0], day(end, -89))
  assert.equal(ticks.at(-1), end)
  assert.ok(ticks.length > 2 && ticks.slice(1, -1).every(stamp => ['01', '15'].includes(stamp.slice(-2))))
  assert.match(await svg.textContent(), /TOKENS/i)
  assert.match(await svg.textContent(), /COST.*USD/i)
  assert.ok(await svg.locator('g rect[fill]').count() >= 89, 'expected stacked token bars')
  assert.ok(await svg.locator('path[stroke-linejoin=round]').count() >= 2, 'missing day must break the cost line')
  const gapHeights = await svg.locator('rect.gap-marker').evaluateAll(rects => rects.map(r => Number(r.getAttribute('height'))))
  assert.ok(gapHeights.length && gapHeights.every(n => n > 0 && n <= 12))
  await page.locator('#legend .gapmark').click()
  const dates = page.locator('#modal details.missing-dates')
  assert.equal(await dates.getAttribute('open'), null)
  await dates.locator('summary').click()
  assert.match(await dates.innerText(), /Dec 3|12-03/)
  await page.keyboard.press('Escape')
  await graph.press('End')
  await graph.press('Enter')
  const scrub = page.getByRole('slider', { name: /inspect date/i })
  assert.ok(await scrub.getAttribute('aria-valuetext'))
  assert.equal(view(page).get('day'), end)
  await scrub.press('ArrowLeft')
  assert.equal(view(page).get('day'), day(end, -1))
  await page.locator('[data-grain=week]').click()
  assert.equal(view(page).has('day'), false)
  assert.equal(await page.locator('#inspect').isVisible(), false)
  await page.reload()
  await page.locator('[data-grain=week][aria-pressed=true]').waitFor()
  await page.locator('#peak').click()
  assert.equal(await page.locator('[data-grain=day]').getAttribute('aria-pressed'), 'true')
  const a = view(page).get('a'), b = view(page).get('b')
  assert.ok(a && b && a <= b && b <= day(a, 6))
  await page.locator('#backrange').click()
  assert.equal(view(page).get('g'), 'week')
})

test('All normalizes impossible daily links, custom and empty windows stay bounded', async page => {
  await open(page, '#p=all&g=day')
  assert.equal(view(page).get('p'), 'all')
  assert.ok(!view(page).has('g'))
  assert.equal(await page.locator('#rank .changecell').count(), 0)
  assert.equal(await page.locator('#rank .delta').count(), 0)
  const daily = page.locator('[data-grain=day]')
  assert.ok(await daily.isDisabled())
  assert.ok(await daily.getAttribute('title'))
  assert.equal(await page.locator('[data-grain=month]').getAttribute('aria-pressed'), 'true')
  await page.locator('[data-grain=week]').click()
  assert.equal(view(page).get('g'), 'week')
  await page.locator('#custom-btn').click()
  await page.locator('#from').fill(gap)
  await page.locator('#to').fill(gap)
  assert.equal(view(page).get('p'), 'all')
  await page.locator('#dates-form button').click()
  assert.equal(view(page).get('a'), gap)
  assert.equal(view(page).get('b'), gap)
  assert.ok(!view(page).has('p'))
  await metric(page, 0, null)
  await metric(page, 1, null)
  await metric(page, 2, null)
  assert.equal(await page.locator('#average').innerText(), 'No records for these dates')
  assert.match(await page.locator('#graph').textContent(), /No records/i)
  await page.locator('[data-action=prior]').click()
  assert.equal(view(page).get('a'), day(gap, -1))
  await metric(page, 0, 2000)
})

test('ranking, family and model links and cache coverage follow the selection', async page => {
  await open(page, '?range=30')
  assert.equal(view(page).get('p'), '30')
  const names = page.locator('#rank .row .name')
  assert.equal(await names.first().innerText(), 'Codex')
  await page.locator('#metricMode [data-mode=cost]').click()
  assert.equal(await names.first().innerText(), 'Gemini')
  assert.equal(view(page).get('by'), 'cost')
  await page.evaluate(() => window.scrollTo({ top: 200, behavior: 'instant' }))
  const scrolledBefore = await page.evaluate(() => ({
    y: window.scrollY,
    top: document.querySelector('.break').getBoundingClientRect().top,
  }))
  assert.ok(scrolledBefore.y > 100, 'expected page scrolled down to Breakdown before row click')
  await page.locator('#rank .row').first().click()
  assert.equal(view(page).get('family'), 'Gemini')
  const scrolledAfter = await page.evaluate(() => ({
    y: window.scrollY,
    top: document.querySelector('.break').getBoundingClientRect().top,
  }))
  assert.ok(scrolledAfter.y > 100, 'clicking a Breakdown row must not jump back to top: 0')
  assert.ok(Math.abs(scrolledAfter.top - Math.max(16, scrolledBefore.top)) <= 2, 'Breakdown section must stay anchored in viewport')
  await metric(page, -1, .6)
  await page.locator('#pick').click()
  await page.locator('#search').fill('Gemini 4 Neon')
  await page.locator('#search').press('Enter')
  assert.equal(view(page).get('model'), 'gemini-4-neon')
  await metric(page, 0, 29 * 400)
  await metric(page, 1, 29 * 10)
  await metric(page, -1, .9)
  // Consecutive date clicks in Model activity keep viewport steady when #inspect is in view,
  // highlight the active date row, and toggle closed on repeat click.
  const dateRows = page.locator('#rank button.row[data-day]')
  await page.evaluate(() => window.scrollTo({ top: 320, behavior: 'instant' }))
  await dateRows.nth(0).click()
  assert.equal(await dateRows.nth(0).getAttribute('aria-current'), 'date')
  assert.equal(await page.locator('#inspect').isVisible(), true)
  const yAfterFirstDate = await page.evaluate(() => window.scrollY)
  await dateRows.nth(1).click()
  assert.equal(await dateRows.nth(0).getAttribute('aria-current'), null)
  assert.equal(await dateRows.nth(1).getAttribute('aria-current'), 'date')
  assert.equal(await page.evaluate(() => window.scrollY), yAfterFirstDate, 'switching dates with #inspect visible must not scroll')
  await dateRows.nth(2).click()
  assert.equal(await dateRows.nth(2).getAttribute('aria-current'), 'date')
  assert.equal(await page.evaluate(() => window.scrollY), yAfterFirstDate, 'consecutive date clicks must stay at exact scrollY')
  await dateRows.nth(2).click()
  assert.equal(await page.locator('#inspect').isVisible(), false)
  assert.equal(await dateRows.nth(2).getAttribute('aria-current'), null)
  await page.reload()
  await page.locator('#metricMode [data-mode=cost][aria-pressed=true]').waitFor()
  await metric(page, -1, .9)
  await page.locator('#clear').click()
  assert.equal(view(page).get('family'), 'Gemini')
  assert.equal(view(page).has('model'), false)
  await page.locator('#clear').click()
  assert.ok(!view(page).has('family'))
  await page.locator('#pick').click()
  await page.locator('#search').fill('unknown-cache')
  await page.locator('#search').press('Enter')
  await metric(page, -1, null)
})

test('coverage respects failed sources and shows report time in its own zone', async page => {
  const data = structuredClone(fixture)
  data.generatedAt = end + 'T04:00:00Z'
  data.sources.cursor = { status: 'failed', window_end: null, error: 'cursor_incomplete' }
  data.sources.oneapi = {
    status: 'stale', window_end: day(end, -2), attempted_at: end + 'T09:12:00+08:00',
    last_success_at: day(end, -2) + 'T08:05:00+08:00', error: 'oneapi_reauth_required', lag_days: 2,
  }
  for (const row of data.days.slice(-2)) {
    row.models = row.models.filter(m => m.family !== 'Gemini')
    row.byFamilyCache.Gemini = 0
  }
  await open(page, '#p=7&family=Gemini&day=' + end, data)
  await metric(page, 0, 5 * 600)
  assert.match(await page.locator('#inspect').innerText(), /No record|unavailable/i)
  assert.ok(await page.locator('#warnings').isVisible())
  assert.match(await page.locator('#stamp').getAttribute('aria-label'), /1 failed.*1 delayed.*12:00.*Asia\/Shanghai/i)
  await page.locator('#stamp').click()
  const dlg = page.getByRole('dialog')
  assert.match(await dlg.innerText(), /Asia\/Shanghai/)
  const status = await dlg.locator('.source-status').allTextContents()
  const oneapi = status.find(s => s.includes('One API'))
  assert.match(oneapi, /Last attempt/i)
  assert.match(oneapi, /Last success/i)
  assert.match(oneapi, /oneapi_reauth_required/)
  await page.keyboard.press('Escape')
  assert.ok(await dlg.isHidden())
})

test('a filtered model row opens the same subtotal, even from the monthly view', async page => {
  await open(page, '#p=all&g=day&by=cost&day=' + end)
  assert.ok(!view(page).has('g') && !view(page).has('day'))
  await page.locator('#history summary').click()
  await page.locator('#filter').fill('Neon')
  await page.locator('#records button.rec').first().click()
  assert.equal(view(page).get('model'), 'gemini-4-neon')
  assert.equal(view(page).get('family'), 'Gemini')
  assert.equal(view(page).get('day'), end)
  assert.match(await page.locator('#dayValues').innerText(), /400/)
  assert.equal(await page.locator('[data-grain=day]').getAttribute('aria-pressed'), 'true')
})

test('dates before gateway coverage are missing and observed early usage survives', async page => {
  const data = structuredClone(fixture)
  data.gatewayStart = day(end, -2)
  for (const row of data.days) {
    if (row.date < data.gatewayStart && row.date !== day(end, -4)) {
      row.models = row.models.filter(m => m.family !== 'Gemini')
      delete row.byFamilyCache.Gemini
    }
  }
  await open(page, '#p=7&family=Gemini', data)
  await metric(page, 0, 4 * 600)
  assert.match(await page.locator('#comparison').innerText(), /4.*7/)
})

test('paired comparisons stay active when the prior window has a missing date', async page => {
  const missingPrior = day(end, -95)
  const data = {
    ...structuredClone(fixture),
    days: fixture.days.filter(r => r.date !== missingPrior),
  }
  await open(page, '#p=90', data)
  // 89 recorded days in current window, 1 extra missing day in prior window -> 88 matched pairs
  await metric(page, 0, 89 * 2000)
  assert.match(await page.locator('#comparison').innerText(), /88 matched prior days/)
  assert.match(await page.locator('#metrics .metric').first().innerText(), /100\.0%[\s\S]*vs 88K/)
  assert.equal(await page.locator('#rank .row').first().locator('.delta').innerText(), '100.0%')
})

test('known USD totals keep their comparison, unmatched prices never appear as new spend', async page => {
  const data = structuredClone(fixture)
  for (const row of data.days) {
    if (row.date >= day(end, -59) && row.date <= day(end, -30)) {
      row.models[0].unpriced = true
      row.models[0].cost = 0
    }
  }
  data.days.at(-1).models[1].unpriced = true
  await open(page, '#p=30&by=cost', data)
  assert.match(await page.locator('#metrics .metric').nth(1).innerText(), /vs /)
  const codex = page.locator('#rank .row').filter({ hasText: 'Codex' })
  assert.equal(await codex.locator('.delta').innerText(), '—')
})

test('partial costs use the same matched-day subtotal for the KPI and ranking', async page => {
  const data = structuredClone(fixture)
  data.days.at(-1).models[0].unpriced = true
  await open(page, '#p=90&by=cost', data)
  const codex = page.locator('#rank .row').filter({ hasText: 'Codex' })
  const change = codex.locator('.delta')
  assert.match(await change.innerText(), /100\.0%\s*\*/)
  assert.match(await change.getAttribute('title'), /Partial cost.*356\.00.*178\.00/)
  await codex.click()
  const kpi = page.locator('#metrics .metric').nth(1).locator('.delta')
  assert.equal(await kpi.innerText(), '100.0%')
  assert.equal(await page.locator('#metrics .metric').nth(1).locator('sup').count(), 1)
  assert.equal(await kpi.getAttribute('title'), await page.locator('#rank .row .delta').getAttribute('title'))
})

test('a retained source is marked on affected rows and the warning follows the selected window', async page => {
  const data = structuredClone(fixture)
  data.sources.cursor = { ...data.sources.cursor, status: 'stale', last_success_at: end + 'T04:03:46Z',
    attempted_at: end + 'T07:03:44Z', last_event_day: day(end, -13), error: 'cursor_incomplete' }
  for (const row of data.days.filter(r => r.date >= day(end, -29))) {
    row.models = row.models.filter(m => m.family !== 'Cursor')
  }
  await open(page, '#p=90&by=cost', data)
  const notice = page.locator('#warnings')
  assert.match(await notice.innerText(), /Cursor delayed · last success 12:03/)
  assert.doesNotMatch(await notice.innerText(), /through/i)
  const badge = page.locator('#rank .row').filter({ hasText: 'Cursor' }).locator('.retained')
  assert.match(await badge.getAttribute('title'), /Retained last good data/)
  await badge.click()
  assert.equal(view(page).get('family'), 'Cursor')
  assert.match(await notice.innerText(), /Retained data.*comparisons paused/i)
  assert.equal(await page.locator('#rank .retained, #rank .delta, #metrics .delta').count(), 0)
  assert.doesNotMatch(await page.locator('#rank').innerText(), /New|Retained/)
  await page.locator('#rank .row').first().click()
  assert.equal(view(page).get('model'), 'unknown-cache')
  assert.equal(await page.locator('#rank .retained, #metrics .delta').count(), 0)
  await page.locator('#clear').click()
  await page.locator('#clear').click()
  assert.equal(await page.locator('#rank .retained').count(), 1)
  // Contrast is a steady-state accessibility assertion. Disable CSS colour
  // transitions for this measurement and wait until the selected theme has
  // actually been applied, otherwise a mid-transition frame can be sampled.
  await page.addStyleTag({ content: '*, *::before, *::after { transition: none !important; animation: none !important; }' })
  await page.locator('#theme').selectOption('dark')
  await page.waitForFunction(() => document.documentElement.dataset.theme === 'dark' && getComputedStyle(document.documentElement).backgroundColor !== 'rgb(255, 255, 255)')
  for (const size of [desktop, mobile]) {
    await page.setViewportSize(size)
    await noOverflow(page)
    const contrast = await page.locator('#stamp span').evaluate(el => {
      const lightness = color => {
        const channels = color.match(/[0-9]+/g).slice(0, 3).map(value => {
          const v = Number(value) / 255
          return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4
        })
        return .2126 * channels[0] + .7152 * channels[1] + .0722 * channels[2]
      }
      const fg = lightness(getComputedStyle(el).color)
      const bg = lightness(getComputedStyle(document.documentElement).backgroundColor)
      return (Math.max(fg, bg) + .05) / (Math.min(fg, bg) + .05)
    })
    assert.ok(contrast >= 4.5, 'low contrast for delayed source at ' + size.width + 'px')
  }
  await page.locator('[data-period="30"]').click()
  assert.doesNotMatch(await notice.textContent(), /Cursor/)
  assert.match(await page.locator('#stamp').getAttribute('aria-label'), /1 delayed/)
  await page.locator('[data-period="90"]').click()
  await page.locator('#legend button').filter({ hasText: 'Gemini' }).click()
  assert.doesNotMatch(await notice.textContent(), /Cursor/)
})

test('antigravity source status renders in coverage dialog and scopes Gemini warnings', async page => {
  const data = structuredClone(fixture)
  data.sources.antigravity = {
    status: 'stale', window_end: day(end, -1), attempted_at: end + 'T12:00:00+08:00',
    last_success_at: day(end, -1) + 'T12:00:00+08:00', error: 'antigravity_scan_incomplete', lag_days: 1,
  }
  await open(page, '#p=7&family=Gemini', data)
  assert.match(await page.locator('#warnings').innerText(), /Antigravity delayed/)
  assert.match(await page.locator('#warnings').innerText(), /comparisons paused/i)
  await page.locator('#stamp').click()
  const dlg = page.getByRole('dialog')
  const status = await dlg.locator('.source-status').allTextContents()
  const ag = status.find(s => s.includes('Antigravity'))
  assert.ok(ag, 'Antigravity source row missing from Data coverage dialog')
  assert.match(ag, /antigravity_scan_incomplete/)
  await page.keyboard.press('Escape')
})

test('usage details show model-level cache splits and reasoning within output', async page => {
  const data = structuredClone(fixture)
  for (const row of data.days) {
    const model = row.models[0]
    Object.assign(model, {
      input: model.tokens - model.cache - 80, output: 80, reasoning: 30,
      cacheRead: model.cache - 100, cacheWrite: 100,
    })
  }
  await open(page, '#p=7&family=Codex&model=astra&day=' + end, data)
  const details = page.locator('#usage-details')
  assert.equal(await details.getAttribute('open'), '')
  await details.locator('summary').click()
  assert.equal(await details.getAttribute('open'), null)
  await details.locator('summary').click()
  assert.match(await page.locator('#pattern-note').innerText(), /Marathon.*7 of 7 days/)
  const fields = page.locator('#composition dd')
  assert.deepEqual(await fields.allTextContents(), ['3.64K', '3.5K', '700', '560', '210'])
  const daily = await page.locator('#dayValues').innerText()
  assert.match(daily, /Cache read\s*500/)
  assert.match(daily, /Cache write\s*100/)
  assert.match(daily, /Reasoning\s*30/)
  await metric(page, 0, 8400)
  await page.locator('[data-period="90"]').click()
  assert.match(await page.locator('#pattern-note').innerText(), /1 of 90 days has no record/)
})

test('theme follows the system, supports manual overrides and persists on reload', async page => {
  await page.emulateMedia({colorScheme: 'dark'})
  await page.setViewportSize(mobile)
  await open(page)
  const root = page.locator('html')
  const theme = page.getByRole('combobox', {name: 'Color theme'})
  assert.equal(await root.getAttribute('data-theme'), 'dark')
  await noOverflow(page)
  await theme.selectOption('light')
  assert.equal(await root.getAttribute('data-theme'), 'light')
  await page.reload()
  await page.locator('#metrics .value').first().waitFor()
  assert.equal(await root.getAttribute('data-theme'), 'light')
  await theme.selectOption('system')
  assert.equal(await root.getAttribute('data-theme'), 'dark')
})

test('daily records paginate calendar dates and export all matches including missing dates', async page => {
  await open(page, '#p=90')
  await page.locator('#history summary').click()
  const rows = page.locator('#records button.rec')
  const next = page.locator('#record-pages [data-action=next-page]')
  const prev = page.locator('#record-pages [data-action=prev-page]')
  assert.equal(await rows.count(), 50)
  assert.equal(await rows.first().getAttribute('data-day'), end)
  assert.ok(await prev.isDisabled())
  await next.click()
  assert.equal(await rows.count(), 40)
  assert.equal(await rows.first().getAttribute('data-day'), day(end, -50))
  assert.ok(await next.isDisabled())
  const csv = page.locator('#history [data-action=csv]')
  const text = readFileSync(await download(page, csv, 'csv'), 'utf8').replace(/^\uFEFF/, '').trimEnd()
  const lines = text.split(/\r?\n/)
  assert.equal(lines.length, 91)
  assert.match(lines[0], /^date,status,.*tokens,estimated_usd,.*cache_share_pct/)
  assert.match(lines[1], /"partial"/)
  assert.match(lines[1], /,2000,"22\.00000000",false,1000,"50\.000000",/)
  const missing = lines.find(line => line.startsWith('"' + gap + '"'))
  assert.match(missing, /"missing"/)
  assert.ok(!missing.includes('0.000000'))
  await page.locator('#filter').fill('Gemini 4 Neon')
  assert.equal(await rows.first().getAttribute('data-day'), end)
  const matching = readFileSync(await download(page, csv, 'csv'), 'utf8').trimEnd().split(/\r?\n/)
  assert.equal(matching.length, 90)
  assert.match(matching[1], /"gemini-4-neon",400,"10\.00000000",false,360,"90\.000000",/)
  await page.locator('#filter').fill('no-such-model')
  assert.equal(await rows.count(), 0)
  assert.ok(await csv.isDisabled())
})

test('downloaded HTML restores the selected model and works without a server', async page => {
  await open(page, '#p=30&family=Gemini&model=gemini-4-neon&by=cost&day=' + end)
  await page.getByRole('combobox', {name: 'Color theme'}).selectOption('dark')
  await page.locator('header [data-action=export]').click()
  const file = await download(page, page.locator('#download-html'), 'html')
  const requests = []
  page.on('request', request => {
    if (/^https?:/.test(request.url())) requests.push(request.url())
  })
  await page.unrouteAll()
  await page.context().setOffline(true)
  await page.goto(pathToFileURL(file).href)
  await page.locator('#inspectDate').waitFor()
  assert.equal(await page.locator('#ledger-loader').count(), 0)
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark')
  assert.equal(await page.locator('#theme').inputValue(), 'dark')
  assert.match(await page.locator('#pick').innerText(), /Gemini 4 Neon/)
  await metric(page, 0, 29 * 400)
  // An explicit link overrides the archived view, without changing the file.
  await page.goto(pathToFileURL(file).href + '#p=all&by=cost')
  await page.locator('[data-period=all][aria-pressed=true]').waitFor()
  assert.equal(view(page).has('model'), false)
  await page.goto(pathToFileURL(file).href)
  await page.locator('#inspectDate').waitFor()
  assert.equal(view(page).get('p'), '30')
  await page.locator('#clear').click()
  await page.locator('[data-period="7"]').click()
  await metric(page, 0, 7 * 600)
  assert.deepEqual(requests, [])
})

test('mobile retains both scales, date labels, full pagination and keyboard accessible controls', async page => {
  await page.setViewportSize(mobile)
  await open(page)
  for (const grain of ['day', 'week', 'month']) {
    await page.locator('[data-grain=' + grain + ']').click()
    await noOverflow(page)
    const ticks = await page.locator('#graph text.date-tick').evaluateAll(nodes => nodes.map(n => {
      const r = n.getBoundingClientRect()
      return [r.left, r.right]
    }))
    assert.ok(ticks.length > 1)
    for (const [i, [left, right]] of ticks.entries()) {
      assert.ok(left >= 0 && right <= mobile.width && (!i || left >= ticks[i - 1][1] - 1), JSON.stringify(ticks))
    }
  }
  await page.locator('#history summary').click()
  await page.locator('#record-pages [data-action=next-page]').click()
  await noOverflow(page)
  await page.locator('#pick').click()
  await noOverflow(page)
  await page.keyboard.press('Escape')
  assert.ok(await page.getByRole('dialog').isHidden())

})

mkdirSync(evidence, { recursive: true })
const server = createServer(serve)
await new Promise((resolve, reject) => {
  server.once('error', reject)
  server.listen(0, '127.0.0.1', resolve)
})
const origin = 'http://127.0.0.1:' + server.address().port
const browser = await chromium.launch({ headless: true })
try {
  for (const [index, { name, run }] of cases.entries()) {
    const context = await browser.newContext({
      viewport: desktop, reducedMotion: 'reduce', timezoneId: 'America/Los_Angeles',
    })
    const page = await context.newPage()
    page.setDefaultTimeout(8_000)
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await context.tracing.start({ screenshots: true, snapshots: true, sources: true })
    try {
      await run(page)
      assert.deepEqual(errors, [], name + ': browser runtime errors')
      console.log('ok:', name)
    } catch (error) {
      process.exitCode = 1
      console.error('failed:', name, error, errors)
      await page.screenshot({ path: join(evidence, 'failure-' + index + '.png'), fullPage: true })
      await context.tracing.stop({ path: join(evidence, 'trace-' + index + '.zip') })
    } finally {
      await context.close()
    }
  }
} finally {
  await browser.close()
  await new Promise(resolve => server.close(resolve))
}
