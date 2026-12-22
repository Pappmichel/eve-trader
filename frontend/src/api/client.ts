// Thin typed fetch wrapper - one function per backend route (see
// eve_trader/api/routers/*.py). Relative /api/... paths work both in dev
// (Vite proxies to localhost:8000, see vite.config.ts) and in the built
// "single process" mode (FastAPI serves the built frontend on the same
// origin as the API - see api/app.py's StaticFiles mount).
import type * as T from './types'
import type { TradeHub } from '../tradingHubs'

// Captured once at module load (page load), not re-read live on every 401 —
// App.tsx's AuthRedirectHandler clears ?gate= from the URL shortly after
// mount, so a live window.location.search check inside request() could race:
// an in-flight query's 401 landing *after* that cleanup would no longer see
// the gate result and would redirect straight back into EVE SSO. A one-shot
// flag captured at load time survives that cleanup. Covers denied, pending,
// rejected, suspended, and an affiliation error — all of them are "we just
// came back from the gate login, don't immediately start another one".
const _gateResult = new URLSearchParams(window.location.search).get('gate')
const gateLoginFinishedThisLoad = _gateResult === 'denied'
  || _gateResult === 'pending'
  || _gateResult === 'rejected'
  || _gateResult === 'suspended'
  || _gateResult === 'error'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

// FastAPI's default 422 (request body/query failed Pydantic validation)
// sends `detail` as a *list* of {loc, msg, type} objects, not a string -
// every other error path (ActionError -> HTTP 400 via routers' _wrap) sends
// a plain string. Confirmed real bug: `new Error(arrayOfObjects)` stringifies
// to "[object Object],[object Object]", an unreadable toast, for any request
// that fails validation (e.g. a malformed number in a POST body) - exactly
// the case where the message is most useful to see.
function formatErrorDetail(detail: unknown, fallback: string): string {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    const messages = detail.map((item) => {
      if (item && typeof item === 'object' && 'msg' in item) {
        const loc = Array.isArray(item.loc) ? item.loc.filter((p: unknown) => p !== 'body').join('.') : null
        return loc ? `${loc}: ${item.msg}` : String(item.msg)
      }
      return typeof item === 'string' ? item : JSON.stringify(item)
    })
    return messages.join('; ') || fallback
  }
  return fallback
}

// A 401 only ever means "no valid access-gate session" (see
// api/app.py's AccessGateMiddleware - a no-op, so never actually returned,
// unless AccessConfig.access_gate_enabled is true). A 503 with
// detail "service_unavailable" means the gate could not check the session
// (DB/pool outage) - the cookie itself may still be fine, so we must NOT
// redirect to EVE SSO. Every other failure mode in this app is a 400
// (ActionError, via routers' _wrap) or a 422 (Pydantic validation). Skipped
// if the URL already carries a terminal ?gate= result - that means we
// *just* came back from the gate login, and every query on that page
// (e.g. App.tsx's SdeFreshnessChecker, which runs on every route including
// Landing) would otherwise immediately 401 and bounce straight back into
// another login attempt before the user ever sees the message.
async function request<TResp>(path: string, init?: RequestInit): Promise<TResp> {
  const resp = await fetch(path, {
    headers: init?.body ? { 'Content-Type': 'application/json' } : undefined,
    ...init,
  })
  if (resp.status === 401 && !gateLoginFinishedThisLoad) {
    // Plain fetch, not get()/request() - avoids recursing back into this
    // same function (this endpoint is exempt from the gate middleware, so
    // it can't itself 401, but there's no reason to depend on that).
    const { url } = await fetch('/api/auth/gate/start').then((r) => r.json())
    window.location.href = url
    return new Promise<TResp>(() => {})  // navigating away, never resolves
  }
  if (!resp.ok) {
    let detail = resp.statusText
    try {
      const body = await resp.json()
      detail = formatErrorDetail(body.detail, detail)
    } catch {
      /* not JSON */
    }
    if (resp.status === 429) {
      // From the reverse proxy's rate limit (HTML body, no detail). Never retried here.
      detail = 'Too many requests. Wait a moment and try again.'
    }
    if (resp.status === 503 && detail === 'service_unavailable') {
      detail = 'The server is temporarily unavailable. Your session is fine, try again shortly.'
    }
    throw new ApiError(resp.status, detail)
  }
  if (resp.status === 204) return undefined as TResp
  return resp.json() as Promise<TResp>
}

const get = <TResp>(path: string) => request<TResp>(path)
const post = <TResp>(path: string, body?: unknown) =>
  request<TResp>(path, { method: 'POST', body: body ? JSON.stringify(body) : undefined })
// For routes that can outlast nginx's 60 s: the server answers 202
// {pending: run_id} when a run takes longer, and <path>/status waits on
// (eve_trader/api/deferred.py). Resolves with the final result either way.
const postDeferred = async <TResp>(path: string): Promise<TResp> => {
  const [base, query] = path.split('?')
  let result = await post<TResp | { pending: string }>(path)
  let failures = 0
  while (result && typeof result === 'object' && 'pending' in result) {
    const statusUrl = `${base}/status?run_id=${encodeURIComponent(result.pending)}${query ? `&${query}` : ''}`
    try {
      result = await get<TResp | { pending: string }>(statusUrl)
      failures = 0
    } catch (err) {
      // The run goes on without us; only a real answer from the app ends it.
      const lost = !(err instanceof ApiError) || [429, 502, 503, 504].includes(err.status)
      if (!lost || ++failures >= 5) throw err
      await new Promise((resolve) => setTimeout(resolve, 2000))
    }
  }
  return result as TResp
}
const put = <TResp>(path: string, body?: unknown) =>
  request<TResp>(path, { method: 'PUT', body: body ? JSON.stringify(body) : undefined })
const patch = <TResp>(path: string, body?: unknown) =>
  request<TResp>(path, { method: 'PATCH', body: body ? JSON.stringify(body) : undefined })
const del = <TResp>(path: string) => request<TResp>(path, { method: 'DELETE' })

// ------------------------------------------------------------------- auth
// Identity-only gate login. Prefix /api/auth/{role_prefix}/start is gone
// (Phase 9) — ESI tokens are re-authorized from the Characters page.
export const authApi = {
  start: () => get<{ url: string }>('/api/auth/gate/start'),
}

// -------------------------------------------------------------- access gate
// FRONTEND_PLAN.md B.12: when this tenant's data last changed, per source.
export const updatesApi = {
  versions: () => get<Record<string, string | null>>('/api/updates/versions'),
}

export const gateApi = {
  status: () => get<T.GateStatus>('/api/gate/status'),
  logout: () => post<{ ok: boolean }>('/api/gate/logout'),
}

// ---------------------------------------------------------------- trading
export const tradingApi = {
  kpis: () => get<T.TradingKpis>('/api/trading/kpis'),
  shortlistSnapshot: () => get<T.ShortlistRow[]>('/api/trading/shortlist/snapshot'),
  shortlistItems: () => get<T.ShortlistItem[]>('/api/trading/shortlist/items'),
  shortlistTrends: () => get<Record<number, T.MarginTrend>>('/api/trading/shortlist/trends'),
  candidateUniverse: () => get<T.Candidate[]>('/api/trading/candidates/universe'),
  focusedCandidates: () => get<T.Candidate[]>('/api/trading/candidates/focused'),
  newCandidates: () => get<T.NewCandidateResult[]>('/api/trading/candidates/new'),
  historyTypeIds: () => get<T.HistoryTypeIdOption[]>('/api/trading/history/type-ids'),
  sparklines: (typeIds: number[]) => get<Record<string, T.SparklineSeries>>(`/api/trading/history/sparklines?type_ids=${typeIds.join(',')}`),
  history: (typeId: number) => get<T.PriceHistory>(`/api/trading/history/${typeId}`),
  realizedSummary: (periodQuery: string) =>
    get<T.TradingRealizedSummary>(`/api/trading/realized/summary?${periodQuery}`),
  realizedItems: (periodQuery: string) =>
    get<T.TradingRealizedItemList>(`/api/trading/realized/items?${periodQuery}`),
  realizedItem: (typeId: number, periodQuery: string) =>
    get<T.TradingRealizedItemDetail>(`/api/trading/realized/items/${typeId}?${periodQuery}`),
  realizedSale: (saleRef: string) =>
    get<T.TradingRealizedSaleDetail>(`/api/trading/realized/sales?sale_ref=${encodeURIComponent(saleRef)}`),
  realizedInventory: () =>
    get<{ needs_rebuild: boolean; rows: T.TradingRealizedInventoryRow[] }>('/api/trading/realized/inventory'),
  realizedWarnings: () =>
    get<{ needs_rebuild: boolean; rows: T.TradingRealizedWarning[] }>('/api/trading/realized/warnings'),
  realizedObservedFees: () => get<T.ObservedSellFees>('/api/trading/realized/observed-fees'),
  startRealizedRebuild: () => post<T.PipelineRunStatus>('/api/trading/realized/rebuild'),
  realizedRebuildStatus: () => get<T.PipelineRunStatus>('/api/trading/realized/rebuild/status'),
  settings: () => get<T.TradingSettings>('/api/trading/settings'),
  feeSuggestions: () => get<T.TradingFeeSuggestions>('/api/trading/fee-suggestions'),
  updateSettings: (s: Partial<T.TradingSettings>) => post<T.TradingSettings>('/api/trading/settings', s),
  esiSyncTime: () => get<{ synced_at: string | null }>('/api/trading/esi/sync-time'),
  esiKindSyncTimes: () => get<T.EsiKindSyncTimes>('/api/trading/esi/kind-sync-times'),

  buildUniverse: () => post<{ count: number }>('/api/trading/universe/build'),
  buildFocused: () => post<{ count: number }>('/api/trading/universe/focus'),
  findNewCandidates: (safe = true) =>
    post<{ evaluated: number; recommended: number }>(`/api/trading/candidates/find-new?safe=${safe}`),
  addToShortlist: () => post<{ added: number }>('/api/trading/shortlist/add-new'),
  refreshShortlist: () => post<T.PipelineRunStatus>('/api/trading/shortlist/refresh'),
  recategorizeShortlist: () => post<{ checked: number; recategorized: number }>('/api/trading/shortlist/recategorize'),
  startRefreshAndPrune: (safe = true) =>
    post<T.PipelineRunStatus>(`/api/trading/candidates/refresh-and-prune?safe=${safe}`),
  refreshAndPruneStatus: () =>
    get<T.PipelineRunStatus>('/api/trading/candidates/refresh-and-prune/status'),
  runPipeline: (safe = true, rebuildUniverse = false) =>
    post<T.PipelineRunStatus>(
      `/api/trading/pipeline/run?safe=${safe}&rebuild_universe=${rebuildUniverse}`,
    ),
  checkSellerUnlistedStock: () => post<T.UnlistedStockRow[]>('/api/trading/seller/unlisted-stock'),
  checkUndercut: () => post<T.UndercutRow[]>('/api/trading/seller/undercut'),

  // GitHub issue #46: buyer/seller are multi-character now, same pattern as
  // productionApi.producerCharacters/removeCharacter below.
  buyerCharacters: () => get<T.TradingCharacter[]>('/api/trading/buyer-characters'),
  sellerCharacters: () => get<T.TradingCharacter[]>('/api/trading/seller-characters'),
  removeCharacter: (roleKey: string) => del(`/api/trading/auth/character/${roleKey}`),

  transactionCharacters: () => get<T.TradingCharacter[]>('/api/trading/transaction-characters'),
  walletTransactions: (roleKey: string, lookbackDays?: number) =>
    get<T.WalletTransaction[]>(
      `/api/trading/wallet-transactions?role_key=${encodeURIComponent(roleKey)}` +
        (lookbackDays ? `&lookback_days=${lookbackDays}` : ''),
    ),
  walletBalance: (roleKey: string) =>
    get<T.WalletBalance>(`/api/trading/wallet-balance?role_key=${encodeURIComponent(roleKey)}`),
}

