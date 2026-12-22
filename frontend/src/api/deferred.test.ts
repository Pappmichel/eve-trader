import { afterEach, describe, expect, it, vi } from 'vitest'

import { charactersApi, productionApi } from './client'

const answer = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('requests that outlast the proxy limit', () => {
  it('returns a quick result without asking again', async () => {
    const fetchMock = vi.fn().mockResolvedValue(answer(200, { jobs: 2 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(productionApi.refreshAssetPlan()).resolves.toEqual({ jobs: 2 })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('waits on the status route and survives one gateway error', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(answer(202, { pending: 'r1' }))
      .mockResolvedValueOnce(answer(504, {}))
      .mockResolvedValueOnce(answer(202, { pending: 'r1' }))
      .mockResolvedValueOnce(answer(200, { ok: 1 }))
    vi.stubGlobal('fetch', fetchMock)
    const result = charactersApi.sync('production')
    await vi.runAllTimersAsync()
    await expect(result).resolves.toEqual({ ok: 1 })
    expect(fetchMock.mock.calls[0][0]).toBe('/api/characters/sync?tool_key=production')
    expect(fetchMock.mock.calls[3][0]).toBe('/api/characters/sync/status?run_id=r1&tool_key=production')
  })

  it('passes on the error of the run', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(answer(202, { pending: 'r1' }))
      .mockResolvedValueOnce(answer(400, { detail: 'No stock targets configured.' })))
    await expect(productionApi.refreshPlan()).rejects.toThrow('No stock targets configured.')
  })
})
