import { useCallback, useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  Card, Title, Text, Stack, Button, Group, Select, SimpleGrid, ActionIcon, UnstyledButton, NumberInput, SegmentedControl,
} from '@mantine/core'
import { modals } from '@mantine/modals'
import { IconX } from '@tabler/icons-react'
import type { ColumnDef } from '@tanstack/react-table'

import { productionApi } from '../../api/client'
import type { CategoryFacilityUpdate, DistributionRow, LogisticsRow, LogisticsScope, MarketRestockRow } from '../../api/types'
import { DataTable } from '../../components/DataTable'
import { HintCard } from '../../components/HintCard'
import { StructureIdField } from '../../components/StructureIdField'
import { useAction } from '../../hooks/useAction'
import { qty, volume } from '../../format'
import { CategoryFacilityFields } from './CategoryFacilityFields'
import { RigSheetCard } from './RigSheetCard'
import { StalePlanAlert } from './StalePlanAlert'

const SCOPE_KEY = 'production-logistics-scope'

const SCOPE_OPTIONS = [
  { label: 'Full build list', value: 'build_list' },
  { label: 'Ready now (Asset-Optimized)', value: 'asset_ready' },
]

function readScope(): LogisticsScope {
  try {
    if (localStorage.getItem(SCOPE_KEY) === 'asset_ready') return 'asset_ready'
  } catch {
    // Private mode can throw. The page still opens on the full build list.
  }
  return 'build_list'
}

function writeScope(value: LogisticsScope) {
  try {
    localStorage.setItem(SCOPE_KEY, value)
  } catch {
    // Remembering the scope is optional.
  }
}