// ------------------------------------------------------------- production
export const productionApi = {
  kpis: () => get<T.ProductionKpis>('/api/production/kpis'),
  sdeCounts: () => get<Record<string, number>>('/api/production/sde/counts'),
  sdeFreshness: () => get<T.SdeFreshness>('/api/production/sde/freshness'),
  stockTargets: () => get<T.StockTarget[]>('/api/production/stock-targets'),
  manualStock: () => get<Record<string, number>>('/api/production/manual-stock'),
  manualStockEntries: () => get<T.ManualStockEntry[]>('/api/production/manual-stock/entries'),
  manualBuildBuy: () => get<Record<string, string>>('/api/production/manual-build-buy'),
  selectedDecryptors: () => get<Record<string, string>>('/api/production/selected-decryptors'),
  plan: () => get<T.ProductionPlan | null>('/api/production/plan'),
  assetPlan: () => get<T.AssetPlan | null>('/api/production/asset-plan'),
  marketStatus: () => get<T.MarketStatusRow[]>('/api/production/market-status'),
  stockValue: () => get<{ total_value: number; priced_items: number; unpriced_items: number }>('/api/production/stock-value'),
  // Background job: the check reads corporation assets/orders live from ESI
  // and can take minutes. Start returns {run_id, status}; the rows arrive in
  // the status's result.rows (also after a page reload, from the last run).
  checkUnlistedStock: () => post<T.PipelineRunStatus>('/api/production/unlisted-stock/check'),
  checkUnlistedStockStatus: () => get<T.PipelineRunStatus>('/api/production/unlisted-stock/check/status'),
  // Background job (2026-09-13, Phase 2 of the button-transparency pass) -
  // the scan can walk up to ~19,400 SDE items on a cold cache, genuinely
  // slow enough to warrant progress reporting instead of a blocking
  // spinner. Start returns {run_id, status: running} immediately; poll
  // discoverBuildCandidatesStatus, then fetch the real rows via
  // buildCandidates once status flips to succeeded (same "job result is a
  // signal to re-fetch, not the payload" shape as the other background jobs).
  discoverBuildCandidates: (topN = 200) => post<T.PipelineRunStatus>(`/api/production/build-candidates/discover?top_n=${topN}`),
  discoverBuildCandidatesStatus: () => get<T.PipelineRunStatus>('/api/production/build-candidates/discover/status'),
  buildCandidates: (topN = 200) => get<T.BuildCandidate[]>(`/api/production/build-candidates?top_n=${topN}`),
  shipMargins: () => get<T.ShipMarginRow[]>('/api/production/margins'),
  itemMargin: (itemName: string) => post<T.ShipMarginRow>('/api/production/margins/search', { item_name: itemName }),
  materialTree: (typeName: string, quantity: number) =>
    post<T.MaterialTreeNode>('/api/production/material-tree', { type_name: typeName, quantity }),
  jobs: () => get<T.IndustryJobRow[]>('/api/production/jobs'),
  // Manual industry jobs (docs/MANUAL_TRACKING_PLAN.md phase 6) - rows come
  // back mixed into jobs() above (source: 'manual'); these are the write
  // endpoints for that subset. Exactly one of quantity/runs.
  addManualIndustryJob: (req: {
    item_name: string
    quantity: number | null
    runs: number | null
    location_id: number
    ready_at: string | null
  }) => post<{ manual_id: number }>('/api/production/manual-jobs', req),
  updateManualIndustryJob: (manualId: number, req: {
    quantity: number | null
    runs: number | null
    location_id: number | null
    ready_at: string | null
  }) => patch<{ manual_id: number }>(`/api/production/manual-jobs/${manualId}`, req),
  removeManualIndustryJob: (manualId: number) => del(`/api/production/manual-jobs/${manualId}`),
  completeManualIndustryJob: (manualId: number, locationId: number | null) =>
    post<{ manual_id: number; location_id: number }>(
      `/api/production/manual-jobs/${manualId}/complete`, { location_id: locationId },
    ),
  slots: () => get<T.CharacterSlotRow[]>('/api/production/slots'),
  setCharacterSlotExcluded: (characterName: string, excluded: boolean) =>
    put<{ character_name: string; excluded: boolean }>(
      `/api/production/slots/${encodeURIComponent(characterName)}/excluded`, { excluded },
    ),
  producerCharacters: () => get<T.ProducerCharacter[]>('/api/production/producer-characters'),
  ownedBlueprints: () => get<T.OwnedBlueprintRow[]>('/api/production/blueprints'),
  // Manual owned blueprints (docs/MANUAL_TRACKING_PLAN.md phase 5) - rows
  // come back mixed into ownedBlueprints() above (source: 'manual'); these
  // are the write endpoints for that subset.
  addManualOwnedBlueprint: (req: {
    item_name: string
    is_original: boolean
    material_efficiency: number
    time_efficiency: number
    runs: number | null
    quantity: number
    location_id: number
  }) => post<{ manual_id: number }>('/api/production/manual-blueprints', req),
  updateManualOwnedBlueprint: (manualId: number, req: {
    material_efficiency: number
    time_efficiency: number
    runs: number | null
    quantity: number
  }) => patch<{ manual_id: number }>(`/api/production/manual-blueprints/${manualId}`, req),
  removeManualOwnedBlueprint: (manualId: number) =>
    del(`/api/production/manual-blueprints/${manualId}`),
  manualBlueprintCopyCosts: () => get<T.ManualBlueprintCopyCostRow[]>('/api/production/blueprints/manual-copy-costs'),
  addManualBlueprintCopyCost: (itemName: string, purchaseCost: number, runs: number) =>
    post<{ type_id: number; type_name: string; purchase_cost: number; runs: number }>(
      '/api/production/blueprints/manual-copy-costs', { item_name: itemName, purchase_cost: purchaseCost, runs },
    ),
  updateManualBlueprintCopyCost: (typeId: number, purchaseCost: number, runs: number) =>
    put<{ type_id: number; purchase_cost: number; runs: number }>(
      `/api/production/blueprints/manual-copy-costs/${typeId}`, { purchase_cost: purchaseCost, runs },
    ),
  removeManualBlueprintCopyCost: (typeId: number) =>
    del(`/api/production/blueprints/manual-copy-costs/${typeId}`),
  manualBlueprintMeTeOverrides: () => get<T.ManualBlueprintMeTeOverrideRow[]>('/api/production/blueprints/manual-me-te-overrides'),
  addManualBlueprintMeTeOverride: (itemName: string, materialEfficiency: number, timeEfficiency: number) =>
    post<{ type_id: number; type_name: string; material_efficiency: number; time_efficiency: number }>(
      '/api/production/blueprints/manual-me-te-overrides',
      { item_name: itemName, material_efficiency: materialEfficiency, time_efficiency: timeEfficiency },
    ),
  updateManualBlueprintMeTeOverride: (typeId: number, materialEfficiency: number, timeEfficiency: number) =>
    put<{ type_id: number; material_efficiency: number; time_efficiency: number }>(
      `/api/production/blueprints/manual-me-te-overrides/${typeId}`,
      { material_efficiency: materialEfficiency, time_efficiency: timeEfficiency },
    ),
  removeManualBlueprintMeTeOverride: (typeId: number) =>
    del(`/api/production/blueprints/manual-me-te-overrides/${typeId}`),
  settings: () => get<T.ProductionSettings>('/api/production/settings'),
  updateSettings: (s: Partial<T.ProductionSettings>) => post<T.ProductionSettings>('/api/production/settings', s),
  reactionCapacityStatus: () => get<T.ReactionCapacityStatus>('/api/production/settings/reaction-capacity'),
  reactionChainChoices: () => get<Record<number, string>>('/api/production/reaction-chain-choices'),
  setReactionChainChoice: (typeId: number, choice: 'buy' | 'wait' | null) =>
    put<{ type_id: number; choice: string | null }>('/api/production/reaction-chain-choice', {
      type_id: typeId, choice,
    }),
  structureOptions: () => get<{ structure_types: string[]; rig_tiers: string[]; invention_rig_tiers?: string[]; hangar_division_flags: string[] }>(
    '/api/production/settings/structure-options',
  ),
  systemSettings: () =>
    get<{
      component_system_name: string | null
      component_system_id: number | null
      manufacturing_system_name: string | null
      manufacturing_system_id: number | null
    }>('/api/production/settings/systems'),
  setSystem: (profile: string, systemId: number, systemName: string) =>
    post('/api/production/settings/systems', { profile, system_id: systemId, system_name: systemName }),
  allSolarSystems: () => get<T.SolarSystemOption[]>('/api/production/systems'),
  systemCostIndices: () => get<T.SystemCostIndices>('/api/production/settings/system-cost-indices'),
  itemNameOptions: () => get<T.SdeItemNameOption[]>('/api/production/sde/item-names'),
  decryptors: () => get<string[]>('/api/production/decryptors'),
  jobCategories: () => get<string[]>('/api/production/job-categories'),
  categoryLocations: () => get<Record<string, number>>('/api/production/logistics/locations'),
  setCategoryLocation: (category: string, locationId: number) =>
    post('/api/production/logistics/locations', { category, location_id: locationId }),
  clearCategoryLocation: (category: string) => del(`/api/production/logistics/locations/${encodeURIComponent(category)}`),
  categoryCostIndexOverrides: () => get<Record<string, number>>('/api/production/logistics/cost-index-overrides'),
  setCategoryCostIndexOverride: (category: string, value: number) =>
    post('/api/production/logistics/cost-index-overrides', { category, value }),
  clearCategoryCostIndexOverride: (category: string) =>
    del(`/api/production/logistics/cost-index-overrides/${encodeURIComponent(category)}`),
  categoryFacilities: () => get<T.CategoryFacilities>('/api/production/logistics/facilities'),
  setCategoryFacility: (body: T.CategoryFacilityUpdate) => post('/api/production/logistics/facilities', body),
  reloadRigSheet: () => post<T.RigSheetStatus>('/api/production/logistics/rig-sheet/reload', {}),
  clearCategoryFacility: (category: string) =>
    del(`/api/production/logistics/facilities/${encodeURIComponent(category)}`),
  categoryLocationOptions: () => get<Record<string, number[]>>('/api/production/logistics/location-options'),
  addCategoryLocationOption: (category: string, locationId: number) =>
    post('/api/production/logistics/location-options', { category, location_id: locationId }),
  removeCategoryLocationOption: (category: string, locationId: number) =>
    del(`/api/production/logistics/location-options/${encodeURIComponent(category)}/${locationId}`),
  logisticsStatus: (scope: T.LogisticsScope = 'build_list') =>
    get<T.Computed<T.LogisticsRow>>(`/api/production/logistics?scope=${scope}`),
  distributionRecommendations: (scope: T.LogisticsScope = 'build_list') =>
    get<T.Computed<T.DistributionRow>>(`/api/production/logistics/distribution?scope=${scope}`),
  marketRestock: () => get<T.MarketRestockRow[]>('/api/production/logistics/market-restock'),
  inventionLogistics: () => get<T.Computed<T.LogisticsRow>>('/api/production/logistics/invention'),
  t1BpcInventionNeeds: () => get<T.Computed<T.T1BpcInventionNeedRow>>('/api/production/invention/t1-bpc-needs'),
  structureNames: () => get<Record<string, string | null>>('/api/production/logistics/structure-names'),
  structureSystemIds: () => get<Record<string, number | null>>('/api/production/logistics/structure-system-ids'),
  resolveStructureName: (locationId: number, force = false) =>
    post<{ location_id: number; name: string | null; cached: boolean }>(
      '/api/production/logistics/resolve-structure-name', { location_id: locationId, force },
    ),

  // LocationPicker (docs/MANUAL_TRACKING_PLAN.md phase 2) - type-ahead
  // across NPC stations, this tenant's own resolved structures and its own
  // manual names.
  searchLocations: (query: string) =>
    get<T.LocationSearchRow[]>(`/api/production/locations/search?q=${encodeURIComponent(query)}`),
  setManualLocationName: (locationId: number, name: string) =>
    post<{ location_id: number; name: string }>(
      '/api/production/locations/manual-names', { location_id: locationId, name },
    ),
  removeManualLocationName: (locationId: number) =>
    del(`/api/production/locations/manual-names/${locationId}`),

  // No previewSde() here, deliberately - moved to adminApi below (GitHub
  // issue #34): the SDE cache is global/shared, not per-tenant, so
  // triggering a refresh is a cross-tenant-impacting action.
  removeCharacter: (roleKey: string) => del(`/api/production/auth/character/${roleKey}`),
  syncEsi: () => post<Record<string, unknown>>('/api/production/esi/sync'),
  esiSyncTime: () => get<{ synced_at: string | null }>('/api/production/esi/sync-time'),
  esiKindSyncTimes: () => get<T.EsiKindSyncTimes>('/api/production/esi/kind-sync-times'),

  addStockTarget: (req: {
    type_name: string
    backup_stock?: number
    home_market_stock?: number | null
    jita_market_stock?: number | null
  }) => post<T.StockTarget>('/api/production/stock-targets', req),
  removeStockTarget: (typeId: number) => del(`/api/production/stock-targets/${typeId}`),
  updateStockTarget: (typeId: number, updates: {
    backup_stock?: number | null
    home_market_stock?: number | null
    jita_market_stock?: number | null
  }) => patch<T.StockTarget>(`/api/production/stock-targets/${typeId}`, updates),
  // Dynamic stock targets (docs/DYNAMIC_STOCK_TARGETS_PLAN.md section 10).
  setStockTargetMode: (typeId: number, req: {
    mode: 'fixed' | 'dynamic'
    dynamic_min?: number | null
    dynamic_max?: number | null
  }) => put<T.StockTargetModeResult>(`/api/production/stock-targets/${typeId}/mode`, req),
  setAllStockTargetModes: (mode: 'fixed' | 'dynamic') =>
    put<T.AllStockTargetModesResult>('/api/production/stock-targets/mode', { mode }),
  recalculateDynamicTargets: () => post<{ written: number }>('/api/production/stock-targets/recalculate'),
  dynamicTargetSettings: () => get<T.DynamicTargetSettings>('/api/production/settings/dynamic-targets'),
  updateDynamicTargetSettings: (s: T.DynamicTargetSettings) =>
    post<T.DynamicTargetSettings>('/api/production/settings/dynamic-targets', s),
  setManualStock: (typeId: number, count: number, locationId = 0) =>
    post('/api/production/manual-stock', { type_id: typeId, count, location_id: locationId }),
  // Manual stock table (docs/MANUAL_TRACKING_PLAN.md phase 3, decision 9) -
  // separate per-(item, location) entries, as opposed to setManualStock's
  // own single per-type total above.
  addManualStockEntry: (itemName: string, count: number, locationId: number) =>
    post<T.ManualStockEntry>('/api/production/manual-stock/entries', {
      item_name: itemName, count, location_id: locationId,
    }),
  removeManualStockEntry: (typeId: number, locationId: number) =>
    del(`/api/production/manual-stock/entries/${typeId}/${locationId}`),
  // Manual listed stock (docs/MANUAL_TRACKING_PLAN.md phase 7).
  manualListedStock: () => get<T.ManualListedStockEntry[]>('/api/production/manual-listed-stock'),
  setManualListedStock: (typeId: number, market: 'home' | 'jita', quantity: number) =>
    post<{ type_id: number; market: string; quantity: number }>(
      '/api/production/manual-listed-stock', { type_id: typeId, market, quantity },
    ),
  clearManualListedStock: (typeId: number, market: 'home' | 'jita') =>
    del(`/api/production/manual-listed-stock/${typeId}/${market}`),
  // Asset paste (docs/MANUAL_TRACKING_PLAN.md phase 4) - commit re-parses
  // the same text server-side, never takes preview's own rows back.
  previewAssetPaste: (text: string, locationId: number, mode: 'replace' | 'merge') =>
    post<T.AssetPastePreviewResult>('/api/production/manual-stock/paste/preview', {
      text, location_id: locationId, mode,
    }),
  commitAssetPaste: (text: string, locationId: number, mode: 'replace' | 'merge') =>
    post<T.AssetPasteCommitResult>('/api/production/manual-stock/paste/commit', {
      text, location_id: locationId, mode,
    }),
  setManualBuildBuy: (typeId: number, decision: string) =>
    post('/api/production/manual-build-buy', { type_id: typeId, decision }),
  clearManualBuildBuy: (typeId: number) => del(`/api/production/manual-build-buy/${typeId}`),
  setSelectedDecryptor: (typeId: number, decryptor: string) =>
    post('/api/production/selected-decryptors', { type_id: typeId, decryptor }),
  clearSelectedDecryptor: (typeId: number) => del(`/api/production/selected-decryptors/${typeId}`),

  estimateInvention: (productName: string, decryptorName?: string | null) =>
    post<T.InventionResult[]>('/api/production/invention/estimate', {
      product_name: productName,
      decryptor_name: decryptorName ?? null,
    }),

  refreshPlan: () =>
    postDeferred<{ stock_targets: number; missing_types: number; buy_entries: number; build_jobs: number }>(
      '/api/production/plan/refresh',
    ),
  refreshAssetPlan: () => postDeferred<{ jobs: number }>('/api/production/asset-plan/refresh'),

  specialOrders: (status?: 'open' | 'done') =>
    get<T.SpecialOrder[]>(`/api/production/special-orders${status ? `?status=${status}` : ''}`),
  createSpecialOrder: (req: {
    items: { type_id?: number; name?: string; quantity: number }[]
    note?: string | null
    net_against_stock?: boolean
    include_in_production?: boolean
  }) =>
    post<{ order_id: string; item_count: number }>('/api/production/special-orders', req),
  getSpecialOrder: (orderId: string) => get<T.SpecialOrderDetail>(`/api/production/special-orders/${orderId}`),
  updateSpecialOrder: (orderId: string, updates: {
    status?: string | null
    note?: string | null
    net_against_stock?: boolean | null
    include_in_production?: boolean | null
  }) =>
    patch<T.SpecialOrderDetail>(`/api/production/special-orders/${orderId}`, updates),
  removeSpecialOrder: (orderId: string) => del(`/api/production/special-orders/${orderId}`),
  setSpecialOrderItem: (orderId: string, typeId: number, quantity: number, recompute = false) =>
    put<T.SpecialOrderDetail | T.SpecialOrderPreviewResult>(
      `/api/production/special-orders/${orderId}/items${recompute ? '?recompute=true' : ''}`,
      { type_id: typeId, quantity },
    ),
  removeSpecialOrderItem: (orderId: string, typeId: number, recompute = false) =>
    del<T.SpecialOrderDetail | T.SpecialOrderPreviewResult>(
      `/api/production/special-orders/${orderId}/items/${typeId}${recompute ? '?recompute=true' : ''}`,
    ),
  computeSpecialOrder: (orderId: string) =>
    post<T.SpecialOrderComputeResult>(`/api/production/special-orders/${orderId}/compute`),
  computeCombinedSpecialOrders: (orderIds: string[], netAgainstStock: boolean) =>
    post<T.SpecialOrderComputeResult>('/api/production/special-orders/combine/compute',
      { order_ids: orderIds, net_against_stock: netAgainstStock }),
  maxBuildable: (item: string, mode: T.MaxBuildableMode, targetQuantity: number | null) =>
    post<T.MaxBuildableResult>('/api/production/max-buildable',
      { item, mode, target_quantity: targetQuantity }),
  auditSpecialOrders: () => get<{ ok: boolean; issues: T.SpecialOrderAuditIssue[] }>('/api/production/special-orders/audit'),
  specialOrderEvents: (orderId?: string) =>
    get<{ rows: T.SpecialOrderEventRow[] }>(
      orderId ? `/api/production/special-orders/${orderId}/events` : '/api/production/special-orders/events',
    ),

  // Realized profit (docs/PRODUCTION_REALIZED_PROFIT_PLAN.md). `periodQuery`
  // is the search string from realizedPeriodSearch (days / since_t0 / start+end).
  realizedSummary: (periodQuery: string) =>
    get<T.RealizedSummary>(`/api/production/realized/summary?${periodQuery}`),
  realizedProducts: (periodQuery: string) =>
    get<T.RealizedProductList>(`/api/production/realized/products?${periodQuery}`),
  realizedProduct: (typeId: number, periodQuery: string) =>
    get<T.RealizedProductDetail>(`/api/production/realized/products/${typeId}?${periodQuery}`),
  realizedSaleChain: (saleRef: string) =>
    get<T.RealizedSaleChain>(`/api/production/realized/sale-chain?sale_ref=${encodeURIComponent(saleRef)}`),
  realizedJobs: (search = '') =>
    get<T.RealizedJobList>(`/api/production/realized/jobs${search ? `?${search}` : ''}`),
  realizedInventory: () => get<T.RealizedInventoryList>('/api/production/realized/inventory'),
  realizedReprocessing: () => get<T.RealizedReprocessList>('/api/production/realized/reprocessing'),
  realizedWarnings: () => get<T.RealizedWarningList>('/api/production/realized/warnings'),
  realizedObservedFees: () => get<T.ObservedSellFees>('/api/production/realized/observed-fees'),
  realizedOpening: () => get<T.RealizedOpeningList>('/api/production/realized/opening'),
  realizedEntries: () => get<T.RealizedLedgerEntryList>('/api/production/realized/entries'),
  addRealizedEntry: (body: {
    entry_kind: 'cost' | 'revenue'
    amount: number
    entry_date: string
    type_id?: number | null
    quantity?: number | null
    note?: string | null
  }) => post<T.RealizedLedgerEntry>('/api/production/realized/entries', body),
  deleteRealizedEntry: (entryId: number) =>
    del<{ deleted: number }>(`/api/production/realized/entries/${entryId}`),
  setRealizedOpeningCost: (body: { type_id: number; unit_cost: number; entry_date?: string | null }) =>
    post<{ entry_id: number; type_id: number; unit_cost: number; entry_date: string; applied_on_next_rebuild: boolean }>(
      '/api/production/realized/opening-cost', body,
    ),
  realizedArchiveStatus: () => get<T.RealizedArchiveStatus>('/api/production/realized/archive-status'),
  realizedCourier: () => get<T.RealizedCourierComparison>('/api/production/realized/courier'),
  countHiddenArchive: (ownerType: string, ownerId: number, kind: string) =>
    get<T.HiddenArchiveCount>(
      `/api/production/realized/archive/${encodeURIComponent(ownerType)}/${ownerId}/${encodeURIComponent(kind)}`,
    ),
  deleteHiddenArchive: (ownerType: string, ownerId: number, kind: string) =>
    del<T.HiddenArchiveDeleted>(
      `/api/production/realized/archive/${encodeURIComponent(ownerType)}/${ownerId}/${encodeURIComponent(kind)}`,
    ),
  reapplyRealizedFreight: (dryRun: boolean) =>
    post<T.FreightReapplyResult>(
      `/api/production/realized/freight/reapply?dry_run=${dryRun ? 'true' : 'false'}`,
    ),
  startRealizedRebuild: () => post<T.PipelineRunStatus>('/api/production/realized/rebuild'),
  realizedRebuildStatus: () => get<T.PipelineRunStatus>('/api/production/realized/rebuild/status'),
}

