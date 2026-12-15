import type { DailyRow, ModelUsage, ToolId } from './usage.ts'

type FamilyId = `family:${string}`
export type ScopeId = ToolId | FamilyId
type FamilyPoint = { tokens: number; cost: number; models: ModelUsage[] }
export type Family = {
  id: FamilyId
  label: string
  days: Map<string, FamilyPoint>
}

// Presentation only. A new gateway prefix participates without a registry entry.
const spelling = new Map([
  ['deepseek', 'DeepSeek'],
  ['minimax', 'MiniMax'],
  ['ernie', 'ERNIE'],
  ['glm', 'GLM'],
])
const unspecified = new Set(['', 'auto', 'unknown', 'legacy unknown', 'unclassified'])

function familyName(model: string): string {
  const name = model.trim().toLowerCase().split('/').at(-1) ?? ''
  if (unspecified.has(name)) return 'other'
  const prefix = name.replaceAll('_', '-').replaceAll(' ', '-').split('-', 1)[0]
  return prefix || 'other'
}

/** Partition the residual gateway ledger once, keeping the source totals intact. */
export function gatewayFamilies(rows: DailyRow[]): Map<ScopeId, Family> {
  const families = new Map<ScopeId, Family>()
  for (const row of rows) {
    function pointFor(name: string): FamilyPoint {
      const id: FamilyId = `family:${name}`
      let family = families.get(id)
      if (!family) {
        family = {
          id,
          label: spelling.get(name) ?? name[0].toUpperCase() + name.slice(1),
          days: new Map(),
        }
        families.set(id, family)
      }
      let point = family.days.get(row.date)
      if (!point) {
        point = { tokens: 0, cost: 0, models: [] }
        family.days.set(row.date, point)
      }
      return point
    }

    let tokens = row.oneapi_tokens
    let cost = row.oneapi_cost
    for (const model of row.oneapi_models ?? []) {
      if (!model.tokens && !model.cost) continue
      const point = pointFor(familyName(model.model))
      point.models.push(model)
      point.tokens += model.tokens
      point.cost += model.cost
      tokens -= model.tokens
      cost -= model.cost
    }
    // A published total can predate model attribution. Never drop its remainder.
    if (tokens > 0 || Math.abs(cost) > 1e-9) {
      const other = pointFor('other')
      other.tokens += Math.max(tokens, 0)
      other.cost += Math.abs(cost) > 1e-9 ? cost : 0
    }
  }
  return families
}

/** Use the same model drill-down as the source, restricted to a single family. */
export function familyRow(row: DailyRow, family: Family): DailyRow {
  const point = family.days.get(row.date)
  const models = point?.models ?? []
  const component = (key: 'input' | 'output' | 'cache_read' | 'cache_write') =>
    models.reduce((sum, model) => sum + (model[key] ?? 0), 0)
  return {
    ...row,
    oneapi_tokens: point?.tokens ?? 0,
    oneapi_cost: point?.cost ?? 0,
    oneapi_models: row.oneapi_models ? models : undefined,
    oneapi_input: component('input'),
    oneapi_output: component('output'),
    oneapi_cache_read: component('cache_read'),
    oneapi_cache_write: component('cache_write'),
  }
}
