import { useEffect, useRef, useState } from 'react'
import type { Evidence, ID, KnowledgePassage, PlanningStatus, Revision, SavedPlan } from '../api/types'
import { ApiError, errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { knowledgeSourceLabel } from './KnowledgeBase'
import { hours, label, MAX_ATTEMPTS } from './state'

const comparators: Record<string, string> = { lt: '<', le: '≤', eq: '=', ge: '≥', gt: '>' }

export function ProjectPlanning({ api, id }: { api: WorkspaceApi; id: ID }) {
  const [status, setStatus] = useState<PlanningStatus | null>(null)
  const [contract, setContract] = useState<Revision | null>(null)
  const [focusedSource, setFocusedSource] = useState<ID | null>(null)
  const [passage, setPassage] = useState<KnowledgePassage | null>(null)
  const [sourceIssue, setSourceIssue] = useState('')
  const [sourceRetry, setSourceRetry] = useState(0)
  const [excerpt, setExcerpt] = useState<Evidence | null>(null)
  const [readIssue, setReadIssue] = useState('')
  const [issue, setIssue] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [busy, setBusy] = useState(false)
  const [recovery, setRecovery] = useState<ID | null>(null)
  const active = useRef(false)
  const sourcePanel = useRef<HTMLElement>(null)
  const sourceTrigger = useRef<HTMLElement | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    api.planning(id, controller.signal).then(
      (value) => { if (!controller.signal.aborted) { setStatus(value); setReadIssue('') } },
      (cause: unknown) => { if (!controller.signal.aborted) setReadIssue(errorText(cause)) },
    )
    return () => controller.abort()
  }, [api, id, refresh])

  const revisionId = status?.contract_revision_id
  const running = status?.workflow_status === 'running'
  useEffect(() => {
    if (!busy && !running) return
    const timer = setInterval(() => setRefresh((value) => value + 1), 4000)
    return () => clearInterval(timer)
  }, [busy, running])

  useEffect(() => {
    if (!revisionId) return
    const controller = new AbortController()
    api.revision(id, revisionId, controller.signal).then(
      (value) => { if (!controller.signal.aborted) setContract(value) },
      (cause: unknown) => { if (!controller.signal.aborted) setIssue(errorText(cause)) },
    )
    return () => controller.abort()
  }, [api, id, revisionId])

  useEffect(() => {
    if (!focusedSource) return
    const controller = new AbortController()
    api.knowledgePassage(focusedSource, controller.signal).then(
      (value) => { if (!controller.signal.aborted) setPassage(value) },
      (cause: unknown) => { if (!controller.signal.aborted) setSourceIssue(errorText(cause)) },
    )
    return () => controller.abort()
  }, [api, focusedSource, sourceRetry])

  useEffect(() => {
    if (!excerpt && !focusedSource) return
    sourcePanel.current?.focus({ preventScroll: true })
    sourcePanel.current?.scrollIntoView({ block: 'nearest' })
  }, [excerpt, focusedSource])

  async function start() {
    if (!status?.available || !revisionId || active.current || readIssue) return
    const claim = running ? status.advance_id : null
    if (running && (!claim || claim !== recovery)) return
    active.current = true; setBusy(true); setIssue('')
    try { setStatus(await api.startPlanning(id, revisionId, status.attempts, claim)) }
    catch (cause) { setIssue(errorText(cause)) }
    finally {
      active.current = false; setBusy(false); setRecovery(null); setRefresh((value) => value + 1)
    }
  }

  const current = contract?.id === revisionId ? contract : null
  const ready = status?.available && !status.plan && (running ? !!status.advance_id : status.attempts < MAX_ATTEMPTS)
  return <>
    <header className="page-head"><div><h1>Project Planning</h1><p>{current ? `Contract revision ${current.revision_no}` :
      'Confirmed contract and grounded draft'}</p></div><a className="secondary" href={`#initiations/${id}`}>View contract</a></header>
    <section className="panel"><div className="panel-head"><h2>Planning status</h2>
      <button className="secondary small" onClick={() => setRefresh((value) => value + 1)}>Refresh status</button></div>
      <div className="panel-body stack">
        {readIssue && <p className="notice error" role="alert">{readIssue}</p>}
        {issue && <p className="notice error" role="alert">{issue}</p>}
        {busy || running ? <p className="notice" role="status">Planning is running or awaiting recovery.</p> :
          <p role="status">{status ? status.plan ? 'Grounded draft saved' : status.available ? label(status.workflow_status) :
            'Planning requires the current confirmed contract.' : 'Loading planning status…'}</p>}
        {status?.error_code && <p role="alert">{errorText(new ApiError(503, status.error_code))}</p>}
        {status?.available && <p className="muted">{status.attempts} of {MAX_ATTEMPTS} planning attempts used.</p>}
        {status?.plan && <div><a className="primary" href={`#initiations/${id}/staffing`}>Open Staffing and Scheduling</a></div>}
        {running && !busy && ready && <label className="check"><input type="checkbox" checked={recovery === status.advance_id}
          onChange={(event) => setRecovery(event.target.checked ? status.advance_id : null)} /> I’ve verified the original execution has stopped.</label>}
        {ready && <div><button type="button" className="primary" disabled={busy || !!readIssue || (running && !recovery)}
          onClick={start}>{running ? 'Recover planning' : status.attempts ? 'Retry planning' : 'Generate plan'}</button></div>}
      </div>
    </section>
    {status?.plan && <PlanDetails plan={status.plan} contract={current} showPassage={(chunk) => {
      sourceTrigger.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
      if (focusedSource !== chunk) { setPassage(null); setSourceIssue('') }
      setExcerpt(null); setFocusedSource(chunk)
    }} showExcerpt={(item) => {
      sourceTrigger.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
      setFocusedSource(null); setExcerpt(item)
    }} />}
    {status?.plan && (excerpt || focusedSource) && <section ref={sourcePanel} tabIndex={-1} className="panel" aria-label="Planning source reference">
      <div className="panel-head"><h2>Source evidence</h2>
        <button className="quiet" onClick={() => {
          setFocusedSource(null); setExcerpt(null); sourceTrigger.current?.focus()
        }}>Close source</button></div>
      <div className="panel-body quote" aria-live="polite">
        {excerpt ? <><h3>{excerpt.source === 'sow' ? `Contract PDF page ${excerpt.page}` : 'Manager record'}</h3>
          <blockquote>{excerpt.quotation}</blockquote></> : passage?.chunk_id === focusedSource ?
          <><h3>{knowledgeSourceLabel(passage)}</h3><blockquote>{passage.text}</blockquote></> : sourceIssue ?
          <div className="stack"><p role="alert">{sourceIssue}</p><button className="secondary small" onClick={() => {
            setSourceIssue(''); setSourceRetry((value) => value + 1)
          }}>Retry excerpt</button></div> : <p role="status">Loading knowledge excerpt…</p>}
      </div>
    </section>}
  </>
}