// ------------------------------------------------------------- portfolio
export const portfolioApi = {
  overview: () => get<T.PortfolioOverview>('/api/portfolio/overview'),
  wealthChange: () => get<T.WealthChange>('/api/portfolio/wealth-change'),
  history: (days?: number) =>
    get<T.PortfolioSnapshotRow[]>(days == null ? '/api/portfolio/history' : `/api/portfolio/history?days=${days}`),
  wealth: () => get<T.TotalWealth>('/api/portfolio/wealth'),
  wealthBreakdown: () => get<T.WealthBreakdown>('/api/portfolio/wealth/breakdown'),
  capital: () => get<T.PortfolioCapital>('/api/portfolio/capital'),
  manualPrices: () => get<T.ManualItemPriceRow[]>('/api/portfolio/manual-prices'),
  setManualPrice: (itemName: string, price: number) =>
    post<{ type_id: number; type_name: string; price: number }>(
      '/api/portfolio/manual-prices', { item_name: itemName, price },
    ),
  removeManualPrice: (typeId: number) => del(`/api/portfolio/manual-prices/${typeId}`),
  attention: () => get<T.PortfolioAttention>('/api/portfolio/attention'),
  realizedCards: (period = '30') =>
    get<T.RealizedToolCards>(`/api/portfolio/realized-cards?period=${encodeURIComponent(period)}`),
  realizedHistory: (period = '30') =>
    get<T.RealizedHistory>(`/api/portfolio/realized-history?period=${encodeURIComponent(period)}`),
}

