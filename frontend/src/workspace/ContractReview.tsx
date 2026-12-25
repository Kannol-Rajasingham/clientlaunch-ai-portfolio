import { useState } from 'react'
import type { FormEvent } from 'react'
import { factKinds, identityFields } from '../api/types'
import type { Correction, DateField, Evidence, Fact, FactKind, Gate, ID, IdentityField, InitiationDetail, Issue, Revision, Timing } from '../api/types'
import { dateLabel, label } from './state'

const symbols: Record<string, string> = { lt: '<', le: '≤', eq: '=', ge: '≥', gt: '>' }
const gates: Gate[] = ['planning', 'scheduling', 'approval']
const workflowOrder = ['objectives', 'deliverables', 'acceptance_criteria', 'scope_inclusions', 'scope_exclusions',
  'requirements', 'constraints', 'client_responsibilities', 'client_information', 'explicit_skills'] as const
const normalize = (value: string) => value.trim().replace(/\s+/g, ' ').replace(/[.]+$/, '').toLowerCase()

function groupRows<T>(items: T[], groupKey: (item: T) => string) {
  const groups = new Map<string, T[]>()
  for (const item of items) {
    const key = groupKey(item)
    const group = groups.get(key)
    if (group) group.push(item)
    else groups.set(key, [item])
  }
  return [...groups.values()]
}

const timingDate = (item: Timing) => item.resolved_date ?? item.absolute_date
const isProjectDate = (item: Timing, field: DateField, date: string) => !item.target_id && item.state === 'stated' && timingDate(item) === date
  && (field === 'commencement' ? item.relation === 'start' : item.relation === 'finish' || item.relation === 'due')

function issueText(issue: Issue) {
  if (issue.code.endsWith('_unstated')) return `The signed document leaves ${issue.code.slice(0, -9).replaceAll('_', ' ')} unstated.`
  const wording: Record<string, string> = {
    deadline_or_duration_missing: 'Record a project deadline or verify the signed project duration.',
    commencement_missing: 'Record the commencement date to schedule the signed duration.',
    relative_timing_unresolved: 'Resolve the date or prerequisite used to calculate this timing.',
    binding_timing_unresolved: 'Confirm the signed timing required to schedule this work.',
    acceptance_unresolved: 'Confirm the outstanding acceptance requirement.',
    budget_unresolved: 'Confirm the outstanding budget requirement.',
  }
  return wording[issue.code] ?? label(issue.code)
}

interface ReviewProps {
  record: Revision; run: InitiationDetail; editable: boolean; confirmable: boolean; busy: boolean
  submit: (id: ID, correction?: Correction) => Promise<boolean>
}

