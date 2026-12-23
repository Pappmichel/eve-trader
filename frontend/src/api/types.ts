// Mirrors eve_trader/api/schemas.py 1:1 - keep field names/optionality in sync
// with the backend when either side changes.

export interface Candidate {
  item: string
  type_id: number
  volume_m3: number
  category: string
  market_group_path: string
  meta_level: number | null
}

export interface ShortlistItem {
  item: string
  item_id: number
  category: string
  volume_m3: number
  active: boolean
  meta_level: number | null
}

export interface ShortlistRow {
  item: string
  category: string
  landed_cost: number | null
  net_sell: number | null
  sell_volume: number | null
  own_orders_remaining: number
  profit_per_unit: number | null
  margin: number | null
  profit_per_m3: number | null
  decision: string
  active: boolean
  item_id: number
  volume_m3: number
  jita_sell: number | null
  import_cost: number | null
  meta_level: number | null
  days_until_deactivation: number | null
  // Highest hub buy price that still breaks even (GitHub issue #221)
  breakeven_buy_price: number | null
  // Real average daily *market-wide* traded quantity (GitHub issue #100,
  // Goonmetrics region history for C-J's own home region) - what
  // "Profit / Day" is actually computed from, NOT sell_volume (order-book
  // depth) and NOT this trader's own sales. null means Goonmetrics has no
  // history for this item in that region.
  avg_daily_volume: number | null
  // The same turnover in ISK (each day's quantity x that day's region
  // average price, averaged over the history window).
  avg_daily_isk_volume: number | null
}

export interface NewCandidateResult {
  item: string
  category: string
  type_id: number
  volume_m3: number
  paired_days: number
  profitable_days: number
  hit_rate: number
  latest_margin: number
  best_margin: number
  avg_profit_m3: number
  avg_sell_movement: number
  score: number
  recommendation: string
  add: boolean
  meta_level: number | null
}

export interface WalletTransaction {
  transaction_id: number
  date: string
  type_id: number
  item: string
  is_buy: boolean
  quantity: number
  unit_price: number
  total: number
  location_id: number
  location_name: string | null
}

export interface WalletBalance {
  role_key: string
  balance: number
}

export interface UnlistedStockRow {
  type_id: number
  item: string
  asset_quantity: number
  sell_order_remaining: number
  unlisted_quantity: number
  sell_volume: number | null
  margin: number | null
  // Doctrine stockpile shortfall for this item (warning badge), null if none.
  doctrine_shortfall?: number | null
  doctrine_names?: string[]
  // Units Production still has to buy (last Build List), null if none.
  production_needed?: number | null
}

export interface UndercutRow {
  type_id: number
  item: string
  my_price: number
  competitor_price: number
  difference: number
}

export interface MarginTrend {
  recent_avg_margin: number
  baseline_avg_margin: number
  trend_pct: number
}

export interface HistoryTypeIdOption {
  type_id: number
  type_name: string
}

export interface SdeItemNameOption {
  type_id: number
  type_name: string
}

// One row of the shared per-hub freight table (#222); null = no entry, the
// tool's own freight value applies.
export interface HubFreightRow {
  region_id: number
  hub: string
  freight_cost_per_m3: number | null
}

// One hub's freight suggestion (GET /api/hubs/observed-freight): finished courier
// contracts to the home structure, reward / volume. Aggregates only. No value -> `reason`.
export interface ObservedFreightRow {
  region_id: number
  hub: string
  source: 'courier_contracts'
  suggested: number | null
  shipments: number
  volume_m3: number
  window_days: number
  min_shipments: number
  start: string
  end: string
  reason: 'no_home_structure' | 'no_couriers' | 'too_few_shipments' | null
  message: string | null
}

export interface RegionOption {
  region_id: number
  region_name: string
}

export interface SolarSystemOption {
  solar_system_id: number
  solar_system_name: string
}

export interface SystemCostIndexPair {
  manufacturing: number
  reaction: number
}

export interface SystemCostIndices {
  component: SystemCostIndexPair | null
  manufacturing: SystemCostIndexPair | null
}

export interface PriceHistoryPoint {
  date: string
  min_price: number
  max_price: number
  avg_price: number
  movement: number
  num_orders: number
}

// Buy hub and reference region as separate series (never mixed into one line).
export interface PriceHistory {
  hub_region_id: number
  reference_region_id: number
  hub: PriceHistoryPoint[]
  reference: PriceHistoryPoint[]
}

/** [date, avg_price] points of the last 30 calendar days, per region. */
export interface SparklineSeries {
  hub: [string, number][]
  ref: [string, number][]
}

// What the wallet charged on the last `window_days` of market sales
// (GET /realized/observed-fees, one per channel). `quote` is the fee share of
// gross; `suggested` is the value for the setting named by `setting`
// (Trading's haircut is the share kept, 1 - quote). No value -> `reason`.
// `upper_bound_quote` also counts order fees of days without a sale (relists,
// unsold new orders, buy orders); `upper_bound_value` is it in the setting's
// terms (Trading: 1 - upper_bound_quote). Display only, never applied.
export interface ObservedSellFees {
  setting: 'market_fees' | 'structure_sell_haircut'
  window_days: number
  min_sales: number
  sales: number
  quote: number | null
  suggested: number | null
  sales_tax_rate: number | null
  broker_fee_rate: number | null
  upper_bound_quote: number | null
  upper_bound_value: number | null
  order_fees_without_sale: number | null
  reason: 'no_run' | 'needs_rebuild' | 'too_few_sales' | 'no_basis' | null
  message: string | null
  relist_note: string
}

// Fee hints from one chosen character's skills and standings (GET
// /fee-suggestions on Trading, Station Trading and PI). Nothing here changes a
// setting; "Use this value" goes through the page's normal save.
export type FeeSkillReason =
  | 'no_character_selected' | 'not_shared' | 'reauth_needed' | 'not_synced' | 'error'
  | 'player_structure'

export interface FeeSkillCandidate {
  character_id: number
  character_name: string
  shares_standings: boolean
}

export interface FeeSkillPart {
  setting: string
  source: 'skills' | 'skills_standings'
  suggested: number | null
  rate: number | null
  characters: number
  upper_bound: boolean
  reason: FeeSkillReason | null
  message: string | null
  // broker fee only
  upper_bound_reason?: string | null
  upper_bound_message?: string | null
  standings?: {
    faction_id: number | null
    faction_standing: number
    corporation_id: number | null
    corporation_standing: number
    as_of: string | null
  } | null
}

export interface FeeSkillHints {
  tool_key: string
  character_id: number | null
  character_name: string | null
  candidates: FeeSkillCandidate[]
  reason: FeeSkillReason | null
  message: string | null
  skills_as_of: string | null
  skill_levels: { accounting: number; broker_relations: number } | null
  location: {
    location_id: number | null
    kind: 'none' | 'npc_station' | 'player_structure'
    name: string | null
    corporation_id: number | null
    faction_id: number | null
  }
  sales_tax: FeeSkillPart | null
  broker_fee: FeeSkillPart | null
}

// The broker fee share the wallet paid on market purchases at the hub.
export interface ObservedBuyFees {
  setting: 'jita_buy_broker_fee'
  source: 'wallet_purchases'
  window_days: number
  min_buys: number
  buys: number
  purchase_value: number
  quote: number | null
  suggested: number | null
  reason: 'no_run' | 'needs_rebuild' | 'no_hub_system' | 'too_few_buys' | 'no_basis' | null
  message: string | null
}

export interface TradingFeeSuggestions {
  hub: string | null
  skills: FeeSkillHints
  observed_buy: ObservedBuyFees
}

export interface StationTradingObservedFees extends Omit<ObservedSellFees, 'setting'> {
  suggested_sales_tax_rate: number | null
  suggested_broker_fee_rate: number | null
}

export interface StationTradingFeeSuggestions {
  skills: FeeSkillHints
  observed: StationTradingObservedFees
}

export interface PiFeeSuggestions {
  skills: FeeSkillHints
}

export interface TradingSettings {
  import_cost_per_m3: number
  structure_sell_haircut: number
  jita_buy_broker_fee: number
  fee_skill_character_id: number | null
  min_profit_threshold: number
  min_margin_threshold: number
  skip_grace_period_days: number
  enforce_shortlist_cap: boolean
  max_active_shortlist_items: number
  max_shortlist_growth_per_run: number
  min_hit_rate: number
  min_avg_movement: number
  min_paired_days: number
  excluded_path_prefixes: string[]
  safe_mode_max_ids: number
  lookback_days: number
  jita_region_id: number
  reference_region_id: number
  structure_id: number | null
  structure_market_slug: string | null
  buyer_character_name: string | null
  seller_character_name: string | null
  esi_frequent_interval_hours: number
  esi_normal_interval_hours: number
  esi_rare_interval_hours: number
  esi_stale_clear_multiples: number
  scheduler_enabled: boolean
}

export interface PipelineRunProgress {
  phase?: string
  batch?: number
  total_batches?: number
  evaluated?: number
  skipped?: number
  refreshed?: number
  message?: string
}

export interface PipelineRunStatus {
  run_id: string | null
  job_name?: string
  tool?: string
  status: 'idle' | 'running' | 'succeeded' | 'failed' | 'degraded'
  started_at?: string | null
  updated_at?: string | null
  finished_at?: string | null
  progress?: PipelineRunProgress | null
  result?: Record<string, unknown> | null
  error?: string | null
}

export interface TradingKpis {
  shortlist_count: number
  import_candidates: number
  own_sell_orders: number
  new_recommendations: number
}

export interface ProductionKpis {
  stock_targets: number
  active_jobs: number
  open_special_orders: number
}

// ------------------------------------------------------------ production
// LocationPicker (docs/MANUAL_TRACKING_PLAN.md phase 2) - a search hit from
// GET /production/locations/search, same three kinds storage.search_locations
// combines (the global structure cache is deliberately not searchable, see
// that function's own docstring).
export interface LocationSearchRow {
  location_id: number
  name: string
  kind: 'station' | 'structure' | 'manual'
}

// Manual stock table (docs/MANUAL_TRACKING_PLAN.md phase 3, decision 9) -
// one row per (type_id, location_id).
// docs/MANUAL_TRACKING_PLAN.md phase 7.
export interface ManualListedStockEntry {
  type_id: number
  market: 'home' | 'jita'
  quantity: number
  updated_at: string
}

export interface ManualStockEntry {
  type_id: number
  type_name: string
  location_id: number
  count: number
}

// Asset paste (docs/MANUAL_TRACKING_PLAN.md phase 4).
export interface AssetPastePreviewRow {
  type_id: number
  name: string
  old: number
  new: number
  status: 'new' | 'changed' | 'unchanged' | 'removed'
}
export interface AssetPasteUnresolvedLine {
  line: string
  suggestion: string | null
}
export interface AssetPasteError {
  line: string
  error: string
}
export interface AssetPastePreviewResult {
  rows: AssetPastePreviewRow[]
  skipped_blueprints: string[]
  unresolved: AssetPasteUnresolvedLine[]
  errors: AssetPasteError[]
}
export interface AssetPasteCommitResult {
  applied: number
  skipped_blueprints: string[]
  unresolved: AssetPasteUnresolvedLine[]
  errors: AssetPasteError[]
}

export interface StockTarget {
  type_id: number
  type_name: string
  backup_stock: number
  home_market_stock: number | null
  jita_market_stock: number | null
  // Dynamic stock targets (docs/DYNAMIC_STOCK_TARGETS_PLAN.md section 10). home_market_stock stays
  // the configured value (the last fixed one for a dynamic row); the effective value is what the
  // planners use while the global switch is on.
  target_mode: 'fixed' | 'dynamic'
  dynamic_min: number | null
  dynamic_max: number | null
  effective_home_market_stock: number | null
  dynamic_day: string | null
  reason: string | null
  velocity_source: 'own' | 'market' | null
  velocity_used: number | null
  velocity_own: number | null
  velocity_market: number | null
  margin: number | null
  margin_source: 'live' | 'realized' | null
  factor: number | null
  gate_margin: number | null
  gate_blocked: boolean | null
  max_day_share: number | null
}

export interface DynamicTargetSettings {
  dynamic_targets_enabled: boolean
  dynamic_target_window_days: number
  dynamic_target_min_history_days: number
  dynamic_target_market_share: number
  dynamic_target_coverage_days: number
  dynamic_target_reference_margin: number
  dynamic_target_factor_min: number
  dynamic_target_factor_max: number
  dynamic_target_smoothing: number
  dynamic_target_deadband: number
  dynamic_target_day_cap_multiple: number
  dynamic_target_margin_hysteresis: number
}

export interface StockTargetModeResult {
  type_id: number
  target_mode: 'fixed' | 'dynamic'
  dynamic_min: number | null
  dynamic_max: number | null
}

export interface AllStockTargetModesResult {
  mode: 'fixed' | 'dynamic'
  updated: number
  skipped: { type_id: number; type_name: string; reason: string }[]
}

export interface InventoryRow {
  type_id: number
  type_name: string
  activity: string
  backup_stock: number
  current_stock: number
  total_missing: number
  reserved_for_orders?: number
}

export interface BuyListEntry {
  type_id: number
  type_name: string
  quantity: number
  unit_price: number | null
  total_price: number | null
  on_hand_pct: number
  buy_from: string | null
  hub_region_id?: number | null
  hub_name?: string | null
  category: string | null
  special_order_quantity?: number
  /** Reaction capacity solver: "capacity" | "formula" | null */
  capacity_reason?: string | null
  isk_given_up?: number | null
  /** Covered by open buy orders in the hub region; to_buy is what is left. */
  on_order?: number
  to_buy?: number | null
  /** "If built" figures (row detail drawer); absent on plans computed before they existed. */
  buildable?: boolean | null
  unit_build_cost?: number | null
  build_margin_home?: number | null
  buy_reason?: 'no_blueprint' | 'capacity' | 'manual' | 'no_build_cost' | 'cheaper_to_buy' | 'other' | null
}

export interface BuildJobEntry {
  type_id: number
  type_name: string
  blueprint_type_id: number
  activity: string
  quantity: number
  job_runs: number
  job_time_seconds: number
  unit_build_cost: number | null
  decryptor: string | null
  tech_level: string | null
  job_category: string | null
  job_cost: number | null
  invention_cost_per_unit?: number | null
  margin: number | null
  recipe_source: string | null
  special_order_quantity?: number
  reaction_jobs?: number | null
  reaction_runs_per_job?: number | null
  formulas_owned?: number | null
  formulas_needed?: number | null
  // Capacity mode: formulas the next window's jobs need, and how many the
  // Buy List buys for this recipe (both windows, D11).
  formulas_needed_next_window?: number | null
  formulas_to_buy?: number | null
  /** Material multiplier the plan applied to this job's direct materials. */
  material_mult?: number | null
  /** C-J sell quote and profit per unit after market fees. */
  home_sell_price?: number | null
  profit_per_unit?: number | null
}

export interface ReactionChainingRow {
  product_type_id: number
  type_name?: string | null
  buy_now_cost: number
  wait_cost: number
  isk_saved_by_waiting: number
  units_delayed: number
  preferred: 'buy' | 'wait'
  short_input_ids: number[]
}

export interface ReactionCapacityRecipeRow {
  recipe_key: string
  product_type_id: number
  type_name?: string | null
  recipe_kind?: 'normal' | 'alchemy' | string
  jobs: number
  runs: number
  runs_per_job: number
  formulas_to_buy: number
  formulas_needed_next_window?: number
}