export default function Logistics() {
  const { data: categories, isLoading: categoriesLoading } = useQuery({ queryKey: ['production', 'job-categories'], queryFn: productionApi.jobCategories })
  const { data: locations, isLoading: locationsLoading } = useQuery({ queryKey: ['production', 'category-locations'], queryFn: productionApi.categoryLocations })
  const { data: locationOptions } = useQuery({ queryKey: ['production', 'category-location-options'], queryFn: productionApi.categoryLocationOptions })
  const { data: costIndexOverrides } = useQuery({ queryKey: ['production', 'category-cost-index-overrides'], queryFn: productionApi.categoryCostIndexOverrides })
  const { data: structureNames } = useQuery({ queryKey: ['production', 'structure-names'], queryFn: productionApi.structureNames })
  const { data: structureSystemIds } = useQuery({ queryKey: ['production', 'structure-system-ids'], queryFn: productionApi.structureSystemIds })
  const { data: facilities } = useQuery({ queryKey: ['production', 'category-facilities'], queryFn: productionApi.categoryFacilities })
  const [scope, setScope] = useState<LogisticsScope>(readScope)
  const changeScope = (value: string) => {
    const next = value === 'asset_ready' ? 'asset_ready' : 'build_list'
    setScope(next)
    writeScope(next)
  }
  const { data: status, isError, refetch: refetchStatus } = useQuery({
    queryKey: ['production', 'logistics', 'status', scope], queryFn: () => productionApi.logisticsStatus(scope), retry: false,
  })
  const rows = status?.rows
  const { data: distribution } = useQuery({
    queryKey: ['production', 'logistics', 'distribution', scope],
    queryFn: () => productionApi.distributionRecommendations(scope), retry: false,
  })
  const distributionRows = distribution?.rows
  const { data: assetPlan } = useQuery({
    queryKey: ['production', 'asset-plan'], queryFn: productionApi.assetPlan, enabled: scope === 'asset_ready',
  })
  const { data: restockRows, isError: restockError } = useQuery({
    queryKey: ['production', 'logistics', 'market-restock'], queryFn: productionApi.marketRestock, retry: false,
  })
  const { data: inventionLogistics } = useQuery({
    queryKey: ['production', 'logistics', 'invention'], queryFn: productionApi.inventionLogistics, retry: false,
  })
  const inventionRows = inventionLogistics?.rows
  const { data: settings } = useQuery({ queryKey: ['production', 'settings'], queryFn: productionApi.settings })

  const [sourceDraft, setSourceDraft] = useState<number | null>(null)
  const [inventionDraft, setInventionDraft] = useState<number | null>(null)
  useEffect(() => {
    if (!settings) return
    setSourceDraft(settings.distribution_source_location_id ?? null)
    setInventionDraft(settings.invention_location_id ?? null)
  }, [settings])

  const saveDistributionSource = useAction('Distribution Source Saved', async () => {
    if (!settings) return
    const locationId = sourceDraft
    const result = await productionApi.updateSettings({
      distribution_source_location_id: locationId,
    })
    // Same best-effort resolve-after-save pattern as saveLocation below
    // (GitHub issue #21 - this used to never be called at all for the
    // distribution source/home station, so its name never showed up no
    // matter how many times a *category* location got resolved).
    if (locationId != null) {
      try {
        await productionApi.resolveStructureName(locationId)
      } catch {
        // best-effort - the source save above already succeeded
      }
    }
    return result
  }, [['production', 'settings'], ['production', 'logistics', 'distribution'], ['production', 'structure-names']])

  const saveInventionLocation = useAction('Invention Station Saved', async () => {
    if (!settings) return
    const locationId = inventionDraft
    const result = await productionApi.updateSettings({ invention_location_id: locationId })
    if (locationId != null) {
      try {
        await productionApi.resolveStructureName(locationId)
      } catch {
        // best-effort - the invention station save above already succeeded
      }
    }
    return result
  }, [['production', 'settings'], ['production', 'logistics', 'invention'], ['production', 'structure-names']])

  const [draft, setDraft] = useState<Record<string, string>>({})
  // Only fills in categories *missing* from draft (a first load, or a newly
  // appeared category) - never overwrites an entry already there. Confirmed
  // real bug: this used to unconditionally replace the *whole* draft object
  // from `locations` on every change - since saveLocation/clearLocation both
  // invalidate the shared `category-locations` query, saving category A's
  // structure ID refetched `locations` and silently wiped whatever the user
  // had mid-typed (not yet saved) into category B's field, with no warning.
  useEffect(() => {
    if (!locations) return
    setDraft((d) => {
      const next = { ...d }
      for (const [cat, val] of Object.entries(locations)) {
        if (!(cat in next)) next[cat] = String(val)
      }
      return next
    })
  }, [locations])

  const saveLocation = useAction('Structure Saved', async (args: { category: string; locationId: number }) => {
    const result = await productionApi.setCategoryLocation(args.category, args.locationId)
    try {
      await productionApi.resolveStructureName(args.locationId)
    } catch {
      // Confirmed real bug: the location assignment above already succeeded
      // and persisted - a name-resolution failure (e.g. "No Production
      // character shared yet") is a separate, best-effort step (the name
      // has its own manual "resolve" retry link once savedId is set) and
      // must not make this whole action report as a failure when the actual
      // save it was for went through fine.
    }
    return result
  }, [
    ['production', 'category-locations'], ['production', 'logistics'], ['production', 'structure-names'],
    ['production', 'category-location-options'],
  ])
  // Which category's Save/Remove button triggered the in-flight mutation -
  // saveLocation/clearLocation are each a single shared mutation instance
  // reused across every category's row (mapped below), so `.isPending` alone
  // can't tell them apart. Confirmed real bug: clicking Save for one category
  // put *every* category's Save button into the loading/disabled state for
  // the duration of that one request.
  const [pendingCategory, setPendingCategory] = useState<string | null>(null)
  const clearLocation = useAction('Structure Removed', productionApi.clearCategoryLocation, [
    ['production', 'category-locations'], ['production', 'logistics'],
  ])
  const resolveName = useAction('Name Resolved', (locationId: number) =>
    productionApi.resolveStructureName(locationId, true), [
    ['production', 'structure-names'], ['production', 'structure-system-ids'],
  ])

  // Per-category ISK job-cost-index override (confirmed with the user
  // 2026-09-16) - finer-grained than the flat reaction/component/
  // manufacturing fields on the Settings page, see engine.py's
  // _job_cost_rate for the priority this slots into. Stored/displayed as a
  // percentage in the UI, same convention as the Settings page's own cost
  // index override fields - persisted as a fraction (value/100).
  const [overrideDraft, setOverrideDraft] = useState<Record<string, string>>({})
  useEffect(() => {
    if (!costIndexOverrides) return
    setOverrideDraft((d) => {
      const next = { ...d }
      for (const [cat, val] of Object.entries(costIndexOverrides)) {
        if (!(cat in next)) next[cat] = String(val * 100)
      }
      return next
    })
  }, [costIndexOverrides])

  const saveCostIndexOverride = useAction('Cost Index Override Saved',
    (args: { category: string; value: number }) => productionApi.setCategoryCostIndexOverride(args.category, args.value), [
    ['production', 'category-cost-index-overrides'],
  ])
  const [pendingOverrideCategory, setPendingOverrideCategory] = useState<string | null>(null)
  const clearCostIndexOverride = useAction('Cost Index Override Removed', productionApi.clearCategoryCostIndexOverride, [
    ['production', 'category-cost-index-overrides'],
  ])

  const facilityByCategory = useMemo(
    () => new Map((facilities?.categories ?? []).map((row) => [row.category, row])),
    [facilities],
  )
  const [pendingFacilityCategory, setPendingFacilityCategory] = useState<string | null>(null)
  const saveFacility = useAction('Structure Rigs Saved', (update: CategoryFacilityUpdate) =>
    productionApi.setCategoryFacility(update), [
    ['production', 'category-facilities'], ['production', 'logistics'],
  ])

  const reloadRigSheet = useAction('Rig Sheet Reloaded', productionApi.reloadRigSheet, [
    ['production', 'category-facilities'], ['production', 'logistics'],
  ])
  const reloadRigSheetNow = useCallback(() => reloadRigSheet.mutate(), [reloadRigSheet.mutate])  // eslint-disable-line react-hooks/exhaustive-deps

  const grouped = useMemo(() => {
    const map = new Map<string, LogisticsRow[]>()
    for (const r of rows ?? []) {
      if (!map.has(r.category)) map.set(r.category, [])
      map.get(r.category)!.push(r)
    }
    return map
  }, [rows])

  const columns = useMemo<ColumnDef<LogisticsRow, any>[]>(() => [
    { header: 'Item', accessorKey: 'type_name', size: 240, meta: { copyable: true } },
    { header: 'Needed', accessorKey: 'needed', size: 110, cell: (i) => qty(i.getValue()) },
    { header: 'Available on Site', accessorKey: 'available', size: 140, cell: (i) => qty(i.getValue()) },
    {
      header: 'Missing', accessorKey: 'missing', size: 100, meta: { exportRole: 'qty' },
      cell: (i) => <Text c={i.getValue() > 0 ? 'warn' : 'accent'} fw={i.getValue() > 0 ? 600 : 400}>{qty(i.getValue())}</Text>,
    },
    { header: 'Volume', accessorKey: 'volume_m3', size: 100, cell: (i) => volume(i.getValue()) },
    {
      // One or more stops, in the order to move them: the warehouse, then
      // other category stations' surplus (largest first), then this
      // category's former stations, then any other place that holds the
      // item (another category's former station, an unassigned structure
      // or office, largest first). Each line is the quantity to take
      // there, and later rows of the same item already see what earlier
      // rows claimed.
      header: 'Pull From', id: 'pull_from', size: 240,
      accessorFn: (row) => (row.pull_from ?? []).map((stop) => {
        const name = structureNames?.[String(stop.location_id)] ?? stop.location_id
        return `${name} (${qty(stop.quantity)})`
      }).join(', '),
      cell: (i) => {
        const stops = i.row.original.pull_from ?? []
        if (stops.length === 0) return '–'
        return (
          <Stack gap={0}>
            {stops.map((stop) => {
              const name = structureNames?.[String(stop.location_id)] ?? stop.location_id
              return <Text key={stop.location_id} size="sm">{name} ({qty(stop.quantity)})</Text>
            })}
          </Stack>
        )
      },
    },
  ], [structureNames])

  const distributionColumns = useMemo<ColumnDef<DistributionRow, any>[]>(() => [
    { header: 'Item', accessorKey: 'type_name', size: 220, meta: { copyable: true } },
    {
      header: 'From', accessorKey: 'from_location_id', size: 200,
      cell: (i) => structureNames?.[String(i.getValue())] ?? i.getValue(),
    },
    { header: 'To Category', accessorKey: 'to_category', size: 160 },
    {
      header: 'To', accessorKey: 'to_location_id', size: 200,
      cell: (i) => structureNames?.[String(i.getValue())] ?? i.getValue(),
    },
    { header: 'Quantity', accessorKey: 'quantity', size: 110, cell: (i) => qty(i.getValue()) },
    { header: 'Volume', accessorKey: 'volume_m3', size: 100, cell: (i) => volume(i.getValue()) },
  ], [structureNames])

  const restockColumns = useMemo<ColumnDef<MarketRestockRow, any>[]>(() => [
    { header: 'Item', accessorKey: 'type_name', size: 220, meta: { copyable: true } },
    { header: 'Quantity', accessorKey: 'quantity', size: 110, meta: { exportRole: 'qty' }, cell: (i) => qty(i.getValue()) },
    { header: 'Volume', accessorKey: 'volume_m3', size: 100, cell: (i) => volume(i.getValue()) },
    { header: 'C-J Target', accessorKey: 'home_target', size: 110, cell: (i) => qty(i.getValue()) },
    { header: 'Listed', accessorKey: 'home_listed', size: 100, cell: (i) => qty(i.getValue()) },
    { header: 'In C-J, Unlisted', accessorKey: 'home_unlisted', size: 130, cell: (i) => qty(i.getValue()) },
    { header: 'C-J Short', accessorKey: 'home_short', size: 110, cell: (i) => qty(i.getValue()) },
  ], [])

  const restockBySource = useMemo(() => {
    const map = new Map<number, MarketRestockRow[]>()
    for (const r of restockRows ?? []) {
      if (!map.has(r.from_location_id)) map.set(r.from_location_id, [])
      map.get(r.from_location_id)!.push(r)
    }
    return map
  }, [restockRows])

  const distributionTotalVolume = useMemo(
    () => (distributionRows ?? []).reduce((sum, r) => sum + r.volume_m3, 0),
    [distributionRows],
  )

  return (
    <Stack>
      <RigSheetCard status={facilities?.rig_sheet} reloading={reloadRigSheet.isPending} onReload={reloadRigSheetNow} />
      <Card withBorder>
        <Title order={4} mb="xs">Structure per Category</Title>
        <Text size="xs" c="dimmed" mb="sm">
          Structure/location ID per job category (only the ID matters, not the system prefix in the name, which can
          change). Leave empty for categories you don't want to track. The name resolves automatically after saving,
          using a character with docking rights/access to the structure. Cost index override, if set, is
          the highest-priority ISK job-cost-index source for that category - it beats even this structure's own
          live system index and the flat Settings-page overrides, so use it when you need a category's rate to
          differ from what its assigned system would otherwise give it. Leave blank to use the live system index.
          ME rig and structure type: "Auto" reads the rig tier from the structure name (e.g. "T2 Adv L T1 Basic L"),
          else uses the Settings page. The rig bonus scales with the security of the structure's system.
        </Text>
        <SimpleGrid cols={{ base: 1, xs: 2, sm: 3 }}>
          {(categories ?? []).map((cat) => {
            const savedId = locations?.[cat]
            const resolvedName = savedId != null ? structureNames?.[String(savedId)] : undefined
            // Name known but solar_system_id still missing (see
            // storage.list_structure_system_ids' own docstring for why -
            // a structure resolved before GitHub issue #12, or from an ESI
            // response that didn't include one, gets permanently stuck here
            // otherwise, with no way to trigger a re-resolve from the UI at
            // all: get_cached_structure_name's was_cached check only looks
            // at `name`, so every non-force resolve attempt short-circuits
            // on the cached name and never retries the system lookup).
            const systemMissing = savedId != null && !!resolvedName &&
              (structureSystemIds?.[String(savedId)] ?? null) == null
            const options = locationOptions?.[cat] ?? []
            return (
              <div key={cat}>
                {options.length > 1 && (
                  <Select
                    label={`${cat} - known locations`}
                    data={options.map((id) => ({
                      value: String(id),
                      label: structureNames?.[String(id)] ? `${structureNames[String(id)]} (${id})` : String(id),
                    }))}
                    value={savedId != null ? String(savedId) : null}
                    onChange={(v) => {
                      if (!v) return
                      setPendingCategory(cat)
                      saveLocation.mutate({ category: cat, locationId: Number(v) })
                    }}
                    mb={4}
                  />
                )}
                <Group align="flex-end" gap="xs">
                  <div style={{ flex: 1 }}>
                    <StructureIdField
                      label={options.length > 1 ? 'Other/new structure ID' : cat}
                      value={draft[cat] ? Number(draft[cat]) : null}
                      onChange={(v) => setDraft((d) => ({ ...d, [cat]: v != null ? String(v) : '' }))}
                      structureNames={structureNames}
                    />
                  </div>
                  <Button
                    size="xs" variant="default"
                    disabled={!draft[cat]}
                    loading={saveLocation.isPending && pendingCategory === cat}
                    onClick={() => {
                      setPendingCategory(cat)
                      saveLocation.mutate({ category: cat, locationId: Number(draft[cat]) })
                    }}
                  >
                    Save
                  </Button>
                  {savedId != null && (
                    <ActionIcon
                      size="lg" variant="subtle" color="danger" aria-label="Remove structure"
                      loading={clearLocation.isPending && pendingCategory === cat}
                      onClick={() => modals.openConfirmModal({
                        title: 'Remove structure',
                        children: (
                          <Text size="sm">
                            Remove the assigned structure for {cat}{resolvedName ? ` (${resolvedName})` : ''}?
                            You can set it again any time.
                          </Text>
                        ),
                        labels: { confirm: 'Remove', cancel: 'Cancel' },
                        confirmProps: { color: 'danger' },
                        onConfirm: () => {
                          setPendingCategory(cat)
                          setDraft((d) => {
                            const next = { ...d }
                            delete next[cat]
                            return next
                          })
                          clearLocation.mutate(cat)
                        },
                      })}
                    >
                      <IconX size={16} />
                    </ActionIcon>
                  )}
                </Group>
                {savedId != null && (
                  <Text size="xs" c={resolvedName && !systemMissing ? 'dimmed' : 'warn'} mt={4}>
                    {(() => {
                      const resolveLink = (
                        <UnstyledButton
                          c="accent"
                          style={{ display: 'inline', textDecoration: 'underline', fontSize: 'var(--mantine-font-size-xs)' }}
                          onClick={() => resolveName.mutate(savedId)}
                        >
                          resolve
                        </UnstyledButton>
                      )
                      if (!resolvedName) return <>Name unknown - {resolveLink}</>
                      // System unresolved (see systemMissing's own comment
                      // above) - still show the known name, but with the
                      // resolve link this repo's own bug otherwise hides
                      // whenever a name happens to already be cached.
                      if (systemMissing) return <>{resolvedName} (system unknown) - {resolveLink}</>
                      return resolvedName
                    })()}
                  </Text>
                )}
                <Group align="flex-end" gap="xs" mt={4}>
                  <NumberInput
                    label="Cost index override" placeholder="Auto" suffix="%" decimalScale={2} min={0} max={100} step={0.1}
                    value={overrideDraft[cat] ?? ''}
                    onChange={(v) => setOverrideDraft((d) => ({ ...d, [cat]: v === '' ? '' : String(v) }))}
                    style={{ flex: 1 }} size="xs"
                  />
                  <Button
                    size="xs" variant="default"
                    disabled={overrideDraft[cat] == null || overrideDraft[cat] === ''}
                    loading={saveCostIndexOverride.isPending && pendingOverrideCategory === cat}
                    onClick={() => {
                      setPendingOverrideCategory(cat)
                      saveCostIndexOverride.mutate({ category: cat, value: Number(overrideDraft[cat]) / 100 })
                    }}
                  >
                    Save
                  </Button>
                  {costIndexOverrides?.[cat] != null && (
                    <ActionIcon
                      size="lg" variant="subtle" color="danger" aria-label="Remove cost index override"
                      loading={clearCostIndexOverride.isPending && pendingOverrideCategory === cat}
                      onClick={() => {
                        setPendingOverrideCategory(cat)
                        setOverrideDraft((d) => {
                          const next = { ...d }
                          delete next[cat]
                          return next
                        })
                        clearCostIndexOverride.mutate(cat)
                      }}
                    >
                      <IconX size={16} />
                    </ActionIcon>
                  )}
                </Group>
                {facilities && facilityByCategory.get(cat) && (
                  <CategoryFacilityFields
                    row={facilityByCategory.get(cat)!}
                    structureTypes={facilities.structure_types}
                    rigTiers={facilities.rig_tiers}
                    saving={saveFacility.isPending && pendingFacilityCategory === cat}
                    onSave={(update) => {
                      setPendingFacilityCategory(cat)
                      saveFacility.mutate(update)
                    }}
                  />
                )}
              </div>
            )
          })}
        </SimpleGrid>
      </Card>

      <Card withBorder>
        <Group justify="space-between" align="flex-start" gap="sm">
          <div style={{ flex: 1, minWidth: 240 }}>
            <Title order={4} mb="xs">Material scope</Title>
            <Text size="xs" c="dimmed">
              Which jobs the material tables and Distribution below cover: every job on the Build List, or only the
              runs of the Asset-Optimized list whose materials are on hand right now (free job slots not considered).
              Market Restock and Invention do not depend on this.
            </Text>
          </div>
          <SegmentedControl size="xs" value={scope} onChange={changeScope} data={SCOPE_OPTIONS}
            aria-label="Logistics material scope" />
        </Group>
        {scope === 'asset_ready' && (
          <div style={{ marginTop: 'var(--mantine-spacing-sm)' }}>
            <StalePlanAlert stale={assetPlan?.stale} />
          </div>
        )}
      </Card>

      {categoriesLoading || locationsLoading ? (
        <DataTable data={[]} columns={columns} isLoading maxHeight={320} />
      ) : isError ? (
        <DataTable data={[]} columns={columns} isError onRetry={() => refetchStatus()} maxHeight={320} />
      ) : status?.computed === false ? (
        scope === 'asset_ready' ? (
          <HintCard>
            No asset-optimized build list computed yet - run <b>Refresh Asset Build List</b> in the Build List
            (Asset-Optimized) tab first.
          </HintCard>
        ) : (
          <HintCard>No build list computed yet - run <b>Compute Buy/Build List</b> in the Build List tab first.</HintCard>
        )
      ) : !locations || Object.keys(locations).length === 0 ? (
        <HintCard>No category has a structure assigned yet - enter at least one structure ID above.</HintCard>
      ) : grouped.size === 0 ? (
        <HintCard>
          {scope === 'asset_ready'
            ? 'No job in the assigned categories is ready to start right now.'
            : 'There are no jobs in the build list for the assigned categories right now.'}
        </HintCard>
      ) : (
        Array.from(grouped.entries()).map(([category, categoryRows]) => {
          const locationId = locations[category]
          const name = structureNames?.[String(locationId)]
          const totalVolume = categoryRows.reduce((sum, r) => sum + r.volume_m3, 0)
          return (
            <Card withBorder key={category}>
              <Group justify="space-between" mb="xs">
                <Title order={5}>{category}</Title>
                <Text size="xs" c="dimmed">{name ? `${name} (${locationId})` : `Structure ID ${locationId}`}</Text>
              </Group>
              {totalVolume > 0 && (
                <Text size="xs" c="dimmed" mb="xs">
                  Total missing volume: <Text span fw={600} c="accent">{volume(totalVolume)}</Text>
                </Text>
              )}
              <DataTable tableId="production-logistics" rowDetail data={categoryRows} columns={columns} maxHeight={320} />
            </Card>
          )
        })
      )}

      <Card withBorder>
        <Title order={4} mb="xs">Market Restock</Title>
        <Text size="xs" c="dimmed" mb="sm">
          Stock targets with a home market target that the home structure is short of (target minus your listed and
          unlisted stock there), and which category structure (current or former) holds the units to cover it - one
          group per pickup station. Stock anywhere else isn't suggested. The backup stock reserve is left in place,
          and running jobs don't count.
        </Text>
        {restockError ? (
          <Text size="sm" c="dimmed">Couldn't load the market restock list.</Text>
        ) : !settings?.home_location_id ? (
          <Text size="sm" c="dimmed">Set the home structure in Production Settings to track this.</Text>
        ) : !locations || Object.keys(locations).length === 0 ? (
          <Text size="sm" c="dimmed">Assign a structure to at least one category above to track this.</Text>
        ) : restockBySource.size === 0 ? (
          <Text size="sm" c="dimmed">Nothing to bring to the home structure right now.</Text>
        ) : (
          <Stack gap="md">
            {Array.from(restockBySource.entries()).map(([locationId, sourceRows]) => {
              const name = sourceRows[0].from_location_name ?? structureNames?.[String(locationId)] ?? `Location ${locationId}`
              const totalVolume = sourceRows.reduce((sum, r) => sum + r.volume_m3, 0)
              return (
                <div key={locationId}>
                  <Group justify="space-between" mb="xs">
                    <Title order={5}>{name}</Title>
                    <Text size="xs" c="dimmed">
                      Total volume: <Text span fw={600} c="accent">{volume(totalVolume)}</Text>
                    </Text>
                  </Group>
                  <DataTable tableId="production-logistics-restock" rowDetail data={sourceRows} columns={restockColumns} maxHeight={320} />
                </div>
              )
            })}
          </Stack>
        )}
      </Card>

      <Card withBorder>
        <Title order={4} mb="xs">Distribution</Title>
        <Text size="xs" c="dimmed" mb="sm">
          What to move from a central source station to whichever category stations are currently short of it -
          defaults to the home structure (Production Settings) if left empty.
        </Text>
        <Group align="flex-end" gap="xs" mb="sm">
          <div style={{ flex: 1, maxWidth: 300 }}>
            <StructureIdField label="Distribution source structure ID" value={sourceDraft}
              onChange={setSourceDraft} structureNames={structureNames} />
          </div>
          <Button size="xs" variant="default" loading={saveDistributionSource.isPending}
            onClick={() => saveDistributionSource.mutate()}>
            Save
          </Button>
        </Group>
        {!distributionRows || distributionRows.length === 0 ? (
          <Text size="sm" c="dimmed">Nothing to move right now.</Text>
        ) : (
          <>
            <Text size="xs" c="dimmed" mb="xs">
              Total volume: <Text span fw={600} c="accent">{volume(distributionTotalVolume)}</Text>
            </Text>
            <DataTable tableId="production-logistics-2" rowDetail data={distributionRows} columns={distributionColumns} maxHeight={320} />
          </>
        )}
      </Card>

      <Card withBorder>
        <Title order={4} mb="xs">Invention</Title>
        <Text size="xs" c="dimmed" mb="sm">
          Datacores/decryptors/T1 blueprint copies needed vs. what's at the configured invention station.
        </Text>
        <Group align="flex-end" gap="xs" mb="sm">
          <div style={{ flex: 1, maxWidth: 300 }}>
            <StructureIdField label="Invention structure ID" value={inventionDraft}
              onChange={setInventionDraft} structureNames={structureNames} />
          </div>
          <Button size="xs" variant="default" loading={saveInventionLocation.isPending}
            onClick={() => saveInventionLocation.mutate()}>
            Save
          </Button>
        </Group>
        {!inventionRows || inventionRows.length === 0 ? (
          <Text size="sm" c="dimmed">
            {inventionDraft ? 'Nothing needed right now.' : 'Set an invention structure ID above to track this.'}
          </Text>
        ) : (
          <>
            {(() => {
              const totalVolume = inventionRows.reduce((sum, r) => sum + r.volume_m3, 0)
              return totalVolume > 0 && (
                <Text size="xs" c="dimmed" mb="xs">
                  Total missing volume: <Text span fw={600} c="accent">{volume(totalVolume)}</Text>
                </Text>
              )
            })()}
            <DataTable tableId="production-logistics-3" rowDetail data={inventionRows} columns={columns} maxHeight={320} />
          </>
        )}
      </Card>
    </Stack>
  )
}