export function ContractReview({ record, run, editable, confirmable, busy, submit }: ReviewProps) {
  const [selected, setSelected] = useState<ID | null>(null)
  const [open, setOpen] = useState<'correction' | 'confirm' | null>(null)
  const { facts, evidence } = record
  const source = evidence.spans.find((item) => item.id === selected) ?? evidence.spans[0]
  const evidenceById = new Map(evidence.spans.map((item, index) => [item.id, { item, index }]))
  const issues = [...facts.missing_information, ...facts.contradictions].filter((issue) => issue.code.trim())
  const blocking = issues.filter((issue) => issue.blocks !== null)
  const optional = issues.filter((issue) => issue.blocks === null)
  const names = new Map([...facts.facts.map((item) => [item.id, item.value ?? label(item.kind)] as const),
    ...facts.timeline.map((item) => [item.id, item.value ?? 'Contract timing'] as const)])
  const timingGroups = groupRows(facts.timeline, (item) => JSON.stringify([item.relation, item.target_id, timingDate(item), item.kind,
    item.anchor, item.direction, item.amount, item.unit, item.state, item.alternatives, timingDate(item) ? '' : item.value]))
  const citations = (ids: ID[]) => ids.length > 0 && <div className="citation-group">{[...new Set(ids)].map((id) => {
    const entry = evidenceById.get(id)
    const item = entry?.item
    return item && <a href="#contract-source" className="citation" key={id} onClick={(event) => {
      event.preventDefault(); setSelected(id)
      const panel = document.getElementById('contract-source')
      panel?.focus({ preventScroll: true }); panel?.scrollIntoView({ block: 'nearest' })
    }}>{item.source === 'sow' ? `PDF p. ${item.page}` : sourceLabel(item)}<span className="sr-only"> · excerpt {(entry?.index ?? 0) + 1}</span></a>
  })}</div>
  const issueList = (entries: Issue[]) => <ul>{entries.map((issue, index) => <li key={`${issue.code}:${index}`}>
    <div>{issueText(issue)} {issue.blocks && <span className="badge" data-status="waiting">{label(issue.blocks)}</span>}</div>
    {issue.item_ids.some((id) => names.has(id)) && <small>{[...new Set(issue.item_ids.map((id) => names.get(id)).filter(Boolean))].join(' · ')}</small>}
  </li>)}</ul>

  return <>
    <section className="panel" id="contract-readiness" tabIndex={-1} aria-labelledby="readiness-heading">
      <div className="panel-head"><div><h2 id="readiness-heading">Contract readiness</h2><p className="muted">Information gates on revision {record.revision_no}</p></div>
        <span className="badge">{record.id === run.current_revision_id ? 'Current revision' : 'Historical revision'}</span></div>
      <div className="gates">{gates.map((gate) => <div key={gate}><span>{label(gate)}</span>
        <strong data-blocked={facts.gates[`${gate}_blocked`]}>{facts.gates[`${gate}_blocked`] ? 'Blocked' : 'Clear'}</strong></div>)}</div>
      {blocking.length > 0 && <details className="panel-body issue-list" open><summary>{blocking.length} {blocking.length === 1 ? 'issue needs' : 'issues need'} resolution</summary>
        {issueList(blocking)}</details>}
      {optional.length > 0 && <details className="panel-body issue-list"><summary>Additional contract notes · {optional.length} non-blocking</summary>
        {issueList(optional)}</details>}
      {editable && <div className="review-actions">
        <button className="secondary" disabled={busy} onClick={() => setOpen(open === 'correction' ? null : 'correction')} aria-expanded={open === 'correction'}>Add correction</button>
        {confirmable && <button className="primary" disabled={busy} onClick={() => setOpen(open === 'confirm' ? null : 'confirm')} aria-expanded={open === 'confirm'}>Review and confirm</button>}
      </div>}
      {confirmable && open === 'confirm' && <div className="review-box stack">
        <h3>Confirm revision {record.revision_no}</h3>
        <p>{facts.gates.planning_blocked ? 'Confirmation records your review and leaves the run waiting for clarification.' :
          'Confirmation records your review and releases this contract for planning. The other readiness gates still apply.'}</p>
        <div className="inline"><button className="primary" disabled={busy} onClick={async () => {
          if (await submit(record.id)) setOpen(null)
        }}>Confirm revision {record.revision_no}</button><button className="quiet" disabled={busy} onClick={() => setOpen(null)}>Cancel</button></div>
      </div>}
      {editable && open === 'correction' && <CorrectionForm record={record} source={source} busy={busy} onCancel={() => setOpen(null)}
        onSave={async (edit) => { if (await submit(record.id, edit)) setOpen(null) }} />}
    </section>

    <div className="review-layout">
      <section className="panel facts" aria-labelledby="facts-heading">
        <div className="panel-head"><h2 id="facts-heading">Contract facts</h2></div>
        <div className="panel-body">
          <dl className="identity">{identityFields.map((field) => {
            const value = facts.identity[field]
            return <div key={field}><dt>{label(field)}</dt><dd>{value.value ?? label(value.state)}
              {value.alternatives.length > 0 && <small>{value.alternatives.join(' / ')}</small>}{citations(value.evidence_ids)}</dd></div>
          })}</dl>
          {workflowOrder.map((kind) => {
            const items = facts.facts.filter((item) => item.kind === kind)
            const state = facts.sections.find((item) => item.kind === kind)?.state
            if (!items.length && state === 'missing') return null
            const groups = groupRows(items, (item) => kind === 'acceptance_criteria' && item.value
              ? JSON.stringify([normalize(item.value), item.target_id, item.qualifier, item.modality, item.state, item.alternatives]) : item.id)
            return <section key={kind} className="fact-group"><h3>{label(kind)}</h3>
              {items.length === 0 ? <p className="muted">{state ? label(state) : 'No entries'}</p> : <ul>
                {groups.map(([item, ...repeated]) => {
                  const rows = [item, ...repeated]
                  const ids = rows.map((entry) => entry.id)
                  const bounds = facts.bounds.filter((bound) => ids.includes(bound.item_id))
                  const measures = groupRows(bounds, (bound) => JSON.stringify([bound.metric, bound.comparator, bound.threshold, bound.unit, bound.condition]))
                  return <li key={item.id}><div>{item.value ?? label(item.state)}</div>
                  {kind === 'acceptance_criteria' && item.target_id && names.has(item.target_id) && <small>Applies to {names.get(item.target_id)}</small>}
                  {item.modality !== 'unspecified' && <small>{label(item.modality)}</small>}
                  {item.qualifier && <small>{item.qualifier}</small>}
                  {item.alternatives.length > 0 && <small>{item.alternatives.join(' / ')}</small>}
                  {measures.map(([bound], index) => <div className="measure" key={index}>
                    {bound.metric} {symbols[bound.comparator] ?? bound.comparator} {bound.threshold} {bound.unit}
                    {bound.condition && ` · ${bound.condition}`}</div>)}
                  {citations([...rows.flatMap((entry) => entry.evidence_ids), ...bounds.flatMap((bound) => bound.evidence_ids)])}
                  <details className="quiet-disclosure"><summary>Fact references</summary><small className="mono">{ids.join(', ')}</small>
                    {repeated.filter((entry) => entry.value !== item.value).map((entry) => <small key={entry.id}>{entry.value}</small>)}</details>
                </li>})}
              </ul>}
            </section>
          })}
          <section className="fact-group"><h3>Deadlines and timing</h3>
            {timingGroups.length ? <ul>{timingGroups.map(([item, ...repeated]) => {
              const wording = item.value ?? label(item.state)
              const date = timingDate(item)
              const target = item.target_id ? names.get(item.target_id) : 'Project'
              const managerField = (['commencement', 'deadline'] as const).find((field) => facts.manager_inputs[field] && isProjectDate(item, field, facts.manager_inputs[field]!))
              const recorded = managerField ? evidence.spans.filter((entry) => entry.source !== 'sow'
                && (entry.field ?? entry.date_field) === managerField && entry.quotation.includes(date ?? '')).map((entry) => entry.id) : []
              return <li key={item.id}>{date ? <><strong>{label(item.relation ?? 'Date')} · {dateLabel(date)}</strong>
                {target && <small>{target}{managerField ? ' · Also on the manager record' : ''}</small>}</> : <>{wording}{target && <small>{target}</small>}</>}
                {citations([item, ...repeated].flatMap((entry) => entry.evidence_ids).concat(recorded))}
                <details className="quiet-disclosure"><summary>{date ? 'Contract wording and references' : 'Timing references'}</summary>
                  {date && [...new Set([wording, ...repeated.map((entry) => entry.value)].filter(Boolean))].map((value) => <small key={value}>{value}</small>)}
                  {[item, ...repeated].flatMap((entry) => entry.alternatives).map((value, index) => <small key={index}>{value}</small>)}
                  <small className="mono">{[item, ...repeated].map((entry) => entry.id).join(', ')}</small></details>
              </li>
            })}</ul> : <p className="muted">No deadlines or timing extracted.</p>}
            {(['commencement', 'deadline'] as const).map((field) => facts.manager_inputs[field] &&
              !facts.timeline.some((item) => isProjectDate(item, field, facts.manager_inputs[field]!)) ? <div className="measure" key={field}>
              {label(field)} on record · {dateLabel(facts.manager_inputs[field]!)}
                {citations(evidence.spans.filter((item) => item.source !== 'sow' && (item.field ?? item.date_field) === field
                  && item.quotation.includes(facts.manager_inputs[field] ?? '')).map((item) => item.id))}
            </div> : null)}
          </section>
          {facts.dependencies.length > 0 && <section className="fact-group"><h3>Dependencies</h3><ul>{facts.dependencies.map((link, index) => <li key={index}>
            {link.phrase}{citations(link.evidence_ids)}
            <details className="quiet-disclosure"><summary>Related contract facts</summary>
              <small>{names.get(link.dependent_id)}{link.prerequisite_id && ` → ${names.get(link.prerequisite_id) ?? link.prerequisite_id}`}</small>
              <small className="mono">{link.dependent_id}{link.prerequisite_id && ` → ${link.prerequisite_id}`}</small></details>
          </li>)}</ul></section>}
        </div>
      </section>
      <aside className="panel source-panel" id="contract-source" tabIndex={-1} aria-labelledby="source-heading">
        <div className="panel-head"><h2 id="source-heading">Source evidence</h2></div>
        <div className="panel-body stack">
          <details className="disclosure"><summary>Revision and source IDs</summary><dl>
            <div><dt>Revision ID</dt><dd className="mono">{record.id}</dd></div>
            <div><dt>Pinned PDF version</dt><dd className="mono">{evidence.sow_version_id}</dd></div>
            {source && <div><dt>Excerpt reference</dt><dd className="mono">{source.id}</dd></div>}
          </dl></details>
          {source ? <>
            <label>Evidence excerpt<select value={source.id} onChange={(event) => setSelected(event.target.value)}>
              {evidence.spans.map((item, index) => <option value={item.id} key={item.id}>{sourceLabel(item)} · excerpt {index + 1}</option>)}
            </select></label>
            <div className="quote" aria-live="polite"><span className="eyebrow">{sourceLabel(source)}</span>
              <blockquote>{source.quotation}</blockquote></div>
          </> : <p className="muted">No source excerpts are attached to this revision.</p>}
        </div>
      </aside>
    </div>
  </>
}