export interface ReactionCapacityBlock {
  slots_used: number
  slots_available: number
  total_slots: number
  busy_slots: number
  window_anchor?: string | null
  window_next: string | null
  w1_cost: number
  w2_preview_cost: number
  slot_shadow_price: number
  formula_shadow_prices: Record<string, number>
  formulas_to_buy_count?: number
  formulas_to_buy_isk?: number
  chaining: ReactionChainingRow[]
  warnings: string[]
  recipes: ReactionCapacityRecipeRow[]
  buy: Record<string, number>
  deferred: Record<string, number>
  next_window: {
    jobs_used: number
    buy: Record<string, number>
    recipes: ReactionCapacityRecipeRow[]
  } | null
  component_slot_days: number
  cycle_days: number
  w2_demand?: {
    source: 'sales' | 'backlog'
    sales_types: number
    contract_types?: number
    market_types?: number
    no_sales_types?: number
    fallback_types: number
    reason: string | null
  } | null
  /** Overbuild buffer per reaction product: built only with spare slots, never bought. */
  buffer?: ReactionBufferRow[]
}

export interface ReactionBufferRow {
  product_type_id: number
  type_name?: string | null
  target: number
  filled: number
  open: number
  /** Still open after the W2 preview (W1 intermediates reacted into buffer in W2). */
  open_after_w2?: number
}

export interface ReactionCapacityStatus {
  derived_slots: number | null
  slot_override: number | null
  slots_total: number
  slots_busy: number
  slots_free: number
  slots_busy_w2: number
  slots_free_w2: number
  window_anchor?: string | null
  window_next: string | null
  cycle_days: number
  capacity_slot_days: number
  enabled: boolean
}

// Which plan the Logistics material tables read: the whole Build List, or
// only the ready-now runs of the Asset-Optimized plan.
export type LogisticsScope = 'build_list' | 'asset_ready'

export interface PullFromStop {
  location_id: number
  quantity: number
}

/** `computed: false` = no cached Build List / asset plan yet (a normal state
 *  after a restart); `rows` is then empty. */
export interface Computed<Row> {
  computed: boolean
  rows: Row[]
}

export interface LogisticsRow {
  category: string
  location_id: number
  type_id: number
  type_name: string
  needed: number
  available: number
  missing: number
  pull_from: PullFromStop[]
  volume_m3: number
}

export interface DistributionRow {
  type_id: number
  type_name: string
  from_location_id: number
  to_category: string
  to_location_id: number
  quantity: number
  volume_m3: number
}

export interface MarketRestockRow {
  type_id: number
  type_name: string
  from_location_id: number
  from_location_name: string | null
  quantity: number
  volume_m3: number
  home_target: number
  home_listed: number
  home_unlisted: number
  home_short: number
}

export interface MarketStatusRow {
  type_id: number
  type_name: string
  backup_target: number
  backup_current: number
  home_target: number | null
  home_listed: number
  jita_target: number | null
  jita_listed: number
}

export interface InventionResult {
  t1_blueprint_type_id: number
  t1_blueprint_name: string
  product_type_id: number
  product_name: string
  decryptor: string
  probability: number
  output_runs: number
  datacore_cost: number
  decryptor_cost: number
  relic_cost: number
  // Invention + copy job fees per attempt.
  job_fee: number
  total_attempt_cost: number
  expected_cost_per_success: number | null
  expected_cost_per_run: number | null
  me: number
  te: number
  // T3-05 (2026-09-26): null when reducible_material_cost couldn't price
  // every material, rather than a silent (understated) 0.
  material_savings_per_run: number | null
  net_cost_per_run: number | null
  // Picked over a cheaper option because its BPC has more runs.
  preferred_for_runs: boolean
}

export interface AssetPlanBlocker {
  type_id: number
  type_name: string
  needed: number
  covered: number
  // Location mode only: units of the shortfall lying free at other locations.
  elsewhere?: number
  // Capacity-mode reactions: shortfall units running reaction jobs deliver
  // before the window starts.
  from_jobs?: number
}

export interface AssetPlanJob {
  type_id: number
  type_name: string
  blueprint_type_id: number
  activity: string
  quantity: number
  job_runs: number
  runs_ready_now: number
  job_time_seconds: number
  unit_build_cost: number | null
  decryptor: string | null
  tech_level: string | null
  job_category: string | null
  invention_cost_per_unit?: number | null
  margin: number | null
  stock_coverage: number | null
  unlock_time_seconds: number
  recommended_slots: number | null
  runs_per_slot: number | null
  slots_at_runs_per_slot?: number | null
  /** Capacity-mode reactions: extra runs ready once running reaction jobs deliver (before the window). */
  runs_ready_at_window?: number | null
  awaiting_delivery?: AssetPlanBlocker[]
  days_to_complete_at_recommended_slots: number | null
  recipe_source: string | null
  blockers: AssetPlanBlocker[]
  special_order_runs?: number
  special_order_ready_runs?: number
  special_order_ids?: string[]
  // Aligned with special_order_ids; "" for an order without a note.
  special_order_notes?: string[]
  // Runs from stock targets that are part of an active doctrine fitting.
  doctrine_runs?: number
  doctrine_ready_runs?: number
  formulas_owned?: number | null
  formulas_needed?: number | null
  // Capacity mode: formulas the next window's jobs need, and how many the
  // Buy List buys for this recipe (both windows, D11).
  formulas_needed_next_window?: number | null
  formulas_to_buy?: number | null
  /** Material multiplier the plan applied to this job's direct materials. */
  material_mult?: number | null
  /** C-J sell quote and profit per unit after market fees. */
  home_sell_price?: number | null
  profit_per_unit?: number | null
}

export interface AssetPlan {
  jobs: AssetPlanJob[]
  order_progress?: AssetPlanOrderProgressRow[]
  // True once an integrated special order changed after this plan was
  // computed (still shown, with a recompute hint).
  stale?: boolean
  reaction_capacity?: ReactionCapacityBlock
  // Readiness counted only stock at each category's build location.
  ready_at_build_location?: boolean
  // Compare with === false so an older cached plan without the field
  // shows no warning.
  adjusted_prices_available?: boolean
  cost_indices_available?: boolean
  prices_available?: boolean
  price_data_stale_hours?: number | null
  home_book_slow?: boolean
  // Recipe materials ESI has no adjusted price for (Job Cost understated).
  adjusted_prices_missing?: number[]
}

// ready_to_deliver is per order: true on every line of an order whose
// lines are all fully in the hangar.
export interface AssetPlanOrderProgressRow extends OrderProgressRow {
  hangar_covered: number
  job_covered: number
  ready_runs: number
  missing: number
  ready_to_deliver: boolean
}

export interface SpecialOrder {
  order_id: string
  note: string | null
  net_against_stock: boolean
  status: string // "open" | "done"
  created_at: string | null
  item_count: number
  include_in_production: boolean
}

export interface SpecialOrderLineItem {
  type_id: number
  type_name: string
  quantity: number
}

export interface StockOverlapWarningRow {
  type_id: number
  type_name: string
  current_stock: number
}

export interface SpecialOrderComputeResult {
  line_items: SpecialOrderLineItem[]
  buy_list: BuyListEntry[]
  build_list: BuildJobEntry[]
  invention_list: InventionNeedRow[]
  stock_overlap_warning: StockOverlapWarningRow[]
  // T2-02 (business-logic audit, 2026-09-25/26): false means ESI's
  // adjusted-price fetch failed this run, so every build_list row's
  // job_cost - and this page's own Total Job Cost/Gesamt sum - silently
  // reads 0 rather than its real value.
  adjusted_prices_available: boolean
  // Compare with === false so an older cached plan without the field
  // shows no warning.
  cost_indices_available?: boolean
  prices_available?: boolean
  price_data_stale_hours?: number | null
  home_book_slow?: boolean
  // Recipe materials ESI has no adjusted price for (Job Cost understated).
  adjusted_prices_missing?: number[]
}

export interface SpecialOrderDetail {
  order: SpecialOrder
  items: SpecialOrderLineItem[]
}

export interface SpecialOrderPreviewResult extends SpecialOrderDetail {
  plan: SpecialOrderComputeResult
}

export interface SpecialOrderAuditIssue {
  kind: string
  order_id: string
  detail: string
}

export interface SpecialOrderEventRow {
  event_id: string
  order_id: string
  event: string
  detail: string | null
  at: string | null
}

export interface InventionNeedRow {
  type_id: number
  type_name: string
  t1_blueprint_type_id: number
  t1_blueprint_name: string
  decryptor: string
  probability: number
  output_runs: number
  runs_needed: number
  bpcs_needed: number
  recommended_invention_runs: number
  t2_bpc_owned: number
  t2_bpc_in_progress: number
  stockpile_pct: number
  bpc_target_runs: number
  t1_bpc_target_runs: number
  special_order_runs?: number
  from_stock?: boolean
}

export interface T1BpcInventionNeedRow {
  type_id: number
  name: string
  needed: number
  available: number
  missing: number
  bpo_present: boolean
  stockpile_pct: number
}

export interface IndustryJobRow {
  job_id: number
  type_name: string
  activity: string
  runs: number
  quantity: number | null
  status: string
  start_date: string | null
  end_date: string | null
  remaining_seconds: number | null
  installer_name: string
  output_value: number | null
  // docs/MANUAL_TRACKING_PLAN.md phase 6.
  source: 'esi' | 'manual'
  manual_id: number | null
}

export interface CharacterSlotRow {
  character_name: string
  job_type: string
  total_slots: number
  used_slots: number
  free_slots: number
  excluded_from_planning: boolean
}

export interface OwnedBlueprintRow {
  type_id: number
  type_name: string
  is_original: boolean
  quantity: number
  material_efficiency: number
  time_efficiency: number
  runs: number | null
  // docs/MANUAL_TRACKING_PLAN.md phase 5.
  source: 'esi' | 'manual'
  manual_id: number | null
  location_id: number | null
}

export interface ManualBlueprintCopyCostRow {
  type_id: number
  type_name: string
  purchase_cost: number
  runs: number
  cost_per_run: number
}

export interface ManualBlueprintMeTeOverrideRow {
  type_id: number
  type_name: string
  material_efficiency: number
  time_efficiency: number
}

export interface AlchemyComparison {
  product_type_id: number
  product_type_name: string
  normal_isk_per_hour: number | null
  alchemy_isk_per_hour: number | null
  alchemy_unrefined_type_id: number
  alchemy_unrefined_type_name: string
  scrapmetal_yield_pct: number
}

export interface BuildCandidate {
  type_id: number
  type_name: string
  activity: string
  build_cost: number
  margin: number
  daily_movement: number
  potential_daily_profit: number
  meta_level: number | null
  invention_cost_per_unit?: number | null
  alchemy_comparison?: AlchemyComparison | null
}

export interface ShipMarginRow {
  type_id: number
  type_name: string
  activity: string
  home_price: number | null
  jita_price: number | null
  build_cost: number | null
  margin_home: number | null
  margin_jita: number | null
  meta_level: number | null
  invention_cost_per_unit?: number | null
}

export type MaxBuildableMode = 'full' | 'direct'

export interface MaxBuildableBlueprint {
  blueprint_type_id: number
  blueprint_name: string
  // original = BPO / reaction formula (unlimited), copies = owned BPCs only, none = not owned
  source: 'original' | 'copies' | 'none'
  copy_runs: number | null
}

export interface MaxBuildableRow {
  type_id: number
  type_name: string
  depth: number
  needed: number
  on_hand: number
  from_stock: number
  built: number
  runs: number
  short: number
  reason: 'material' | 'no_recipe' | 'no_blueprint' | 'blueprint_runs' | 'not_built_direct_mode' | null
  blueprint: MaxBuildableBlueprint | null
}

export interface MaxBuildableResult {
  type_id: number
  type_name: string
  mode: MaxBuildableMode
  max_quantity: number
  capped: boolean
  // Set when no blueprint original is owned: what materials alone would allow.
  material_max_quantity: number | null
  product_qty_per_run: number
  blueprint: MaxBuildableBlueprint
  bottleneck_quantity: number | null
  bottlenecks: MaxBuildableRow[]
  requirements_quantity: number
  requirements_feasible: boolean
  requirements: MaxBuildableRow[]
}

export interface MaterialTreeNode {
  type_id: number
  type_name: string
  quantity: number
  activity: string
  decryptor: string | null
  children: MaterialTreeNode[]
}

export interface ProductionUnlistedStockRow {
  type_id: number
  type_name: string
  stock_quantity: number
  sell_volume: number | null
  margin: number | null
  // Doctrine stockpile shortfall for this item (warning badge), null if none.
  doctrine_shortfall?: number | null
  doctrine_names?: string[]
  // Units Production still has to buy (last Build List), null if none.
  production_needed?: number | null
}

export interface WealthDelta {
  isk: number
  pct: number | null
}

export interface PriceJump {
  type_id: number
  type_name: string | null
  previous_price: number
  price: number
  value_change: number
}

export interface WealthChange {
  d1: WealthDelta | null
  d7: WealthDelta | null
  d30: WealthDelta | null
  price_jumps?: PriceJump[]
}

export interface PortfolioOverview {
  trading_realized_profit: number
  trading_average_margin: number
  trading_daily_profit_volatility: number | null
  trading_trade_count: number
  production_stock_value: number
  production_stock_targets_configured: boolean
  combined_value: number
  wealth_change: WealthChange
}

export interface PortfolioSnapshotRow {
  snapshot_date: string
  trading_realized_profit: number
  trading_average_margin: number
  trading_daily_profit_volatility: number | null
  trading_trade_count: number
  production_stock_value: number
  production_stock_targets_configured: boolean
  combined_value: number
  total_wealth: number | null
  wealth_assets_value: number | null
  wealth_wallet_balance: number | null
  wealth_listed_value: number | null
  wealth_contract_value: number | null
  wealth_escrow: number | null
  wealth_in_production_value?: number | null
}

export interface CharacterMissingWalletScope {
  character_id: number
  character_name: string
}

export interface WealthSync {
  assets: string | null
  blueprints: string | null
  listed: string | null
  contracts: string | null
  wallet: string | null
  escrow: string | null
  in_production?: string | null
}

export interface TotalWealth {
  total_wealth: number | null
  wealth_assets_value: number | null
  wealth_blueprints_value: number | null
  wealth_wallet_balance: number | null
  wealth_listed_value: number | null
  wealth_contract_value: number | null
  wealth_escrow: number | null
  wealth_in_production_value?: number | null
  wealth_priced_items: number
  wealth_unpriced_items: number
  characters_missing_wallet_scope: CharacterMissingWalletScope[]
  sync: WealthSync
  freight_per_m3?: number | null
}

export interface WealthShareRow {
  label: string
  value: number
  share: number | null
}

export interface WealthTopRow {
  type_id: number
  type_name: string
  quantity: number
  value: number
  share: number | null
  owner_name: string
  location_name: string
  component: string
}

export interface UnpricedWealthItem {
  type_id: number
  type_name: string | null
  quantity: number
  positions: number
  owner_name: string
  location_name: string
  component: string
}

export interface CapitalEstimate {
  reason: string
  quantity: number
  market_value: number
}

export interface CapitalBucket {
  key: string
  label: string
  quantity: number | null
  cost_basis: number | null
  market_value: number | null
  unrealized: number | null
  coverage: number | null
  estimated: boolean
  // Why part of the cost is an estimate, largest value first.
  reasons?: CapitalEstimate[]
  comparison_value?: number | null
}

