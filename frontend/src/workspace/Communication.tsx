import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import type { CommunicationStatus, DeliveryEvent, EmailDelivery, EmailDraft, Presentation, Reconciliation, Slot } from '../api/communication'
import type { ID } from '../api/types'
import { errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { dateLabel, label } from './state'
import { Icon } from './Icon'

const standard: Presentation = { tone: 'standard', detail: 'summary', first: 'milestones' }
const timeFormat = new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' })
const timeLabel = (date: string) => `${timeFormat.format(new Date(date))} UTC`

export function Communication({ api, id }: { api: WorkspaceApi; id: ID }) {
  const [value, setValue] = useState<CommunicationStatus | null>(null)
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<ID | null>(null)
  const [slotKey, setSlotKey] = useState('')
  const [version, setVersion] = useState(0)
  const [busy, setBusy] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [readError, setReadError] = useState('')
  const [error, setError] = useState('')
  const [resultNotice, setResultNotice] = useState('')
  const working = useRef(false)

  useEffect(() => {
    const controller = new AbortController()
    api.communications(id, offset, controller.signal).then((result) => {
      if (!controller.signal.aborted) { setValue(result); setReadError(''); setRefreshing(false) }
    }).catch((cause: unknown) => {
      if (!controller.signal.aborted) { setReadError(errorText(cause)); setRefreshing(false) }
    })
    return () => controller.abort()
  }, [api, id, offset, version])

  function refresh(page = offset) { setRefreshing(true); setOffset(page); setVersion((n) => n + 1) }

  async function action(run: () => Promise<void>, page = offset) {
    if (working.current || refreshing || readError) return
    working.current = true; setBusy(true); setError(''); setResultNotice('')
    try { await run() }
    catch (cause) { setError(errorText(cause)) }
    finally { working.current = false; setBusy(false); refresh(page) }
  }

  const slot = value?.slots.find((item) => item.key === slotKey) ?? value?.slots[0]
  const draft = value?.drafts.find((item) => item.id === selected) ?? value?.drafts[0]
  const delivery = value?.deliveries.find((item) => item.draft_id === draft?.id)
  const current = value?.slots.some((item) => item.latest_draft_id === draft?.id) && draft?.contract_revision_id === value?.contract_revision_id
  const blocked = busy || refreshing || !!readError

  function compose(purposeSlot: Slot, presentation?: Presentation) {
    if (!value) return
    void action(async () => {
      const saved = await api.saveEmail(id, value.contract_revision_id, purposeSlot, presentation)
      setSelected(saved.id)
      setResultNotice(presentation ? `Draft revision ${saved.revision_no} saved.`
        : `Communication Agent saved draft revision ${saved.revision_no}. Review the exact draft before approval.`)
    }, 0)
  }

  return <>
    <header className="page-head"><div><h1>Communication</h1><p>Draft review, email authorization, and delivery status</p></div><div className="inline">
      <a className="secondary" href={`#initiations/${id}`}>Contract workspace</a>
      {value?.project_id && <a className="secondary" href={`#projects/${value.project_id}/onboarding`}>Onboarding report</a>}
      <button className="secondary" onClick={() => refresh()} disabled={busy || refreshing}><Icon name="refresh" size={15} />Refresh status</button>
    </div></header>
    {readError && <p className="notice error" role="alert">{readError}</p>}
    {error && <p className="notice error" role="alert">{error}</p>}
    {resultNotice && <p className="notice success" role="status">{resultNotice}</p>}
    {(busy || refreshing) && <p className="notice" role="status">{busy ? 'Saving communication action…' : 'Refreshing saved communication status…'}</p>}
    {!value && !readError && <p role="status">Loading communication…</p>}
    {value && <div className={draft ? 'comm-grid' : 'stack'}>
    {(draft || offset > 0) && <section className="panel"><div className="panel-head"><h2>Draft and delivery history</h2></div><div className="panel-body stack">
      {!draft ? <p>No saved email drafts on this page.</p> : <>
        <label>Exact draft<select value={draft.id} onChange={(event) => { setSelected(event.target.value); setError(''); setResultNotice('') }} disabled={busy || refreshing}>
          {value.drafts.map((item) => {
            const status = value.deliveries.find((entry) => entry.draft_id === item.id)?.status
            return <option key={item.id} value={item.id}>{label(item.purpose)} · Revision {item.revision_no}{status ? ` · ${label(status)}` : ''} · {dateLabel(item.created_at)}</option>
          })}
        </select></label>
        <DraftReview key={draft.id} draft={draft} delivery={delivery} current={!!current} busy={blocked}
          events={value.delivery_events.filter((item) => item.draft_id === draft.id)}
          decide={(decision) => void action(async () => {
            await api.reviewEmail(id, draft.id, decision)
            setResultNotice(decision === 'approve' ? 'Exact draft approved. Sending requires separate authorization.' : 'Draft skipped.')
          })}
          send={() => void action(async () => {
            const saved = await api.sendEmail(id, draft.id)
            setResultNotice(`Delivery status recorded: ${label(saved.status)}.`)
          })}
          reconcile={(body) => void action(async () => {
            const saved = await api.reconcileEmail(id, draft.id, body)
            setResultNotice(`Delivery reconciled: ${label(saved.status)}.`)
          })} />
      </>}
      {(offset > 0 || value.has_more) && <div className="pagination">
        <button className="quiet" disabled={blocked || offset === 0} onClick={() => { setSelected(null); refresh(offset - 20) }}>Newer drafts</button>
        <button className="quiet" disabled={blocked || !value.has_more} onClick={() => { setSelected(null); refresh(offset + 20) }}>Older drafts</button>
      </div>}
    </div></section>}
    <section className="panel"><div className="panel-head"><h2>Compose email</h2><Icon name="mail" /></div><div className="panel-body stack">
      {!value.recipient && <p className="notice">The client needs a verified primary contact before an email can be drafted.</p>}
      {!!value.recipient && <p>Verified recipient <strong>{value.recipient}</strong></p>}
      {!slot && <p>Save an open clarification question or commit a project to start an email draft.</p>}
      {slot && value.recipient && <><label>Purpose<select value={slot.key} disabled={blocked} onChange={(event) => setSlotKey(event.target.value)}>
        {value.slots.map((item) => <option key={item.key} value={item.key}>{label(item.purpose)}{item.question ? ` · ${item.question}` : ''}</option>)}
      </select></label>
        {slot.question && <p>{slot.question}</p>}
        {value.deliveries.some((item) => item.slot_key === slot.key && item.status !== 'pending')
          ? <p>This email has a dispatch record. See delivery history.</p>
          : <PresentationForm key={`${slot.key}:${slot.latest_draft_id}`}
            initial={value.drafts.find((item) => item.id === slot.latest_draft_id)?.selection ?? standard}
            busy={blocked} canGenerate={value.drafting_available}
            save={(selection) => compose(slot, selection)} generate={() => compose(slot)} />}
      </>}
    </div></section></div>}
  </>
}

function PresentationForm({ initial, busy, canGenerate, save, generate }: {
  initial: Presentation; busy: boolean; canGenerate: boolean
  save: (value: Presentation) => void; generate: () => void
}) {
  const [selection, setSelection] = useState(initial)
  return <form className="stack" onSubmit={(event) => { event.preventDefault(); save(selection) }}>
    <div className="detail-grid">
      <label>Tone<select value={selection.tone} onChange={(event) => setSelection({ ...selection, tone: event.target.value as Presentation['tone'] })}>
        <option value="standard">Standard</option><option value="formal">Formal</option></select></label>
      <label>Detail<select value={selection.detail} onChange={(event) => setSelection({ ...selection, detail: event.target.value as Presentation['detail'] })}>
        <option value="summary">Summary</option><option value="detailed">Detailed</option></select></label>
      <label>Lead with<select value={selection.first} onChange={(event) => setSelection({ ...selection, first: event.target.value as Presentation['first'] })}>
        <option value="milestones">Milestones</option><option value="requirements">Requirements</option><option value="assignments">Assignments</option></select></label>
    </div>
    <div className="inline"><button className="secondary" disabled={busy}>Save new draft</button>
      {canGenerate && <button type="button" className="primary" onClick={generate} disabled={busy}>Draft with Communication Agent</button>}</div>
  </form>
}

function DraftReview({ draft, delivery, events, current, busy, decide, send, reconcile }: {
  draft: EmailDraft; delivery?: EmailDelivery; events: DeliveryEvent[]; current: boolean; busy: boolean
  decide: (decision: 'approve' | 'skip') => void; send: () => void; reconcile: (body: Reconciliation) => void
}) {
  const [reviewed, setReviewed] = useState(false)
  const [confirmed, setConfirmed] = useState(false)
  const audit = useRef<HTMLDetailsElement>(null)
  return <div className="stack">
    <div className="inline"><span className="badge" data-status={draft.decision === 'approve' ? 'completed' : 'waiting'}>
      {draft.decision === 'approve' ? 'Approved exact draft' : draft.decision === 'skip' ? 'Skipped exact draft' : 'Awaiting email review'}</span>
      {!current && <span className="badge">Historical draft</span>}
      {events.length > 0 && <button type="button" className="quiet small" onClick={() => {
        if (!audit.current) return
        audit.current.open = true
        audit.current.querySelector('summary')?.focus({ preventScroll: true })
        audit.current.scrollIntoView({ block: 'start' })
      }}>Jump to delivery history</button>}</div>
    <article className="mail-preview" aria-label="Exact email preview">
      <dl className="mail-preview-header"><div><dt>To</dt><dd>{draft.recipient}</dd></div><div><dt>Subject</dt><dd><strong>{draft.subject}</strong></dd></div></dl>
      <div className="mail-preview-body">{draft.body}</div>
    </article>
    <details className="disclosure"><summary>Draft provenance</summary>
      <dl className="detail-grid"><div><dt>Draft revision</dt><dd>{draft.revision_no}</dd></div>
        <div><dt>Contract revision ID</dt><dd className="mono">{draft.contract_revision_id}</dd></div></dl>
    </details>
    {current && !draft.decision && <><label className="check"><input type="checkbox" checked={reviewed}
      onChange={(event) => setReviewed(event.target.checked)} disabled={busy} />I reviewed this exact recipient, subject, and body.</label>
      <div className="inline">
        <button className="primary" disabled={!reviewed || busy} onClick={() => decide('approve')}>Approve exact draft</button>
        <button className="danger" disabled={!reviewed || busy} onClick={() => decide('skip')}>Skip email</button>
      </div></>}
    {delivery && <section className="stack delivery-status"><div className="inline"><h3>Delivery status</h3><span className="badge" data-status={delivery.status}>{label(delivery.status)}</span></div>
      {delivery.accepted_at && <p>Provider accepted <time dateTime={delivery.accepted_at}>{timeLabel(delivery.accepted_at)}</time></p>}
      {delivery.delivered_at && <p>Delivery confirmed <time dateTime={delivery.delivered_at}>{timeLabel(delivery.delivered_at)}</time></p>}
      {delivery.provider_message_id && <details className="quiet-disclosure"><summary>Provider message ID</summary><p className="mono">{delivery.provider_message_id}</p></details>}
      {delivery.last_error_code && <p className="notice" role="status">{label(delivery.last_error_code)}</p>}
      {current && delivery.status === 'pending' && <><h4>Send authorization</h4><label className="check"><input type="checkbox" checked={confirmed}
        onChange={(event) => setConfirmed(event.target.checked)} disabled={busy} />I authorize sending this approved email now.</label>
        <div><button className="primary" disabled={!confirmed || busy} onClick={() => { setConfirmed(false); send() }}>Send approved email</button></div></>}
      {['dispatching', 'uncertain', 'provider_accepted'].includes(delivery.status) &&
        <ReconcileForm key={delivery.status} delivery={delivery} busy={busy} save={reconcile} />}
    </section>}
    {events.length > 0 && <details className="disclosure" ref={audit} open><summary>Delivery audit history</summary><ol className="audit-timeline">
      {[...events].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)).map((item) => <li key={item.id}><strong>{label(item.event)}</strong>
        <small><time dateTime={item.created_at}>{timeLabel(item.created_at)}</time>
          {item.status && ` · ${label(item.status)}`}{item.evidence && ` · ${label(item.evidence)}`}</small></li>)}
    </ol></details>}
  </div>
}

