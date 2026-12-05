import { Group, Stack, Text, Tooltip } from '@mantine/core'
import { useQuery, type QueryKey } from '@tanstack/react-query'

import type { EsiKindSyncTime, EsiKindSyncTimes as EsiKindSyncTimesResponse } from '../api/types'
import { dateTime } from '../format'

// One row per ESI data kind (endpoint) a tool consumes, with its own newest
// data state. Same basis as the sidebar's single "ESI Sync" time, which is
// the newest of these rows, so one stale endpoint no longer hides behind a
// fresh one. The kind list comes from the backend registry.
export function EsiKindSyncList({ kinds }: { kinds: EsiKindSyncTime[] }) {
  if (kinds.length === 0) return null
  return (
    <Stack gap={2}>
      {kinds.map((k) => {
        const notShared = k.shared_owners === 0
        const time = notShared ? 'not shared' : dateTime(k.synced_at)
        return (
          <Group key={k.key} justify="space-between" wrap="nowrap" gap="xs">
            <Text size="xs" c="dimmed">{k.label}</Text>
            {k.failing_owners > 0 ? (
              <Tooltip
                label={`${k.failing_owners} of ${k.shared_owners} owners failed on the last attempt`}
                multiline w={240}
              >
                <Text size="xs" c="warn">{time} ⚠</Text>
              </Tooltip>
            ) : (
              <Text size="xs" c="dimmed" fs={notShared ? 'italic' : undefined}>{time}</Text>
            )}
          </Group>
        )
      })}
    </Stack>
  )
}

export function EsiKindSyncTimes({ queryKey, queryFn, kinds }: {
  queryKey: QueryKey
  queryFn: () => Promise<EsiKindSyncTimesResponse>
  // Restricts the rows to these kind keys (Doctrine splits contracts and assets).
  kinds?: string[]
}) {
  const { data } = useQuery({ queryKey, queryFn })
  const rows = (data?.kinds ?? []).filter((k) => !kinds || kinds.includes(k.key))
  return <EsiKindSyncList kinds={rows} />
}