export interface PortfolioCapital {
  source: string
  // No ledger run, or sharing changed since it: no buckets, total null.
  needs_rebuild?: boolean
  hint?: string | null
  // Goods held before this moment are the opening stock.
  cutover_t0?: string | null
  buckets: CapitalBucket[]
  total: {
    cost_basis: number | null
    market_value: number | null
    unrealized: number | null
    estimated: boolean
    coverage: number | null
    excluded: string[]
  }
}

export interface WealthBreakdown {
  total: number | null
  by_owner: WealthShareRow[]
  by_location: WealthShareRow[]
  by_category: WealthShareRow[]
  top: WealthTopRow[]
  unpriced: UnpricedWealthItem[]
  unpriced_types: number
}

export interface ManualItemPriceRow {
  type_id: number
  type_name: string
  price: number
  updated_at: string
}

export interface ProductionPlan {
  inventory: InventoryRow[]
  buy_list: BuyListEntry[]
  build_list: BuildJobEntry[]
  invention_list: InventionNeedRow[]
  // T2-02 (business-logic audit, 2026-09-25/26): false means ESI's
  // adjusted-price fetch failed this run, so every BuildJobEntry.job_cost
  // above silently reads 0 rather than its real value.
  adjusted_prices_available: boolean
  // Compare with === false so an older cached plan without the field
  // shows no warning.
  cost_indices_available?: boolean
  prices_available?: boolean
  price_data_stale_hours?: number | null
  home_book_slow?: boolean
  // Recipe materials ESI has no adjusted price for (Job Cost understated).
  adjusted_prices_missing?: number[]
  order_progress?: OrderProgressRow[]
  // See AssetPlan.stale.
  stale?: boolean
  reaction_capacity?: ReactionCapacityBlock
}

export interface OrderProgressRow {
  order_id: string
  note: string | null
  type_id: number
  type_name: string
  ordered: number
  covered: number
  remaining: number
}

export interface ProductionSettings {
  component_overbuild: number
  bpc_inventory: number
  market_fees: number
  // jita_buy_broker_fee is not here: TradingConfig's own copy is the single
  // source of truth, edited from Trading Settings.
  min_margin: number
  min_daily_profit: number
  haul_cost_per_m3: number
  hub_region_id: number
  facility_tax_rate: number
  home_market: string | null
  home_location_id: number | null
  distribution_source_location_id: number | null
  invention_location_id: number | null
  stock_hangar_flags: string[]
  excluded_system_ids: number[]
  reaction_structure_type: string
  reaction_rig_tier: string
  component_structure_type: string
  component_rig_tier: string
  supercapital_structure_type: string
  supercapital_rig_tier: string
  manufacturing_structure_type: string
  manufacturing_rig_tier: string
  // Time-efficiency rig per profile; null = same tier as the ME rig.
  reaction_te_rig_tier?: string | null
  component_te_rig_tier?: string | null
  supercapital_te_rig_tier?: string | null
  manufacturing_te_rig_tier?: string | null
  invention_rig_tier?: string
  // Link to the shared rig sheet (docs.google.com spreadsheet); empty = no sheet source.
  rig_sheet_url?: string
  encryption_skill_level: number
  datacore_skill_1_level: number
  datacore_skill_2_level: number
  industry_skill_level: number
  advanced_industry_skill_level: number
  reactions_skill_level: number
  specialist_skill_level: number
  reaction_cost_index_override: number | null
  component_cost_index_override: number | null
  manufacturing_cost_index_override: number | null
  asset_plan_slot_days_target: number | null
  asset_plan_ready_at_build_location?: boolean
  alchemy_reactions_enabled: boolean
  reaction_capacity_enabled: boolean
  reaction_cycle_days: number
  reaction_slot_override: number | null
  reaction_window_next: string | null
  reaction_window_interval_days: number
  reaction_formula_payback_cycles: number
  reaction_next_window_demand_factor: number
  reaction_stock_carry_value: boolean
  reaction_w2_from_sales: boolean
}

export interface ProducerCharacter {
  role_key: string
  character_id: number
  character_name: string
}

export interface SdeFreshness {
  local_refreshed_at: string | null
  remote_check_succeeded: boolean
  newer_sde_available: boolean
  // When the daily check job last saw the remote dump (set only when the
  // live check failed and its stored result was used).
  remote_checked_at?: string | null
  trading_universe_stale: boolean
  trading_universe_built_at: string | null
}

// GitHub issue #46: buyer/seller are multi-character now (see
// ProducerCharacter above, same shape) - AuthStatus's old single
// buyer/seller-name-or-null shape is gone.
export type TradingCharacter = ProducerCharacter

export interface GateStatus {
  enabled: boolean
  logged_in: boolean
  character_name: string | null
  tools: string[]
  suspended: boolean
  /** Pending access-request count. Null unless this session holds admin. */
  pending_access_requests: number | null
}

export interface AllowlistEntry {
  entry_type: 'corporation' | 'alliance'
  entry_id: number
  name: string
  added_at: string | null
  added_by_character_id: number | null
}

export interface AllowlistCandidate {
  type: 'corporation' | 'alliance'
  id: number
  name: string
}

export interface AllowlistImpactUser {
  character_id: number
  character_name: string | null
  corporation_id: number | null
  alliance_id: number | null
}

export interface AllowlistImpact {
  would_suspend: AllowlistImpactUser[]
  activates_recheck: boolean
  disables_recheck: boolean
  actor_exempt_but_affected: boolean
}

export interface AccessRequestRow {
  character_id: number
  character_name: string
  corporation_id: number
  corporation_name: string | null
  alliance_id: number | null
  alliance_name: string | null
  status: string
  requested_at: string | null
  last_login_at: string | null
  decided_at: string | null
  decided_by_character_id: number | null
  no_longer_allowlisted: boolean
}

export interface AccessPreviewItem {
  key: string
  label: string
  group: number
  added: boolean
}

export interface AccessPreview {
  title: string
  items: AccessPreviewItem[]
}

export interface EsiSharingRow {
  owner_type: string
  owner_id: number
  data_kind: string
  tool_key: string
}

export interface EsiFreshnessRow {
  owner_type: string
  owner_id: number
  data_kind: string
  last_success_at: string | null
  last_attempt_at: string | null
  last_error: string | null
  /** When ESI generated the last synced data (its Last-Modified); null before the first sync. */
  data_as_of: string | null
}

export interface EsiCapabilityRow {
  character_id: number
  capability_key: string
}

export interface EsiTokenCharacter {
  character_id: number
  character_name: string
  write_role: string
  character_has_token_pool: boolean
  /** SSO rejected the stored refresh token(s); the character must be re-authorized. Optional for older payloads. */
  refresh_rejected?: boolean
  roles: string[]
  /** Known gap 2 (docs/ESI_ACCESS_PLAN.md) - null if the live lookup failed. */
  corporation_id: number | null
  /** Resolved display name for corporation_id above - null if the live lookup failed. */
  corporation_name: string | null
}

/** DELETE /api/characters/owners/{character_id} — tokens dropped; sharing/capabilities kept. */
export interface EsiRemovedCharacter {
  removed: number
  character_name: string
  roles: string[]
  shared_tools: string[]
  capabilities: string[]
  mail_archive_deleted: { headers: number; messages: number } | null
}

/** Known gap 2's role warning - POST /api/characters/corporation-roles/check. */
export interface CorporationRoleCheck {
  corporation_id: number
  checked_characters: string[]
  unchecked_characters: string[]
  data_kinds: Record<string, { required_roles: string[]; has_role: boolean | null }>
}

export interface CorporationRoleCheckResult {
  corporations: CorporationRoleCheck[]
}

export interface RemoveUserResult {
  removed: number
  tokens_deleted: number
  revoked: number
  revoke_failed: number
  revoke_skipped: boolean
  discord_unlinked: boolean
}

export interface TenantPurgeTable { table: string; rows: number }

export interface TenantPurgePreview {
  tenant_id: string
  name: string
  total_rows: number
  tables: TenantPurgeTable[]
}

export interface TenantPurgeResult {
  purged: string
  tokens_deleted: number
  revoked: number
  revoke_failed: number
  revoke_skipped: boolean
  discord_unlinked: boolean
  name: string
  rows_deleted: number
  tables: TenantPurgeTable[]
}

export interface AdminTenant {
  tenant_id: string
  name: string
  created_at: string | null
}

export interface AdminUser {
  character_id: number
  character_name: string | null
  tenant_id: string
  tenant_name: string
  tool_keys: string[]
  corporation_id: number | null
  corporation_name: string | null
  alliance_id: number | null
  alliance_name: string | null
  affiliation_checked_at: string | null
  access_suspended: boolean
}

export interface SdeDiffItem {
  /** Present on item rows. Other tables use `key` (a string, composite keys joined with ":"). */
  type_id?: number
  key?: string
  name: string
}

export interface SdeChangedItem {
  type_id?: number
  key?: string
  name: string
  changes: Record<string, [unknown, unknown]>
}

export interface SdeBlueprintMaterialChange {
  material_type_id: number
  name: string
  old_qty: number
  new_qty: number
}

export interface SdeQtyChange {
  old_qty: number
  new_qty: number
}

export interface SdeValueChange {
  old: number | null
  new: number | null
}

export interface SdeChangedBlueprint {
  blueprint_type_id: number
  product_type_id: number
  product_name: string
  materials: SdeBlueprintMaterialChange[]
  products: SdeQtyChange | null
  time: SdeValueChange | null
  invention_probability: SdeValueChange | null
}

export interface SdeTableRowDiff {
  new: SdeDiffItem[]
  removed: SdeDiffItem[]
  changed: SdeChangedItem[]
  // Entries per list that were cut off (only sde_pi_planets caps its lists).
  truncated?: { new: number; removed: number; changed: number }
}

export interface SdeDiff {
  new_items: SdeDiffItem[]
  removed_items: SdeDiffItem[]
  changed_items: SdeChangedItem[]
  changed_blueprints: SdeChangedBlueprint[]
  other_tables: Record<string, SdeTableRowDiff>
  // Tables that would lose more than 20 % of their rows. Apply needs an
  // explicit confirmation while this is not empty.
  shrink_warnings?: SdeShrinkWarning[]
  // Hard-coded industry constants compared with the dump's dogma.
  constant_drift?: SdeConstantDrift
  // Published ship groups missing from SHIP_SIZE_GROUP_IDS (no rig tier).
  unmapped_ship_groups?: SdeUnmappedShipGroup[]
}

export interface SdeUnmappedShipGroup {
  group_id: number
  name: string
  published_types: number
}

export interface SdeShrinkWarning {
  table: string
  old: number
  new: number
  drop_percent: number
}

export interface SdeConstantDriftRow {
  constant: string
  type_id: number
  type_name: string | null
  attribute: string
  expected: number
  actual: number
}

export interface SdeConstantDrift {
  checked: number
  drifts: SdeConstantDriftRow[]
  unchecked: string[]
}

export type SdeApplyResult = Record<string, number>

export interface ErrorLogRow {
  id: number
  tenant_id: string | null
  source: string
  message: string
  detail: string | null
  path: string | null
  created_at: string | null
}

export interface ErrorLogGroup {
  source: string
  message: string
  count: number
  tenant_count: number
  first_seen: string | null
  last_seen: string | null
  detail: string | null
  path: string | null
}

export interface BackupInfo {
  name: string
  created_at: string
  size_bytes: number
}

// ------------------------------------------------------------------ doctrine
export interface Doctrine {
  doctrine_id: string
  name: string
  description: string | null
  active: boolean
  created_at: string | null
}

export interface Fitting {
  fitting_id: string
  doctrine_id: string
  name: string
  hull_type_id: number
  raw_eft: string
  variant_label: string | null
  contract_target: number
  stockpile_target: number
  cargo_tolerance_pct: number | null
  active: boolean
  created_at: string | null
  updated_at: string | null
  fuel_bay_text: string | null
  ship_maintenance_bay_text: string | null
  reserve_target: number
}

export interface DoctrineFittingItem {
  line_no: number
  slot_section: string
  type_id: number
  type_name: string
  quantity: number
  is_offline: boolean
}

export interface DoctrineParseIssue {
  line_no: number
  raw_line: string
  issue_kind: string
  message: string
}

export interface ParsedFittingPreview {
  hull_type_id: number
  hull_name: string
  fit_name: string
  items: DoctrineFittingItem[]
  issues: DoctrineParseIssue[]
}

export interface DoctrineDeviation {
  contract_id: number
  type_id: number
  type_name: string
  kind: string
  severity: string
  expected_qty: number
  actual_qty: number
}

export interface DoctrineContractRow {
  contract_id: number
  source_role: string
  for_corporation: boolean
  status: string
  validation_status: string
  issuer_id: number | null
  start_location_id: number | null
  start_location_name?: string | null
  title: string | null
  price: number | null
  date_expired: string | null
  matched_fitting_id: string | null
  match_score: number | null
  synced_at: string | null
  source_character_name: string | null
  hull_type_id: number | null
  hull_name: string | null
}

export interface DoctrineContractWithDeviations extends DoctrineContractRow {
  deviations: DoctrineDeviation[]
}

export interface ContractHistoryRow {
  contract_id: number
  source_role: string
  fitting_id: string | null
  fitting_name: string | null
  hull_type_id: number | null
  hull_name: string | null
  title: string | null
  price: number | null
  acceptor_id: number | null
  acceptor_name: string | null
  date_issued: string | null
  date_completed: string | null
  source_character_name: string | null
}

export interface StockpileRow {
  fitting_id: string
  fitting_name: string
  doctrine_id: string
  doctrine_name: string
  type_id: number
  type_name: string
  slot_section: string
  required_total: number
  available: number
  shortfall: number
  severity: string | null
  // Part of `available` covered by equivalent variants (same stats).
  variant_available: number
  variant_names: string[]
  // Hint only: how much of the shortfall the Strategic Reserve holds.
  reserve_on_hand?: number
}

export interface AggregatedStockpileRow {
  type_id: number
  type_name: string
  required_total: number
  available: number
  shortfall: number
  severity: string | null
  fitting_count: number
  variant_available: number
  variant_names: string[]
  reserve_on_hand?: number
}

export interface ShoppingListRow {
  type_id: number
  type_name: string
  shortfall: number
  build_cost: number | null
  cj_price: number | null
  jita_landed_price: number | null
  recommended_source: 'Build' | 'C-J' | 'Jita' | null
  total_cost: number | null
  hub_region_id: number | null
  hub_name: string | null
  required_total: number
  available: number
  // Covered by the buyer characters' hangars / open buy orders in the hub region.
  hub_hangar: number
  on_order: number
  to_buy: number
  // Set when an equivalent variant is the cheapest buy; prices are then its prices.
  buy_type_id: number | null
  buy_type_name: string | null
  // Hint only: to_buy does not net the Strategic Reserve.
  reserve_on_hand?: number
}

export interface ShoppingListResponse {
  rows: ShoppingListRow[]
  warnings: string[]
  buyers_configured: boolean
}

export interface DoctrineBuyerOption {
  character_id: number
  character_name: string
  assets_shared: boolean
  market_orders_shared: boolean
}