// -------------------------------------------------------------- doctrine
export const doctrineApi = {
  listDoctrines: () => get<T.DoctrineStatus[]>('/api/doctrine/doctrines'),
  createDoctrine: (name: string, description?: string | null) =>
    post<T.Doctrine>('/api/doctrine/doctrines', { name, description: description ?? null }),
  updateDoctrine: (doctrineId: string, req: { name?: string; description?: string | null; active?: boolean }) =>
    request<T.Doctrine>(`/api/doctrine/doctrines/${doctrineId}`, { method: 'PATCH', body: JSON.stringify(req) }),
  deleteDoctrine: (doctrineId: string) => del(`/api/doctrine/doctrines/${doctrineId}`),

  parseFitting: (rawEft: string) => post<T.ParsedFittingPreview>('/api/doctrine/fittings/parse', { raw_eft: rawEft }),
  addFitting: (doctrineId: string, req: {
    raw_eft: string
    name?: string | null
    variant_label?: string | null
    contract_target?: number
    stockpile_target?: number
    cargo_tolerance_pct?: number | null
    fuel_bay_text?: string | null
    ship_maintenance_bay_text?: string | null
  }) => post<{ fitting: T.Fitting; issues: T.DoctrineParseIssue[] }>(`/api/doctrine/doctrines/${doctrineId}/fittings`, req),
  updateFitting: (fittingId: string, req: {
    reserve_target?: number | null
    raw_eft?: string | null
    name?: string | null
    variant_label?: string | null
    contract_target?: number | null
    stockpile_target?: number | null
    cargo_tolerance_pct?: number | null
    active?: boolean | null
    fuel_bay_text?: string | null
    ship_maintenance_bay_text?: string | null
  }) =>
    request<{ fitting: T.Fitting; issues: T.DoctrineParseIssue[] }>(`/api/doctrine/fittings/${fittingId}`, {
      method: 'PATCH', body: JSON.stringify(req),
    }),
  deleteFitting: (fittingId: string) => del(`/api/doctrine/fittings/${fittingId}`),
  fittingDetail: (fittingId: string) => get<T.FittingDetail>(`/api/doctrine/fittings/${fittingId}`),
  assemblable: (fittingId: string, targetSets?: number) =>
    get<T.AssemblableResult>(
      `/api/doctrine/fittings/${fittingId}/assemblable${targetSets ? `?target_sets=${targetSets}` : ''}`),

  syncContracts: () => post<T.PipelineRunStatus>('/api/doctrine/sync'),
  syncContractsStatus: () => get<T.PipelineRunStatus>('/api/doctrine/sync/status'),
  validateContracts: () => post<{ revalidated: number }>('/api/doctrine/validate'),
  syncTime: () => get<{ synced_at: string | null }>('/api/doctrine/sync-time'),
  kindSyncTimes: () => get<T.EsiKindSyncTimes>('/api/doctrine/kind-sync-times'),

  syncAssets: () => post<{ characters: Record<string, unknown>; corporations: Record<string, unknown> }>('/api/doctrine/assets/sync'),
  assetSyncTime: () => get<{ synced_at: string | null; corp_synced_at: string | null }>('/api/doctrine/assets/sync-time'),

  status: (doctrineId?: string) =>
    get<{ doctrines: T.DoctrineStatus[] }>(`/api/doctrine/status${doctrineId ? `?doctrine_id=${doctrineId}` : ''}`),
  contracts: (fittingId?: string, status?: string, locationId?: number) => {
    const params = new URLSearchParams()
    if (fittingId) params.set('fitting_id', fittingId)
    if (status) params.set('status', status)
    if (locationId != null) params.set('location_id', String(locationId))
    const qs = params.toString()
    return get<T.DoctrineContractRow[]>(`/api/doctrine/contracts${qs ? `?${qs}` : ''}`)
  },
  contractHistory: () => get<T.ContractHistoryRow[]>('/api/doctrine/contracts/history'),
  contractMarket: () => get<T.ContractMarketResponse>('/api/doctrine/contract-market'),
  scanContractMarket: (systemId?: number | null) =>
    post<T.PipelineRunStatus>('/api/doctrine/contract-market/scan',
      { system_id: systemId ?? null }),
  scanContractMarketStatus: () => get<T.PipelineRunStatus>('/api/doctrine/contract-market/scan/status'),
  stockpile: (doctrineId?: string, locationId?: number) => {
    const params = new URLSearchParams()
    if (doctrineId) params.set('doctrine_id', doctrineId)
    if (locationId != null) params.set('location_id', String(locationId))
    const qs = params.toString()
    return get<{
      rows: T.StockpileRow[]; aggregated_rows: T.AggregatedStockpileRow[]; assets_available: boolean
      locations: T.DoctrineLocationOption[]
    }>(`/api/doctrine/stockpile${qs ? `?${qs}` : ''}`)
  },
  shoppingList: (doctrineId?: string) =>
    get<T.ShoppingListResponse>(`/api/doctrine/shopping-list${doctrineId ? `?doctrine_id=${doctrineId}` : ''}`),
  strategicReserve: () => get<T.StrategicReserveStatus>('/api/doctrine/strategic-reserve'),
  reserveHangars: () => get<T.ReserveHangarOption[]>('/api/doctrine/strategic-reserve/hangars'),

  equivalents: () => get<T.EquivalentsResponse>('/api/doctrine/equivalents'),
  setEquivalentExcluded: (typeId: number, excluded: boolean) =>
    post<{ revalidated: number }>(`/api/doctrine/equivalents/types/${typeId}/excluded`, { excluded }),
  setEquivalentGroupDisabled: (typeId: number, disabled: boolean) =>
    post<{ revalidated: number }>(`/api/doctrine/equivalents/groups/${typeId}/disabled`, { disabled }),
  addEquivalent: (typeId: number, targetTypeId: number) =>
    post<{ revalidated: number }>(`/api/doctrine/equivalents/types/${typeId}/group`, { target_type_id: targetTypeId }),
  equivalentCandidates: (targetTypeId: number, q: string) =>
    get<{ type_id: number; type_name: string }[]>(
      `/api/doctrine/equivalents/candidates?target_type_id=${targetTypeId}&q=${encodeURIComponent(q)}`),

  characters: () => get<T.DoctrineCharacter[]>('/api/doctrine/characters'),
  removeCharacter: (roleKey: string) => del(`/api/doctrine/characters/${roleKey}`),

  // Separate character group - see doctrine/esi_sync.py's module docstring.
  // Add/re-auth lives on the Characters page, not a second SSO start here.
  assetCharacters: () => get<T.DoctrineCharacter[]>('/api/doctrine/asset-characters'),
  removeAssetCharacter: (roleKey: string) => del(`/api/doctrine/asset-characters/${roleKey}`),

  settings: () => get<T.DoctrineSettings>('/api/doctrine/settings'),
  updateSettings: (s: Partial<T.DoctrineSettings>) => post<T.DoctrineSettings>('/api/doctrine/settings', s),
  hangarDivisionOptions: () => get<{ hangar_division_flags: string[] }>(
    '/api/doctrine/settings/hangar-division-options',
  ),
  buyerCharacterOptions: () => get<T.DoctrineBuyerOption[]>('/api/doctrine/settings/buyer-character-options'),
  realizedSummary: (periodQuery: string) =>
    get<T.DoctrineRealizedSummary>(`/api/doctrine/realized/summary?${periodQuery}`),
  realizedFittings: (periodQuery: string) =>
    get<{ needs_rebuild: boolean; rows: T.DoctrineRealizedFitting[] }>(
      `/api/doctrine/realized/fittings?${periodQuery}`,
    ),
  realizedContracts: (periodQuery: string) =>
    get<{ needs_rebuild: boolean; rows: T.DoctrineRealizedContract[]; before_archive: T.DoctrineRealizedContract[] }>(
      `/api/doctrine/realized/contracts?${periodQuery}`,
    ),
  realizedContract: (saleRef: string) =>
    get<T.DoctrineRealizedContractDetail>(`/api/doctrine/realized/contract?sale_ref=${encodeURIComponent(saleRef)}`),
  realizedWarnings: () => get<{ needs_rebuild: boolean; rows: { type_id: number; warning: string }[] }>(
    '/api/doctrine/realized/warnings',
  ),
  startRealizedRebuild: () => post<T.PipelineRunStatus>('/api/doctrine/realized/rebuild'),
  realizedRebuildStatus: () => get<T.PipelineRunStatus>('/api/doctrine/realized/rebuild/status'),
}