function ReconcileForm({ delivery, busy, save }: { delivery: EmailDelivery; busy: boolean; save: (body: Reconciliation) => void }) {
  const [outcome, setOutcome] = useState<Reconciliation['outcome']>(delivery.status === 'dispatching' ? 'uncertain' : 'delivered')
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const providerId = String(form.get('provider') ?? '').trim()
    const evidence = outcome === 'uncertain' ? 'execution_stopped' :
      form.get('evidence') === 'recipient_confirmation' ? 'recipient_confirmation' : 'provider_activity'
    save({ delivery_id: delivery.id, expected_status: delivery.status, outcome, evidence,
      ...(providerId ? { provider_message_id: providerId } : {}), confirm: true })
  }
  return <form className="stack" onSubmit={submit}>
    <label>Reconciliation outcome<select value={outcome} onChange={(event) => setOutcome(event.target.value as Reconciliation['outcome'])}>
      {delivery.status === 'dispatching' ? <option value="uncertain">Original execution stopped, outcome uncertain</option> : <>
        <option value="delivered">Delivery confirmed</option><option value="failed">Provider confirmed failure</option>
        {delivery.status === 'uncertain' && <option value="provider_accepted">Provider acceptance confirmed</option>}
      </>}
    </select></label>
    {outcome !== 'uncertain' && <label>Evidence source<select key={outcome} name="evidence">
      <option value="provider_activity">Provider activity</option>
      {outcome === 'delivered' && <option value="recipient_confirmation">Recipient confirmed receipt</option>}
    </select></label>}
    {outcome !== 'uncertain' && outcome !== 'failed' && !delivery.provider_message_id &&
      <label>Exact provider message ID<input name="provider" required maxLength={256} /></label>}
    <label className="check"><input type="checkbox" required />I verified the evidence for this delivery attempt.</label>
    <div><button className="secondary" disabled={busy}>Record delivery outcome</button></div>
  </form>
}