export interface FittingStatus {
  fitting_id: string
  fitting_name: string
  doctrine_id: string
  contract_status: 'green' | 'yellow' | 'red' | 'gray'
  valid_contracts: number
  tolerable_contracts: number
  contract_target: number
  stockpile_status: 'green' | 'yellow' | 'red' | 'gray'
  stockpile_target: number
  worst_stockpile_shortfall_pct: number
  last_synced_at: string | null
  assets_available: boolean
  hull_type_id: number
  hull_name: string
  multibuy_cost: number | null
  multibuy_missing: string[]
  // Complete fits the stockpile holds right now (null without shared assets)
  assemblable_now?: number | null
  assemblable_bottleneck?: string | null
  // Assembled ships in the ready-to-list hangar (valid or tolerable fit)
  ready_to_list?: number | null
}

export interface AssemblableRow {
  type_id: number
  type_name: string
  slot_section: string
  item_class: 'exact' | 'consume'
  per_set: number
  on_hand: number
  // Part of on_hand from equivalent variants (same stats, Equivalents tab).
  variant_on_hand?: number
  sets: number
  short_for_next: number
  // Missing for AssemblableResult.target_sets fits; null without a target.
  short_for_target?: number | null
  // Hint only: the reserve never counts as stockpile.
  reserve_on_hand?: number
  buildable: boolean
  also_needed_by: string[]
}

export interface AssemblableResult {
  fitting_id: string
  fitting_name: string
  hull_type_id: number
  hull_name: string
  assets_available: boolean
  stockpile_locations: DoctrineLocationOption[]
  max_sets: number | null
  next_sets: number | null
  target_sets?: number | null
  bottlenecks: AssemblableRow[]
  requirements: AssemblableRow[]
}

export interface DoctrineStatus {
  doctrine_id: string
  doctrine_name: string
  overall: 'green' | 'yellow' | 'red' | 'gray'
  contract_rollup: 'green' | 'yellow' | 'red' | 'gray'
  stockpile_rollup: 'green' | 'yellow' | 'red' | 'gray'
  fittings: FittingStatus[]
  home_book_slow?: boolean
}

export interface FittingDetail {
  fitting: Fitting
  items: DoctrineFittingItem[]
  issues: DoctrineParseIssue[]
  contracts: DoctrineContractWithDeviations[]
  status: FittingStatus
}

export interface DoctrineSyncReport {
  characters: Record<string, unknown>
  contracts_synced: number
  contracts_dropped_this_run: number
  corp_errors: Record<string, string>
  item_fetch_errors: Record<string, string>
}

export interface DoctrineLocationOption {
  location_id: number
  name: string | null
}

export interface DoctrineSettings {
  // Several contract structures / stockpile locations. Empty contract list =
  // Trading's structure; empty stockpile list = the contract structures.
  doctrine_structure_ids: number[]
  stockpile_location_ids: number[]
  // Read-only (GET only): what Doctrine actually uses, with names.
  effective_structure_ids?: number[]
  effective_stockpile_location_ids?: number[]
  contract_structures?: DoctrineLocationOption[]
  stockpile_locations?: DoctrineLocationOption[]
  cargo_tolerance_pct: number
  strict_extras: boolean
  accept_equivalent_variants: boolean
  import_cost_per_m3: number
  hub_region_id: number
  stockpile_hangar_flags: string[]
  buyer_character_ids: number[]
  strategic_reserve_owner_type: 'character' | 'corporation' | null
  strategic_reserve_owner_id: number | null
  strategic_reserve_location_id: number | null
  strategic_reserve_hangar_flag: string | null
  // Optional: only this container in the hangar is the reserve.
  strategic_reserve_container_id: number | null
  strategic_reserve_include_hulls: boolean
  // Ready-to-list hangar (assembled ships ready to contract). All four or none.
  ready_to_list_owner_type: 'character' | 'corporation' | null
  ready_to_list_owner_id: number | null
  ready_to_list_location_id: number | null
  ready_to_list_hangar_flag: string | null
  // Contract Market (GitHub issue #428)
  contract_market_system_id: number | null
  contract_market_include_public: boolean
  contract_market_include_alliance: boolean
}

export interface ContractMarketListing {
  contract_id: number
  source: 'public' | 'alliance'
  issuer_id: number | null
  issuer_name: string | null
  start_location_id: number | null
  location_name: string | null
  status: string
  title: string | null
  price: number | null
  date_issued: string | null
  date_expired: string | null
  match_score: number | null
  validation_status: string
  /** Issued by this tenant (character, corporation or an own Doctrine contract). */
  own: boolean
}

export interface ContractMarketFitting {
  fitting_id: string
  fitting_name: string
  hull_type_id: number | null
  hull_name: string | null
  count: number
  /** How many of `count` are the tenant's own; min/avg ignore them. */
  own_count: number
  min_price: number | null
  avg_price: number | null
  contracts: ContractMarketListing[]
}

export interface ContractMarketDoctrine {
  doctrine_id: string | null
  doctrine_name: string
  fittings: ContractMarketFitting[]
}

export interface ContractMarketScanInfo {
  scanned_at: string
  system_id: number
  system_name: string | null
  include_public: boolean
  include_alliance: boolean
  public_candidates: number
  alliance_candidates: number
  matched: number
  unknown_locations: number
  items_pending: number
  items_failed: number
  asks_for_items: number
  alliance_skipped: boolean
}

export interface ContractMarketResponse {
  scan: ContractMarketScanInfo | null
  doctrines: ContractMarketDoctrine[]
  settings: {
    system_id: number | null
    include_public: boolean
    include_alliance: boolean
  }
}

export interface ReserveContainerOption {
  item_id: number
  type_name: string
  item_name: string | null
  // Items inside it, nested ones included.
  item_rows: number
}

export interface ReserveHangarOption {
  owner_type: 'character' | 'corporation'
  owner_id: number
  owner_name: string | null
  location_id: number
  location_name: string | null
  hangar_flag: string
  division_name: string | null
  item_rows: number
  containers: ReserveContainerOption[]
}

export interface ReserveFittingRow {
  fitting_id: string
  fitting_name: string
  doctrine_name: string
  hull_name: string
  reserve_target: number
  // Null while nothing can be counted or the fitting has no target.
  complete_sets: number | null
  missing_units: number | null
}

export interface ReserveMissingRow {
  type_id: number
  type_name: string
  required: number
  on_hand: number
  missing: number
  fitting_count: number
}

export interface StrategicReserveStatus {
  state: 'ok' | 'not_configured' | 'not_shared' | 'container_missing'
  hangar: {
    owner_type: string
    owner_id: number
    location_id: number
    location_name: string | null
    hangar_flag: string
    container_item_id: number | null
    container_name: string | null
  } | null
  include_hulls: boolean
  assembled_ships_not_counted: number
  fittings: ReserveFittingRow[]
  below_target: { fitting_id: string; fitting_name: string; complete_sets: number; reserve_target: number }[]
  missing: ReserveMissingRow[]
}

export interface EquivalentMember {
  type_id: number
  type_name: string
  meta_group: string | null
  in_fitting: boolean
  excluded: boolean
  manual: boolean
  jita_sell: number | null
  // null also when Goonmetrics only repeats the Jita price (home_repeats_jita).
  home_sell: number | null
  home_repeats_jita: boolean
  cheapest_jita: boolean
  cheapest_home: boolean
}

export interface EquivalentClass {
  // Changes with SDE updates - edits go through anchor_type_id (a member).
  class_id: number
  anchor_type_id: number
  group_name: string
  disabled: boolean
  manual: boolean
  active: boolean
  in_fitting: boolean
  jita_saving: number
  members: EquivalentMember[]
}

export interface EquivalentsResponse {
  enabled: boolean
  classes: EquivalentClass[]
}

export interface DoctrineCharacter {
  role_key: string
  character_id: number
  character_name: string
}

// --------------------------------------------------------- ore & minerals
export interface OreShortlistItem {
  item_id: number
  item: string
  family: string
  is_ice: boolean
  active: boolean
}

export interface OreShortlistRow {
  item_id: number
  item: string
  family: string
  is_ice: boolean
  active: boolean
  volume_m3: number | null
  landed_cost: number | null
  yield_pct: number | null
  mineral_value: number | null
  refining_tax: number | null
  net_sell: number | null
  sell_listed_qty: number | null
  profit_per_unit: number | null
  margin: number | null
  profit_per_m3: number | null
  decision: string
  // Hub the ore was priced at; the winning hub when the tool is set to "All hubs" (GitHub issue #222).
  hub_region_id: number | null
  hub_name: string | null
  // Highest hub buy price per unit that still breaks even after broker fee, freight, structure sale haircut and refining tax.
  breakeven_buy_price: number | null
}

export interface RefinableMineral {
  type_id: number
  name: string
}

export interface MineralRequirement {
  type_id: number
  name: string | null
  required_qty: number
}

export interface OrePurchase {
  type_id: number
  item: string
  family: string
  is_ice: boolean
  portions: number
  units: number
  volume_m3: number
  // Average over the order-book tiers bought.
  landed_cost_per_unit: number
  total_cost: number
  hub_region_id: number | null
  hub_name: string | null
  // False when some units come from a source with unknown listed volume.
  depth_checked: boolean
}

export interface DirectMineralPurchase {
  type_id: number
  name: string
  quantity: number
  landed_cost_per_unit: number
  total_cost: number
  // "Home" or the name of the trade hub it is bought at (e.g. "Jita", "Amarr").
  source: string | null
  hub_region_id: number | null
  // False for the home-market quote: Goonmetrics gives no listed volume.
  depth_checked: boolean
}

export interface MineralCoverage {
  type_id: number
  name: string
  required: number
  from_ore: number
  from_direct: number
  delivered: number
  surplus: number
  // Not available at an acceptable price from any source.
  short: number
  // Effective cost per delivered unit; null when nothing was delivered.
  landed_price_per_unit: number | null
}

// A material a mineral shopping list's reprocessing yields that is not on the
// list. unit_value: home sell quote x structure sell haircut, null = no quote.
export interface ShoppingByproduct {
  type_id: number
  name: string
  quantity: number
  unit_value: number | null
  total_value: number | null
  sources: string[]
}

export interface ShoppingListPlan {
  ore_purchases: OrePurchase[]
  direct_purchases: DirectMineralPurchase[]
  coverage: MineralCoverage[]
  ore_cost: number
  direct_cost: number
  total_cost: number
  lp_cost: number
  all_direct_cost: number | null
  savings_vs_all_direct: number | null
  total_volume_m3: number
  shortfall: boolean
  approximate: boolean
  // Outputs not on the list (always listed; credited only with credit_byproducts).
  byproducts: ShoppingByproduct[]
  byproduct_value: number
  net_cost: number
  byproducts_credited: boolean
}

export interface RefiningSettings {
  hub_region_id: number
  structure_type: string
  rig_tier: string
  security_status: number
  implant: string
  reprocessing_skill_level: number
  reprocessing_efficiency_skill_level: number
  ore_family_skill_levels: Record<string, number>
  scrapmetal_processing_skill_level: number
  refining_tax_rate: number
  shopping_price_tolerance: number
  credit_byproducts: boolean
  gas_decompression_yield: number
}

export interface ReprocessingQuoteRow {
  name: string
  quantity: number
  type_id: number | null
  category: string
  sell_as_is_value: number | null
  refined_value: number | null
  mineral_value: number | null
  refining_tax: number | null
  decision: string
  error: string | null
}

export interface ReprocessingQuoteTotals {
  reprocess_count: number
  total_mineral_value: number
  total_refined_value: number
  total_sell_as_is_value: number
  total_batch_value_optimal: number
}

export interface ReprocessingMineralTotal {
  type_id: number
  name: string
  quantity: number
  unit_sell_price: number | null
  value: number | null
}

export interface ReprocessingQuoteResult {
  rows: ReprocessingQuoteRow[]
  totals: ReprocessingQuoteTotals
  mineral_totals: ReprocessingMineralTotal[]
  priced_via_fallback: boolean
}

// ------------------------------------------------------------ station trading
export interface StationTradingSettings {
  station_id: number
  hub_region_id: number
  broker_fee_rate: number
  sales_tax_rate: number
  fee_skill_character_id: number | null
  min_spread_threshold: number
  min_daily_volume: number
  enforce_shortlist_cap: boolean
  max_active_shortlist_items: number
}

export interface StationTradingShortlistRow {
  type_id: number
  name: string
  category: string
  spread_pct: number
  avg_daily_volume: number
  discovered_at: string
  active: boolean
  live_buy: number | null
  live_sell: number | null
  profit_per_unit: number | null
  margin: number | null
  profit_per_day: number | null
}

export interface StationTradingUndercutRow {
  type_id: number
  name: string
  my_price: number
  competitor_price: number
  difference: number
}

export interface StationTradingUndercutCheckResult {
  sell: StationTradingUndercutRow[]
  buy: StationTradingUndercutRow[]
}

export interface SkillSummary {
  character_name: string
  levels: Record<string, number> | null
  order_slots: number | null
  error: string | null
}

// ---------------------------------------------------------------- sorting
export interface ToolDemandRow {
  tool: string
  wanted_qty: number
}

export interface SortingSourceQty {
  source_label: string
  qty: number
}

export interface SortingRow {
  type_id: number
  type_name: string
  intake_qty: number
  by_source: SortingSourceQty[]
  wanted_by_tool: ToolDemandRow[]
  unclaimed: boolean
}

export interface SortingList {
  rows: SortingRow[]
  // Set when the live C-J price check behind the "reprocess" tag failed.
  reprocess_error?: string | null
}

export interface SortingPasteResult extends SortingList {
  unresolved: AssetPasteUnresolvedLine[]
  errors: AssetPasteError[]
}

export interface SortingIntakeSource {
  id: number
  source_kind: string
  owner_name: string | null
  hangar_flag: string
  label: string | null
}

export interface SortingIntakeSourceList {
  sources: SortingIntakeSource[]
}

// ---------------------------------------------------- module reprocessing
export interface ModuleShortlistItem {
  item_id: number
  item: string
  active: boolean
}

export interface ModuleShortlistRow {
  item_id: number
  item: string
  active: boolean
  volume_m3: number | null
  landed_cost: number | null
  yield_pct: number | null
  mineral_value: number | null
  refining_tax: number | null
  net_sell: number | null
  sell_listed_qty: number | null
  profit_per_unit: number | null
  margin: number | null
  profit_per_m3: number | null
  decision: string
  breakeven_buy_price: number | null
}

// Module Reprocessing's Mineral Shopping List - reuses MineralRequirement,
// DirectMineralPurchase and RefinableMineral above as-is.
export interface ReprocessPurchase {
  type_id: number
  item: string
  category: 'ore' | 'module'
  family: string | null
  is_ice: boolean
  portions: number
  units: number
  volume_m3: number
  // Average over the order-book tiers bought.
  landed_cost_per_unit: number
  total_cost: number
  hub_region_id: number | null
  hub_name: string | null
  // False when some units come from a source with unknown listed volume.
  depth_checked: boolean
}

export interface ReprocessMineralCoverage {
  type_id: number
  name: string
  required: number
  from_reprocessing: number
  from_direct: number
  delivered: number
  surplus: number
  // Not available at an acceptable price from any source.
  short: number
  // Effective cost per delivered unit; null when nothing was delivered.
  landed_price_per_unit: number | null
}

