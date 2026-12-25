import { useCallback, useEffect, useRef, useState } from 'react'
import type { Client, Correction, ID, InitiationDetail, Page, Revision, RevisionSummary } from '../api/types'
import { ApiError, errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { ContractReview } from './ContractReview'
import { canCorrect, extractionAction, failureText, initiationReference, isCurrentReview, label, MAX_ATTEMPTS, rejectedBeforeClaim, requestIntent, statusName } from './state'
import type { Advance } from './state'

export function RunWorkspace({ api, clients, id, scope }: { api: WorkspaceApi; clients: Client[]; id: ID; scope: string }) {
  const [run, setRun] = useState<InitiationDetail | null>(null)
  const [history, setHistory] = useState<Page<RevisionSummary> | null>(null)
  const [historyOffset, setHistoryOffset] = useState(0)
  const [selected, setSelected] = useState<ID | null>(null)
  const [record, setRecord] = useState<Revision | null>(null)
  const [committed, setCommitted] = useState<{ id: ID | null; issue: string } | null>(null)
  const [mutation, setMutation] = useState('')
  const [error, setError] = useState('')
  const [readError, setReadError] = useState('')
  const [historyError, setHistoryError] = useState('')
  const [recordError, setRecordError] = useState('')
  const [reload, setReload] = useState(0)
  const [recoveryId, setRecoveryId] = useState<ID | null>(null)
  const [contention, setContention] = useState(false)
  const slot = `clientlaunch.advance:${scope}:${id}`
  const [unconfirmed, setUnconfirmed] = useState(() => sessionStorage.getItem(slot) !== null)
  const [checked, setChecked] = useState(false)
  const inFlight = useRef(false)
  const active = useRef(true)
  const latestRead = useRef(0)

  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])

  const syncStatus = useCallback(async (signal?: AbortSignal) => {
    const serial = ++latestRead.current
    try {
      const value = await api.status(id, signal)
      if (!signal?.aborted && active.current && serial === latestRead.current) {
        setRun(value); setReadError('')
        const marker = sessionStorage.getItem(slot)
        if (marker !== null && marker !== `${value.advance_attempts}:${value.advance_id ?? ''}:${value.workflow_status}`) {
          sessionStorage.removeItem(slot); setUnconfirmed(false)
        }
      }
      return value
    } catch (cause) {
      if (!signal?.aborted && active.current && serial === latestRead.current) {
        if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) setRun(null)
        setReadError(errorText(cause))
      }
      return null
    }
  }, [api, id, slot])

  useEffect(() => {
    const controller = new AbortController()
    const timer = setTimeout(() => { void syncStatus(controller.signal) }, 0)
    return () => { clearTimeout(timer); controller.abort() }
  }, [syncStatus])

  const poll = run?.workflow_status === 'running' || !!mutation || unconfirmed || contention
  useEffect(() => {
    if (!poll) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    const tick = async () => {
      await syncStatus(controller.signal)
      if (!controller.signal.aborted) timer = setTimeout(tick, 3500)
    }
    timer = setTimeout(tick, 2000)
    return () => { controller.abort(); clearTimeout(timer) }
  }, [poll, syncStatus])

  const current = run?.current_revision_id ?? null
  const displayedRevision = selected ?? current
  const projectCreated = run?.stage === 'communication' || run?.stage === 'done' || run?.workflow_status === 'completed'
  useEffect(() => {
    if (!projectCreated) return
    const controller = new AbortController()
    api.staffing(id, controller.signal).then((value) => {
      if (!controller.signal.aborted) setCommitted({ id: value.project_id, issue: '' })
    }, (cause: unknown) => {
      if (!controller.signal.aborted) setCommitted({ id: null, issue: errorText(cause) })
    })
    return () => controller.abort()
  }, [api, id, projectCreated, reload])
  useEffect(() => {
    if (!current) return
    const controller = new AbortController()
    api.revisions(id, historyOffset, controller.signal).then(
      (value) => { if (!controller.signal.aborted) { setHistory(value); setHistoryError('') } },
      (cause: unknown) => { if (!controller.signal.aborted) setHistoryError(errorText(cause)) },
    )
    return () => controller.abort()
  }, [api, current, historyOffset, id, reload])

  useEffect(() => {
    if (!displayedRevision) return
    const controller = new AbortController()
    api.revision(id, displayedRevision, controller.signal).then(
      (value) => { if (!controller.signal.aborted) { setRecord(value); setRecordError('') } },
      (cause: unknown) => { if (!controller.signal.aborted) setRecordError(errorText(cause)) },
    )
    return () => controller.abort()
  }, [api, displayedRevision, id, reload])

  async function refreshStatus() {
    const value = await syncStatus()
    if (value) { setChecked(true); setContention(false); setReload((count) => count + 1) }
  }

  async function advance(action: Advance) {
    if (!run || unconfirmed || readError || inFlight.current || extractionAction(run) !== action) return
    if (action === 'recover' && recoveryId !== run.advance_id) return
    inFlight.current = true; setMutation('Analyzing contract…'); setError(''); setContention(false); setChecked(false)
    try {
      sessionStorage.setItem(slot, `${run.advance_attempts}:${run.advance_id ?? ''}:${run.workflow_status}`)
      await api.advance(run, action)
      sessionStorage.removeItem(slot)
    } catch (cause) {
      // A lost response may conceal a persisted claim or completed revision. Reconcile through GET.
      const knownConflict = cause instanceof ApiError && rejectedBeforeClaim(cause.status, cause.code)
      if (knownConflict) sessionStorage.removeItem(slot)
      else setUnconfirmed(sessionStorage.getItem(slot) !== null)
      if (cause instanceof ApiError && ['execution_busy', 'execution_recovery_required'].includes(cause.code)) setContention(true)
      setError(errorText(cause))
    } finally {
      setRecoveryId(null)
      if (active.current) await syncStatus()
      inFlight.current = false; setMutation('')
    }
  }

  async function review(revision: ID, correction?: Correction) {
    if (!run || inFlight.current || readError || !(correction ? canCorrect(run, revision) : isCurrentReview(run, revision))) return false
    const action = correction ? 'correct' : 'confirm'
    inFlight.current = true; setMutation(correction ? 'Saving correction…' : 'Confirming revision…'); setError('')
    try {
      const intent = await requestIntent(scope, action, { id, revision, correction })
      if (correction) await api.correct(id, revision, correction, intent.key)
      else await api.confirm(id, revision, intent.key)
      intent.complete(); setSelected(null); setHistoryOffset(0)
      return true
    } catch (cause) { setError(errorText(cause)); return false }
    finally {
      if (active.current) await syncStatus()
      inFlight.current = false; setMutation('')
    }
  }

  if (!run) return <section className="panel empty"><h1>Contract workspace</h1>
    {readError ? <><p role="alert">{readError}</p><button className="secondary" onClick={refreshStatus}>Refresh status</button></> : <p role="status">Loading initiation…</p>}
  </section>
  const action = extractionAction(run)
  const canAct = !mutation && !unconfirmed && !readError && !contention
  const shown = record?.id === displayedRevision ? record : null
  const client = clients.find((entry) => entry.id === run.client_id)

  return <>
    <header className="page-head"><div><h1>{client?.name ?? 'Contract workspace'}</h1>
      <p>Contract initiation · {initiationReference(id, client?.code)}</p></div><div className="inline">
        <button className="secondary" onClick={refreshStatus}>Refresh status</button>
        {projectCreated && committed?.id && <a className="primary" href={`#projects/${committed.id}`}>View project</a>}
      </div></header>
    <WorkflowSteps stage={run.stage} />
    <section className="panel status-panel" aria-labelledby="status-heading">
      <div className="panel-head"><div><h2 id="status-heading">Workflow status</h2><p className="muted">{label(run.stage)} stage · {run.advance_attempts} of {MAX_ATTEMPTS} extraction attempts used</p></div>
        <span className="badge" data-status={run.workflow_status} role="status">{statusName(run)}</span></div>
      <div className="panel-body stack">
        <details className="disclosure"><summary>Initiation and source IDs</summary>
          <dl className="detail-grid"><div><dt>Initiation ID</dt><dd className="mono">{run.id}</dd></div>
            <div><dt>Pinned SOW version</dt><dd className="mono">{run.sow_version_id}</dd></div></dl>
        </details>
        {readError && <p className="notice error" role="alert">{readError}</p>}
        {error && <p className="notice error" role="alert">{error}</p>}
        {mutation && <div className="notice inline" role="status"><progress aria-label={mutation} />{mutation}</div>}
        {unconfirmed && <div className="notice stack" role="status"><span>Outcome unconfirmed. Refresh to check the saved attempt before doing anything else.</span>
          {checked && !readError && !mutation && <div><button className="secondary small" onClick={() => {
            sessionStorage.removeItem(slot); setUnconfirmed(false); setChecked(false)
          }}>Acknowledge saved status</button></div>}</div>}
        {contention && <p className="muted">Status checks continue while the runner is busy. Refresh before another submission.</p>}
        {run.stage === 'contract' && run.workflow_status === 'running' && !mutation && <p>The saved claim is active or awaiting recovery. Only recover it if the original execution has stopped.</p>}
        {run.workflow_status === 'failed' && <p className="notice error" role="alert">{failureText(run)}</p>}
        {projectCreated && committed?.issue && <p className="notice" role="status">The project link could not be loaded. <a href="#projects">Open Projects</a> or refresh status.</p>}
        {run.pending_action === 'clarification' && <p>Resolve the open contract issues to continue this initiation.</p>}
        {current && !selected && isCurrentReview(run, current) && !readError && <div>
          <button type="button" className="primary" disabled={!shown} onClick={() => {
            const panel = document.getElementById('contract-readiness')
            panel?.focus({ preventScroll: true }); panel?.scrollIntoView({ block: 'start' })
          }}>Open contract review</button>
        </div>}
        {current && <div className="inline"><a className="secondary" href={`#initiations/${id}/clarifications`}>Open Clarifications</a>
          <a className="secondary" href={`#initiations/${id}/communication`}>Open Communication</a></div>}
        {run.stage === 'planning' && run.workflow_status === 'ready' && <p>The current contract revision is confirmed and released for planning.</p>}
        {current && ['planning', 'staffing', 'validation', 'proposal_review', 'project_commit', 'communication', 'done'].includes(run.stage) && <div className="inline">
          <a className="secondary" href={`#initiations/${id}/planning`}>Open Project Planning</a>
          {run.stage !== 'planning' && <a className="secondary" href={`#initiations/${id}/staffing`}>{projectCreated ? 'View approved proposal' : 'Open Staffing'}</a>}
        </div>}
        {action === 'recover' && !mutation && <label className="check"><input type="checkbox" checked={recoveryId === run.advance_id}
          onChange={(event) => setRecoveryId(event.target.checked ? run.advance_id : null)} disabled={!canAct} /> I’ve verified the original execution has stopped.</label>}
        {action && <div><button type="button" className="primary" disabled={!canAct || (action === 'recover' && recoveryId !== run.advance_id)}
          onClick={() => advance(action)}>{action === 'start' ? 'Analyze contract' : action === 'retry' ? 'Retry analysis' : 'Recover execution'}</button></div>}
        {!current && run.workflow_status === 'draft' && <p className="muted">Analysis uses the pinned PDF version. You’ll review its findings before planning.</p>}
      </div>
    </section>
    {current && <section className="panel revision-bar" aria-labelledby="history-heading">
      <div className="panel-body">
        <div className="revision-toolbar"><h2 id="history-heading">Revision history</h2>
        {selected && <button className="quiet small" onClick={() => { setSelected(null); setHistoryOffset(0) }}>View current</button>}
        {historyError && <p className="notice error" role="alert">{historyError}</p>}
        {!history ? <p role="status">Loading revision history…</p> : <div className="inline">
          <select className="revision-picker" aria-label="View revision" value={displayedRevision ?? ''} onChange={(event) => setSelected(event.target.value === current ? null : event.target.value)}>
            {!history.items.some((item) => item.id === displayedRevision) && <option value={displayedRevision ?? ''}>{selected ? 'Selected revision' : 'Current revision'}</option>}
            {history.items.map((item) => <option key={item.id} value={item.id}>Revision {item.revision_no} · {label(item.source)}{item.id === current ? ' (current)' : ''}</option>)}
          </select>
          {historyOffset > 0 && <button className="quiet small" onClick={() => setHistoryOffset(historyOffset - history.limit)}>Newer revisions</button>}
          {history.has_more && <button className="quiet small" onClick={() => setHistoryOffset(historyOffset + history.limit)}>Older revisions</button>}
        </div>}
        </div>
      </div>
    </section>}
    {displayedRevision && (recordError ? <p className="notice error" role="alert">{recordError}</p> : shown ?
      <ContractReview key={shown.id} record={shown} run={run} editable={canCorrect(run, shown.id) && !readError}
        confirmable={isCurrentReview(run, shown.id) && !readError} busy={!!mutation} submit={review} /> :
      <p className="notice" role="status">Loading exact revision…</p>)}
  </>
}

function WorkflowSteps({ stage }: { stage: string }) {
  const steps = [
    { title: 'Contract review', stages: ['contract', 'clarification'] },
    { title: 'Planning', stages: ['planning'] },
    { title: 'Staffing', stages: ['staffing', 'validation'] },
    { title: 'Approval', stages: ['proposal_review'] },
    { title: 'Project', stages: ['project_commit'] },
    { title: 'Communication', stages: ['communication'] },
  ]
  const active = stage === 'done' ? steps.length : steps.findIndex((step) => step.stages.includes(stage))
  return <ol className="workflow-steps" aria-label="Initiation progress">{steps.map((step, index) =>
    <li key={step.title} aria-label={index < active ? `${step.title} complete` : undefined} aria-current={index === active ? 'step' : undefined} data-complete={index < active}>
      <span className="step-dot" aria-hidden="true" />
      {step.title}
    </li>)}</ol>
}
