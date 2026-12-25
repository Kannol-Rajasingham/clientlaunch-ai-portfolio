import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import type { ClarificationStatus, Resolution, Reply, SavedQuestion } from '../api/communication'
import type { ID, Revision } from '../api/types'
import { errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { dateLabel, label, requestIntent } from './state'

const resolutions: Record<Resolution, string> = {
  record_only: 'Record reply and keep issue open', commencement: 'Set commencement date',
  deadline: 'Set project deadline', objective: 'Add the confirmed objective', scope: 'Add the confirmed deliverable',
  timing: 'Set the unresolved contractual date', term: 'Fill the stated placeholder',
  alternative: 'Select a stated alternative', prerequisite: 'Link the confirmed prerequisite ID',
}

export function Clarifications({ api, id, scope }: { api: WorkspaceApi; id: ID; scope: string }) {
  const [status, setStatus] = useState<ClarificationStatus | null>(null)
  const [revision, setRevision] = useState<Revision | null>(null)
  const [reload, setReload] = useState(0)
  const [readError, setReadError] = useState('')
  const [failure, setFailure] = useState('')
  const [message, setMessage] = useState('')
  const [active, setActive] = useState<{ question: SavedQuestion; correct: boolean } | null>(null)
  const [busy, setBusy] = useState(false)
  const working = useRef(false)
  const replyTrigger = useRef<HTMLButtonElement | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    api.clarifications(id, controller.signal).then(async (saved) => {
      const contract = await api.revision(id, saved.contract_revision_id, controller.signal)
      if (!controller.signal.aborted) { setStatus(saved); setRevision(contract); setReadError('') }
    }).catch((error: unknown) => { if (!controller.signal.aborted) setReadError(errorText(error)) })
    return () => controller.abort()
  }, [api, id, reload])

  async function act(action: () => Promise<void>) {
    if (working.current || readError) return
    working.current = true; setBusy(true); setFailure(''); setMessage('')
    try { await action() }
    catch (error) { setFailure(errorText(error)) }
    finally { working.current = false; setBusy(false); setReload((value) => value + 1) }
  }

  return <>
    <header className="page-head"><div><h1>Clarifications</h1>
      {revision && <p>Contract revision {revision.revision_no} · {label(status?.stage ?? '')}</p>}</div>
      <div className="inline"><a className="secondary" href={`#initiations/${id}`}>Contract workspace</a>
        <button className="secondary" disabled={busy} onClick={() => setReload((value) => value + 1)}>Refresh</button></div>
    </header>
    {readError && <p className="notice error" role="alert">{readError}</p>}
    {failure && <p className="notice error" role="alert">{failure}</p>}
    {message && <p className="notice success" role="status">{message}</p>}
    {busy && <p className="notice" role="status">Saving clarification…</p>}
    {!status && !readError && <p role="status">Loading clarifications…</p>}
    {status && <section className="panel"><div className="panel-head"><h2>Open contractual issues</h2></div>
      <div className="panel-body stack">
        {status.questions.length === 0 && <p>No unresolved contractual blockers on this revision.</p>}
        {status.questions.map((item) => {
          const saved = status.history.find((entry) => entry.question.key === item.key && entry.contract_revision_id === status.contract_revision_id
            && entry.state === 'open')
          return <article className="record-section stack" key={item.key}>
            <div><h3>{label(item.issue.code)}</h3><p>{item.question}</p>
              {item.issue.blocks && <small className="badge" data-status="waiting">Blocks {label(item.issue.blocks)}</small>}</div>
            {[...new Set(item.evidence_ids)].map((ref) => {
              const span = revision?.evidence.spans.find((entry) => entry.id === ref)
              return span && <details className="disclosure" key={ref}><summary>{span.source === 'sow' ? `PDF page ${span.page}` : label(span.source)}</summary>
                <blockquote className="quote evidence-text">{span.quotation}</blockquote><small className="mono">{ref}</small></details>
            })}
            {status.can_record && <div className="inline">
              {saved ? <><button className="primary small" disabled={busy || !!readError}
                onClick={(event) => { replyTrigger.current = event.currentTarget; setActive({ question: saved, correct: false }); setFailure('') }}>Record reply</button>
                <a href={`#initiations/${id}/communication`}>Review clarification email</a></> :
                <button className="secondary small" disabled={busy || !!readError} onClick={() => void act(async () => {
                  await api.saveQuestion(id, status.contract_revision_id, item.key)
                  setMessage('Clarification question saved.')
                })}>Save question</button>}
            </div>}
          </article>
        })}
      </div></section>}
    {status && active && status.can_record && (active.correct
      ? active.question.answer_revision_id === status.contract_revision_id
      : active.question.contract_revision_id === status.contract_revision_id) &&
        <ReplyForm key={active.question.id} item={active.question} busy={busy || !!readError}
        cancel={() => { setActive(null); replyTrigger.current?.focus() }} save={(reply) => void act(async () => {
          const expected = status.contract_revision_id
          const intent = await requestIntent(scope, 'clarification-reply', { id, expected, question: active.question.id, correct: active.correct, reply })
          await api.recordReply(id, expected, active.question.id, reply, active.correct, intent.key)
          intent.complete(); setActive(null)
          setMessage('Reply recorded in a new contract revision. The workspace reflects the recalculated readiness gates.')
        })} />}
    {status && <section className="panel"><div className="panel-head"><h2>Question and reply history</h2></div><div className="panel-body stack">
      {status.history.length === 0 && <p>No questions saved yet.</p>}
      {status.history.map((item) => <article className="record-section stack" key={item.id}><h3>{item.question.question}</h3>
        <p>{label(item.state)} · {dateLabel(item.created_at)}</p>
        {item.response && <><blockquote className="quote evidence-text">{item.response}</blockquote>
          <small>{label(item.response_source ?? '')} · Recorded {item.recorded_at ? dateLabel(item.recorded_at) : ''}
            {item.supersedes_id && ' · Corrected reply'}</small></>}
        {item.state === 'answered' && item.answer_revision_id === status.contract_revision_id && status.can_record &&
          <div><button className="quiet small" disabled={busy || !!readError}
            onClick={(event) => { replyTrigger.current = event.currentTarget; setActive({ question: item, correct: true }) }}>Correct recorded reply</button></div>}
      </article>)}
    </div></section>}
  </>
}

