import type { AssetPlanJob } from '../../api/types'
import { qty } from '../../format'

// `blocked` overrides the job's own blocked runs (the Asset-Optimized order
// filter shows only the order or stock-target share); the missing materials
// listed are always the whole job's.
export function blockedRunsTitle(row: AssetPlanJob, blocked = row.job_runs - row.runs_ready_now): string | undefined {
  if (blocked <= 0) return undefined
  if (!row.blockers?.length) return 'Missing materials (see this job\'s bill of materials)'
  return row.blockers.map((b) => {
    const fromJobs = b.from_jobs ?? 0
    const missing = Math.max(0, b.needed - b.covered - fromJobs)
    const elsewhere = (b.elsewhere ?? 0) > 0 ? ` - ${qty(b.elsewhere ?? 0)} at other locations` : ''
    const jobs = fromJobs > 0 ? ` - ${qty(fromJobs)} from running reaction jobs` : ''
    if (b.covered > 0) {
      return `${b.type_name}: ${qty(missing)} missing (${qty(b.covered)} of ${qty(b.needed)} on hand for this job)${jobs}${elsewhere}`
    }
    return `${b.type_name}: ${qty(missing)} missing${jobs}${elsewhere}`
  }).join('\n')
}

// Capacity-mode reactions: runs whose inputs reaction jobs ending before the
// reaction window deliver. They already have a slot in "Split Into".
export function awaitingDeliveryTitle(row: AssetPlanJob): string {
  const head = `${qty(row.runs_ready_at_window ?? 0)} runs can start at the reaction window once running reaction jobs deliver:`
  const lines = (row.awaiting_delivery ?? []).map((b) =>
    `${b.type_name}: ${qty(b.from_jobs ?? 0)} from running jobs (${qty(b.covered)} of ${qty(b.needed)} on hand)`)
  return [head, ...lines].join('\n')
}
