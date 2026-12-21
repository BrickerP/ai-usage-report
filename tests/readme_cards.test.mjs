import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

const generator = new URL('../scripts/generate_readme_cards.mjs', import.meta.url)
const packageJson = JSON.parse(
  readFileSync(new URL('../package.json', import.meta.url), 'utf8'),
)
const publishSource = readFileSync(
  new URL('../scripts/publish.sh', import.meta.url),
  'utf8',
)

function dailyRow(date, values, cache = 0) {
  return {
    date,
    models: ['Codex', 'Claude', 'Cursor', 'Gemini'].map((family, index) => ({
      family, name: 'sample', tokens: values[index], cache: null,
    })),
    cache,
  }
}

function generateCards(payload) {
  const root = mkdtempSync(join(tmpdir(), 'readme-cards-'))
  const input = join(root, 'usage.json')
  const output = join(root, 'out')
  writeFileSync(input, `${JSON.stringify(payload)}\n`)
  execFileSync(process.execPath, [generator.pathname, input, output])

  return {
    light: readFileSync(join(output, 'ai-usage-card-light.svg'), 'utf8'),
    dark: readFileSync(join(output, 'ai-usage-card-dark.svg'), 'utf8'),
    cleanup: () => rmSync(root, { recursive: true, force: true }),
  }
}

