import type { ID, Initiation, InitiationDetail, Timing } from '../api/types.ts'
import { ApiError, errorText } from '../api/workspace.ts'

export const MAX_ATTEMPTS = 2
export type Advance = 'start' | 'retry' | 'recover'

export function rejectedBeforeClaim(status: number, code: string): boolean {
  return status === 409 && ['execution_busy', 'execution_recovery_required', 'stale_execution_claim',
    'attempt_changed', 'extraction_not_ready'].includes(code)
}

export function extractionAction(run: InitiationDetail): Advance | null {
  if (run.stage !== 'contract' || run.current_revision_id || run.pending_action) return null
  // Recovering an exhausted, abandoned claim can finalize its status without another provider call.
  if (run.workflow_status === 'running') return run.advance_id ? 'recover' : null
  if (run.advance_attempts >= MAX_ATTEMPTS) return null
  if (run.workflow_status === 'draft') return 'start'
  return run.workflow_status === 'failed' ? 'retry' : null
}

export function isCurrentReview(run: InitiationDetail, revisionId: ID): boolean {
  return run.advance_id === null && run.stage === 'contract' && run.workflow_status === 'waiting'
    && run.pending_action === 'contract_review' && run.current_revision_id === revisionId
}

export function canCorrect(run: InitiationDetail, revisionId: ID): boolean {
  return run.current_revision_id === revisionId && run.advance_id === null && (isCurrentReview(run, revisionId)
    || (run.workflow_status === 'waiting' && run.stage === 'clarification' && run.pending_action === 'clarification')
    || (run.workflow_status === 'ready' && run.stage === 'planning' && run.pending_action === null))
}

export function statusName(run: Initiation): string {
  if (run.stage === 'planning' && run.workflow_status === 'ready') return 'Ready for planning'
  if (run.stage === 'planning' && run.workflow_status === 'running') return 'Planning'
  if (run.stage === 'staffing' && run.workflow_status === 'ready') return 'Grounded draft ready'
  if (run.stage === 'staffing' && run.workflow_status === 'running') return 'Staffing'
  if (run.stage === 'proposal_review' && run.workflow_status === 'waiting') return 'Proposal awaiting review'
  if (run.stage === 'communication' && run.workflow_status === 'ready') return 'Project created'
  if (run.pending_action === 'contract_review') return 'Needs review'
  if (run.pending_action === 'clarification') return 'Needs clarification'
  return { draft: 'Draft', running: 'Analyzing', failed: 'Failed', completed: 'Completed' }[run.workflow_status] ?? label(run.workflow_status)
}

export function label(value: string): string {
  const words = value.replaceAll('_', ' ')
  return words.charAt(0).toUpperCase() + words.slice(1)
}

export async function fingerprint(value: string | ArrayBuffer): Promise<string> {
  const bytes = typeof value === 'string' ? new TextEncoder().encode(value) : value
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

// Persist nonsecret intent fingerprints only. Exact submissions reuse the same key after a reload.
export async function requestIntent(scope: string, action: string, payload: object) {
  const slot = `clientlaunch.intent:${scope}:${action}:${await fingerprint(JSON.stringify(payload))}`
  const existing = sessionStorage.getItem(slot)
  const key = existing ?? crypto.randomUUID()
  if (!existing) sessionStorage.setItem(slot, key)
  return { key, replay: existing !== null, complete: () => sessionStorage.removeItem(slot) }
}

export function dateLabel(date: string): string {
  return new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeZone: 'UTC' }).format(new Date(date))
}

export function dateRange(start: string, end: string): string {
  return start === end ? dateLabel(start) : `${dateLabel(start)} – ${dateLabel(end)}`
}

const hourFormat = new Intl.NumberFormat('en')

export function hours(minutes: number): string {
  const wholeHours = Math.floor(minutes / 60)
  const remainder = minutes % 60
  if (!remainder) return `${hourFormat.format(wholeHours)} h`
  return wholeHours ? `${hourFormat.format(wholeHours)} h ${remainder} min` : `${remainder} min`
}

export function initiationReference(id: ID, clientCode?: string): string {
  return `${clientCode ?? 'INIT'} · ${id.slice(0, 8).toUpperCase()}`
}

export function workflowLink(run: Initiation): string {
  const route = run.pending_action === 'clarification' || run.stage === 'clarification' ? '/clarifications'
    : run.pending_action === 'email_review' || run.stage === 'communication' ? '/communication'
    : ['proposal_review', 'staffing', 'validation', 'project_commit'].includes(run.stage) ? '/staffing'
    : run.stage === 'planning' ? '/planning'
    : ''
  return `#initiations/${run.id}${route}`
}

export function failureText(run: Initiation): string {
  if (run.stage === 'planning' && (!run.last_error_code || run.last_error_code === 'execution_failed')) {
    return 'The saved planning attempt failed. Open Planning to review the reason and remaining attempts.'
  }
  if (run.stage === 'contract' && (run.advance_attempts >= MAX_ATTEMPTS || run.last_error_code === 'extraction_attempts_exhausted')) {
    const guidance = 'The extraction attempt limit has been reached. Review the pinned PDF before starting a new initiation.'
    return run.last_error_code && run.last_error_code !== 'extraction_attempts_exhausted'
      ? `${errorText(new ApiError(503, run.last_error_code))} ${guidance}` : guidance
  }
  const reason = run.last_error_code ? errorText(new ApiError(503, run.last_error_code)) : 'The last workflow attempt failed.'
  if (run.stage !== 'contract') return reason
  return `${reason} Open the contract to review retry availability.`
}

export function distinctTiming(items: Timing[]): Timing[] {
  const rows = new Map<string, Timing>()
  for (const item of items) {
    const key = JSON.stringify([
      item.relation, item.target_id, item.resolved_date, item.absolute_date, item.amount, item.unit,
      item.kind, item.anchor, item.direction, item.value?.trim().replace(/\s+/g, ' ').toLowerCase(),
      item.state, item.alternatives,
    ])
    const previous = rows.get(key)
    rows.set(key, previous ? { ...previous, evidence_ids: [...new Set([...previous.evidence_ids, ...item.evidence_ids])] } : item)
  }
  return [...rows.values()]
}