function PlanDetails({ plan, contract, showPassage, showExcerpt }: {
  plan: SavedPlan; contract: Revision | null; showPassage: (id: ID) => void; showExcerpt: (evidence: Evidence) => void
}) {
  const { draft, validation } = plan
  const evidence = new Map(contract?.evidence.spans.map((span) => [span.id, span]))
  const taskNumbers = draft.tasks.map((_, index) => index + 1)
  const evidenceLinks = (ids: ID[]) => [...new Set(ids)].map((id) => {
    const span = evidence.get(id)
    return span && <button key={id} className="quiet small" type="button" onClick={() => showExcerpt(span)}>
      {span.source === 'sow' ? `PDF p. ${span.page}` : span.source === 'recorded_client_reply' ? 'Client reply' : 'Manager record'}</button>
  })
  return <>
    <section className="panel">
      <div className="panel-head"><div><h2>Draft plan {plan.revision_no}</h2><p className="muted">Proposed effort and skills for manager review</p></div></div>
      <div className="panel-body stack">
        {draft.objectives.length > 0 && <div><h3>Project objectives</h3>
          {draft.objectives[0].kind === 'deliverables' && <p className="muted">From the confirmed deliverables.</p>}<ul>
          {draft.objectives.map((item) => <li key={item.id}>{item.value}{evidenceLinks(item.evidence_ids)}</li>)}
        </ul></div>}
        {draft.milestones.map((name, index) => <section className="fact-group" key={index}>
          <h3>{name}</h3><div className="table-scroll"><table className="responsive-table planning-table">
            <thead><tr><th scope="col">Task</th><th scope="col">Effort and skills</th><th scope="col">Dependencies and evidence</th></tr></thead>
            <tbody>{taskNumbers.filter((number) => draft.tasks[number - 1].milestone === index + 1).map((number) => {
              const task = draft.tasks[number - 1]
              return <tr key={number}><th scope="row">T{number} · {task.title}<small>{task.outcome}</small></th>
                <td data-label="Effort and skills">{hours(task.effort_minutes)} estimated
                  {!!task.skills.length && <ul className="tag-list">{task.skills.map((skill) => <li className="badge" key={skill}>{skill}</li>)}</ul>}</td>
                <td data-label="Dependencies and evidence">{task.prerequisites.length > 0 && <ul className="plain-list">{task.prerequisites.map((item) =>
                  <li key={item}><small>After T{item} · {draft.tasks[item - 1]?.title}</small></li>)}</ul>}
                  {task.requirements.length > 0 && <small>Contract {task.requirements.join(', ')}</small>}
                  {[...new Set(task.sources)].map((sourceNumber) => {
                    const source = draft.sources[sourceNumber - 1]
                    return <button className="quiet small" type="button" key={source.chunk_id}
                      onClick={() => showPassage(source.chunk_id)}>{knowledgeSourceLabel(source)}</button>
                  })}</td></tr>
            })}</tbody>
          </table></div>
        </section>)}
      </div>
    </section>
    <section className="panel"><div className="panel-head"><h2>Contract coverage</h2></div>
      <div className="panel-body stack">
        {draft.requirements.length === 0 && <p className="muted">No contract requirements were carried into this draft.</p>}
        {draft.requirements.map((item) => {
          const bounds = draft.bounds.filter((bound) => bound.item_id === item.id)
          const tasks = validation.coverage[item.id] ?? []
          return <div className="record-section" key={item.id}><div>{item.value ?? label(item.kind)}</div>
            <small>{tasks.length ? `Covered by ${tasks.map((number) => `T${number}`).join(', ')}` : 'No task mapped in this draft'}</small>
            {bounds.map((bound, index) => <div key={index}>{bound.metric} {comparators[bound.comparator]} {bound.threshold}
              {' '}{bound.unit}{bound.condition && ` · ${bound.condition}`}</div>)}
            {evidenceLinks([...item.evidence_ids, ...bounds.flatMap((bound) => bound.evidence_ids)])}
            <details className="quiet-disclosure"><summary>Contract reference</summary><small className="mono">{item.id}</small></details>
          </div>
        })}
      </div>
    </section>
    <section className="panel"><div className="panel-head"><h2>Assumptions and limitations</h2></div>
      <div className="panel-body stack">
        <p className="muted">This saved draft records the planning assumptions. Review Staffing for the latest schedule and approval.</p>
        {(draft.gates.scheduling_blocked || draft.gates.approval_blocked) && <p>Contract readiness blocked a later stage when this draft was saved.</p>}
        {[['Planning assumptions', draft.assumptions], ['Open questions', draft.questions],
          ['Contract issues', draft.contract_issues.map((item) => label(item.code))]].map(([title, entries]) =>
          Array.isArray(entries) && entries.length > 0 && <div key={String(title)}><h3>{title}</h3><ul>
            {entries.map((item, index) => <li key={index}>{item}</li>)}
          </ul></div>)}
      </div>
    </section>
  </>
}