export interface ModuleShoppingListPlan {
  reprocess_purchases: ReprocessPurchase[]
  direct_purchases: DirectMineralPurchase[]
  coverage: ReprocessMineralCoverage[]
  reprocess_cost: number
  direct_cost: number
  total_cost: number
  lp_cost: number
  all_direct_cost: number | null
  savings_vs_all_direct: number | null
  total_volume_m3: number
  shortfall: boolean
  approximate: boolean
  // Outputs not on the list (always listed; credited only with credit_byproducts).
  byproducts: ShoppingByproduct[]
  byproduct_value: number
  net_cost: number
  byproducts_credited: boolean
}

export interface ModuleReprocessingSettings {
  scrapmetal_processing_skill_level: number
  refining_tax_rate: number
  shopping_price_tolerance: number
  credit_byproducts: boolean
  freight_cost_per_m3: number
  min_profit_threshold: number
  min_margin_threshold: number
  ignore_thresholds: boolean
  purchase_region_id: number
  input_hub_region_id: number
  enforce_shortlist_cap: boolean
  max_active_shortlist_items: number
}


// ---------------------------------------------- Character Info (Character Management)
// Mirrors eve_trader/character_management/info_actions.py. Every optional
// field is a `CharInfoField`: the `state` says why `value` is missing.
export type CharInfoFieldState = 'ok' | 'not_shared' | 'reauth_needed' | 'not_synced' | 'error'

export interface CharInfoField<T> {
  state: CharInfoFieldState
  value: T | null
  detail?: string
  /** Snapshot fields only: when the last successful sync ran. */
  synced_at?: string
}

export interface CharInfoLocation {
  solar_system_id: number | null
  solar_system_name: string | null
  location_id: number | null
  location_kind: 'structure' | 'station' | 'space'
  location_name: string | null
}

export interface CharInfoShip {
  ship_type_id: number | null
  ship_type_name: string | null
  ship_name: string | null
}

export interface CharInfoOnline {
  online: boolean
  last_login?: string
  last_logout?: string
  logins?: number
}

export interface CharInfoStandingRow { from_id: number; name: string; standing: number }
export interface CharInfoStandings {
  faction: CharInfoStandingRow[]
  npc_corp: CharInfoStandingRow[]
  agent: CharInfoStandingRow[]
}
export interface CharInfoFatigue {
  jump_fatigue_expire_date: string | null
  last_jump_date: string | null
  last_update_date: string | null
}
export interface CharInfoLoyaltyRow { corporation_id: number; corporation_name: string; loyalty_points: number }
export interface CharInfoImplant { type_id: number; name: string }
export interface CharInfoJumpClone {
  jump_clone_id: number
  name: string | null
  location_id: number | null
  location_type: string | null
  location_name: string | null
  implants: CharInfoImplant[]
}
export interface CharInfoClones {
  home: { location_id: number; location_type: string | null; location_name: string | null } | null
  jump_clones: CharInfoJumpClone[]
  last_clone_jump_date: string | null
  last_station_change_date: string | null
  /** last_clone_jump_date + clone_jump_cooldown.hours */
  clone_jump_available_at: string | null
  clone_jump_cooldown?: CharInfoCloneCooldown
}
/** basis 'skill': hours = 24 less 1 per Infomorph Synchronizing level (skill_level).
 *  basis 'latest': the 24 h bound; reason says why the level is unknown. */
export interface CharInfoCloneCooldown {
  hours: number
  basis: 'skill' | 'latest'
  skill_level: number | null
  reason: string | null
}
export interface CharInfoCorpHistoryRow { corporation_id: number; corporation_name: string; start_date: string | null }

export interface CharInfoCharacter {
  character_id: number
  character_name: string | null
  corporation_id: number | null
  corporation_name: string | null
  alliance_id: number | null
  alliance_name: string | null
  security_status: number | null
  birthday: string | null
  wallet_balance: CharInfoField<number>
  location: CharInfoField<CharInfoLocation>
  ship: CharInfoField<CharInfoShip>
  online: CharInfoField<CharInfoOnline>
  fatigue?: CharInfoField<CharInfoFatigue>
  freshness: Record<string, { last_success_at: string | null; last_attempt_at: string | null; last_error: string | null; data_as_of?: string | null }>
  // Detail only:
  standings?: CharInfoField<CharInfoStandings>
  loyalty_points?: CharInfoField<CharInfoLoyaltyRow[]>
  clones?: CharInfoField<CharInfoClones>
  implants?: CharInfoField<CharInfoImplant[]>
  corporation_history?: CharInfoCorpHistoryRow[]
}

export interface CharInfoOverview {
  characters: CharInfoCharacter[]
  /** Tenant's normal ESI freshness tier (hours): a page syncs itself past this age. */
  sync_max_age_hours?: number
}

export interface CharInfoSyncResult {
  ok: boolean
  characters: Record<string, unknown>
  /** Owners another sync pass was already running for (not an error). */
  in_flight: number[]
  failed: { owner_id: number; name: string | null; error: string | null }[]
  /** Pairs skipped because ESI's cache had not expired yet (until: ISO time). */
  unchanged?: { owner_type: string; owner_id: number; data_kind: string; until: string }[]
  unchanged_message?: string | null
}


// ------------------------------------------------- Skills (Character Management)
// Mirrors eve_trader/character_management/skills_actions.py. Fields reuse the
// same CharInfoField state wrapper as Character Info.
export interface SkillAttributes {
  charisma: number
  intelligence: number
  memory: number
  perception: number
  willpower: number
  bonus_remaps: number | null
  last_remap_date: string | null
  accrued_remap_cooldown_date: string | null
}

export interface SkillsSummary {
  total_sp: number | null
  unallocated_sp: number | null
  /** Upper bound: extractors' worth of SP above the 5,000,000 SP floor. */
  extractable_estimate: number | null
  attributes: SkillAttributes | null
}

export interface SkillQueueEntry {
  queue_position: number
  skill_id: number
  name: string
  finished_level: number
  start_date: string | null
  finish_date: string | null
  training_start_sp: number | null
  level_start_sp: number | null
  level_end_sp: number | null
}

export interface SkillQueue {
  entries: SkillQueueEntry[]
  length: number
  empty: boolean
  /** Entries exist but none carries a finish date. */
  paused: boolean
  current: SkillQueueEntry | null
  ends_at: string | null
  /** The queue guard (phase 5a): why this queue needs attention, if it does. */
  warning: SkillQueueWarning | null
}

export type SkillQueueWarningKind = 'empty' | 'paused' | 'ended' | 'ends_soon'

export interface SkillQueueWarning {
  kind: SkillQueueWarningKind
  hours_left: number | null
}

export interface SkillsWarnings {
  count: number
  characters: (SkillQueueWarning & { character_id: number; character_name: string })[]
  queue_warning_hours: number
}

export interface SkillRow {
  skill_id: number
  name: string
  /** null until an SDE refresh has filled sde_skill_meta. */
  rank: number | null
  active_level: number
  trained_level: number
  skillpoints: number
  sp_to_level_v: number | null
}

export interface SkillGroup {
  group_id: number | null
  group_name: string
  skills: SkillRow[]
  total_sp: number
  maxed: number
}

export interface SkillsOverviewRow {
  character_id: number
  character_name: string
  summary: CharInfoField<SkillsSummary>
  queue: CharInfoField<SkillQueue>
  freshness: Record<string, { last_success_at: string | null; last_attempt_at: string | null; last_error: string | null; data_as_of?: string | null }>
}

export interface SkillsOverview { characters: SkillsOverviewRow[]; sync_max_age_hours?: number }

export interface CharacterSkills {
  character_id: number
  character_name: string
  summary: CharInfoField<SkillsSummary>
  skills: CharInfoField<SkillGroup[]>
  queue: CharInfoField<SkillQueue>
  freshness: SkillsOverviewRow['freshness']
}

export interface SkillMatrixSkill {
  skill_id: number
  name: string
  /** keyed by str(character_id) */
  levels: Record<string, { active: number; trained: number }>
}

export interface SkillMatrix {
  characters: { character_id: number; character_name: string }[]
  hidden_characters: { character_id: number; character_name: string }[]
  reauth_needed: number[]
  groups: { group_id: number | null; group_name: string; skills: SkillMatrixSkill[] }[]
}


// Mirrors eve_trader/character_management/skill_check.py.
export interface DoctrineMissingSkill {
  skill_id: number
  name: string
  needed: number
  have: number
  sp_remaining: number | null
}

export interface DoctrineCheckCharacter {
  character_id: number
  can_fly: boolean
  missing: DoctrineMissingSkill[]
  /** estimate from current attributes; null when unknown */
  train_seconds: number | null
}

export interface DoctrineCheckFitting {
  fitting_id: string
  name: string
  variant_label: string | null
  doctrine_id: string
  doctrine_name: string | null
  hull_type_id: number
  hull_name: string | null
  required_skills: number
  characters: DoctrineCheckCharacter[]
}

export interface DoctrineCheck {
  sde_ready: boolean
  fittings: DoctrineCheckFitting[]
  characters: { character_id: number; character_name: string }[]
  hidden_characters: { character_id: number; character_name: string }[]
}


// Mirrors eve_trader/character_management/skill_plan_actions.py.
export interface SkillPlanSummary {
  plan_id: number
  name: string
  description: string
  created_at: string | null
  updated_at: string | null
  step_count: number
}
export interface SkillPlanStep {
  position: number
  skill_id: number
  level: number
  level_label: string
  name: string
  group_name: string | null
  rank: number | null
}
export interface SkillPlan {
  plan_id: number
  name: string
  description: string
  created_at: string | null
  updated_at: string | null
  steps: SkillPlanStep[]
  sde_ready: boolean
  added?: number
  removed?: number
  unresolved?: string[]
  steps_added_for_prerequisites?: number
}
export interface SkillPlanProgressStep { skill_id: number; level: number; level_label: string; name: string; sp_remaining: number | null }
export interface SkillPlanProgressRow {
  character_id: number
  character_name: string
  synced: boolean
  steps_total?: number
  steps_done?: number
  sp_remaining?: number | null
  train_seconds?: number | null
  next_steps?: SkillPlanProgressStep[]
}
export interface SkillPlanProgress {
  plan_id: number
  characters: SkillPlanProgressRow[]
  hidden_characters: { character_id: number; character_name: string }[]
}

// Mirrors eve_trader/character_management/contacts_actions.py.
export interface ContactRow {
  contact_id: number
  name: string
  contact_type: string
  standing: number
  is_blocked: boolean
  is_watched: boolean
  labels: string[]
}
export interface ContactsValue { contacts: ContactRow[]; labels: string[] }
export interface CalendarEvent {
  event_id: number
  title: string
  event_date: string | null
  importance: number | null
  response: string | null
}
export interface CalendarEventDetail {
  event_id: number
  title: string | null
  date: string | null
  duration: number | null
  importance: number | null
  owner_name: string | null
  owner_type: string | null
  response: string | null
  text: string | null
}
export interface ContactsCharacter {
  character_id: number
  character_name: string
  contacts: CharInfoField<null>
  calendar: CharInfoField<null>
}

export interface WalletJournalValue {
  window_days: number
  entries: { id: number | null; date: string; ref_type: string | null; amount: number; balance: number | null; description: string | null }[]
  total_entries: number
  truncated: boolean
  income: number
  expense: number
  by_type: { ref_type: string; total: number }[]
}

// Mirrors eve_trader/character_management/notification_actions.py.
export interface NotificationItem {
  character_id: number
  character_name: string | null
  notification_id: number
  type: string
  category: string
  sent_at: string | null
  summary: string
  read: boolean
  read_in_game: boolean
  sender_id: number | null
  sender_type: string | null
}

export interface NotificationsList {
  items: NotificationItem[]
  total: number
  unread_total: number
  types: { type: string; label: string; count: number }[]
  categories: { category: string; label: string; count: number }[]
  sync_max_age_hours?: number
  characters: { character_id: number; character_name: string; synced_at: string | null; last_error: string | null }[]
  hidden_characters: { character_id: number; character_name: string }[]
}

export interface NotificationDetail {
  character_id: number
  notification_id: number
  type: string
  category: string
  sent_at: string | null
  summary: string
  details: { key: string; value: string }[]
  parsed: boolean
  read: boolean
}

// ---------------------------------------------------- Mail (Character Management)
// Mirrors eve_trader/character_management/mail_actions.py.
export interface MailRecipient {
  recipient_id: number
  recipient_type: string   // character | corporation | alliance | mailing_list
  name: string | null
}

export interface MailReceivedBy {
  character_id: number
  character_name: string
  is_read: boolean
  labels: number[]
  /** true: read from the local archive; false: read live from ESI. */
  archived: boolean
}

/** One message, grouped over every selected character that received it. */
export interface MailRow {
  mail_id: number
  from_id: number | null
  from_name: string | null
  subject: string
  timestamp: string | null
  is_read: boolean
  recipients: MailRecipient[]
  received_by: MailReceivedBy[]
}

export interface MailCharacterStatus {
  character_id: number
  character_name: string
  archived: boolean
  state: 'ok' | 'reauth_needed' | 'error'
  detail?: string
}

export interface MailPage {
  mails: MailRow[]
  /** character_id -> last_mail_id to continue from; absent = that character is exhausted. */
  next_cursors: Record<string, number>
  characters: MailCharacterStatus[]
}

export interface MailFolderLabel {
  label_id: number
  name: string
  color: string | null
  unread_count: number
  system: boolean
}

/** ready = ticked on the Characters page AND a token holds the scope. */
export type MailCapabilityState = 'ready' | 'not_enabled' | 'reauth_needed'

export interface MailFolders {
  characters: (MailCharacterStatus & {
    labels: MailFolderLabel[]
    lists: { list_id: number; name: string }[]
    total_unread: number
    capabilities: { send: MailCapabilityState; organize: MailCapabilityState }
  })[]
  /** system label id -> unread summed over every character */
  unread: Record<string, number>
}

export interface MailOpened extends MailRow {
  body: string
  character_id: number
  archived: boolean
}

export interface MailSearchResult {
  mails: MailRow[]
  searched: MailCharacterStatus[]
  unsearchable: MailCharacterStatus[]
}

export type MailBackfillState = 'off' | 'idle' | 'running' | 'done' | 'error' | 'interrupted'

export interface MailArchiveRow {
  character_id: number
  character_name: string
  shared: boolean
  archive_enabled: boolean
  reauth_needed: boolean
  backfill_state: MailBackfillState
  headers_complete: boolean
  error: string | null
  last_refresh_at: string | null
  counts: { headers: number; bodies: number }
}

// Mail write actions (phase 4) - mirrors character_management/mail_write.py.
export interface MailDraftRecipient {
  type?: string
  id?: number
  name?: string
}

export interface MailSendRequest {
  from_character_id: number
  recipients: MailDraftRecipient[]
  subject: string
  body: string
  approved_cost?: number
}

export type MailSendResult =
  | { sent: true; mail_id: number; recipients: { recipient_id: number; recipient_type: string; name: string | null }[] }
  | { sent: false; needs_approval: true; cost: number }

export interface MailRecipientHit {
  type: 'character' | 'corporation' | 'alliance' | 'mailing_list'
  id: number
  name: string
}

// ------------------------------------------------------------- discord alerts
export type AlertType = 'skillqueue_empty' | 'mail_new' | 'pi_extractor_expiry' | 'pi_pad_full' | 'pi_inputs_empty'
  | 'contract_status'

// Opt-in narrowing of the contract alert (GH #382); defaults = unfiltered.
export interface ContractAlertFilters {
  min_interval_minutes: number | null
  notify_finished: boolean
  notify_expired: boolean
  doctrine_only: boolean
  sold_out_only: boolean
}