// ------------------------------------------------------------- ore & minerals
export const refiningApi = {
  shortlistSnapshot: () => get<T.OreShortlistRow[]>('/api/refining/shortlist/snapshot'),
  shortlistItems: () => get<T.OreShortlistItem[]>('/api/refining/shortlist/items'),
  addCandidates: () => post<{ added: number; already_tracked: number }>('/api/refining/shortlist/add-candidates'),
  refreshShortlist: () => post<Record<string, unknown>>('/api/refining/shortlist/refresh'),
  deactivateShortlistItems: (itemIds: number[]) =>
    post<{ deactivated: number }>('/api/refining/shortlist/deactivate', { item_ids: itemIds }),
  activateShortlistItems: (itemIds: number[]) =>
    post<{ activated: number }>('/api/refining/shortlist/activate', { item_ids: itemIds }),
  settings: () => get<T.RefiningSettings>('/api/refining/settings'),
  updateSettings: (s: Partial<T.RefiningSettings>) => post<T.RefiningSettings>('/api/refining/settings', s),
  settingsOptions: () => get<{ structure_types: string[]; rig_tiers: string[]; implants: string[] }>(
    '/api/refining/settings/options',
  ),
  esiSyncTime: () => get<{ synced_at: string | null }>('/api/refining/esi/sync-time'),
  quoteReprocessing: (paste: string) =>
    post<T.ReprocessingQuoteResult>('/api/refining/reprocessing/quote', { paste }),
  // Mineral Shopping List (GitHub issue #93)
  refinableMinerals: () => get<T.RefinableMineral[]>('/api/refining/shopping-list/minerals'),
  mineralRequirements: () => get<T.MineralRequirement[]>('/api/refining/shopping-list/requirements'),
  saveMineralRequirements: (requirements: T.MineralRequirement[]) =>
    post<{ saved: number }>('/api/refining/shopping-list/requirements', { requirements }),
  optimizeShoppingList: (requirements?: T.MineralRequirement[]) =>
    post<T.ShoppingListPlan>('/api/refining/shopping-list/optimize', { requirements: requirements ?? null }),
  planImport: (req: T.ImportPlanRequest) => post<T.ImportPlan>('/api/refining/import/plan', req),
}

// -------------------------------------------------------------- station trading
export const stationTradingApi = {
  shortlist: () => get<T.StationTradingShortlistRow[]>('/api/station-trading/shortlist'),
  refreshShortlist: () =>
    post<{ discovered: number; rows: T.StationTradingShortlistRow[] }>('/api/station-trading/shortlist/refresh'),
  deactivateShortlistItems: (typeIds: number[]) =>
    post<{ deactivated: number }>('/api/station-trading/shortlist/deactivate', { type_ids: typeIds }),
  activateShortlistItems: (typeIds: number[]) =>
    post<{ activated: number }>('/api/station-trading/shortlist/activate', { type_ids: typeIds }),
  checkUndercut: () => post<T.StationTradingUndercutCheckResult>('/api/station-trading/undercut/check'),
  skills: () => get<T.SkillSummary[]>('/api/station-trading/skills'),
  settings: () => get<T.StationTradingSettings>('/api/station-trading/settings'),
  feeSuggestions: () => get<T.StationTradingFeeSuggestions>('/api/station-trading/fee-suggestions'),
  updateSettings: (s: Partial<T.StationTradingSettings>) =>
    post<T.StationTradingSettings>('/api/station-trading/settings', s),
  esiSyncTime: () => get<{ synced_at: string | null }>('/api/station-trading/esi/sync-time'),
  esiKindSyncTimes: () => get<T.EsiKindSyncTimes>('/api/station-trading/esi/kind-sync-times'),

  traderCharacters: () => get<T.ProducerCharacter[]>('/api/station-trading/trader-characters'),
  removeCharacter: (roleKey: string) => del(`/api/station-trading/auth/character/${roleKey}`),
  realizedSummary: (periodQuery: string) =>
    get<T.StationRealizedSummary>(`/api/station-trading/realized/summary?${periodQuery}`),
  realizedItems: (periodQuery: string) =>
    get<T.StationRealizedItemList>(`/api/station-trading/realized/items?${periodQuery}`),
  realizedItem: (typeId: number, periodQuery: string) =>
    get<T.StationRealizedItemDetail>(`/api/station-trading/realized/items/${typeId}?${periodQuery}`),
  realizedSale: (saleRef: string) =>
    get<T.StationRealizedSaleDetail>(`/api/station-trading/realized/sales?sale_ref=${encodeURIComponent(saleRef)}`),
  realizedPosition: () =>
    get<{ needs_rebuild: boolean; rows: T.StationRealizedPositionRow[]; cost: number | null; units: number | null }>(
      '/api/station-trading/realized/position',
    ),
  realizedWarnings: () =>
    get<{ needs_rebuild: boolean; rows: T.TradingRealizedWarning[] }>('/api/station-trading/realized/warnings'),
  startRealizedRebuild: () => post<T.PipelineRunStatus>('/api/station-trading/realized/rebuild'),
  realizedRebuildStatus: () => get<T.PipelineRunStatus>('/api/station-trading/realized/rebuild/status'),
}

