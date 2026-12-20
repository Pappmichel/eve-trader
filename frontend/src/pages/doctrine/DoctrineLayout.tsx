import { AppShell, Stack, Title, Text, Button, Group, Tabs, Container, Divider, Tooltip, Anchor } from '@mantine/core'
import { useDisclosure } from '@mantine/hooks'
import { Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { IconRefresh } from '@tabler/icons-react'

import { doctrineApi } from '../../api/client'
import { useAction } from '../../hooks/useAction'
import { useBackgroundJob, useBackgroundJobStart } from '../../hooks/useBackgroundJob'
import { useRoleCharacters, type RoleCharacter } from '../../hooks/useRoleCharacters'
import { ActionTierIcon, TIER_COPY } from '../../components/ActionTierIcon'
import { dateTime } from '../../format'
import { ToolHeader } from '../../components/ToolHeader'
import { JobProgress } from '../../components/JobProgress'
import CcpNotice from '../../components/CcpNotice'
import { EsiKindSyncTimes } from '../../components/EsiKindSyncTimes'

const TABS = [
  { path: '/doctrine', label: 'Overview' },
  { path: '/doctrine/doctrines', label: 'Doctrines' },
  { path: '/doctrine/contracts', label: 'Contracts' },
  { path: '/doctrine/contracts/history', label: 'History' },
  { path: '/doctrine/contract-market', label: 'Contract Market' },
  { path: '/doctrine/stockpile', label: 'Stockpile' },
  { path: '/doctrine/shopping-list', label: 'Shopping List' },
  { path: '/doctrine/strategic-reserve', label: 'Strategic Reserve' },
  { path: '/doctrine/equivalents', label: 'Equivalents' },
  { path: '/doctrine/realized', label: 'Realized' },
  { path: '/doctrine/settings', label: 'Settings' },
]

const SYNC_RESULT_KEYS: string[][] = [
  ['doctrine', 'status'], ['doctrine', 'contracts'], ['doctrine', 'contract-history'], ['doctrine', 'sync-time'],
  ['doctrine', 'kind-sync-times'],
]
const SYNC_LABELS = { sync_contracts: 'Refresh what I need' }

// A fitting/detail sub-page (path has extra segments beyond a known tab)
// still highlights its parent tab - Tabs.value requires an exact match
// otherwise none of the TABS above would show as active while viewing a
// single doctrine or fitting. History is checked before the plain Contracts
// prefix it would otherwise also match. The bare "/doctrine" root is its own
// Overview tab now, so only an exact match highlights it - everything else
// (including a single doctrine/fitting sub-page) falls through to Doctrines.
function activeTab(pathname: string): string {
  if (pathname === '/doctrine') return '/doctrine'
  if (pathname.startsWith('/doctrine/contracts/history')) return '/doctrine/contracts/history'
  if (pathname.startsWith('/doctrine/contract-market')) return '/doctrine/contract-market'
  if (pathname.startsWith('/doctrine/contracts')) return '/doctrine/contracts'
  if (pathname.startsWith('/doctrine/stockpile')) return '/doctrine/stockpile'
  if (pathname.startsWith('/doctrine/shopping-list')) return '/doctrine/shopping-list'
  if (pathname.startsWith('/doctrine/strategic-reserve')) return '/doctrine/strategic-reserve'
  if (pathname.startsWith('/doctrine/equivalents')) return '/doctrine/equivalents'
  if (pathname.startsWith('/doctrine/realized')) return '/doctrine/realized'
  if (pathname.startsWith('/doctrine/settings')) return '/doctrine/settings'
  return '/doctrine/doctrines'
}

function CharacterGroup({ title, queryKey, listFn }: {
  title: string
  queryKey: string[]
  listFn: () => Promise<RoleCharacter[]>
}) {
  const { characters } = useRoleCharacters(queryKey, listFn)

  return (
    <div>
      <Title order={6} c="dimmed" tt="uppercase" mb="xs">{title}</Title>
      {characters.length === 0 && (
        <Text size="xs" c="dimmed">Share on the Characters page.</Text>
      )}
      <Stack gap="xs">
        {characters.map((c) => (
          <Text key={c.role_key} size="sm">{c.character_name}</Text>
        ))}
      </Stack>
      <Text size="xs" c="dimmed" mt="xs">
        To drop a character&apos;s token, use the Characters page.
      </Text>
    </div>
  )
}

export default function DoctrineLayout() {
  // Starts closed, not open - only `collapsed.mobile` (below) is driven by
  // this state (desktop's navbar visibility is unaffected either way), but
  // starting open meant the drawer covered the entire page on first mobile
  // load, including any table underneath, blocking touch/scroll input to it
  // until the user found and tapped the burger - confirmed real bug across
  // every tool layout (see the other five `useDisclosure` call sites).
  const [opened, { toggle }] = useDisclosure(false)
  const location = useLocation()
  const navigate = useNavigate()

  const { data: syncTime } = useQuery({ queryKey: ['doctrine', 'sync-time'], queryFn: doctrineApi.syncTime })
  const syncJob = useBackgroundJob({
    queryKey: ['doctrine', 'pipeline', 'sync'],
    fetchStatus: doctrineApi.syncContractsStatus,
    resultKeys: SYNC_RESULT_KEYS,
    labels: SYNC_LABELS,
    defaultLabel: 'Refresh what I need',
    // Same reasoning as Admin's SDE refresh - contract sync now reports
    // per-item batch progress, so a tighter poll shows real movement
    // instead of just "Running…" for its (typically short) duration.
    pollIntervalMs: 1000,
  })
  const syncStart = useBackgroundJobStart(syncJob, () => doctrineApi.syncContracts())
  const syncRunning = syncJob.runningStatus || syncStart.isPending
  // Contract sync needs a structure (Doctrine's own, else Trading's).
  const { data: settings } = useQuery({ queryKey: ['doctrine', 'settings'], queryFn: doctrineApi.settings })
  const noStructure = !!settings && (settings.effective_structure_ids ?? []).length === 0

  const { data: assetSyncTime } = useQuery({ queryKey: ['doctrine', 'asset-sync-time'], queryFn: doctrineApi.assetSyncTime })
  const syncAssets = useAction('Sync Assets', doctrineApi.syncAssets, [
    ['doctrine', 'stockpile'], ['doctrine', 'asset-sync-time'], ['doctrine', 'kind-sync-times'],
  ], { tier: 'live', effect: 'Refreshes the ESI asset snapshots shared with Doctrine.' })

  return (
    <AppShell header={{ height: 56 }} navbar={{ width: 260, breakpoint: 'sm', collapsed: { mobile: !opened } }} padding={{ base: 'xs', sm: 'md' }}>
      <AppShell.Header>
        <ToolHeader title="Doctrine" opened={opened} onToggle={toggle} showJump />
      </AppShell.Header>

      <AppShell.Navbar p="md">
        <Stack gap="md">
          <CharacterGroup title="Contract Characters" queryKey={['doctrine', 'characters']}
            listFn={doctrineApi.characters} />

          <div>
            <Group justify="space-between" mb="xs" wrap="nowrap">
              <Title order={6} c="dimmed" tt="uppercase">Contract Sync</Title>
              <Text size="xs" c="dimmed">{dateTime(syncTime?.synced_at)}</Text>
            </Group>
            <div style={{ marginBottom: 'var(--mantine-spacing-xs)' }}>
              <EsiKindSyncTimes queryKey={['doctrine', 'kind-sync-times']}
                queryFn={doctrineApi.kindSyncTimes} kinds={['contracts', 'market_orders']} />
            </div>
            <Tooltip
              label={`Refreshes the contract snapshots this tool is shared (runs as a background job with progress). ${TIER_COPY.live}`}
              multiline w={280}
            >
              <Button size="xs" leftSection={<IconRefresh size={14} />} rightSection={<ActionTierIcon tier="live" />}
                variant={syncRunning ? 'light' : undefined}
                onClick={() => syncStart.mutate()}>
                Refresh what I need
              </Button>
            </Tooltip>
            {noStructure && (
              <Text size="xs" c="warn" mt={4}>
                No contract structure set.{' '}
                <Anchor size="xs" onClick={() => navigate('/doctrine/settings')}>Set one in Settings</Anchor>
                {' '}before syncing.
              </Text>
            )}
            {syncRunning && (
              <div style={{ marginTop: 4 }}>
                <JobProgress label={syncJob.formatProgress(syncJob.status?.progress, syncJob.jobName)} progress={syncJob.status?.progress} />
              </div>
            )}
          </div>

          <Divider />

          <CharacterGroup title="Asset-Scanning Characters" queryKey={['doctrine', 'asset-characters']}
            listFn={doctrineApi.assetCharacters} />

          <div>
            <Group justify="space-between" mb="xs" wrap="nowrap">
              <Title order={6} c="dimmed" tt="uppercase">Asset Sync</Title>
              <Text size="xs" c="dimmed">{dateTime(assetSyncTime?.synced_at)}</Text>
            </Group>
            <div style={{ marginBottom: 'var(--mantine-spacing-xs)' }}>
              <EsiKindSyncTimes queryKey={['doctrine', 'kind-sync-times']}
                queryFn={doctrineApi.kindSyncTimes} kinds={['assets']} />
              {assetSyncTime?.corp_synced_at && (
                <Group justify="space-between" wrap="nowrap" gap="xs" mt={2}>
                  <Tooltip label="Newest corporation asset snapshot. ESI caches corp assets for an hour, so corp hangars (e.g. Ready to list) can be older than the characters' assets."
                    multiline w={260} withArrow>
                    <Text size="xs" c="dimmed">Corp assets</Text>
                  </Tooltip>
                  <Text size="xs" c="dimmed">{dateTime(assetSyncTime.corp_synced_at)}</Text>
                </Group>
              )}
            </div>
            <Tooltip label={syncAssets.tooltip} disabled={!syncAssets.tooltip} multiline w={280}>
              <Button size="xs" leftSection={<IconRefresh size={14} />} rightSection={syncAssets.tierIcon}
                onClick={() => syncAssets.mutate()} loading={syncAssets.isPending}>
                Refresh what I need
              </Button>
            </Tooltip>
          </div>

          <Divider />

          <CcpNotice />
        </Stack>
      </AppShell.Navbar>

      <AppShell.Main>
        <Container size="xl" px={0}>
          <Tabs value={activeTab(location.pathname)} onChange={(v) => v && navigate(v)} mb="md">
            <Tabs.List>
              {TABS.map((t) => (
                <Tabs.Tab key={t.path} value={t.path}>
                  {t.label}
                </Tabs.Tab>
              ))}
            </Tabs.List>
          </Tabs>
          <Outlet />
        </Container>
      </AppShell.Main>
    </AppShell>
  )
}
