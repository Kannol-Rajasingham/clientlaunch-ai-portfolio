import { useEffect, useState } from 'react'
import type { OnboardingReport, ReportSection } from '../api/communication'
import type { ID } from '../api/types'
import { errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { dateLabel, dateRange, hours, label } from './state'
import { Icon } from './Icon'

export function Onboarding({ api, id }: { api: WorkspaceApi; id: ID }) {
  const [report, setReport] = useState<OnboardingReport | null>(null)
  const [issue, setIssue] = useState('')
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const [arranged, setArranged] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    api.onboarding(id, controller.signal).then((value) => {
      if (!controller.signal.aborted) { setReport(value); setIssue(''); setArranged(false) }
    }, (error: unknown) => { if (!controller.signal.aborted) setIssue(errorText(error)) })
    return () => controller.abort()
  }, [api, id, reload])

  async function generate() {
    if (!report || busy) return
    setBusy(true); setIssue('')
    try { setReport(await api.generateOnboarding(id, report.contract_revision_id)); setArranged(true) }
    catch (error) { setIssue(errorText(error)) }
    finally { setBusy(false) }
  }

  const scheduledCompletion = report?.project.tasks.map((task) => task.planned_end).sort().at(-1)

  return <>
    <header className="page-head no-print"><div><h1>Client onboarding report</h1><p>{report?.project.name}</p></div>
      <div className="inline"><a className="secondary" href={`#projects/${id}`}>Committed project</a>
        {report && <><a className="secondary" href={`#initiations/${report.project.initiation_id}/communication`}>Communication</a>
          <button className="primary" type="button" onClick={() => window.print()}><Icon name="print" />Print report</button></>}</div>
    </header>
    {issue && <p role="alert" className="notice error no-print">{issue} <button className="quiet small" onClick={() => setReload((n) => n + 1)}>Reload report</button></p>}
    {!report && !issue && <p role="status">Loading approved project…</p>}
    {report && <>
      <div className="inline no-print">
        <button className="secondary" onClick={() => void generate()} disabled={busy}>{busy ? 'Generating…' : 'Generate with Communication Agent'}</button>
        {arranged && <span className="notice success" role="status">Agent presentation applied to this view.</span>}
        {arranged && <button className="quiet" onClick={() => setReload((n) => n + 1)}>Restore standard order</button>}
      </div>
      <article className="panel report-shell"><div className="panel-body stack">
        <header className="report-hero"><div><p className="eyebrow">Client onboarding report</p><h2>{report.project.name}</h2>
          <p className="muted">Approved plan · Committed {dateLabel(report.project.created_at)}</p></div>
          <dl className="detail-grid"><div><dt>Commencement</dt><dd>{dateLabel(report.project.start_date)}</dd></div>
            <div><dt>Scheduled completion</dt><dd>{scheduledCompletion ? dateLabel(scheduledCompletion) : '—'}</dd></div>
            <div><dt>Deadline on record</dt><dd>{dateLabel(report.project.deadline)}</dd></div>
            <div><dt>Scheduled effort</dt><dd>{hours(report.project.tasks.reduce((total, task) => total + task.effort_minutes, 0))}</dd></div></dl></header>
        {report.sections.map((section) => <ReportContent key={section} section={section} report={report} />)}
        <details className="disclosure no-print"><summary>Report provenance</summary>
          <dl className="detail-grid"><div><dt>Contract revision {report.contract_revision_no}</dt><dd className="mono">{report.contract_revision_id}</dd></div>
            <div><dt>Pinned SOW version</dt><dd className="mono">{report.evidence.sow_version_id}</dd></div>
            <div><dt>Approved proposal</dt><dd className="mono">{report.project.proposal_revision_id}</dd></div></dl>
        </details>
      </div></article>
    </>}
  </>
}

function ReportContent({ section, report }: { section: ReportSection; report: OnboardingReport }) {
  const { project } = report
  if (section === 'requirements') return <section className="report-section"><h3>Contract scope and requirements</h3>
    {!report.requirements.length && <p>No contract scope items or requirements are recorded in this report.</p>}<ul className="report-requirements">
    {report.requirements.map((item) => <li key={item.id}><p>{item.value ?? label(item.state)}</p><small>{label(item.kind)}</small>
      {[...new Set(item.evidence_ids)].map((id) => {
        const span = report.evidence.spans.find((entry) => entry.id === id)
        return span && <details className="report-evidence" key={id}><summary>{span.source === 'sow' ? `PDF page ${span.page}` : label(span.source)}</summary>
          <blockquote className="quote evidence-text">{span.quotation}</blockquote><small className="mono">{item.id} · {id}</small></details>
      })}</li>)}</ul></section>
  if (section === 'milestones') return <section className="report-section"><h3>Scheduled milestone completions</h3><div className="table-scroll">
    <table className="responsive-table"><thead><tr><th scope="col">Milestone</th><th scope="col">Scheduled completion</th></tr></thead>
      <tbody>{project.milestones.map((item) => <tr key={item.id}><th scope="row">{item.title}</th>
        <td data-label="Scheduled completion">{dateLabel(item.due_date)}</td></tr>)}</tbody></table></div></section>
  return <section className="report-section"><h3>Scheduled assignments</h3><div className="table-scroll"><table className="responsive-table">
    <thead><tr><th scope="col">Task</th><th scope="col">Assignee</th><th scope="col">Scheduled dates</th></tr></thead><tbody>
      {project.tasks.map((task) => <tr key={task.id}><th scope="row">{task.title}
        {task.requirements.length > 0 && <details className="quiet-disclosure no-print"><summary>Contract references</summary><small className="mono">{task.requirements.join(', ')}</small></details>}</th>
        <td data-label="Assignee">{task.employee_name}</td><td data-label="Scheduled dates">{dateRange(task.planned_start, task.planned_end)}
          <small>{hours(task.effort_minutes)} reserved</small></td></tr>)}
    </tbody></table></div></section>
}