// ------------------------------------------------------------------- admin
export const adminApi = {
  tenants: () => get<T.AdminTenant[]>('/api/admin/tenants'),
  users: () => get<T.AdminUser[]>('/api/admin/users'),
  addUser: (characterName: string) =>
    post<{ character_id: number; character_name: string; tenant_id: string }>(
      '/api/admin/users', { character_name: characterName },
    ),
  removeUser: (characterId: number) => del<T.RemoveUserResult>(`/api/admin/users/${characterId}`),
  purgeTenantPreview: (tenantId: string) =>
    get<T.TenantPurgePreview>(`/api/admin/tenants/${tenantId}/purge-preview`),
  purgeTenant: (tenantId: string, confirmName: string) =>
    post<T.TenantPurgeResult>(`/api/admin/tenants/${tenantId}/purge`, { confirm_name: confirmName }),
  setToolGrants: (characterId: number, toolKeys: string[]) =>
    put<{ character_id: number; tool_keys: string[] }>(
      `/api/admin/users/${characterId}/tools`, { tool_keys: toolKeys },
    ),
  // GitHub issue #34: moved here from productionApi - the SDE cache is
  // global/shared across every tenant, so triggering a preview/apply is a
  // cross-tenant-impacting action, not a per-tenant Production one.
  previewSde: () => post<T.PipelineRunStatus>('/api/admin/sde/preview'),
  previewSdeStatus: () => get<T.PipelineRunStatus>('/api/admin/sde/preview/status'),
  applySde: (confirmShrink = false) =>
    post<T.SdeApplyResult>('/api/admin/sde/apply', { confirm_shrink: confirmShrink }),
  // Same cross-tenant-cache reasoning as previewSde above - see
  // production/jita_price_cache.py's own docstring.
  refreshJitaPriceCache: () =>
    post<{ cached_type_ids: number; updated_at: string | null }>('/api/admin/jita-price-cache/refresh'),
  // GitHub issue #88 - cross-tenant, same reasoning as everything else here.
  errors: (limit = 200) => get<T.ErrorLogRow[]>(`/api/admin/errors?limit=${limit}`),
  errorGroups: (limit = 1000) => get<T.ErrorLogGroup[]>(`/api/admin/errors/groups?limit=${limit}`),
  // Moved from portfolioApi (confirmed real misplacement 2026-09-21, see
  // admin.do_create_backup's own docstring) - one pg_dump already covers
  // every tenant's data in one shot, same cross-tenant-impacting reasoning
  // as everything else here.
  backups: () => get<T.BackupInfo[]>('/api/admin/backups'),
  createBackup: () => post<T.BackupInfo>('/api/admin/backups'),
  // docs/MANUAL_TRACKING_PLAN.md phase 2, question 1 - Default-Tenant-only
  // operator switch (bulk admin resolution and its own UI section are
  // phase 8, not part of this).
  structureResolutionFallback: () =>
    get<{ global_structure_resolution_fallback: boolean }>('/api/admin/structures/fallback'),
  setStructureResolutionFallback: (enabled: boolean) =>
    put<{ global_structure_resolution_fallback: boolean }>('/api/admin/structures/fallback', { enabled }),
  // docs/MANUAL_TRACKING_PLAN.md phase 8 - bulk structure-name resolution,
  // same "starts a background job, poll status separately" shape as
  // previewSde/previewSdeStatus above.
  startStructureNameResolve: (force: boolean) =>
    post<T.PipelineRunStatus>('/api/admin/structures/resolve', { force }),
  structureResolveStatus: () => get<T.PipelineRunStatus>('/api/admin/structures/resolve/status'),
  locationReport: () => get<T.LocationReport>('/api/admin/locations/report'),
  allowlist: () => get<T.AllowlistEntry[]>('/api/admin/allowlist'),
  searchAllowlist: (q: string) =>
    get<T.AllowlistCandidate[]>(`/api/admin/allowlist/search?q=${encodeURIComponent(q)}`),
  allowlistImpact: (entryType: string, entryId: number, action: 'add' | 'remove') =>
    get<T.AllowlistImpact>(
      `/api/admin/allowlist/impact?entry_type=${encodeURIComponent(entryType)}&entry_id=${entryId}&action=${action}`,
    ),
  addAllowlistEntry: (entryType: string, entryId: number) =>
    post<T.AllowlistEntry>('/api/admin/allowlist', { entry_type: entryType, entry_id: entryId }),
  removeAllowlistEntry: (entryType: string, entryId: number) =>
    del(`/api/admin/allowlist/${encodeURIComponent(entryType)}/${entryId}`),
  accessRequests: (status?: string) =>
    get<T.AccessRequestRow[]>(
      status ? `/api/admin/access-requests?status=${encodeURIComponent(status)}` : '/api/admin/access-requests',
    ),
  approveAccessRequest: (characterId: number, toolKeys: string[]) =>
    post<{ character_id: number; tenant_id: string; tool_keys: string[] }>(
      `/api/admin/access-requests/${characterId}/approve`, { tool_keys: toolKeys },
    ),
  rejectAccessRequest: (characterId: number) =>
    post<{ character_id: number; status: string }>(`/api/admin/access-requests/${characterId}/reject`),
  deleteAccessRequest: (characterId: number) =>
    del(`/api/admin/access-requests/${characterId}`),
  refreshAffiliations: () => post<{ updated: number }>('/api/admin/users/refresh-affiliations'),
}

// -------------------------------------------------------------- character info
export const charInfoApi = {
  overview: () => get<T.CharInfoOverview>('/api/char-info/overview'),
  detail: (characterId: number) => get<T.CharInfoCharacter>(`/api/char-info/characters/${characterId}`),
  walletJournal: (characterId: number) =>
    get<T.CharInfoField<T.WalletJournalValue>>(`/api/char-info/characters/${characterId}/wallet-journal`),
  sync: () => post<T.CharInfoSyncResult>('/api/char-info/sync', {}),
}

// -------------------------------------------------------------- skills
export const charSkillsApi = {
  overview: () => get<T.SkillsOverview>('/api/char-skills/overview'),
  character: (characterId: number) => get<T.CharacterSkills>(`/api/char-skills/characters/${characterId}`),
  matrix: () => get<T.SkillMatrix>('/api/char-skills/matrix'),
  warnings: () => get<T.SkillsWarnings>('/api/char-skills/warnings'),
  settings: () => get<{ queue_warning_hours: number }>('/api/char-skills/settings'),
  setSettings: (queueWarningHours: number) =>
    post<{ queue_warning_hours: number }>('/api/char-skills/settings', { queue_warning_hours: queueWarningHours }),
  doctrineCheck: () => get<T.DoctrineCheck>('/api/char-skills/doctrine-check'),
  sync: () => post<T.CharInfoSyncResult>('/api/char-skills/sync', {}),
}

// -------------------------------------------------------------- skill plans
const PLANS = '/api/char-skill-plans'
export const charSkillPlansApi = {
  list: () => get<{ plans: T.SkillPlanSummary[]; sde_ready: boolean }>(`${PLANS}/plans`),
  create: (name: string, description: string, text?: string) =>
    post<T.SkillPlan>(`${PLANS}/plans`, { name, description, text: text?.trim() ? text : null }),
  get: (planId: number) => get<T.SkillPlan>(`${PLANS}/plans/${planId}`),
  update: (planId: number, name: string, description: string) =>
    put<T.SkillPlan>(`${PLANS}/plans/${planId}`, { name, description }),
  remove: (planId: number) => del<{ deleted: number }>(`${PLANS}/plans/${planId}`),
  addStep: (planId: number, skillId: number, level: number) =>
    post<T.SkillPlan>(`${PLANS}/plans/${planId}/steps`, { skill_id: skillId, level }),
  removeStep: (planId: number, skillId: number, level: number) =>
    del<T.SkillPlan>(`${PLANS}/plans/${planId}/steps/${skillId}/${level}`),
  reorder: (planId: number, order: { skill_id: number; level: number }[]) =>
    put<T.SkillPlan>(`${PLANS}/plans/${planId}/order`, { order }),
  exportText: (planId: number) => get<{ name: string; text: string }>(`${PLANS}/plans/${planId}/export`),
  searchSkills: (q: string) =>
    get<{ skills: { skill_id: number; name: string; group_name: string | null }[] }>(
      `${PLANS}/skills/search?q=${encodeURIComponent(q)}`),
  progress: (planId: number) => get<T.SkillPlanProgress>(`${PLANS}/plans/${planId}/progress`),
  sync: () => post<T.CharInfoSyncResult>(`${PLANS}/sync`, {}),
}

// -------------------------------------------------------------- contacts & calendar
export const charContactsApi = {
  characters: () => get<{ characters: T.ContactsCharacter[] }>('/api/char-contacts/characters'),
  contacts: (characterId: number) =>
    get<T.CharInfoField<T.ContactsValue>>(`/api/char-contacts/contacts/${characterId}`),
  calendar: (characterId: number) =>
    get<T.CharInfoField<T.CalendarEvent[]>>(`/api/char-contacts/calendar/${characterId}`),
  event: (characterId: number, eventId: number) =>
    get<T.CharInfoField<T.CalendarEventDetail>>(`/api/char-contacts/calendar/${characterId}/${eventId}`),
}