test('CLI generates fixed light and dark cards with recorded usage semantics', () => {
  const cards = generateCards({
    days: [
      dailyRow('2026-01-01', [40, 20, 10, 30], 50),
      dailyRow('2026-01-08', [100, 100, 100, 100], 100),
    ],
  })

  try {
    for (const svg of [cards.light, cards.dark]) {
      assert.match(svg, /<svg[^>]*width="560"[^>]*height="160"/)
      assert.match(svg, />LEDGER 02 \/ AI USAGE CHRONICLE</)
      assert.match(svg, />500 recorded tokens</)
      assert.match(svg, />Jan 1 – Jan 8, 2026</)
      assert.match(svg, />150 cached context · 30\.0% of traffic</)
      assert.match(svg, />Weekly tokens · stacked by tool</)
      assert.match(svg, /#2563eb/)
      assert.match(svg, /#c2410c/)
      assert.match(svg, /#0d9488/)
      assert.match(svg, /#7c3aed/)
      assert.match(svg, />Other</)
      assert.doesNotMatch(
        svg,
        /\b(?:spend|models?|machines?|rank|controls?|endpoint)\b/i,
      )
    }
    assert.notEqual(cards.light, cards.dark)
  } finally {
    cards.cleanup()
  }
})

test('families, model components and gateway amounts are never counted twice', () => {
  const cards = generateCards({
    days: [{
      date: '2026-01-02',
      cache: 45,
      byFamilyCache: { Codex: 25, Cursor: 20 },
      gateway: 500,
      external: 100,
      models: [
        { family: 'Codex', name: 'local', tokens: 20, cache: 15 },
        { family: 'Codex', name: 'gateway', tokens: 10, cache: 10, gatewayCache: 10 },
        { family: 'Cursor', name: 'legacy', tokens: 20, cache: null },
        { family: 'Gemini', name: 'neon', tokens: 30 },
        { family: 'Future', name: 'other', tokens: 20 },
        { family: 'Claude', name: 'residual', tokens: 0, cost: 7 },
      ],
    }],
  })
  try {
    assert.match(cards.light, />100 recorded tokens</)
    assert.match(cards.light, />45 cached context · 45\.0% of traffic</)
    const segments = [...cards.light.matchAll(/height="([\d.]+)" fill="(#[a-f0-9]+)"\/>/g)]
    assert.deepEqual(segments.map(([, height, color]) => [Number(height), color]), [
      [25.8, '#2563eb'], [17.2, '#0d9488'], [43, '#7c3aed'],
    ])
    assert.doesNotMatch(cards.light, /Future|neon|residual/)
  } finally {
    cards.cleanup()
  }
})

test('date boundaries and gaps reflect actual token-bearing weeks across years', () => {
  const cards = generateCards({
    days: [
      dailyRow('2026-01-12', [1, 0, 0, 0]),
      dailyRow('2025-12-01', [0, 0, 0, 0]),
      dailyRow('2026-01-26', [0, 0, 0, 0]),
      dailyRow('2025-12-29', [1, 0, 0, 0]),
    ],
  })
  try {
    assert.match(cards.light, />Dec 29, 2025 – Jan 12, 2026</)
    const bars = [...cards.light.matchAll(/<rect x="([\d.]+)" [^>]*fill="#2563eb"/g)]
    assert.equal(bars.length, 2)
    assert.ok(Math.abs(Number(bars[1][1]) - Number(bars[0][1]) - 230 * 2 / 3) < 0.01)
  } finally {
    cards.cleanup()
  }
})

test('Ledger identity and Skyline origin remain static, accessible, and self-contained', () => {
  const cards = generateCards({
    days: [dailyRow('2026-01-05', [10, 20, 30, 40])],
  })

  try {
    for (const svg of [cards.light, cards.dark]) {
      assert.match(svg, /role="img" aria-labelledby="title desc"/)
      assert.match(
        svg,
        /<title id="title">Ledger 02 — AI Usage Chronicle<\/title>/,
      )
      assert.match(svg, /<desc id="desc">[^<]+<\/desc>/)
      assert.match(
        svg,
        /\.identity \{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;/,
      )
      assert.match(
        svg,
        /<circle cx="310" cy="126" r="3" fill="#D9684B" aria-hidden="true"\/>/,
      )
      assert.equal(svg.match(/#D9684B/g)?.length, 1)
      assert.doesNotMatch(
        svg,
        /(?:<script|<foreignObject|\bhref=|\bon[a-z]+=|url\(|@import)/i,
      )
    }
  } finally {
    cards.cleanup()
  }
})

test('CLI output is deterministic and does not expose untrusted input text', () => {
  const payload = {
    name: 'AI <script>alert("unsafe")</script>',
    days: [
      dailyRow('2026-02-02', [10, 20, 30, 40]),
      dailyRow('2026-02-09"><script>alert(1)</script>', [1, 1, 1, 1]),
    ],
  }
  const first = generateCards(payload)
  const second = generateCards(payload)

  try {
    assert.equal(first.light, second.light)
    assert.equal(first.dark, second.dark)
    for (const svg of [first.light, first.dark]) {
      assert.doesNotMatch(svg, /<script|alert\(|unsafe/)
      assert.match(svg, />Feb 2, 2026</)
      assert.match(svg, />100 recorded tokens</)
    }
  } finally {
    first.cleanup()
    second.cleanup()
  }
})

test('CI builds the site and cards while publishers only commit single-writer data ledgers', () => {
  const publishCode = publishSource
    .split('\n')
    .filter((line) => !line.trim().startsWith('#'))
    .join('\n')
  assert.match(packageJson.scripts.build, /scripts\/collect\.py build/)
  assert.match(
    packageJson.scripts['generate:readme-cards'],
    /generate_readme_cards\.mjs/,
  )
  assert.doesNotMatch(publishCode, /\bnpm\b|\bdocs\b|public\/usage\.json|public\/ai-usage-card/)
  assert.match(publishCode, /data\/machines\/%s\.json/)
  assert.match(publishCode, /data\/accounts\/cursor\.json/)
  assert.match(publishCode, /data\/accounts\/oneapi\.json/)
})

test('weekly skyline remains inside the fixed card after years of history', () => {
  const start = Date.UTC(2022, 0, 3)
  const days = Array.from({ length: 200 }, (_, index) =>
    dailyRow(
      new Date(start + index * 7 * 24 * 60 * 60 * 1000)
        .toISOString()
        .slice(0, 10),
      [index + 1, 2, 3, 4],
    ),
  )
  const cards = generateCards({ days })

  try {
    const chartSegments = [
      ...cards.light.matchAll(
        /<rect x="([\d.]+)" y="[\d.]+" width="([\d.]+)" height="[\d.]+" fill="#(?:2563eb|c2410c|0d9488|7c3aed)"\/>/g,
      ),
    ]
    assert.equal(chartSegments.length, 200 * 4)
    for (const [, xValue, widthValue] of chartSegments) {
      assert.ok(Number(xValue) >= 310)
      assert.ok(Number(xValue) + Number(widthValue) <= 540.01)
    }
  } finally {
    cards.cleanup()
  }
})

test('empty history produces an honest zero-value card', () => {
  const cards = generateCards({ days: [] })

  try {
    for (const svg of [cards.light, cards.dark]) {
      assert.match(svg, />0 recorded tokens</)
      assert.match(svg, />No recorded dates</)
      assert.match(svg, />0 cached context · 0\.0% of traffic</)
      assert.match(svg, /Weekly tokens are stacked by tool/)
    }
  } finally {
    cards.cleanup()
  }
})