export interface AlertSubscription {
  shared: boolean
  enabled: boolean
  include_content: boolean
  lead_hours: number
  // contract_status only
  contract_filters?: ContractAlertFilters
}

export interface AlertSettings {
  bot_configured: boolean
  link_configured: boolean
  linked: boolean
  // A logout since the link: mail text stays out of DMs until Discord is linked again.
  mail_content_paused?: boolean
  // The Doctrine contract filters need the doctrine grant.
  doctrine_granted?: boolean
  characters: Array<{
    character_id: number
    character_name: string
    // The PI alert types are newer; an older backend may not send them.
  alerts: Partial<Record<AlertType, AlertSubscription>>
  }>
}

// ------------------------------------------------- Planetary Industry (pi)
export type PiZone = 'highsec' | 'lowsec' | 'nullsec' | 'wormhole'

export interface PiMeta {
  // Player structures PI can price at (the C-J home structure of Trading/Production).
  price_structures?: Array<{ structure_id: number; name: string }>
  products: Array<{ type_id: number; name: string; tier: number; chains: string[] }>
  planet_types: Array<{
    type_id: number; name: string; resources: Array<{ type_id: number; name: string }>
    high_tech: boolean; median_radius_km: number | null
  }>
  chains: string[]
  zones: PiZone[]
  cc_levels: Array<{ level: number; cpu: number; power: number; upgrade_isk: number }>
}

export interface PiTrend {
  days: number
  change: number | null
  volatility: number | null
  avg_daily_volume: number | null
}

export interface PiProfitRow {
  product_type_id: number
  product_name: string
  tier: number
  chain: string
  planet_type_id: number
  planet_type: string | null
  radius_km: number
  factories: number
  heads: number
  launchpads: number
  storages: number
  output_per_day: number
  profit_per_day: number
  revenue_per_day: number
  costs_per_day: { inputs: number; export_tax: number; import_tax: number; freight: number; setup: number }
  worth_it: boolean
  reason: string | null
  interactions_per_week: number
  isk_per_interaction: number | null
  isk_per_m3: number | null
  haul_m3_per_week: number
  market_share: number | null
  trend: PiTrend | null
  buffer_hours: number | null
}

export interface PiProfitAssumptions {
  zone: PiZone
  yield_per_head: number
  effective_yield_per_head: number
  program_hours: number
  interval_hours: number
  tax_rate: number
  freight_per_m3: number
  valuation: string
  hub_region_id: number
  price_structure_id?: number
  market_label?: string
  price_note?: string | null
  npc_tax_rate?: number
  owner_tax_rate?: number
  default_zone?: PiZone
}

export interface PiProfitability {
  zone: PiZone
  cc_level: number
  skill_source: 'esi' | 'manual'
  assumptions: PiProfitAssumptions
  rows: PiProfitRow[]
}

export interface PiDesign {
  chain: string
  product_type_id: number
  planet_type_id: number
  cc_level: number
  factories: Array<[number, number]>
  ecus: Array<[number, number]>
  launchpads: number
  storages: number
}

export interface PiNamedRate { type_id: number; name: string; tier: number | null; per_hour: number }

export interface PiEvaluation {
  design: PiDesign & {
    factories_named: Array<{ type_id: number; name: string; tier: number | null; count: number; utilization?: number }>
    ecus_named: Array<{ type_id: number; name: string; heads: number }>
  }
  fits: boolean
  cpu_used: number; cpu_capacity: number
  power_used: number; power_capacity: number
  links: { count: number; km: number; level: number; cpu: number; power: number }
  product_per_hour: number
  effective_product_per_hour: number
  effective_factor: number
  buffer_hours: number | null
  import_m3_per_hour: number
  export_m3_per_hour: number
  extracted: PiNamedRate[]
  produced: PiNamedRate[]
  imports: PiNamedRate[]
  exports: PiNamedRate[]
  idle_factories: number
  setup_isk: number
  notes: string[]
}

export interface PiEconomics {
  revenue_per_day: number
  input_cost_per_day: number
  export_tax_per_day: number
  import_tax_per_day: number
  freight_per_day: number
  setup_per_day: number
  profit_per_day: number
  output_units_per_day: number
  haul_m3_per_week: number
  interactions_per_week: number
  isk_per_interaction: number | null
  isk_per_m3: number | null
  market_share: number | null
  worth_it: boolean
  reason: string | null
  missing_prices: Array<{ type_id: number; name: string }>
  unpriced_surplus: Array<{ type_id: number; name: string }>
}

export interface PiPlannerResult {
  planet: {
    planet_id: number | null; name: string | null; planet_type_id: number; planet_type: string
    radius_km: number
    system: { solar_system_id: number; name: string | null; security: number | null; region_id: number | null } | null
  }
  zone: PiZone
  cc_level: number
  skill_source: 'esi' | 'manual'
  chain: string
  product: { type_id: number; name: string }
  assumptions: {
    yield_per_head: number; effective_yield_per_head: number; program_hours: number
    interval_hours: number; tax_rate: number; freight_per_m3: number
    market_label?: string; npc_tax_rate?: number; owner_tax_rate?: number; default_zone?: PiZone
  }
  evaluation: PiEvaluation
  economics: PiEconomics
  // side/hub: the hub an import is bought at or an export is valued at
  // (they differ only with "All hubs").
  prices: Record<string, { sell: number | null; buy: number | null; side?: 'input' | 'output'; hub?: string | null }>
  trend: PiTrend | null
}

export interface PiPlannerBody {
  chain: string
  product_type_id: number
  planet_id?: number
  planet_type_id?: number
  radius_km?: number
  cc_level?: number
  zone?: string
  owner_tax_rate?: number
  freight_per_m3?: number
  yield_per_head?: number
  program_hours?: number
  interval_hours?: number
  design?: Partial<PiDesign>
}

export interface PiSystemHit {
  solar_system_id: number; name: string; security: number; region_id: number
  zone: PiZone; planet_count: number
}

export interface PiPlanet {
  planet_id: number; name: string; planet_type_id: number; planet_type: string | null; radius_km: number
}

export interface PiSystemPlanets {
  solar_system_id: number; name: string; security: number; region_id: number
  zone: PiZone; reachable: boolean; planets: PiPlanet[]
}

export interface PiChainNode {
  product_type_id: number
  product_name: string
  tier: number
  chain: string
  colonies: number | null
  colonies_ceil: number | null
  per_colony_per_hour: number | null
  profit_per_colony_day: number | null
  reason: string | null
  children: PiChainNode[]
}

export interface PiChainPlan {
  product_type_id: number
  product_name: string
  per_hour: number | null
  feasible: boolean
  tree: PiChainNode
  stop_at: Array<{
    tier: number; feasible: boolean; planets?: number; planets_ceil?: number
    profit_per_day?: number; profit_per_planet_day?: number | null
  }>
  zone: PiZone
  cc_level: number
}

export interface PiSystemAnalysis {
  system: { solar_system_id: number; name: string; security: number; region_id: number; zone: PiZone; reachable: boolean }
  zone: PiZone
  slots: number
  characters: number
  cc_level: number
  assumptions: { yield_per_head: number; program_hours: number; interval_hours: number; tax_rate: number }
  planets: Array<PiPlanet & {
    best: Array<{
      chain: string; product_type_id: number; product_name: string; profit_per_day: number
      worth_it: boolean; reason: string | null; output_per_day: number; design: PiDesign
    }>
  }>
  plan: {
    status: string
    profit_per_day: number
    profit_per_slot: number
    used_slots: number
    best_single_uses_profit_per_day: number
    chain_gain_per_day: number
    colonies: Array<{
      planet_id: number; planet_name: string | null; chain: string; product_type_id: number
      product_name: string; count: number; yield_factors: number[]
    }>
    flows: Array<{
      type_id: number; name: string; produced: number; consumed: number
      internal: number; sold: number; bought: number
    }>
    notes: string[]
  }
  cannot: string[]
}

export interface PiPlan {
  plan_id: number
  name: string
  planet_id: number | null
  planet_type_id: number
  radius_km: number
  character_id: number | null
  design: PiDesign
  owner_tax_rate: number | null
  freight_per_m3: number | null
  yield_override: number | null
  notes: string | null
  created_at: string | null
  updated_at: string | null
}

export interface PiSettings {
  hub_region_id: number
  pi_price_structure_id: number
  pi_price_structure_slug: string
  pi_broker_fee_rate: number
  pi_sales_tax_rate: number
  pi_fee_skill_character_id: number | null
  pi_valuation: 'sell_orders' | 'buy_orders'
  pi_freight_per_m3: number
  pi_owner_tax_rate: number
  pi_yield_highsec: number
  pi_yield_lowsec: number
  pi_yield_nullsec: number
  pi_yield_wormhole: number
  pi_zone: PiZone
  pi_program_hours: number
  pi_collection_interval_hours: number
  pi_amortisation_days: number
  pi_min_isk_per_planet_day: number
  pi_market_share_warning: number
  pi_planets_per_character: number
  pi_characters: number
  pi_cc_level: number
  pi_customs_code_expertise_level: number
  pi_reference_radius_km: number
  pi_demand_days: number
}

export interface PiColonyExtractor {
  pin_id: number
  product_type_id: number | null
  product_name: string | null
  heads: number
  hours_left: number | null
  expired: boolean
  per_head_per_hour: number
  rate_source: 'esi' | 'expired' | 'assumption'
}

export interface PiColonyProjection {
  age_hours: number | null
  uncertain: boolean
  extractors: PiColonyExtractor[]
  storage_m3: number
  stored_m3: number
  hours_until_full: number | null
  hours_until_inputs_empty: number | null
  inputs_empty_type: string | null
  idle_factories: Array<{ pin: number; product_name: string | null }>
  product_name: string | null
  chain: string | null
  skipped_routes: number
  cc_bypassed: number
}

export interface PiColonyView {
  planet_id: number
  planet_name: string | null
  planet_type: string | null
  zone: string
  upgrade_level: number | null
  radius_km: number | null
  last_update: string | null
  template_available: boolean
  projection: PiColonyProjection
}

export interface PiColoniesCharacter {
  character_id: number
  character_name: string
  state: 'ok' | 'not_shared' | 'reauth_needed' | 'not_synced'
  detail?: string | null
  synced_at: string | null
  colonies: PiColonyView[]
}

export interface PiColonies {
  characters: PiColoniesCharacter[]
  shared: boolean
  now: string
}

export interface PiCalibration {
  min_samples: number
  sample_count: number
  zones: Array<{ zone: string; count: number; median: number | null; default: number; active: boolean }>
  p0: Array<{ type_id: number; name: string | null; count: number; median: number | null }>
}

export interface PiCharacters {
  characters: Array<{
    character_id: number; character_name: string | null; source: 'esi' | 'manual'
    planets: number; cc_level: number; customs_code_expertise: number
  }>
  total_slots: number
  max_cc_level: number
  max_customs_code_expertise: number
  skill_source: 'esi' | 'manual'
  character_count: number
}

export interface PiDemandRow {
  type_id: number
  name: string
  tier: number
  quantity: number
  buy_price: number | null
  buy_total: number | null
  pi_unit_cost: number | null
  chain: string | null
  planet_type_id?: number | null
  pi_total?: number | null
  saving: number | null
  colonies_needed: number | null
  colonies_needed_ceil?: number | null
  make_via_pi: boolean
}

export interface PiDemand { rows: PiDemandRow[]; days: number; zone: PiZone }

export interface PiFinding {
  severity: 'error' | 'warning' | 'info'
  code: string
  message: string
  pins: number[]
  route: number | null
  link: number | null
}

export interface PiAnalysis {
  ok: boolean
  findings: PiFinding[]
  kinds: Array<string | null>
  cpu_used: number; cpu_capacity: number
  power_used: number; power_capacity: number
  link_cpu: number; link_power: number
  links: Array<{ km: number; load_m3h: number; capacity_m3h: number }>
  runs_per_hour: Record<string, number>
  max_runs_per_hour: Record<string, number>
  extracted: PiNamedRate[]
  produced: PiNamedRate[]
  imports: PiNamedRate[]
  exports: PiNamedRate[]
  storage_m3: number
  buffer_hours: number | null
  import_m3_per_hour: number
  export_m3_per_hour: number
  product_type_id: number | null
  product_name: string | null
  chain: string | null
  setup_isk: number
}

export interface PiLayoutPayload {
  template: Record<string, unknown>
  template_json: string
  analysis: PiAnalysis
}

export interface PiGeneratePayload extends PiLayoutPayload {
  design: PiDesign
  notes: string[]
  shape: string | null
  planet: { planet_id: number | null; planet_type_id: number; radius_km: number }
}

export interface PiTemplateRow {
  template_id: number
  name: string
  comment: string | null
  planet_type_id: number | null
  cc_level: number | null
  diameter_km: number | null
  source: string
  created_at: string | null
}

export type PiTemplateDetail = PiTemplateRow & PiLayoutPayload

// ---- PI design tools (phase 5b/5c)
export interface PiTemplateJson {
  CmdCtrLv: number
  Cmt?: string
  Diam: number
  L: Array<{ D: number; Lv: number; S: number }>
  P: Array<{ H: number; La: number; Lo: number; S: number | null; T: number }>
  Pln: number
  R: Array<{ P: number[]; Q: number; T: number }>
}

export type PiEditOp =
  | { op: 'move'; pin: number; la: number; lo: number }
  | { op: 'remove'; pin: number }
  | { op: 'add'; kind: string; product?: number; heads?: number; la: number; lo: number }
  | { op: 'link_level'; link: number; level: number }
  | { op: 'route_storage' }

export interface PiNamedRef { type_id: number; name: string }

export interface PiWayRow {
  made?: PiNamedRef[]
  extracted?: PiNamedRef
  hauled: PiNamedRef[]
  evaluation: PiEvaluation | null
  economics: PiEconomics | null
}

export interface PiWays {
  product: PiNamedRef
  zone: PiZone
  cc_level: number
  variants: PiWayRow[]
  partial: PiWayRow[]
}

export interface PiMixedP2 {
  zone: PiZone
  cc_level: number
  evaluation: PiEvaluation
  economics: PiEconomics
}

export interface PiStorageSuggestion {
  interval_hours: number
  kind: 'covered' | 'add_storage' | 'trade' | 'higher_tier' | 'none'
  buffer_hours?: number | null
  storages?: number
  reaches_interval?: boolean
  removed_factories?: number
  output_share?: number
  chain?: string
  design?: PiDesign
}

export interface PiGrow {
  design: PiDesign
  evaluation: PiEvaluation
}

export interface PiDesignBase {
  planet_id?: number
  planet_type_id?: number
  radius_km?: number
  zone?: string
  cc_level?: number
}

// POST /api/pi/design/chain-plan (eve_trader/pi/chain_actions.py)
export interface PiChainPlanBody {
  product_type_id: number
  solar_system_id?: number
  characters?: Array<{ name?: string; character_id?: number; planets: number; cc_level: number }>
  cc_level?: number
  owner_tax_rate?: number
  allow_buy?: boolean
  target_per_hour?: number
}

export interface PiChainAssignment {
  character_key: string
  character: string
  cc_level: number
  planet_id: number | null
  planet_name: string
  planet_type_id: number | null
  planet_type: string | null
  chain: string
  product_type_id: number
  product_name: string
  is_extraction: boolean
  units_per_day: number
  layout_request: Record<string, unknown>
}

