import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import type { ID, KnowledgeDetail, KnowledgeHit, KnowledgeSource, KnowledgeVersion } from '../api/types'
import { ApiError, errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { matchesSearch, useDirectory, useDirectoryDetails } from './directory'
import { fingerprint, label, requestIntent } from './state'

export function knowledgeSourceLabel(source: KnowledgeSource): string {
  const pages = source.page_start === source.page_end ? `p. ${source.page_start}` : `pp. ${source.page_start}–${source.page_end}`
  return `${source.title} · v${source.version_no} · ${pages}${source.section ? ` · ${source.section}` : ''}`
}

export function KnowledgeBase({ api, scope }: { api: WorkspaceApi; scope: string }) {
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState<ID | null>(null)
  const [offset, setOffset] = useState(0)
  const [refresh, setRefresh] = useState(0)
  const [history, setHistory] = useState<{ revision: number; offset: number; value?: KnowledgeDetail; issue?: string } | null>(null)
  const [panel, setPanel] = useState<'upload' | 'append' | 'search' | null>(null)
  const [filename, setFilename] = useState('')
  const [results, setResults] = useState<KnowledgeHit[] | null>(null)
  const [issue, setIssue] = useState('')
  const [success, setSuccess] = useState('')
  const [busy, setBusy] = useState('')
  const operation = useRef(false)
  const panelRef = useRef<HTMLElement>(null)
  const versionsRef = useRef<HTMLElement>(null)
  const { items: library, issue: readIssue } = useDirectory(api.knowledgeList, refresh)
  const loadLatest = useCallback((id: ID, signal: AbortSignal) => api.knowledgeDetail(id, 0, signal), [api])
  const details = useDirectoryDetails(library, loadLatest, refresh)

  useEffect(() => { if (selected) versionsRef.current?.focus() }, [selected])
  useEffect(() => { if (panel) panelRef.current?.focus() }, [panel])

  useEffect(() => {
    if (!selected || !offset) return
    const controller = new AbortController()
    api.knowledgeDetail(selected, offset, controller.signal).then(
      (value) => { if (!controller.signal.aborted) setHistory({ revision: refresh, offset, value }) },
      (cause: unknown) => { if (!controller.signal.aborted) setHistory({ revision: refresh, offset, issue: errorText(cause) }) },
    )
    return () => controller.abort()
  }, [api, offset, refresh, selected])

  const latest = selected ? details?.get(selected) : undefined
  const older = history?.revision === refresh && history.offset === offset ? history : undefined
  const versionRead = offset ? older : latest
  const current = versionRead?.value
  const documents = library?.filter((item) => matchesSearch(filter, item.title))
  const append = panel === 'append'

  function togglePanel(next: typeof panel) {
    setPanel(panel === next ? null : next); setFilename(''); setIssue('')
  }

  function choose(id: ID | null) {
    setSelected(id); setHistory(null); setOffset(0); setIssue(''); setPanel(null)
  }

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (operation.current) return
    const form = new FormData(event.currentTarget)
    const file = form.get('file')
    if (!(file instanceof File) || !file.size || file.size > 10 * 1024 * 1024 || !/\.pdf$/i.test(file.name)) {
      setIssue('Select a nonempty PDF no larger than 10 MB.'); return
    }
    const parent = append ? selected : null
    const title = parent ? null : String(form.get('title') ?? '').trim()
    if ((!parent && !title) || (append && !parent)) {
      setIssue('Provide a title or select an existing knowledge document.'); return
    }
    operation.current = true; setBusy('Uploading private PDF…'); setIssue(''); setSuccess('')
    try {
      const digest = await fingerprint(await file.arrayBuffer())
      const intent = await requestIntent(scope, 'knowledge-upload', { parent, title, digest })
      if (parent) form.delete('title')
      else form.set('title', title!)
      // Reuse the same intent if the private upload response was interrupted.
      const result = await api.knowledgeUpload(form, intent.key, parent, false)
      intent.complete()
      choose(result.document_id); setFilename(''); setFilter('')
      setSuccess(`Version ${result.version.version_no} uploaded. Index the PDF from its version history.`)
      setRefresh((value) => value + 1)
    } catch (cause) { setIssue(errorText(cause)) }
    finally { operation.current = false; setBusy('') }
  }

  async function index(version: KnowledgeVersion) {
    if (!current || operation.current) return
    operation.current = true; setBusy('Indexing PDF…'); setIssue(''); setSuccess('')
    try {
      const saved = await api.indexKnowledge(current.document.id, version, current.active_id, version.status === 'processing')
      if (saved.error_code) setIssue(errorText(new ApiError(503, saved.error_code)))
      else if (saved.status === 'indexed') setSuccess(`Version ${saved.version_no} is indexed and active.`)
      setResults(null)
    } catch (cause) { setIssue(errorText(cause)) }
    finally { setRefresh((value) => value + 1); operation.current = false; setBusy('') }
  }

  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (operation.current) return
    const query = String(new FormData(event.currentTarget).get('query') ?? '').trim()
    if (query.length < 3) { setIssue('Enter at least three characters to search.'); return }
    operation.current = true; setIssue(''); setSuccess(''); setBusy('Searching knowledge…'); setResults(null)
    try { setResults(await api.searchKnowledge(query)) }
    catch (cause) { setIssue(errorText(cause)) }
    finally { operation.current = false; setBusy('') }
  }

  return <>
    <header className="page-head"><div><h1>Knowledge Base</h1><p>Index private company PDFs for project planning.</p></div>
      <div className="inline"><button className="secondary" aria-expanded={panel === 'search'} disabled={!!busy} onClick={() => togglePanel('search')}>Semantic search</button>
        <button className="primary" aria-expanded={panel === 'upload'} disabled={!!busy} onClick={() => togglePanel('upload')}>Upload document</button></div></header>
    {readIssue && <p className="notice error" role="alert">{readIssue}</p>}
    {issue && <p className="notice error" role="alert">{issue}</p>}
    {busy && <p className="notice" role="status">{busy}</p>}
    {success && <p className="notice success" role="status">{success}</p>}
    {(panel === 'upload' || append) && <section className="panel" ref={panelRef} tabIndex={-1} aria-label="Knowledge upload"><div className="panel-head">
      <h2>{append ? `Upload version to ${latest?.value?.document.title ?? 'selected document'}` : 'Upload a knowledge PDF'}</h2></div>
      <form className="panel-body stack" key={panel} onSubmit={upload}>
        {!append && <label>Document title<input name="title" maxLength={120} required disabled={!!busy} /></label>}
        <label>Knowledge PDF<input name="file" type="file" accept=".pdf,application/pdf" required disabled={!!busy}
          onChange={(event) => setFilename(event.target.files?.[0]?.name ?? '')} /></label>
        {filename && <p className="muted">Selected file <strong>{filename}</strong></p>}
        <div><button className="primary" type="submit" disabled={!!busy}>Upload PDF</button></div>
      </form>
    </section>}
    {panel === 'search' && <section className="panel" ref={panelRef} tabIndex={-1} aria-label="Semantic search"><div className="panel-head"><h2>Search indexed knowledge</h2></div>
      <form className="panel-body stack" onSubmit={search}>
        <label>Search query<input name="query" minLength={3} maxLength={400} required disabled={!!busy} /></label>
        <div><button className="primary" type="submit" disabled={!!busy}>Search knowledge</button></div>
      </form>
      {results && <div className="panel-body stack">
        <p role="status">{results.length ? `${results.length} matching ${results.length === 1 ? 'passage' : 'passages'}` : 'No indexed passages were returned.'}</p>
        {results.map((hit) => <div className="quote" key={hit.chunk_id}>
          <h3>{knowledgeSourceLabel(hit)}</h3><blockquote>{hit.text}</blockquote><small>Cosine similarity {hit.similarity.toFixed(3)}</small>
        </div>)}
      </div>}
    </section>}
    <section className="panel">
      <div className="panel-head"><h2>Knowledge documents</h2><button className="quiet small" disabled={!!busy} onClick={() => setRefresh((value) => value + 1)}>Refresh library</button></div>
      <div className="directory-controls"><label>Search documents<input type="search" value={filter}
        onChange={(event) => setFilter(event.target.value)} placeholder="Document name" /></label></div>
      {!readIssue && (!documents ? <p className="empty" role="status">Loading documents…</p> : !documents.length ?
        <p className="empty" role="status">{library?.length ? 'No documents match this search.' : 'No knowledge documents uploaded.'}</p> :
        <div className="table-scroll"><table className="responsive-table directory-table knowledge-table"><thead><tr>
          <th scope="col">Document</th><th scope="col">Active version</th><th scope="col">Latest version status</th><th scope="col">Actions</th>
        </tr></thead><tbody>{documents.map((item) => {
          const result = details?.get(item.id)
          const active = result?.value?.items.find((version) => version.is_active)
          const newest = result?.value?.items[0]
          return <tr key={item.id} data-selected={selected === item.id}>
            <th scope="row">{item.title}</th>
            <td data-label="Active version">{active ? `Version ${active.version_no}` : result?.value?.active_id ? 'See older versions'
              : result?.value ? 'None' : result?.issue ? 'Unavailable' : 'Loading…'}</td>
            <td data-label="Latest version status">{newest ? <><span className="badge" data-status={newest.status}>{label(newest.status)}</span>
              <small>Version {newest.version_no}</small></> : result?.value ? 'No versions' : result?.issue ? 'Unavailable' : 'Loading…'}</td>
            <td><button id={`knowledge-action-${item.id}`} className="secondary small" disabled={!!busy} aria-expanded={selected === item.id} aria-controls={selected === item.id ? 'knowledge-versions' : undefined}
              aria-label={`${selected === item.id ? 'Hide versions for' : 'Manage versions for'} ${item.title}`}
              onClick={() => choose(selected === item.id ? null : item.id)}>{selected === item.id ? 'Hide versions' : 'Versions'}</button></td>
          </tr>
        })}</tbody></table></div>)}
    </section>
    {selected && <section className="panel" id="knowledge-versions" ref={versionsRef} tabIndex={-1} aria-label="Document versions"><div className="panel-head">
      <h2>{latest?.value?.document.title ?? 'Document versions'}</h2>
      <div className="inline"><button className="secondary small" aria-expanded={append} disabled={!!busy || !latest?.value} onClick={() => togglePanel('append')}>Upload new version</button>
        <button className="quiet small" disabled={!!busy} onClick={() => { document.getElementById(`knowledge-action-${selected}`)?.focus(); choose(null) }}>Close versions</button></div>
    </div><div className="panel-body stack">
      {versionRead?.issue ? <p className="notice error" role="alert">{versionRead.issue}</p> : !current && <p role="status">Loading versions…</p>}
      {current && <div className="table-scroll"><table className="responsive-table">
        <thead><tr><th scope="col">Version</th><th scope="col">Index status</th><th scope="col">Action</th></tr></thead>
        <tbody>{current.items.map((version) => <tr key={version.id}>
          <th scope="row">Version {version.version_no}</th>
          <td data-label="Index status"><span className="badge" data-status={version.status}>{version.is_active ? 'Indexed · Active' : label(version.status)}</span>
            {version.error_code && <small>{errorText(new ApiError(503, version.error_code))}</small>}</td>
          <td>{version.status !== 'indexed' && <button type="button" className="secondary small"
            disabled={!!busy || (version.status === 'processing' && !version.recovery_available)}
            onClick={() => void index(version)}>{version.status === 'processing' ? 'Recover index' : version.status === 'failed' ? 'Retry index' : 'Index PDF'}</button>}</td>
        </tr>)}</tbody>
      </table></div>}
      {(offset > 0 || current?.has_more) && <div className="inline">
        {offset > 0 && <button className="quiet" disabled={!!busy} onClick={() => setOffset(Math.max(0, offset - (current?.limit ?? offset)))}>Newer versions</button>}
        {current?.has_more && <button className="quiet" disabled={!!busy} onClick={() => setOffset(offset + current.limit)}>Older versions</button>}
      </div>}
    </div></section>}
  </>
}