function ReplyForm({ item, busy, save, cancel }: {
  item: SavedQuestion; busy: boolean; save: (reply: Reply) => void; cancel: () => void
}) {
  const [mode, setMode] = useState<Resolution>('record_only')
  const panel = useRef<HTMLElement>(null)
  const dateMode = mode === 'deadline' || mode === 'commencement' || mode === 'timing'
  useEffect(() => { panel.current?.focus() }, [])

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    save({ source: values.get('source') === 'manager_input' ? 'manager_input' : 'recorded_client_reply',
      response: String(values.get('response') ?? '').trim(), resolution: mode,
      ...(mode !== 'record_only' ? { value: String(values.get('value') ?? '').trim() } : {}), confirm: true })
  }

  return <section className="panel" ref={panel} tabIndex={-1} aria-labelledby="reply-heading"><div className="panel-head"><h2 id="reply-heading">{item.state === 'answered' ? 'Correct recorded reply' : 'Record clarification reply'}</h2></div>
    <form className="panel-body stack" onSubmit={submit}>
      <p>{item.question.question}</p>
      <label>Reply provenance<select name="source"><option value="recorded_client_reply">Recorded client reply</option>
        <option value="manager_input">Manager input</option></select></label>
      <label>Exact reply<textarea name="response" rows={4} required maxLength={600} /></label>
      <label>Apply reply<select value={mode} onChange={(event) => setMode(event.target.value as Resolution)}>
        {item.question.resolutions.map((entry) => <option value={entry} key={entry}>{resolutions[entry]}</option>)}</select></label>
      {mode !== 'record_only' && <label>Exact value from the reply<input key={mode} name="value" type={dateMode ? 'date' : 'text'} required maxLength={600} /></label>}
      <label className="check"><input type="checkbox" required />I confirm this reply and authorize a new contract revision.</label>
      <div className="inline"><button className="primary" disabled={busy}>Save reply and recalculate readiness</button>
        <button type="button" className="secondary" onClick={cancel} disabled={busy}>Cancel</button></div>
    </form></section>
}
