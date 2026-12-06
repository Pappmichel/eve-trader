import type { AssetPlanJob } from '../../api/types'

// The "Split Into" cell's run split: groups of [slots, runs per slot] that
// add up to at most runs_ready_now (backend engine._slot_split), and the
// ready runs that do not fit (slot-target cap) and wait for the next round.
export interface SlotSplit {
  groups: Array<[number, number]>
  waiting: number
}

export function slotSplit(
  job: Pick<AssetPlanJob, 'runs_ready_now' | 'runs_per_slot' | 'slots_at_runs_per_slot'>,
  slots: number,
): SlotSplit {
  const perSlot = job.runs_per_slot ?? Math.ceil(job.runs_ready_now / slots)
  // Plans cached before slots_at_runs_per_slot existed: every slot full.
  const atMax = Math.min(slots, Math.max(0, job.slots_at_runs_per_slot ?? slots))
  const groups: Array<[number, number]> = []
  if (atMax > 0) groups.push([atMax, perSlot])
  if (slots - atMax > 0 && perSlot - 1 > 0) groups.push([slots - atMax, perSlot - 1])
  const covered = groups.reduce((sum, [count, runs]) => sum + count * runs, 0)
  return { groups, waiting: Math.max(0, job.runs_ready_now - covered) }
}

export function slotSplitRunsText(groups: Array<[number, number]>, format: (n: number) => string): string {
  if (groups.length === 1) return `× ${format(groups[0][1])} runs`
  return groups.map(([count, runs]) => `${count} × ${format(runs)}`).join(' + ')
}