// -------------------------------------------------------------- notifications
export interface NotificationQuery {
  characterId?: number | null
  type?: string | null
  category?: string | null
  unreadOnly?: boolean
  limit?: number
  offset?: number
}

export const charNotificationsApi = {
  list: (o: NotificationQuery = {}) => {
    const q = new URLSearchParams()
    if (o.characterId) q.set('character_id', String(o.characterId))
    if (o.type) q.set('type', o.type)
    if (o.category) q.set('category', o.category)
    if (o.unreadOnly) q.set('unread_only', 'true')
    if (o.limit) q.set('limit', String(o.limit))
    if (o.offset) q.set('offset', String(o.offset))
    const qs = q.toString()
    return get<T.NotificationsList>(`/api/char-notifications/notifications${qs ? `?${qs}` : ''}`)
  },
  detail: (characterId: number, notificationId: number) =>
    get<T.NotificationDetail>(`/api/char-notifications/notifications/${characterId}/${notificationId}`),
  setRead: (characterId: number, notificationIds: number[], read: boolean) =>
    post<{ changed: number }>('/api/char-notifications/read', {
      character_id: characterId, notification_ids: notificationIds, read,
    }),
  sync: () => post<T.CharInfoSyncResult>('/api/char-notifications/sync', {}),
}

// -------------------------------------------------------------- discord alerts
export const charAlertsApi = {
  settings: () => get<T.AlertSettings>('/api/char-alerts/settings'),
  setSubscription: (s: {
    character_id: number; alert_type: T.AlertType; enabled: boolean; include_content?: boolean; lead_hours?: number
    contract_filters?: T.ContractAlertFilters
  }) => post<unknown>('/api/char-alerts/subscriptions', s),
  linkStart: () => get<{ url: string }>('/api/char-alerts/discord/start'),
  unlink: () => del<{ unlinked: boolean }>('/api/char-alerts/discord'),
  test: () => post<{ sent: boolean }>('/api/char-alerts/test', {}),
}

// -------------------------------------------------------------- mail
export const charMailApi = {
  folders: () => get<T.MailFolders>('/api/char-mail/folders'),
  mails: (opts: { labelId?: number | null; characterId?: number | null; cursors?: Record<string, number> | null }) => {
    const q = new URLSearchParams()
    if (opts.labelId) q.set('label_id', String(opts.labelId))
    if (opts.characterId) q.set('character_id', String(opts.characterId))
    if (opts.cursors) q.set('cursors', JSON.stringify(opts.cursors))
    const qs = q.toString()
    return get<T.MailPage>(`/api/char-mail/mails${qs ? `?${qs}` : ''}`)
  },
  open: (characterId: number, mailId: number) => get<T.MailOpened>(`/api/char-mail/mails/${characterId}/${mailId}`),
  search: (q: string, characterId?: number | null) =>
    get<T.MailSearchResult>(
      `/api/char-mail/search?q=${encodeURIComponent(q)}${characterId ? `&character_id=${characterId}` : ''}`,
    ),
  archive: () => get<{ characters: T.MailArchiveRow[] }>('/api/char-mail/archive'),
  setArchive: (body: { character_id: number; enabled: boolean; confirm_delete?: boolean }) =>
    post<T.MailArchiveRow | { character_id: number; archive_enabled: false; deleted: { headers: number; messages: number } }>(
      '/api/char-mail/archive', body,
    ),
  searchRecipients: (characterId: number, q: string) =>
    get<{ results: T.MailRecipientHit[] }>(
      `/api/char-mail/recipients?character_id=${characterId}&q=${encodeURIComponent(q)}`,
    ),
  send: (body: T.MailSendRequest) => post<T.MailSendResult>('/api/char-mail/send', body),
  markRead: (characterId: number, mailId: number, read: boolean) =>
    post<{ character_id: number; mail_id: number; read: boolean }>(
      `/api/char-mail/mails/${characterId}/${mailId}/read`, { read },
    ),
  setLabels: (characterId: number, mailId: number, labels: number[]) =>
    post<{ character_id: number; mail_id: number; labels: number[] }>(
      `/api/char-mail/mails/${characterId}/${mailId}/labels`, { labels },
    ),
  deleteMail: (characterId: number, mailId: number) =>
    del<{ character_id: number; mail_id: number; deleted: true }>(`/api/char-mail/mails/${characterId}/${mailId}`),
  createLabel: (body: { character_id: number; name: string; color?: string }) =>
    post<{ character_id: number; label_id: number; name: string; color: string }>('/api/char-mail/labels', body),
  deleteLabel: (characterId: number, labelId: number) =>
    del<{ character_id: number; label_id: number; deleted: true }>(`/api/char-mail/labels/${characterId}/${labelId}`),
  refreshArchive: (characterId?: number | null) =>
    post<{ characters: (T.MailCharacterStatus & { new_mails?: number; covered?: number })[] }>(
      '/api/char-mail/archive/refresh', { character_id: characterId ?? null },
    ),
}

// -------------------------------------------------------------- characters
export const charactersApi = {
  owners: () => get<T.EsiTokenCharacter[]>('/api/characters/owners'),
  removeCharacter: (args: { characterId: number; deleteMailArchive?: boolean }) =>
    del<T.EsiRemovedCharacter>(
      `/api/characters/owners/${args.characterId}${args.deleteMailArchive ? '?delete_mail_archive=true' : ''}`),
  sharing: (toolKey?: string) =>
    get<T.EsiSharingRow[]>(toolKey ? `/api/characters/sharing?tool_key=${encodeURIComponent(toolKey)}` : '/api/characters/sharing'),
  freshness: () => get<T.EsiFreshnessRow[]>('/api/characters/freshness'),
  capabilities: () => get<T.EsiCapabilityRow[]>('/api/characters/capabilities'),
  setSharing: (body: {
    owner_type: string
    owner_id: number
    data_kind: string
    tool_key: string
    enabled: boolean
  }) => post<T.EsiSharingRow & { enabled: boolean }>('/api/characters/sharing', body),
  setCapability: (body: {
    character_id: number
    capability_key: string
    enabled: boolean
  }) => post<T.EsiCapabilityRow & { enabled: boolean }>('/api/characters/capabilities', body),
  accessPreview: (characterId: number, extraKinds: string[] = []) =>
    get<T.AccessPreview>(
      `/api/characters/access-preview?character_id=${characterId}`
      + (extraKinds.length ? `&extra_kinds=${encodeURIComponent(extraKinds.join(','))}` : ''),
    ),
  reauthStart: (characterId: number, extraKinds: string[] = []) =>
    get<{ url: string }>(
      `/api/characters/reauth/start?character_id=${characterId}`
      + (extraKinds.length ? `&extra_kinds=${encodeURIComponent(extraKinds.join(','))}` : ''),
    ),
  addStart: () => get<{ url: string }>('/api/characters/add/start'),
  sync: (toolKey?: string) =>
    postDeferred<Record<string, unknown>>(
      toolKey ? `/api/characters/sync?tool_key=${encodeURIComponent(toolKey)}` : '/api/characters/sync',
    ),
  checkCorporationRoles: () =>
    post<T.CorporationRoleCheckResult>('/api/characters/corporation-roles/check'),
}

// ------------------------------------------------------------------ errors
// GitHub issue #88 - self-hosted error tracking. Deliberately its own tiny
// export (not folded into adminApi above) since report() is called from
// ErrorBoundary.tsx/main.tsx's global error listeners on every page, for
// every tenant - unlike adminApi.errors (the list view), it needs no
// "admin" tool grant (see api/routers/errors.py's own docstring).
export const hubsApi = {
  list: () => get<TradeHub[]>('/api/hubs'),
  freight: () => get<T.HubFreightRow[]>('/api/hubs/freight'),
  observedFreight: () => get<T.ObservedFreightRow[]>('/api/hubs/observed-freight'),
  updateFreight: (rows: { region_id: number; freight_cost_per_m3: number | null }[]) =>
    post<T.HubFreightRow[]>('/api/hubs/freight', rows),
}

export const sdeApi = {
  regions: () => get<T.RegionOption[]>('/api/sde/regions'),
  solarSystems: () => get<{ solar_system_id: number; solar_system_name: string }[]>('/api/sde/solar-systems'),
}

export const errorsApi = {
  report: (source: string, message: string, detail?: string, path?: string) =>
    post<{ recorded: boolean }>('/api/errors', { source, message, detail, path }),
}

// ---------------------------------------------------------------- sorting
export const sortingApi = {
  sortingList: () => get<T.SortingList>('/api/sorting/sorting-list'),
  sortingPaste: (text: string) => post<T.SortingPasteResult>('/api/sorting/sorting-paste', { text }),
  intakeSources: () => get<T.SortingIntakeSourceList>('/api/sorting/intake-sources'),
  addIntakeSource: (body: {
    source_kind: string
    hangar_flag: string
    owner_name?: string | null
    label?: string | null
  }) => post<T.SortingIntakeSource>('/api/sorting/intake-sources', body),
  removeIntakeSource: (id: number) => del<{ removed: number }>(`/api/sorting/intake-sources/${id}`),
  availableCharacters: () => get<{ characters: string[] }>('/api/sorting/available-characters'),
  availableCorps: () => get<{ corps: string[] }>('/api/sorting/available-corps'),
  hangarDivisionOptions: () => get<{ hangar_division_flags: string[] }>(
    '/api/sorting/hangar-division-options',
  ),
}