export interface PiChainStage {
  type_id: number
  name: string
  tier: number
  in_tree: boolean
  colonies: number
  made: number
  needed: number
  internal: number
  bought: number
  sold: number
  discarded: number
}

export interface PiChainPurchase {
  type_id: number
  name: string
  units_per_day: number
  cost_per_day: number
  reason_code: string
  reason: string
}

export interface PiChainPlanResult {
  status: 'optimal' | 'time_limit' | 'fallback' | 'infeasible'
  mode: 'target' | 'inputs'
  target_type_id: number
  target_name: string
  target_units_per_day: number
  max_target_units_per_day: number | null
  requested_units_per_day: number | null
  profit_per_day: number
  profit_per_slot: number | null
  used_slots: number
  slots: number
  free_slots: number
  characters: number
  assignments: PiChainAssignment[]
  stages: PiChainStage[]
  purchases: PiChainPurchase[]
  notes: string[]
  system: { solar_system_id?: number; name?: string; zone?: string } | null
  zone: string
  allow_buy: boolean
}

// ---- Production realized profit (docs/PRODUCTION_REALIZED_PROFIT_PLAN.md Phase 4)
// Shapes match eve_trader/api/routers/production_realized.py. Flags are copied
// through; the page does not recompute coverage, estimates, or profit.

export interface RealizedFlags {
  estimated: boolean
  price_missing: boolean
  assumed_me: boolean
  assumed_decryptor: boolean
  coverage: number | null
  tax_missing: boolean
  /** Sale before its wallet's journal: no tax or broker fee on record, none estimated. */
  fees_missing?: boolean
  detail_missing: boolean
  /** null on a job means the bonus is unknown, not absent. */
  no_structure_bonus: boolean | null
}

export interface CostStructureLine {
  key: string
  label: string
  amount: number
}

export interface RealizedPeriodInfo {
  start: string | null
  end: string | null
  since_t0: boolean
  days: number | null
}

export interface RealizedStatus {
  empty: boolean
  needs_rebuild: boolean
  sharing_changed: boolean
  stale: boolean
  hint: string | null
  cutover_t0: string | null
  archive_since: string | null
  last_recompute: string | null
  last_wallet_sync: string | null
  last_jobs_sync: string | null
  run_id: number | null
}

export interface RealizedDay {
  date: string
  revenue: number
  cost: number
  profit: number
}

export interface TradingRealizedSummary {
  period: RealizedPeriodInfo
  status: RealizedStatus
  revenue: number
  cost_of_goods_sold: number
  realized_profit: number
  margin: number | null
  coverage: number | null
  estimated: boolean
  units_sold: number
  sale_count: number
  price_missing: boolean
  tax_missing_sales: number
  fees_missing_sales?: number
  fees_missing_revenue?: number
  fees_missing_profit?: number
  cost_structure: CostStructureLine[]
  by_day: RealizedDay[]
  flags: RealizedFlags
  portfolio_average_margin?: number
  portfolio_daily_profit_volatility?: number | null
}

export interface RealizedHistoryRow {
  date: string
  total: number
  cumulative: number
  production?: number
  trading?: number
  doctrine?: number
  station_trading?: number
}

export interface RealizedHistory {
  bucket: 'day' | 'week'
  channels: string[]
  period: string
  rows: RealizedHistoryRow[]
}

export interface TradingRealizedItem {
  type_id: number
  type_name: string | null
  units_sold: number
  avg_buy_landed: number | null
  avg_net_sell: number | null
  profit: number
  margin: number | null
  coverage: number | null
  warnings: string[]
  flags: RealizedFlags
}

export interface TradingRealizedSale {
  sale_ref: string
  type_id: number
  type_name: string | null
  quantity: number
  revenue: number
  cost: number
  profit: number
  margin: number | null
  coverage: number
  sale_date: string | null
  gross: number
  sales_tax: number | null
  broker_fee: number
  location_id: number | null
  location_name: string | null
  net_price: number | null
  warnings: string[]
  flags: RealizedFlags
  source: string | null
}

export interface TradingRealizedLot {
  quantity: number
  origin: string
  layer_date: string | null
  location_id: number | null
  location_name: string | null
  unit_price: number | null
  freight: number
  fees: number
  unit_cost: number
}

export interface TradingRealizedItemList {
  period: RealizedPeriodInfo
  needs_rebuild: boolean
  rows: TradingRealizedItem[]
}

export interface TradingRealizedItemDetail {
  period: RealizedPeriodInfo
  needs_rebuild: boolean
  item: TradingRealizedItem
  sales: TradingRealizedSale[]
}

export interface TradingRealizedSaleDetail {
  sale: TradingRealizedSale
  lots: TradingRealizedLot[]
}

export interface TradingRealizedInventoryRow {
  type_id: number
  type_name: string | null
  pool: string
  quantity: number
  cost_per_unit: number | null
  total: number
  flags: RealizedFlags
}

export interface TradingRealizedWarning {
  type_id: number
  type_name: string | null
  message: string
}

export interface StationRealizedFeeDay {
  date: string | null
  broker_fee: number
  sales_tax: number | null
  total: number
  tax_missing_sales: number
}

export interface StationRealizedSummary {
  period: RealizedPeriodInfo
  status: RealizedStatus
  revenue: number
  cost_of_goods_sold: number
  realized_profit: number
  margin: number | null
  coverage: number | null
  estimated: boolean
  units_sold: number
  sale_count: number
  avg_buy: number | null
  avg_sell_net: number | null
  spread: number | null
  turnover_days: number | null
  price_missing: boolean
  tax_missing_sales: number
  fees_missing_sales?: number
  fees_missing_revenue?: number
  fees_missing_profit?: number
  freight_from_couriers?: number
  freight_configured?: number
  fees_by_day: StationRealizedFeeDay[]
  by_day: RealizedDay[]
  open_position_cost: number | null
  open_position_units: number | null
  flags: RealizedFlags
}

export interface StationRealizedItem {
  type_id: number
  type_name: string | null
  units_sold: number
  avg_buy: number | null
  avg_sell_net: number | null
  spread: number | null
  profit: number
  margin: number | null
  turnover_days: number | null
  coverage: number | null
  warnings: string[]
  flags: RealizedFlags
}

export interface StationRealizedSale {
  sale_ref: string
  type_id: number
  type_name: string | null
  quantity: number
  revenue: number
  cost: number
  profit: number
  margin: number | null
  coverage: number
  sale_date: string | null
  gross: number
  sales_tax: number | null
  broker_fee: number
  location_id: number | null
  location_name: string | null
  net_price: number | null
  warnings: string[]
  flags: RealizedFlags
  source: string | null
}

export interface StationRealizedLot {
  quantity: number
  origin: string
  layer_date: string | null
  location_id: number | null
  location_name: string | null
  unit_price: number | null
  freight: number
  fees: number
  unit_cost: number
}

export interface StationRealizedItemList {
  period: RealizedPeriodInfo
  needs_rebuild: boolean
  rows: StationRealizedItem[]
}

export interface StationRealizedItemDetail {
  period: RealizedPeriodInfo
  needs_rebuild: boolean
  item: StationRealizedItem
  sales: StationRealizedSale[]
}

export interface StationRealizedSaleDetail {
  sale: StationRealizedSale
  lots: StationRealizedLot[]
}

export interface StationRealizedPositionRow {
  type_id: number
  type_name: string | null
  quantity: number
  cost_per_unit: number | null
  total: number
  flags: RealizedFlags
}

export interface DoctrineOriginCost {
  kind: string
  location_id: number | null
  location_name: string | null
  cost: number
  quantity: number
}

export interface DoctrineRealizedSummary {
  period: RealizedPeriodInfo
  status: RealizedStatus
  contracts: number
  revenue: number
  cost_of_goods_sold: number
  realized_profit: number
  margin: number | null
  coverage: number | null
  estimated: boolean
  price_missing: boolean
  production_saving: number | null
  production_saving_coverage?: number | null
  freight_from_couriers?: number
  freight_configured?: number
  cost_by_origin: DoctrineOriginCost[]
  by_day: RealizedDay[]
  flags: RealizedFlags
}

export interface DoctrineRealizedFitting {
  fitting_id: string | null
  fitting_name: string | null
  contracts: number
  revenue: number
  cost: number
  profit: number
  produced_cost: number
  bought_cost: number
  avg_price: number | null
  avg_cost: number | null
  avg_profit: number | null
  produced_share: number | null
  bought_share: number | null
}

export interface DoctrineRealizedContract {
  sale_ref: string | null
  contract_id: number | null
  sale_date: string | null
  fitting_id: string | null
  fitting_name: string | null
  buyer_id: number | null
  buyer_name: string | null
  issuer_id: number | null
  issuer_name: string | null
  price: number | null
  revenue: number | null
  cost: number | null
  profit: number | null
  margin: number | null
  coverage: number | null
  warnings: string[]
  production_saving: number | null
  production_saving_coverage?: number | null
  before_archive: boolean
  flags: RealizedFlags
}

export interface DoctrineRealizedLine {
  type_id: number
  type_name: string | null
  quantity: number
  origin: string
  unit_cost: number | null
  cost: number
  origins: Record<string, number>
  chain: RealizedChainNode[]
}

export interface DoctrineRealizedContractDetail extends DoctrineRealizedContract {
  lines: DoctrineRealizedLine[]
  cost_by_origin: DoctrineOriginCost[]
}

export interface RealizedToolCard {
  tool: string
  profit: number | null
  revenue: number | null
  margin: number | null
  coverage: number | null
  estimated: boolean
  empty: boolean
  sales_count: number | null
  fees_missing_sales?: number
  fees_missing_revenue?: number
  link: string
}

export interface RealizedFreight {
  courier: number
  configured: number
}

export interface RealizedToolCards {
  rows: RealizedToolCard[]
  total: number | null
  fees_missing_sales?: number
  fees_missing_revenue?: number
  unreported_sales?: number | null
  unreported_revenue?: number | null
  unreported_profit?: number | null
  period: string
  freight: RealizedFreight | null
}

export interface AttentionItem {
  key: string
  text: string
  link: string
}

export interface PortfolioAttention {
  items: AttentionItem[]
}

export interface RealizedJobFeeLine {
  activity_id: number
  label: string | null
  jobs: number
  amount: number
}

/** Spent on jobs started in the period, apart from the cost of goods sold. */
export interface RealizedSpending {
  job_fees: RealizedJobFeeLine[]
  job_fees_total: number
  invention_total: number
  /** Balances as of the latest recompute. */
  produced_in_stock: number
  running_jobs: number
  in_running_jobs: number
}

export interface RealizedSummary {
  period: RealizedPeriodInfo
  status: RealizedStatus
  revenue: number
  cost_of_goods_sold: number
  realized_profit: number
  margin: number | null
  coverage: number | null
  estimated: boolean
  units_sold: number
  price_missing: boolean
  tax_missing_sales: number
  fees_missing_sales?: number
  fees_missing_revenue?: number
  fees_missing_profit?: number
  fees_without_sale: number
  fees_on_other_trading: number
  capital_in_bpos: number
  inventory_at_cost: number
  cancelled_job_losses: number
  failed_invention_losses: number
  manual_costs: number
  manual_revenues: number
  profit_including_manual: number
  cost_structure: CostStructureLine[]
  spending?: RealizedSpending | null
  by_day: RealizedDay[]
  balances_as_of_rebuild: string[]
  flags: RealizedFlags
  sold_through_doctrine?: { contracts: number; units: number; cost: number }
}

export interface RealizedProductRow {
  type_id: number
  type_name: string | null
  units_sold: number
  revenue: number
  cost: number
  cost_per_unit: number | null
  net_sell_per_unit: number | null
  profit: number
  margin: number | null
  coverage: number | null
  planned_cost_per_unit: number | null
  planned_coverage: number | null
  /** Realized minus planned cost per unit, over the units that have a planned value. */
  planned_difference_per_unit: number | null
  warnings: string[]
  flags: RealizedFlags
}

export interface RealizedProductList {
  period: RealizedPeriodInfo
  needs_rebuild: boolean
  rows: RealizedProductRow[]
}

export interface RealizedSaleRow {
  sale_ref: string
  type_id: number
  type_name: string | null
  quantity: number
  revenue: number
  cost: number
  profit: number
  coverage: number
  sale_date: string | null
  gross: number
  sales_tax: number | null
  broker_fee: number
  location_id: number | null
  net_price: number | null
  warnings: string[]
  cost_structure: CostStructureLine[]
  flags: RealizedFlags
  source: string | null
}

export interface RealizedProductDetail {
  period: RealizedPeriodInfo
  needs_rebuild: boolean
  product: RealizedProductRow
  sales: RealizedSaleRow[]
}

export interface RealizedChainNode {
  kind: string
  origin: string | null
  type_id: number | null
  type_name: string | null
  quantity: number | null
  unit: string | null
  unit_cost: number | null
  unit_price: number | null
  reference_price: number | null
  date: string | null
  end_date: string | null
  location_id: number | null
  freight: number | null
  freight_label: string | null
  freight_rate_per_m3: number | null
  source_ref: string | null
  job_id: number | null
  job_ref: string | null
  activity_id: number | null
  runs: number | null
  successful_runs: number | null
  state: string | null
  job_cost: number | null
  facility_id: number | null
  output_quantity: number | null
  cost_total: number | null
  share: number | null
  cost_share: number | null
  sale_ref: string | null
  source: string | null
  /** Reprocessing node: the ore the minerals came from. */
  input_type_id?: number | null
  input_type_name?: string | null
  input_quantity?: number | null
  tax?: number | null
  flags: RealizedFlags
  children: RealizedChainNode[]
}

export interface RealizedSaleChain {
  sale: RealizedSaleRow
  tree: RealizedChainNode
}

export interface RealizedJobRow {
  job_ref: string
  job_id: number
  owner_type: string
  owner_id: number
  owner_name: string | null
  facility_name: string | null
  /** Planner cost per unit frozen when the job was first seen; null when none was. */
  planned_unit_cost: number | null
  activity_id: number
  blueprint_type_id: number
  blueprint_name: string | null
  product_type_id: number | null
  product_name: string | null
  runs: number
  successful_runs: number | null
  start_date: string | null
  end_date: string | null
  status: string | null
  state: string
  job_cost: number
  input_cost: number
  unit_cost: number | null
  output_quantity: number
  output_quantity_left: number | null
  output_unit: string | null
  sold_share: number | null
  cost_per_bpc_run: number | null
  facility_id: number | null
  contract_input: boolean
  cost_structure: CostStructureLine[]
  flags: RealizedFlags
}

/** Jobs summed per (activity, output type), computed by the API. */
export interface RealizedJobGroup {
  activity_id: number
  type_id: number
  type_name: string | null
  output_unit: string | null
  jobs: number
  runs: number
  successful_runs: number
  running: number
  failed: number
  cancelled: number
  input_cost: number
  job_cost: number
  total_cost: number
  output_quantity: number
  unit_cost: number | null
  sold_share: number | null
  planned_unit_cost: number | null
  planned_difference_per_unit: number | null
  cost_per_bpc_run: number | null
  estimated: boolean
  assumed: boolean
}

export interface RealizedJobTotals {
  jobs: number
  input_cost: number
  job_cost: number
  total_cost: number
  failed: number
  cancelled: number
  running: number
}

export interface RealizedJobList {
  cutover_t0: string | null
  needs_rebuild: boolean
  rows: RealizedJobRow[]
  groups: RealizedJobGroup[]
  totals: RealizedJobTotals | null
}

