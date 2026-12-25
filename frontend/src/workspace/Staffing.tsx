import { useEffect, useRef, useState } from 'react'
import type { Assignment, Availability, ID, StaffedProposal, StaffingStatus } from '../api/types'
import { ApiError, errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { matchesSearch } from './directory'
import { dateLabel, dateRange, hours, label } from './state'

const issueLabels: Record<string, string> = {
  unassigned: 'Select an employee for this task.',
  no_active_skill_match: 'No active employee matches all required skills. Review the roster or task skills.',
  staffing_search_limit: 'The checked candidates could not fit this task. Review additional employees manually.',
  skill_gap: 'The assignment lacks one or more required skills.',
  prerequisite_unresolved: 'A prerequisite is not scheduled.',
  insufficient_capacity_before_deadline: 'The checked employees have insufficient capacity before the deadline.',
  contract_dates_unresolved: 'Check the confirmed contract dates and scheduling gate.',
  contract_skill_unmapped: 'The grounded plan must account for the contractual skill requirement before staffing.',
  contract_fixed_date_mismatch: 'The schedule misses a fixed contractual start or finish date.',
}

export function Staffing({ api, id }: { api: WorkspaceApi; id: ID }) {
  const [status, setStatus] = useState<StaffingStatus | null>(null)
  const [refresh, setRefresh] = useState(0)
  const [readIssue, setReadIssue] = useState('')
  const [actionIssue, setActionIssue] = useState('')
  const [resultNotice, setResultNotice] = useState('')
  const [taskNumber, setTaskNumber] = useState(1)
  const [date, setDate] = useState('')
  const [availability, setAvailability] = useState<{ key: string; rows: Availability[]; issue: string } | null>(null)
  const [edits, setEdits] = useState<{ revision: ID; assignments: Assignment[] } | null>(null)
  const [historical, setHistorical] = useState<StaffedProposal | null>(null)
  const [historyId, setHistoryId] = useState<ID | null>(null)
  const [confirm, setConfirm] = useState<ID | null>(null)
  const [reconcile, setReconcile] = useState(false)
  const [recover, setRecover] = useState<ID | null>(null)
  const [busy, setBusy] = useState(false)
  const active = useRef(false)

  useEffect(() => {
    const controller = new AbortController()
    api.staffing(id, controller.signal).then((value) => {
      if (!controller.signal.aborted) { setStatus(value); setReadIssue(''); setReconcile(false) }
    }, (error: unknown) => { if (!controller.signal.aborted) setReadIssue(errorText(error)) })
    return () => controller.abort()
  }, [api, id, refresh])

  const latest = status?.latest
  const base = status?.base_plan
  const expected = latest?.id ?? base?.id
  const window = status?.window
  const running = status?.workflow_status === 'running'
  const task = base?.draft.tasks[taskNumber - 1]
  const availabilityDate = window ? date >= window.start && date <= window.deadline ? date : window.start : ''
  const canReadAvailability = !!task && !!window && status?.can_assign && !historyId
  const availabilityKey = `${expected}:${taskNumber}:${availabilityDate}:${refresh}`

  useEffect(() => {
    if (!busy && !running) return
    const timer = setInterval(() => setRefresh((value) => value + 1), 4000)
    return () => clearInterval(timer)
  }, [busy, running])

  useEffect(() => {
    if (!expected || !canReadAvailability) return
    const controller = new AbortController()
    api.staffAvailability(id, expected, taskNumber, availabilityDate, controller.signal).then((rows) => {
      if (!controller.signal.aborted) setAvailability({ key: availabilityKey, rows, issue: '' })
    }, (error: unknown) => {
      if (!controller.signal.aborted) setAvailability({ key: availabilityKey, rows: [], issue: errorText(error) })
    })
    return () => controller.abort()
  }, [api, availabilityKey, id, expected, taskNumber, availabilityDate, canReadAvailability])

  useEffect(() => {
    if (!historyId) return
    const controller = new AbortController()
    api.proposal(id, historyId, controller.signal).then((value) => {
      if (!controller.signal.aborted) setHistorical(value)
    }, (error: unknown) => { if (!controller.signal.aborted) setActionIssue(errorText(error)) })
    return () => controller.abort()
  }, [api, id, historyId])

  const editing = !!edits && edits.revision === expected
  const assignments = editing ? edits.assignments : latest?.plan.assignments ?? []
  const currentAvailability = availability?.key === availabilityKey ? availability : null
  const disabled = busy || reconcile || !!readIssue
  const visible = historyId ? historical?.id === historyId ? historical : null : latest

  async function act(work: () => Promise<void>, success?: string) {
    if (active.current || disabled) return
    active.current = true; setBusy(true); setActionIssue(''); setResultNotice(''); setConfirm(null)
    try { await work(); setEdits(null); if (success) setResultNotice(success) }
    catch (error) {
      setActionIssue(errorText(error))
    } finally {
      active.current = false; setReconcile(true); setBusy(false); setRecover(null); setRefresh((value) => value + 1)
    }
  }

  function assign(employee: ID) {
    if (!expected) return
    const next = assignments.filter((item) => item.task !== taskNumber)
    if (employee) next.push({ task: taskNumber, employee_id: employee })
    setEdits({ revision: expected, assignments: next })
    setConfirm(null)
  }

  return <>
    <header className="page-head"><div><h1>Staffing and Scheduling</h1>
      <p>{window ? `Start on record ${dateLabel(window.start)} · Deadline on record ${dateLabel(window.deadline)}` : 'Review staffing for the confirmed plan.'}</p></div>
      <a className="secondary" href={`#initiations/${id}/planning`}>View plan and evidence</a></header>
    <section className="panel"><div className="panel-head"><h2>Workflow</h2>
      <button className="secondary small" onClick={() => setRefresh((value) => value + 1)}>Refresh status</button></div>
      <div className="panel-body stack">
        {readIssue && <p className="notice error" role="alert">{readIssue}</p>}
        {actionIssue && <p className="notice error" role="alert">{actionIssue}</p>}
        {resultNotice && <p className="notice success" role="status">{resultNotice}</p>}
        {status?.error_code && <p className="notice error" role="alert">{errorText(new ApiError(503, status.error_code))}</p>}
        {!status && !readIssue && <p role="status">Loading staffing status…</p>}
        {status && !base && <p role="status">Generate and save a grounded plan before staffing.</p>}
        {status?.project_id && <a className="primary" href={`#projects/${status.project_id}`}>View created project</a>}
        {(busy || running || reconcile && !readIssue) && <p className="notice" role="status">A request is running or awaiting reconciliation.</p>}
        {status?.can_allocate && expected && !historyId && <>
          {running && <label className="check"><input type="checkbox" checked={recover === status.advance_id && !!recover}
            onChange={(event) => setRecover(event.target.checked ? status.advance_id : null)} /> I’ve verified the original run stopped.</label>}
          <div><button className="secondary" disabled={disabled || (running && (!recover || recover !== status.advance_id))}
            onClick={() => void act(async () => { setStatus(await api.startStaffing(id, expected, status.attempts, recover)) })}>
            {running ? 'Recover staffing' : status.attempts ? 'Retry staffing recommendation' : 'Recommend staff'}
          </button></div></>}
      </div>
    </section>

    {base && status?.can_assign && !historyId && task && <section className="panel">
      <div className="panel-head"><h2>Task assignments</h2></div>
      <div className="panel-body stack">
        <div className="actions">
          <label>Task <select value={taskNumber} onChange={(event) => setTaskNumber(Number(event.target.value))}>
            {base.draft.tasks.map((item, index) => <option key={index} value={index + 1}>{item.title}</option>)}
          </select></label>
          {window && <label>Availability from <input type="date" min={window.start} max={window.deadline} value={availabilityDate}
            onChange={(event) => setDate(event.target.value)} /></label>}
        </div>
        <div className="quote"><h3>{task.title}</h3><p>{task.outcome}</p>
          <small>{hours(task.effort_minutes)} estimated · {task.skills.length ? task.skills.join(', ') : 'No specific skill required'}</small></div>
        {window && !currentAvailability && <p role="status">Loading employees and availability…</p>}
        {currentAvailability?.issue && <p className="notice error" role="alert">{currentAvailability.issue}</p>}
        {currentAvailability && !currentAvailability.issue && <EmployeeChoices rows={currentAvailability.rows}
          selected={assignments.find((item) => item.task === taskNumber)?.employee_id} onSelect={assign} disabled={disabled || running} />}
        <p>{assignments.length} of {base.draft.tasks.length} tasks assigned. Saving calculates a new schedule for review.</p>
        {expected && <div><button className="primary" disabled={disabled || running}
          onClick={() => void act(async () => { await api.saveStaffing(id, expected, assignments) }, 'Proposal saved. Review the recalculated schedule below.')}>Save new proposal</button></div>}
      </div>
    </section>}

    {status && status.history.length > 0 && <section className="panel">
      <div className="panel-head"><h2>Proposal revisions</h2></div>
      <div className="panel-body stack">
        <label>Open revision <select value={historyId ?? ''} onChange={(event) => {
          setHistoryId(event.target.value || null); setConfirm(null)
        }}><option value="">Latest proposal</option>{status.history.filter((item) => item.id !== latest?.id).map((item) =>
          <option key={item.id} value={item.id}>Revision {item.revision_no} · {label(item.validation_status)}</option>)}</select></label>
        {historyId && !visible && <p role="status">Loading saved revision…</p>}
        {visible && <ScheduleReview proposal={visible} />}
        {visible?.needs_reschedule && <p className="notice" role="status">
          Capacity changed for this revision. Save a new proposal before approval.
        </p>}
        {latest?.approvable && !historyId && !editing && !status.project_id && <>
          <label className="check"><input type="checkbox" checked={confirm === latest.id}
            onChange={(event) => setConfirm(event.target.checked ? latest.id : null)} /> I reviewed proposal revision {latest.revision_no}.</label>
          <div className="actions">
            <button className="primary" disabled={disabled || confirm !== latest.id}
              onClick={() => void act(async () => {
                const outcome = await api.decideProposal(id, latest.id, 'approve')
                if (outcome.project_id) location.hash = `#projects/${outcome.project_id}`
              })}>Approve and create project</button>
            <button className="danger" disabled={disabled || confirm !== latest.id}
              onClick={() => void act(async () => { await api.decideProposal(id, latest.id, 'reject') }, 'Proposal rejected.')}>Reject this proposal</button>
          </div>
        </>}
      </div>
    </section>}
  </>
}

function EmployeeChoices({ rows, selected, onSelect, disabled }: {
  rows: Availability[]; selected?: ID; onSelect: (id: ID) => void; disabled: boolean
}) {
  const [query, setQuery] = useState('')
  const visible = rows.filter((row) => matchesSearch(query, row.name, ...row.skills))
  return <>
    {rows.length === 0 && <p>No active employees have the required skills.</p>}
    {selected && !rows.some((row) => row.id === selected) &&
      <p className="notice">The saved assignment is outside the available candidates.</p>}
    {rows.length > 0 && <label className="filter">Find eligible employees<input type="search" value={query} placeholder="Name or skill"
      onChange={(event) => setQuery(event.target.value)} /></label>}
    {selected && <div className="inline"><span>Selected · {rows.find((row) => row.id === selected)?.name ?? 'Saved employee'}</span>
      <button type="button" className="quiet small" onClick={() => onSelect('')} disabled={disabled}>Unassign task</button></div>}
    {rows.length > 0 && <p className="muted">Availability reflects booked work over the next 14 calendar days, through the project deadline if sooner. The schedule is recalculated when you save.</p>}
    {rows.length > 0 && !visible.length && <p role="status">No eligible employees match this search.</p>}
    {visible.length > 0 && <div className="table-scroll"><table className="responsive-table availability-table" aria-label="Employee availability">
      <thead><tr><th scope="col">Employee and skills</th><th scope="col">Configured per week</th><th scope="col">Remaining by workday</th><th scope="col">Assignment</th></tr></thead>
      <tbody>{visible.map((item) => {
        const first = item.remaining.find((day) => day.minutes > 0)
        return <tr key={item.id} data-selected={selected === item.id}><th scope="row">{item.name}<small>{item.skills.join(', ')}</small></th>
          <td data-label="Configured per week">{hours(item.weekly_minutes)}</td>
          <td data-label="Remaining by workday">{first ? `${hours(first.minutes)} on ${dateLabel(first.date)}` : 'No remaining hours in this window'}
            {item.remaining.length > 0 && <details className="quiet-disclosure"><summary>Daily availability</summary>
              {item.remaining.map((day) => <small key={day.date}>{dateLabel(day.date)} · {hours(day.minutes)}</small>)}</details>}</td>
          <td><button type="button" className="secondary small" aria-pressed={selected === item.id} aria-label={`Assign ${item.name}`}
            onClick={() => onSelect(item.id)} disabled={disabled}>Assign</button></td>
        </tr>
      })}</tbody>
    </table></div>}
  </>
}

function ScheduleReview({ proposal }: { proposal: StaffedProposal }) {
  const { draft, schedule } = proposal.plan
  const entries = new Map(schedule.tasks.map((item) => [item.task, item]))
  const assigned = new Map(proposal.plan.assignments.map((item) => [item.task, item.employee_id]))
  const outcomes = new Map((proposal.task_outcomes ?? []).map((item) => [item.task, item]))
  const globalIssues = schedule.issues.filter((item) => item.task === null)
  const start = schedule.window ? Date.parse(schedule.window.start) : 0
  const span = schedule.window ? Date.parse(schedule.window.deadline) - start + 86_400_000 : 1
  return <>
    <h3>Schedule for revision {proposal.revision_no}</h3>
    <p>{proposal.decision ? proposal.decision === 'approve' ? 'Approved proposal' : 'Rejected proposal' : schedule.issues.length ? 'Staffing or scheduling needs attention.' :
      proposal.approvable ? 'Feasible and ready for review.' : 'The current approval gate is closed.'}</p>
    {globalIssues.length > 0 && <ul className="notice" aria-label="Feasibility warnings">
      {globalIssues.map((item, index) => <li key={index}>{issueLabels[item.code] ?? label(item.code)}</li>)}</ul>}
    <div className="table-scroll"><table className="responsive-table staffing-table" aria-label="Scheduling timeline">
      <thead><tr><th>Task and skills</th><th>Assignment</th><th>Schedule and deadlines</th><th>Reservations</th></tr></thead>
      <tbody>{draft.tasks.map((task, index) => {
        const item = entries.get(index + 1)
        const outcome = outcomes.get(index + 1)
        const employee = proposal.employee_names[item?.employee_id ?? assigned.get(index + 1) ?? '']
        const issues = schedule.issues.filter((entry) => entry.task === index + 1)
        const reasons = [...new Set([...issues.map((issue) => issue.code), ...(outcome?.unassigned_reason ? [outcome.unassigned_reason] : [])])]
        return <tr key={index}><th scope="row">{task.title}<small>{task.outcome}</small>
          <small>{hours(task.effort_minutes)} estimated{task.skills.length ? ` · ${task.skills.join(', ')}` : ''}</small></th>
          <td data-label="Assignment">{employee ?? 'Unassigned'}
            {employee && !item && <small>Saved choice · Unscheduled</small>}
            {reasons.map((reason) => <small className="staffing-reason" key={reason}>{issueLabels[reason] ?? label(reason)}</small>)}</td>
          <td data-label="Schedule and deadlines">{draft.milestones[task.milestone - 1]}<small>{item ? `Scheduled ${dateRange(item.start, item.end)}` : 'Unscheduled'}</small>
            {item && <div className="schedule-track" aria-hidden="true"><span style={{
              marginLeft: `${(Date.parse(item.start) - start) / span * 100}%`,
              width: `${(Date.parse(item.end) - Date.parse(item.start) + 86_400_000) / span * 100}%`,
            }} /></div>}
            {task.prerequisites.map((parent) => <small key={parent}>After {draft.tasks[parent - 1].title}</small>)}
            {draft.timeline.filter((timing) => timing.target_id && task.requirements.includes(timing.target_id)
              && timing.resolved_date && ['finish', 'due'].includes(timing.relation ?? ''))
              .map((timing) => <small key={timing.id}>Contract {timing.relation === 'finish' ? 'fixed finish' : 'due'} {dateLabel(timing.resolved_date!)}</small>)}</td>
          <td data-label="Reservations">{item?.reservations.length ? <details className="disclosure"><summary>
            {hours(item.reservations.reduce((sum, reservation) => sum + reservation.minutes, 0))}</summary>
            {item.reservations.map((day) => <small key={day.date}>{dateLabel(day.date)} · {hours(day.minutes)}</small>)}</details> : '—'}</td>
        </tr>
      })}</tbody>
    </table></div>
  </>
}