function sourceLabel(item: Evidence): string {
  if (item.source === 'sow') return `Physical PDF page ${item.page}`
  return item.source === 'manager_input' ? 'Manager input' : 'Recorded client reply'
}

function CorrectionForm({ record, source, busy, onSave, onCancel }: {
  record: Revision; source?: Evidence; busy: boolean; onSave: (edit: Correction) => Promise<void>; onCancel: () => void
}) {
  const [kind, setKind] = useState('date')
  const [dateField, setDateField] = useState<DateField>('commencement')
  const [factId, setFactId] = useState('')
  const [issue, setIssue] = useState('')
  const [clearDate, setClearDate] = useState(false)
  const reviewable = record.facts.facts.filter((item) => item.state === 'stated' || item.state === 'missing')
  const fact: Fact | undefined = reviewable.find((item) => item.id === factId)
  const canClear = record.evidence.spans.some((item) => item.source === 'manager_input' && item.field === dateField)
  const timeline = record.facts.sections.find((item) => item.kind === 'timeline')
  const canAddDuration = (timeline?.state === 'missing' || timeline?.state === 'stated') &&
    !record.facts.timeline.some((item) => item.kind === 'duration' && item.target_id === null)

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    const text = (name: string) => String(values.get(name) ?? '')
    setIssue('')
    if (kind === 'date') {
      await onSave({ manager_dates: { [dateField]: clearDate && canClear ? null : text('date') } }); return
    }
    if (kind === 'fact' && !fact) { setIssue('Select an existing fact.'); return }
    const quotation = { page: Number(text('page')), text: text('quotation') }
    if (kind === 'duration') { await onSave({ project_duration: quotation }); return }
    const value = text('wording').trim()
    if (!value || !quotation.text.includes(value)) { setIssue('The exact wording must appear in the quotation.'); return }
    if (kind === 'identity') await onSave({ identity: [{ field: text('field') as IdentityField, value, quotation }] })
    else await onSave({ facts: [{ kind: fact?.kind ?? text('section') as FactKind, item_id: fact?.id,
      modality: fact?.modality ?? 'unspecified', value, quotation }] })
  }

  return <form className="review-box stack" onSubmit={save}>
    <div><h3>Correct revision {record.revision_no}</h3><p className="muted">Each accepted correction creates a new revision and returns the contract to review.</p></div>
    <fieldset className="stack" disabled={busy}>
      <label>Correction type<select value={kind} onChange={(event) => { setKind(event.target.value); setIssue('') }}>
        <option value="date">Manager date</option><option value="identity">Identity wording</option>
        <option value="fact">Correct an existing fact</option><option value="add">Add a PDF-backed fact</option>
        {canAddDuration && <option value="duration">Add project duration</option>}
      </select></label>
      {kind === 'date' ? <>
        <label>Date field<select value={dateField} onChange={(event) => { setDateField(event.target.value as DateField); setClearDate(false) }}>
          <option value="commencement">Commencement</option><option value="deadline">Deadline</option>
        </select></label>
        {canClear && <label className="check"><input type="checkbox" checked={clearDate} onChange={(event) => setClearDate(event.target.checked)} /> Remove the previous manager-entered date</label>}
        {!clearDate && <label key={dateField}>Manager-provided date<input type="date" name="date" required defaultValue={record.facts.manager_inputs[dateField] ?? ''} /></label>}
      </> : <>
        {kind === 'identity' && <label>Identity field<select name="field">{identityFields.filter((field) => ['stated', 'missing'].includes(record.facts.identity[field].state))
          .map((field) => <option key={field} value={field}>{label(field)}</option>)}</select></label>}
        {kind === 'fact' && <label>Fact<select value={factId} required onChange={(event) => setFactId(event.target.value)}><option value="">Select a fact</option>
          {reviewable.map((item) => <option key={item.id} value={item.id}>{item.id} · {item.value ?? label(item.kind)}</option>)}</select></label>}
        {kind === 'add' && <label>Section<select name="section">{factKinds.filter((entry) => record.facts.sections.find((section) => section.kind === entry)?.state !== 'not_applicable')
          .map((entry) => <option key={entry} value={entry}>{label(entry)}</option>)}</select></label>}
        <div className="source-inputs" key={`${kind}:${factId}`}>
          {kind !== 'duration' && <label>Exact wording<input name="wording" required maxLength={600} defaultValue={fact?.value ?? ''} /></label>}
          <label>Physical PDF page<input name="page" type="number" min="1" max="30" required defaultValue={source?.source === 'sow' ? source.page : undefined} /></label>
          <label>Exact PDF quotation<textarea name="quotation" required maxLength={600} rows={3} defaultValue={kind !== 'duration' && source?.source === 'sow' ? source.quotation : ''} /></label>
        </div>
        <small>{kind === 'duration' ? 'Quote the complete signed sentence that states how long the project lasts.' :
          'Keep the original meaning. The server verifies the quotation and recomputes readiness.'}</small>
      </>}
    </fieldset>
    {issue && <p className="notice error" role="alert">{issue}</p>}
    <div className="inline"><button className="primary" disabled={busy}>Save correction</button><button type="button" className="quiet" onClick={onCancel} disabled={busy}>Cancel</button></div>
  </form>
}