export interface RealizedInventoryRow {
  type_id: number
  type_name: string | null
  unit: string
  quantity: number
  cost_per_unit: number | null
  total: number
  origin_mix: Record<string, number>
  esi_stock: number | null
  drift: number | null
  flags: RealizedFlags
}

export interface RealizedInventoryList {
  needs_rebuild: boolean
  rows: RealizedInventoryRow[]
}

export interface RealizedReprocessOutput {
  type_id: number
  type_name: string | null
  quantity: number
  unit_cost: number | null
}

export interface RealizedReprocessRow {
  ref: string
  kind: 'reprocess' | 'compress' | string
  type_id: number
  type_name: string | null
  quantity: number
  date: string | null
  detected_at: string | null
  tax: number
  cost: number
  cost_per_unit: number | null
  outputs: RealizedReprocessOutput[]
  flags: RealizedFlags
}

export interface RealizedReprocessList {
  needs_rebuild: boolean
  observed_since: string | null
  rows: RealizedReprocessRow[]
}

export interface RealizedWarningGroup {
  kind: string
  count: number
  items: Record<string, unknown>[]
}

export interface RealizedWarningList {
  needs_rebuild: boolean
  groups: RealizedWarningGroup[]
}

export interface RealizedOpeningRow {
  type_id: number
  type_name: string | null
  raw_quantity: number
  quantity: number
  reference_price: number | null
  unit_cost: number
  price_source: string
  /** How the T0 value was found: buy_home, buy_hub, build or forge_average. */
  valued_as: string | null
  override_unit_cost: number | null
  frozen_at: string | null
  flags: RealizedFlags
}

export interface RealizedOpeningList {
  cutover_t0: string | null
  needs_rebuild: boolean
  rows: RealizedOpeningRow[]
}

export interface RealizedLedgerEntry {
  entry_id: number
  entry_kind: string
  type_id: number | null
  type_name: string | null
  quantity: number | null
  amount: number
  entry_date: string | null
  note: string | null
  created_at: string | null
}

export interface RealizedLedgerEntryList {
  rows: RealizedLedgerEntry[]
}

export interface RealizedArchiveOwner {
  owner_type: string
  owner_id: number
  /** Character or corporation name; null when it could not be resolved. */
  owner_name: string | null
  shared: Record<string, boolean>
  last_sync: Record<string, string | null>
  gaps: Record<string, number>
  hidden_kinds: string[]
}

export interface RealizedArchiveStatus {
  rows: RealizedArchiveOwner[]
}

export interface FreightReapplyResult {
  dry_run: boolean
  would_update?: number
  updated?: number
  freight_rate_per_m3: number
  freight_label: string
  rebuild_required?: boolean
}

export interface RealizedCourierContract {
  contract_id: number
  issued: string | null
  volume_m3: number
  reward: number
  collateral: number
}

export interface RealizedCourierShipment {
  shipment_ref: string
  contract_ids: number[]
  issued: string | null
  start_location_id: number
  end_location_id: number
  volume_m3: number
  reward: number
  isk_per_m3: number | null
  collateral: number
  booked_freight: number
  before_cutover_freight: number
  gap: number
  couriers: RealizedCourierContract[]
}

export interface RealizedRewardWithoutCourier {
  contract_id: number | null
  date: string | null
  amount: number
  label: string
}

export interface RealizedFailedCourier {
  contract_id: number
  issued: string | null
  collateral: number
  volume_m3: number | null
  reward: number
}

export interface RealizedCourierComparison {
  home_location_id: number | null
  configured_rate_per_m3: number
  needs_rebuild: boolean
  shipments: RealizedCourierShipment[]
  rewards_without_courier: RealizedRewardWithoutCourier[]
  failed: RealizedFailedCourier[]
}

export interface HiddenArchiveCount {
  owner_type: string
  owner_id: number
  kind: string
  count: number
}

export interface HiddenArchiveDeleted {
  owner_type: string
  owner_id: number
  kind: string
  deleted: number
}

// ------------------------------------------------------------ asset manager
// docs/ASSET_MANAGER_PLAN.md - eve_trader/asset_manager/*.
export type AssetSource = 'esi' | 'manual' | 'listed' | 'contract' | 'in_production'
export type AssetGroupBy = 'none' | 'type' | 'type_location'

export interface AssetWantedBy {
  tool: string
  label: string
  quantity: number | null
}

export interface AssetRow {
  key: string
  type_id: number
  type_name: string
  group_id: number | null
  group_name: string | null
  category_id: number | null
  category_name: string | null
  quantity: number
  volume: number | null
  value: number | null
  unit_price: number | null
  unpriced: number
  stacks: number
  owners: string[]
  sources: AssetSource[]
  badges: string[]
  wanted_by?: AssetWantedBy[]
  location_count?: number
  // type_location and item rows
  location_id?: number | null
  location_name?: string | null
  location_kind?: string | null
  location_status?: string | null
  solar_system_id?: number | null
  solar_system_name?: string | null
  security?: number | null
  region_id?: number | null
  region_name?: string | null
  // item rows (group_by = none)
  source?: AssetSource
  owner_type?: string
  owner_id?: number
  owner_name?: string | null
  item_id?: number | null
  item_name?: string | null
  flag?: string | null
  hangar?: string | null
  container_path?: string[]
  parent_item_id?: number | null
  is_singleton?: boolean
  stock?: boolean
  me?: number | null
  te?: number | null
  runs?: number | null
  unit_volume?: number | null
  job_end?: string | null
}

export interface AssetTotals {
  stacks: number
  quantity: number
  volume: number
  value: number
  unpriced: number
  types: number
  locations: number
  owners: number
}

export interface AssetFacetOption {
  id?: number
  key?: string
  name: string | null
  count: number
  owner_type?: string
  region_id?: number | null
  solar_system_id?: number | null
  category_id?: number | null
  security?: number | null
  kind?: string | null
}

export interface AssetFacets {
  owners: AssetFacetOption[]
  regions: AssetFacetOption[]
  systems: AssetFacetOption[]
  locations: AssetFacetOption[]
  categories: AssetFacetOption[]
  groups: AssetFacetOption[]
  sources: AssetSource[]
  badges: string[]
}

export interface AssetItemsResult {
  rows: AssetRow[]
  total_rows: number
  page: number
  page_size: number
  totals: AssetTotals
  facets: AssetFacets
  manual_stock_visible: boolean
  shared: boolean
}

export interface AssetQuery {
  q?: string
  owners?: string[]
  region_id?: number | null
  system_id?: number | null
  location_id?: number | null
  hangar?: string | null
  container_item_id?: number | null
  category_ids?: number[]
  group_ids?: number[]
  type_ids?: number[]
  sources?: string[]
  hide_badges?: string[]
  stock_only?: boolean
  group_by?: AssetGroupBy
  sort?: string
  desc?: boolean
  page?: number
  page_size?: number
}

export interface AssetTreeNode {
  key: string
  label: string
  kind: 'region' | 'system' | 'location' | 'owner' | 'hangar' | 'ship' | 'container' | 'item' | 'source'
  quantity: number | null
  value: number | null
  volume: number | null
  unpriced: number
  stacks: number
  children: AssetTreeNode[]
  region_id?: number | null
  solar_system_id?: number | null
  security?: number | null
  location_id?: number | null
  location_kind?: string | null
  owners?: string[]
  sources?: string[]
  named?: boolean
  item_id?: number | null
  type_id?: number
  owner_type?: string
  owner_id?: number
  owner_name?: string | null
  badges?: string[]
  section?: string | null
}

export interface AssetFreshnessKind {
  last_success_at: string | null
  last_attempt_at: string | null
  last_error: string | null
}

export interface AssetFreshness {
  owners: { owner_type: string; owner_id: number; owner_name: string; kinds: Record<string, AssetFreshnessKind> }[]
  oldest_success: Record<string, string | null>
}

export interface AssetDoctrineMatch {
  fitting_id: string
  fitting_name: string
  variant_label: string | null
  doctrine_name: string
  score: number
  matches: boolean
  missing: { type_id: number; type_name: string; quantity: number }[]
}

export interface AssetShip {
  ship: AssetRow
  sections: { label: string; items: AssetRow[] }[]
  eft: string
  contents_value: number
  total_value: number
  doctrine_visible: boolean
  doctrine_matches: AssetDoctrineMatch[]
}

export interface AssetTypeDetail {
  type_id: number
  type_name: string
  group_name: string | null
  category_name: string | null
  unit_price: number | null
  totals: AssetTotals
  places: AssetRow[]
  stacks: AssetRow[]
  wanted_by: AssetWantedBy[]
  price_history: { region_id: number; points: { date: string; avg_price: number; volume: number }[] }
}

export interface AssetSavedView {
  id: number
  name: string
  query: AssetQuery
  updated_at: string
  error: string | null
}

export interface AssetHistoryRow {
  type_id: number
  type_name: string
  location_id: number | null
  location_name: string | null
  location_status?: string | null
  solar_system_name: string | null
  before: number
  after: number
  delta: number
  value_delta: number | null
  owner_type?: string
  owner_id?: number
}

export interface AssetHistory {
  dates: string[]
  from_date: string | null
  to_date: string | null
  rows: AssetHistoryRow[]
  total_rows?: number
  arrived_value?: number
  left_value?: number
}

export interface AssetInsights {
  home_location_id: number | null
  haul_cost_per_m3: number
  min_value: number
  consolidation: {
    type_id: number; type_name: string; category_name: string | null; quantity: number
    outside_quantity: number; outside_volume: number; outside_value: number
    unit_price: number | null; location_count: number; freight_cost: number
  }[]
  forgotten: {
    type_id: number; type_name: string; location_id: number | null; location_name: string | null
    location_status?: string | null
    solar_system_name: string | null; region_name: string | null; quantity: number; value: number
    volume: number; owners: string[]
  }[]
  asset_safety: {
    owner_name: string | null; location_id: number | null; location_name: string | null
    location_status?: string | null
    solar_system_name: string | null; region_name: string | null; stacks: number; value: number
    unpriced: number; volume: number
  }[]
}

export interface LocationReportUnresolved {
  location_id: number
  kind: string
  state: string
  sources: string[]
  reachable_by_bulk_resolve: boolean
  only_planetary_goods?: boolean
}

export interface LocationReportSource {
  ids: number
  structures: number
  offices: number
  containers: number
  unresolved: number
  covered_by_bulk_resolve: boolean
}

export interface LocationReport {
  totals: { ids: number; by_kind: Record<string, number> }
  structures: Record<'resolved' | 'manual' | 'failed' | 'never_attempted', number>
  by_source: Record<string, LocationReportSource>
  unresolved: LocationReportUnresolved[]
  unresolved_total: number
  capable_characters: number
  estimated_esi_calls_per_sync: number
  offices_resolved_through_parent: number
  containers_resolved_through_parent: number
  bulk_resolve_candidates: number
  registry_status: Record<string, number>
  unresolved_planetary_goods_only: number
  suggested_characters: { character_id: number; character_name: string; structures: number }[]
}

// Per-category structure type and ME rigs (Logistics page).
export type FacilitySource = 'set' | 'sheet' | 'name' | 'global'
// A time-efficiency rig tier follows the ME tier unless one is set.
export type TeFacilitySource = 'set' | 'global' | 'same as ME'

export interface CategoryFacilityUpdate {
  category: string
  structure_type: string | null
  rig_tier_basic: string | null
  rig_tier_advanced: string | null
  // Time-efficiency rig tiers; null/absent = same tier as the ME rig.
  te_rig_tier_basic?: string | null
  te_rig_tier_advanced?: string | null
  // Facility tax override as a fraction (0.0025 = 0.25%); null = last observed, then Settings.
  facility_tax_rate: number | null
}

// Where the facility tax in use comes from: the override saved here, the rate
// last observed on the tenant's own jobs at the category's structure, or the
// Settings page fallback.
export type FacilityTaxSource = 'override' | 'observed' | 'settings'

export interface FacilityTaxObservation {
  rate: number
  observed_at: string
  age_days: number
  jobs: number
}

export interface CategoryFacilityTax {
  saved: number | null
  // Shown even while an override wins.
  observed: FacilityTaxObservation | null
  effective: number
  source: FacilityTaxSource
  settings_rate: number
}

// State of the tenant's rig sheet (Production settings link); what the planners read is the last good fetch.
export interface RigSheetStatus {
  configured: boolean
  fetched_at: string | null
  age_hours: number | null
  system_count: number
  duplicates: string[]
  error: string | null
  error_at: string | null
  // Only on the reload response: whether this fetch succeeded.
  ok?: boolean
}

export interface CategoryFacilityRow {
  category: string
  profile: string
  location_id: number | null
  structure_name: string | null
  security: number | null
  // Ship categories have a separate rig for Tech II/III hulls.
  split_by_tech: boolean
  saved: Omit<CategoryFacilityUpdate, 'category'>
  from_name: { rig_tier_basic: string | null; rig_tier_advanced: string | null }
  // What the rig sheet states for the category structure's system (null = no value).
  from_sheet?: { rig_tier_basic: string | null; rig_tier_advanced: string | null }
  tax: CategoryFacilityTax
  effective: {
    structure_type: string
    structure_source: FacilitySource
    rig_tier_basic: string
    rig_source_basic: FacilitySource
    rig_tier_advanced: string | null
    rig_source_advanced: FacilitySource | null
    te_rig_tier_basic?: string
    te_rig_source_basic?: TeFacilitySource
    te_rig_tier_advanced?: string | null
    te_rig_source_advanced?: TeFacilitySource | null
    security_multiplier: number
    te_security_multiplier?: number
  }
}

export interface CategoryFacilities {
  categories: CategoryFacilityRow[]
  structure_types: string[]
  rig_tiers: string[]
  rig_sheet?: RigSheetStatus
}

// ------------------------------------------- Import tab (import_planner.py)
export interface ImportPlanLine {
  type_id: number
  item: string
  category: string
  hub_region_id: number | null
  hub_name: string
  units: number
  portions: number
  cost: number
  avg_unit_cost: number
  max_unit_cost: number
  max_hub_price: number
  units_within_cap: number
  listed_units: number | null
  volume_m3: number
  net_value: number
  profit: number
  margin: number | null
  profit_per_m3: number | null
  breakeven_buy_price: number | null
  price_cap: number | null
}

export interface ImportPlanMineral {
  type_id: number
  name: string
  quantity: number
  unit_value: number | null
  value: number | null
  home_listed: number | null
  exceeds_listed: boolean
}

export interface ImportPlan {
  lines: ImportPlanLine[]
  minerals: ImportPlanMineral[]
  budget_isk: number | null
  volume_limit_m3: number | null
  total_cost: number
  total_volume_m3: number
  total_mineral_value: number | null
  total_net_value: number
  total_profit: number
  margin: number | null
  limited_by: 'budget' | 'volume' | 'supply'
  candidates: number
  profitable_candidates: number
  home_listed_known: boolean
}

export interface ImportPlanRequest {
  budget_isk: number | null
  volume_m3: number | null
}

// GET /api/<tool>/esi/kind-sync-times: one row per ESI data kind the tool
// consumes, newest data state over the owners sharing it with the tool.
export interface EsiKindSyncTime {
  key: string
  label: string
  synced_at: string | null
  shared_owners: number
  failing_owners: number
}

export interface EsiKindSyncTimes {
  kinds: EsiKindSyncTime[]
}
