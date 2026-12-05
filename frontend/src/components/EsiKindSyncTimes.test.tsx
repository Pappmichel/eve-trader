import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MantineProvider } from '@mantine/core'

import { EsiKindSyncList } from './EsiKindSyncTimes'

const row = (over: Partial<Parameters<typeof EsiKindSyncList>[0]['kinds'][number]>) => ({
  key: 'assets', label: 'Assets', synced_at: null, shared_owners: 1, failing_owners: 0, ...over,
})

describe('EsiKindSyncList', () => {
  it('labels unshared, never-synced and failing kinds', () => {
    render(
      <MantineProvider>
        <EsiKindSyncList kinds={[
          row({ key: 'wallet', label: 'Wallet', shared_owners: 0 }),
          row({ key: 'blueprints', label: 'Blueprints' }),
          row({ key: 'assets', label: 'Assets', synced_at: '2026-09-01T00:00:00Z', shared_owners: 2, failing_owners: 1 }),
        ]} />
      </MantineProvider>,
    )
    expect(screen.getByText('Wallet')).toBeInTheDocument()
    expect(screen.getByText('not shared')).toBeInTheDocument()
    expect(screen.getByText('never')).toBeInTheDocument()
    expect(screen.getByText(/⚠/)).toBeInTheDocument()
  })

  it('renders nothing without kinds', () => {
    render(<MantineProvider><EsiKindSyncList kinds={[]} /></MantineProvider>)
    expect(screen.queryByText('never')).toBeNull()
    expect(screen.queryByText('not shared')).toBeNull()
  })
})