// ------------------------------------------------------ module reprocessing
export const moduleReprocessingApi = {
  shortlistSnapshot: () => get<T.ModuleShortlistRow[]>('/api/module-reprocessing/shortlist/snapshot'),
  shortlistItems: () => get<T.ModuleShortlistItem[]>('/api/module-reprocessing/shortlist/items'),
  refreshShortlist: () => post<{
    discovered: number; evaluated: number; import_candidates: number; priced_via_fallback: boolean
  }>('/api/module-reprocessing/shortlist/refresh'),
  deactivateShortlistItems: (itemIds: number[]) =>
    post<{ deactivated: number }>('/api/module-reprocessing/shortlist/deactivate', { item_ids: itemIds }),
  activateShortlistItems: (itemIds: number[]) =>
    post<{ activated: number }>('/api/module-reprocessing/shortlist/activate', { item_ids: itemIds }),
  settings: () => get<T.ModuleReprocessingSettings>('/api/module-reprocessing/settings'),
  updateSettings: (s: Partial<T.ModuleReprocessingSettings>) =>
    post<T.ModuleReprocessingSettings>('/api/module-reprocessing/settings', s),
  esiSyncTime: () => get<{ synced_at: string | null }>('/api/module-reprocessing/esi/sync-time'),
  // Mineral Shopping List (ore/ice AND modules/drones as reprocessing sources)
  shoppableMinerals: () => get<T.RefinableMineral[]>('/api/module-reprocessing/shopping-list/minerals'),
  shoppingRequirements: () => get<T.MineralRequirement[]>('/api/module-reprocessing/shopping-list/requirements'),
  saveShoppingRequirements: (requirements: T.MineralRequirement[]) =>
    post<{ saved: number }>('/api/module-reprocessing/shopping-list/requirements', { requirements }),
  optimizeShoppingList: (requirements?: T.MineralRequirement[]) =>
    post<T.ModuleShoppingListPlan>('/api/module-reprocessing/shopping-list/optimize', {
      requirements: requirements ?? null,
    }),
  planImport: (req: T.ImportPlanRequest) => post<T.ImportPlan>('/api/module-reprocessing/import/plan', req),
}

// ------------------------------------------------- Planetary Industry (pi)
const piQuery = (params: Record<string, string | number | null | undefined>) => {
  const qs = Object.entries(params)
    .filter(([, v]) => v !== null && v !== undefined && v !== '')
    .map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`)
    .join('&')
  return qs ? `?${qs}` : ''
}

export const piApi = {
  meta: () => get<T.PiMeta>('/api/pi/meta'),
  profitability: (zone?: string, ccLevel?: number) =>
    get<T.PiProfitability>(`/api/pi/profitability${piQuery({ zone, cc_level: ccLevel })}`),
  planner: (body: T.PiPlannerBody) => post<T.PiPlannerResult>('/api/pi/planner', body),
  chain: (productTypeId: number, zone?: string, ccLevel?: number, perHour?: number) =>
    get<T.PiChainPlan>(`/api/pi/chain/${productTypeId}${piQuery({ zone, cc_level: ccLevel, per_hour: perHour })}`),
  searchSystems: (q: string) => get<T.PiSystemHit[]>(`/api/pi/systems${piQuery({ q })}`),
  systemPlanets: (id: number) => get<T.PiSystemPlanets>(`/api/pi/systems/${id}`),
  systemAnalysis: (id: number, body: {
    slots?: number; characters?: number; cc_level?: number; owner_tax_rate?: number
  }) => post<T.PiSystemAnalysis>(`/api/pi/systems/${id}/analysis`, body),
  plans: () => get<T.PiPlan[]>('/api/pi/plans'),
  savePlan: (plan: Record<string, unknown>) => post<T.PiPlan>('/api/pi/plans', plan),
  updatePlan: (id: number, plan: Record<string, unknown>) => put<T.PiPlan>(`/api/pi/plans/${id}`, plan),
  deletePlan: (id: number) => del<{ deleted: number }>(`/api/pi/plans/${id}`),
  settings: () => get<T.PiSettings>('/api/pi/settings'),
  feeSuggestions: () => get<T.PiFeeSuggestions>('/api/pi/fee-suggestions'),
  updateSettings: (updates: Partial<T.PiSettings>) => put<T.PiSettings>('/api/pi/settings', updates),
  characters: () => get<T.PiCharacters>('/api/pi/characters'),
  colonies: () => get<T.PiColonies>('/api/pi/colonies'),
  syncColonies: () => post<Record<string, unknown>>('/api/pi/colonies/sync'),
  colonyTemplate: (characterId: number, planetId: number, body: { save?: boolean; name?: string } = {}) =>
    post<T.PiLayoutPayload & { saved: T.PiTemplateRow | null; skipped_routes: number; cc_bypassed: number }>(
      `/api/pi/colonies/${characterId}/${planetId}/template`, body),
  calibration: () => get<T.PiCalibration>('/api/pi/calibration'),
  productionDemand: () => get<T.PiDemand>('/api/pi/production-demand'),
  validateLayout: (body: {
    template: unknown; planet_id?: number; radius_km?: number; yield_per_head?: number
  }) => post<T.PiLayoutPayload>('/api/pi/layouts/validate', body),
  generateLayout: (body: T.PiPlannerBody & { shape?: string; comment?: string }) =>
    post<T.PiGeneratePayload>('/api/pi/layouts/generate', body),
  retargetLayout: (body: {
    template: unknown; planet_type_id?: number; product_type_id?: number; planet_id?: number; radius_km?: number
  }) => post<T.PiLayoutPayload>('/api/pi/layouts/retarget', body),
  templates: () => get<T.PiTemplateRow[]>('/api/pi/templates'),
  template: (id: number) => get<T.PiTemplateDetail>(`/api/pi/templates/${id}`),
  saveTemplate: (body: { template: unknown; name?: string; source: string }) =>
    post<T.PiTemplateRow>('/api/pi/templates', body),
  deleteTemplate: (id: number) => del<{ deleted: number }>(`/api/pi/templates/${id}`),
  exportTemplate: (id: number) => get<{ name: string; json: string }>(`/api/pi/templates/${id}/export`),
  editLayout: (body: { template: unknown; edit: T.PiEditOp; planet_id?: number; radius_km?: number }) =>
    post<T.PiLayoutPayload>('/api/pi/design/edit', body),
  ways: (body: T.PiDesignBase & { product_type_id: number }) =>
    post<T.PiWays>('/api/pi/design/ways', body),
  mixedP2: (body: T.PiDesignBase & { assignments: Record<number, number>; launchpads?: number; storages?: number }) =>
    post<T.PiMixedP2>('/api/pi/design/mixed-p2', body),
  storageSuggestion: (body: T.PiDesignBase & {
    chain: string; product_type_id: number; interval_hours?: number; design?: Partial<T.PiDesign>
  }) => post<T.PiStorageSuggestion>('/api/pi/design/storage-suggestion', body),
  grow: (body: T.PiDesignBase & {
    chain: string; product_type_id: number; yield_per_head?: number; design?: Partial<T.PiDesign>
  }) => post<T.PiGrow>('/api/pi/design/grow', body),
  chainPlan: (body: T.PiChainPlanBody) => post<T.PiChainPlanResult>('/api/pi/design/chain-plan', body),
}

// --------------------------------------------------------- asset manager
// docs/ASSET_MANAGER_PLAN.md. Filters travel as repeated query parameters
// (owners=a&owners=b), the shape FastAPI's list[str] = Query() reads.
export function assetQueryString(query: object): string {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue
    if (Array.isArray(value)) {
      for (const v of value) params.append(key, String(v))
    } else {
      params.set(key, String(value))
    }
  }
  return params.toString()
}

export const assetManagerApi = {
  items: (query: T.AssetQuery) => get<T.AssetItemsResult>(`/api/asset-manager/items?${assetQueryString(query)}`),
  locations: (query: T.AssetQuery) =>
    get<{ regions: T.AssetTreeNode[] }>(`/api/asset-manager/locations?${assetQueryString(query)}`),
  locationTree: (locationId: number, query: T.AssetQuery) =>
    get<{ location_id: number | null; nodes: T.AssetTreeNode[] }>(
      `/api/asset-manager/locations/${locationId}/tree?${assetQueryString(query)}`),
  ship: (ownerType: string, ownerId: number, itemId: number) =>
    get<T.AssetShip>(`/api/asset-manager/ships/${ownerType}/${ownerId}/${itemId}`),
  typeDetail: (typeId: number) => get<T.AssetTypeDetail>(`/api/asset-manager/types/${typeId}`),
  freshness: () => get<T.AssetFreshness>('/api/asset-manager/freshness'),
  sync: () => post<T.PipelineRunStatus>('/api/asset-manager/sync'),
  setLocationName: (locationId: number, name: string) =>
    put<{ location_id: number; name: string }>(`/api/asset-manager/locations/${locationId}/name`, { name }),
  removeLocationName: (locationId: number) =>
    del<{ location_id: number }>(`/api/asset-manager/locations/${locationId}/name`),
  retryLocation: (locationId: number) =>
    post<{ location_id: number; name: string | null; status: string | null }>(
      `/api/asset-manager/locations/${locationId}/retry`),
  syncStatus: () => get<T.PipelineRunStatus>('/api/asset-manager/sync/status'),
  csvUrl: (query: T.AssetQuery) => `/api/asset-manager/export.csv?${assetQueryString(query)}`,
  eveList: (query: T.AssetQuery) =>
    fetch(`/api/asset-manager/export-eve-list?${assetQueryString(query)}`).then((r) => {
      if (!r.ok) throw new ApiError(r.status, r.statusText)
      return r.text()
    }),
  views: () => get<{ views: T.AssetSavedView[] }>('/api/asset-manager/views'),
  saveView: (name: string, query: T.AssetQuery) =>
    post<{ id: number; name: string; query: T.AssetQuery }>('/api/asset-manager/views', { name, query }),
  deleteView: (id: number) => del<{ deleted: number }>(`/api/asset-manager/views/${id}`),
  history: (fromDate?: string | null, toDate?: string | null, byOwner = false) =>
    get<T.AssetHistory>(`/api/asset-manager/history?${assetQueryString({
      from_date: fromDate, to_date: toDate, by_owner: byOwner || undefined,
    })}`),
  insights: (minValue: number) => get<T.AssetInsights>(`/api/asset-manager/insights?min_value=${minValue}`),
}
