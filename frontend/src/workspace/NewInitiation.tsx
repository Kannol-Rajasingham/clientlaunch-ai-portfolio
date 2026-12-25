import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import type { Client, DocumentDetail, DocumentSummary, ID, Page, UploadResult } from '../api/types'
import { ApiError, errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { fingerprint, label, requestIntent } from './state'

export function NewInitiation({ api, clients, loadingClients, scope }: {
  api: WorkspaceApi; clients: Client[]; loadingClients: boolean; scope: string
}) {
  const [documents, setDocuments] = useState<Page<DocumentSummary> | null>(null)
  const [versions, setVersions] = useState<DocumentDetail | null>(null)
  const [offset, setOffset] = useState(0)
  const [versionOffset, setVersionOffset] = useState(0)
  const [revision, setRevision] = useState(0)
  const [client, setClient] = useState('')
  const [document, setDocument] = useState<ID>('')
  const [version, setVersion] = useState<ID>('')
  const [mode, setMode] = useState<'existing' | 'upload'>('existing')
  const [file, setFile] = useState<File | null>(null)
  const [title, setTitle] = useState('')
  const [attachToDocument, setAttachToDocument] = useState(false)
  const [posted, setPosted] = useState<UploadResult | null>(null)
  const [serverIssue, setServerIssue] = useState('')
  const [problem, setProblem] = useState('')
  const [progress, setProgress] = useState('')
  const busy = useRef(false)

  useEffect(() => {
    const controller = new AbortController()
    api.documents(offset, controller.signal).then((page) => {
      if (!controller.signal.aborted) { setDocuments(page); setServerIssue('') }
    }, (error: unknown) => { if (!controller.signal.aborted) setServerIssue(errorText(error)) })
    return () => controller.abort()
  }, [api, offset, revision])

  useEffect(() => {
    if (!document) return
    const controller = new AbortController()
    api.document(document, versionOffset, controller.signal).then((detail) => {
      if (!controller.signal.aborted) setVersions(detail)
    }, (error: unknown) => { if (!controller.signal.aborted) setServerIssue(errorText(error)) })
    return () => controller.abort()
  }, [api, document, versionOffset, revision])

  const chosen = versions?.document.id === document ? versions.versions : []
  const documentTitle = versions?.document.id === document ? versions.document.title :
    documents?.items.find((entry) => entry.id === document)?.title
  const picked = chosen.find((entry) => entry.id === version) ?? (posted?.document_id === document && posted.version.id === version ? posted.version : null)
  const activeUpload = posted && (chosen.find((entry) => entry.id === posted.version.id) ?? posted.version)

  useEffect(() => {
    if (activeUpload?.status !== 'processing') return
    const timer = setTimeout(() => setRevision(revision + 1), 3500)
    return () => clearTimeout(timer)
  }, [activeUpload, revision])

  function selectDocument(id: ID) {
    setDocument(id); setVersion(''); setVersionOffset(0); setVersions(null); setPosted(null)
  }

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!file || busy.current) return
    if (!/\.pdf$/i.test(file.name) || file.size === 0 || file.size > 10 * 1024 * 1024) {
      setProblem('Select a nonempty PDF no larger than 10 MB.'); return
    }
    const parent = attachToDocument ? document : null
    if (attachToDocument && !parent) { setProblem('Select the document for this version first.'); return }
    const cleanTitle = title.trim()
    if (!parent && !cleanTitle) { setProblem('Enter a document title.'); return }
    busy.current = true; setProgress('Preparing PDF…'); setProblem('')
    try {
      const digest = await fingerprint(await file.arrayBuffer())
      const intent = await requestIntent(scope, 'upload', { parent, title: parent ? null : cleanTitle, digest })
      const body = new FormData()
      body.set('file', file, file.name)
      if (!parent) body.set('title', cleanTitle)
      const reconcile = intent.replay
      setProgress(reconcile ? 'Checking the previous upload…' : 'Uploading and validating PDF…')
      const result = await api.upload(body, intent.key, parent, reconcile)
      if (result.version.status === 'parsed' || result.version.status === 'failed') intent.complete()
      setPosted(result); setVersionOffset(0); setOffset(0)
      setDocument(result.document_id); setVersion(result.version.id); setRevision(revision + 1)
      if (result.version.status === 'parsed') setMode('existing')
    } catch (error) {
      setProblem(errorText(error))
    } finally { busy.current = false; setProgress('') }
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!client || !picked || picked.status !== 'parsed' || mode !== 'existing' || busy.current) return
    busy.current = true; setProgress('Saving initiation…'); setProblem('')
    try {
      const payload = { client_id: client, sow_version_id: picked.id }
      const intent = await requestIntent(scope, 'create', payload)
      const run = await api.create(payload, intent.key)
      location.hash = `initiations/${run.id}`
      intent.complete()
    } catch (error) { setProblem(errorText(error)) }
    finally { busy.current = false; setProgress('') }
  }

  return <>
    <header className="page-head"><div><h1>New initiation</h1><p>Choose a client and pin a private PDF version for analysis.</p></div></header>
    <div className="form-area">
      <section className="panel"><div className="panel-head"><h2>Client</h2></div><div className="panel-body">
        <label>Client organization<select value={client} onChange={(event) => setClient(event.target.value)} disabled={!!progress || loadingClients}>
          <option value="">{loadingClients ? 'Loading directory…' : clients.length ? 'Select a client' : 'No active clients'}</option>
          {clients.map((entry) => <option key={entry.id} value={entry.id}>{entry.name} ({entry.code})</option>)}
        </select></label>
      </div></section>
      <section className="panel"><div className="panel-head"><h2>Statement of work</h2><button className="quiet small" disabled={!!progress} onClick={() => setRevision(revision + 1)}>Refresh documents</button></div>
        <div className="panel-body stack">
          {serverIssue && <p className="notice error" role="alert">{serverIssue}</p>}
          <div className="segmented" aria-label="Document source">
            <button type="button" aria-pressed={mode === 'existing'} disabled={!!progress} onClick={() => setMode('existing')}>Existing document</button>
            <button type="button" aria-pressed={mode === 'upload'} disabled={!!progress} onClick={() => setMode('upload')}>Upload PDF</button>
          </div>
          {(mode === 'existing' || attachToDocument) && <>
            <label>Document<select value={document} disabled={!!progress} onChange={(event) => selectDocument(event.target.value)}>
              <option value="">{!documents ? 'Loading documents…' : documents.items.length ? 'Select a document' : 'No documents on this page'}</option>
              {document && !documents?.items.some((entry) => entry.id === document) && <option value={document}>{versions?.document.title ?? 'Selected document'}</option>}
              {documents?.items.map((entry) => <option value={entry.id} key={entry.id}>{entry.title}</option>)}
            </select></label>
            {documentTitle && <p className="muted">Selected document <strong>{documentTitle}</strong></p>}
            {documents && (offset > 0 || documents.items.length === documents.limit) && <div className="inline">
              <button className="quiet small" disabled={offset === 0 || !!progress} onClick={() => setOffset(offset - documents.limit)}>Previous documents</button>
              <button className="quiet small" disabled={documents.items.length < documents.limit || !!progress} onClick={() => setOffset(offset + documents.limit)}>Next documents</button>
            </div>}
          </>}
          {mode === 'existing' && document && <>
            <label>PDF version<select value={version} disabled={!!progress} onChange={(event) => setVersion(event.target.value)}>
              <option value="">{versions ? 'Select a version' : 'Loading versions…'}</option>
              {picked && !chosen.some((entry) => entry.id === picked.id) && <option value={picked.id}>Version {picked.version_no} · {label(picked.status)}</option>}
              {chosen.map((entry) => <option key={entry.id} value={entry.id}>Version {entry.version_no} · {label(entry.status)}{entry.page_count ? ` · ${entry.page_count} pages` : ''}</option>)}
            </select></label>
            {versions && (versionOffset > 0 || chosen.length === versions.limit) && <div className="inline">
              <button className="quiet small" disabled={!versionOffset || !!progress} onClick={() => setVersionOffset(versionOffset - versions.limit)}>Previous versions</button>
              <button className="quiet small" disabled={chosen.length < versions.limit || !!progress} onClick={() => setVersionOffset(versionOffset + versions.limit)}>Next versions</button>
            </div>}
          </>}
          {mode === 'upload' && <form className="stack" onSubmit={upload}>
            <label className="check"><input type="checkbox" checked={attachToDocument} disabled={!!progress}
              onChange={(event) => setAttachToDocument(event.target.checked)} /> Add a version to an existing document</label>
            {!attachToDocument && <label>Document title<input required maxLength={120} value={title} disabled={!!progress}
              onChange={(event) => setTitle(event.target.value)} /></label>}
            <label className="file-control">PDF file<input type="file" accept="application/pdf,.pdf" required disabled={!!progress}
              onChange={(event) => { setFile(event.target.files?.[0] ?? null); setProblem('') }} />
              <small>Text-based PDF, up to 10 MB and 30 pages.</small></label>
            {file && <p className="muted">Selected file <strong>{file.name}</strong></p>}
            <div><button className="secondary" disabled={!!progress || !file}>Upload and validate</button></div>
          </form>}
          {activeUpload && <p className="notice" role="status">Version {activeUpload.version_no} · {label(activeUpload.status)}
            {activeUpload.error_code && ` · ${errorText(new ApiError(422, activeUpload.error_code))}`}
            {activeUpload.status === 'processing' && ' · Checking status automatically.'}</p>}
          {mode === 'upload' && activeUpload?.status === 'parsed' && <button className="quiet" onClick={() => setMode('existing')}>Use validated version</button>}
          {picked && picked.status !== 'parsed' && !activeUpload && <p className="notice">Only a validated PDF can be used for analysis.</p>}
        </div>
      </section>
      {progress && <div className="notice inline" role="status"><progress aria-label={progress} />{progress}</div>}
      {problem && <p className="notice error" role="alert">{problem}</p>}
      <form onSubmit={create} className="form-actions"><a href="#initiations" className="quiet">Cancel</a>
        <button className="primary" disabled={!!progress || !client || mode !== 'existing' || picked?.status !== 'parsed'}>Create initiation</button></form>
    </div>
  </>
}
