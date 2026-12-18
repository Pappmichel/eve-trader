import { describe, expect, it } from 'vitest'

import type { AssetPlanJob } from '../../api/types'
import { awaitingDeliveryTitle, blockedRunsTitle } from './assetPlanBlockers'
import { slotSplit, slotSplitRunsText } from './assetPlanSlotSplit'

function job(partial: Partial<AssetPlanJob>): AssetPlanJob {
  return {
    type_id: 1,
    type_name: 'Photonic Metamaterials',
    blueprint_type_id: 101,
    activity: 'Reaction',
    quantity: 2478,
    job_runs: 2478,
    runs_ready_now: 0,
    job_time_seconds: 0,
    unit_build_cost: null,
    decryptor: null,
    tech_level: 'Reaction',
    job_category: 'Reactions',
    margin: null,
    stock_coverage: null,
    unlock_time_seconds: 0,
    recommended_slots: null,
    runs_per_slot: null,
    days_to_complete_at_recommended_slots: null,
    recipe_source: null,
    blockers: [],
    ...partial,
  }
}

describe('blockedRunsTitle', () => {
  it('says how much of a shortfall lies at other locations', () => {
    expect(blockedRunsTitle(job({
      blockers: [
        { type_id: 30389, type_name: 'Fulleroferrocene', needed: 100, covered: 40, elsewhere: 60 },
        { type_id: 30390, type_name: 'Carbon Fiber', needed: 10, covered: 0, elsewhere: 0 },
      ],
    }))).toBe(
      'Fulleroferrocene: 60 missing (40 of 100 on hand for this job) - 60 at other locations\n'
      + 'Carbon Fiber: 10 missing',
    )
  })

  it('is undefined when every run is ready', () => {
    expect(blockedRunsTitle(job({ job_runs: 10, runs_ready_now: 10 }))).toBeUndefined()
  })

  it('lists each short material and how much is missing', () => {
    expect(blockedRunsTitle(job({
      blockers: [
        { type_id: 30389, type_name: 'Fulleroferrocene', needed: 12480, covered: 0 },
        { type_id: 16670, type_name: 'Dysprosium', needed: 100, covered: 40 },
      ],
    }))).toBe(
      'Fulleroferrocene: 12,480 missing\n'
      + 'Dysprosium: 60 missing (40 of 100 on hand for this job)',
    )
  })
})

describe('slotSplit', () => {
  const fmt = (n: number) => String(n)

  it('adds up to exactly the ready runs', () => {
    const split = slotSplit(job({ runs_ready_now: 301, runs_per_slot: 151, slots_at_runs_per_slot: 1 }), 2)
    expect(split).toEqual({ groups: [[1, 151], [1, 150]], waiting: 0 })
    expect(slotSplitRunsText(split.groups, fmt)).toBe('1 × 151 + 1 × 150')
  })

  it('shows a single group when every slot runs the same', () => {
    const split = slotSplit(job({ runs_ready_now: 300, runs_per_slot: 150, slots_at_runs_per_slot: 2 }), 2)
    expect(slotSplitRunsText(split.groups, fmt)).toBe('× 150 runs')
  })

  it('reports the runs over the slot-target cap as waiting', () => {
    const split = slotSplit(job({ runs_ready_now: 500, runs_per_slot: 222, slots_at_runs_per_slot: 2 }), 2)
    expect(split.waiting).toBe(56)
  })

  it('treats a plan without slots_at_runs_per_slot as all slots full', () => {
    const split = slotSplit(job({ runs_ready_now: 10, runs_per_slot: 3 }), 4)
    expect(split).toEqual({ groups: [[4, 3]], waiting: 0 })
  })
})

describe('runs ready at the reaction window', () => {
  const fmt = (n: number) => String(n)

  it('splits runs ready now plus runs ready once running jobs deliver', () => {
    const split = slotSplit(job({ runs_ready_now: 100, runs_ready_at_window: 201, runs_per_slot: 151, slots_at_runs_per_slot: 1 }), 2)
    expect(split).toEqual({ groups: [[1, 151], [1, 150]], waiting: 0 })
    expect(slotSplitRunsText(split.groups, fmt)).toBe('1 × 151 + 1 × 150')
  })

  it('names the materials running jobs deliver', () => {
    const text = awaitingDeliveryTitle(job({
      runs_ready_at_window: 7,
      awaiting_delivery: [{ type_id: 2, type_name: 'Titanium Chromide', needed: 1000, covered: 300, from_jobs: 700 }],
    }))
    expect(text).toContain('7 runs can start at the reaction window')
    expect(text).toContain('Titanium Chromide: 700 from running jobs (300 of 1,000 on hand)')
  })

  it('does not count delivered units as missing', () => {
    const text = blockedRunsTitle(job({
      job_runs: 10, runs_ready_now: 0,
      blockers: [{ type_id: 2, type_name: 'Titanium Chromide', needed: 1000, covered: 0, from_jobs: 400 }],
    }))
    expect(text).toBe('Titanium Chromide: 600 missing - 400 from running reaction jobs')
  })
})
