# Caching patterns

> Moved out of CLAUDE.md on 2026-11-20 to keep that file small. Section names are
> unchanged, so a code comment citing `CLAUDE.md "<section>"` finds its section
> here (CLAUDE.md lists which file holds which section). "This file", "above"
> and "below" in the text may refer to CLAUDE.md or another file in `docs/claude/`.

## Caching pattern

The shared idea everywhere that caches an expensive call: a plain
`time.time()`-based TTL, no external caching library - but it's grown three
slightly different shapes as new needs came up, not one uniform pattern:
- `esi_client.py`'s `ESIClient` uses **class-level** attributes
  (`_adjusted_prices_cache`/`_adjusted_prices_cache_at`, etc, `clear_price_caches()`
  to reset for tests) - deliberately class-wide, not per-instance, since a
  fresh `ESIClient()` is constructed per call/request elsewhere in this
  codebase, so an instance-level cache would never actually hit.
- `goonmetrics_client.py`'s `current_prices` uses **module-level dicts**
  (`_prices_cache`/`_prices_cache_at`, keyed by market) plus a **per-market**
  lock (`_prices_locks`) - narrower than a single shared lock so concurrent
  requests for two different markets don't serialize behind one one lock held
  for the whole (multi-second) fetch.
- `discover_build_candidates` (`production/engine.py`) uses a module-level
  value (`_discover_cache`/`_discover_cache_at`) behind **one single lock**
  covering the whole cached computation, plus explicit invalidation
  (`invalidate_discover_cache()`) from every action that actually changes its
  result set (Settings save, stock target add/remove, decryptor change, SDE
  refresh) -   TTL alone would let a just-changed Setting serve stale results
 for the rest of the TTL window, a real correctness problem, not just a
 performance one.
- `production/engine.py`'s market-velocity estimate (`_w2_market_velocity`)
  keeps a small dict (cap 8, other days dropped on insert) behind a lock that
  guards only the dict, plus one lock per key, so a slow network call blocks
  only callers with the same key; a failed estimate is never cached.
- `production/reaction_capacity.py`'s solution cache (`_solve_shared`) is keyed
  by the **full content** of the solver's input, so it needs neither TTL nor
  invalidation and is safe across tenants (cap 8, same two-level locking as
  above; callers get a copy; failed or time-limited results are not kept).
- Per-id SDE lookups (`get_sde_type`, `get_type_materials`, and the recipe
 getters `get_blueprint_for_product` / `get_blueprint_materials` /
 `get_blueprint_time` / `find_invention_recipe_candidates_by_product_type_id`)
 are an `lru_cache` over a plain-dict **sidecar** that bulk loaders fill
 (`lru_cache` has no setter); `cache_clear` is overridden to wipe both, and
 `replace_sde_data` calls it. Tables are global (no tenant_id), so the
 sidecars are shared by every tenant. Two ways to fill the recipe sidecars,
 both in `storage.py`: `prefetch_recipes(ids)` (planner entry points: the
 structural material closure calls it once per BFS level; caches absence
 only for the ids asked for, so a row inserted later is still found) and
 `load_recipe_index()` (every recipe, blueprint skill
 and invention outcome in six queries; `get_blueprint_skills` and
 `get_invention_recipe` answer from it too; sets
 `_recipe_index_complete`, after which an unknown key is answered
 "no recipe" without a query; loaded under one lock, reset by any
 `cache_clear`; readers read the flag *before* the dict). A new bulk
 loader that races an SDE apply must compare `_recipe_generation`. Only
 `warm_sde_caches()` sets the complete flag: it runs at server start in a
 daemon thread (`api/app.py` `_warm_sde_caches`, same
 `PYTEST_CURRENT_TEST` guard as the Asset Manager warm-up; failures are
 logged, startup never waits) under `DEFAULT_TENANT_ID`, and adds the type
 and category rows the recipes mention (~+18 MB RSS, ~0.2 s on a 53k-type SDE). Tests
 never call it, so tests that insert SDE rows by hand after an earlier
 lookup keep working.

- **Order books** (`ESIClient.region_orders_raw`, `structure_orders_raw`) are
  kept until ESI's own `Expires` (about 5 minutes; at least 30 s, at most
  10 minutes), because until then ESI answers with the same data. An expired
  *structure* book is still served for up to 5 more minutes while one
  background thread reads the new one, so a quoted C-J price can be about
  10 minutes old. A caller that compares the tenant's own orders with the book
  (undercut checks) passes `allow_stale=False`. A 403 is remembered per
  character for 5 minutes. Expired region books are dropped once a minute.
  With `max_wait` a caller gives up on a missing book after that many seconds
  (`ESIBookSlow`); the read goes on in the background and the next caller gets
  the book. ESI has no type filter for a structure, so even one price needs all
  54 pages. `production/pricing.limited_book_wait()` (8 s, user decision
  2026-12-22) uses it for Build/asset plan refresh, Doctrine overview, shopping
  list and Unlisted Stock: they take Goonmetrics' quotes for that run and set
  `home_book_slow`, which the pages show. It is opt-in on purpose. Values that are
  stored for good (ledger, dynamic targets, wealth) and undercut checks wait
  for the real book, and a plan with substitute prices is not used for frozen
  ledger costs (`peek_cached_unit_build_cost`).
  Reads slower than 5 s and retried ESI errors are logged as
  `ESI slow read` / `ESI HTTP <status>`, at most once a minute per route,
  without ids.
- **Live-read Jita quotes** (`production/jita_price_cache.remember_live_prices`):
  a type outside the shared snapshot is read live once and remembered for an
  hour, for every tenant. The snapshot wins; a type without a quote is not
  remembered, because a failed read looks the same.

**One query per item is the usual reason a list gets slow.** Production's
planners, `market_status`, `stock_value`, the listing shortfall (Sorting) and
`market_restock` run inside `engine.planner_reads()`: a memo for one run, never
a TTL cache. Stock is prefetched for the known types; own and manual listings,
manual stock per location, blueprint copies and running inventions are read as
one whole-table `GROUP BY` on first use (`_PlannerReads.total`). A new per-type
reader in these loops goes through that scope and needs a test that it returns
the same figure as the single-id reader (`tests/test_planner_reads.py`). A page
that needs the status of every doctrine calls `engine.doctrine_statuses`, which
reads assets, contracts and prices once for all of them.

Each shape exists for a reason specific to its own caller (see above) - when
adding a new cache, match whichever of these three actually fits your
situation (per-instance-never-hits -> class-level; multiple independent
cache keys -> per-key lock; one whole-computation cache that must never
serve stale-after-a-write results -> single lock + explicit invalidation)
rather than assuming there's one canonical "the" pattern to copy.
