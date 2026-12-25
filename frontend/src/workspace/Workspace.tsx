import { useEffect, useState } from 'react'
import { Brand } from './Brand'
import type { Client, ID, Manager } from '../api/types'
import { errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { NewInitiation } from './NewInitiation'
import { RunWorkspace } from './RunWorkspace'
import { KnowledgeBase } from './KnowledgeBase'
import { ProjectPlanning } from './ProjectPlanning'
import { Staffing } from './Staffing'
import { CommittedProject, Projects } from './Projects'
import type { ProjectView } from './Projects'
import { Clarifications } from './Clarifications'
import { Communication } from './Communication'
import { Onboarding } from './Onboarding'
import { Dashboard } from './Dashboard'
import { readPages, matchesSearch, useDirectory } from './directory'
import { Clients, Employees } from './Directories'
import { Icon } from './Icon'
import type { IconName } from './Icon'
import { dateLabel, failureText, initiationReference, label, statusName, workflowLink } from './state'

type View = { kind: 'dashboard' | 'list' | 'new' | 'knowledge' | 'projects' | 'clients' | 'employees' }
  | { kind: 'run' | 'planning' | 'staffing' | 'clarifications' | 'communication' | 'onboarding'; id: ID }
  | { kind: 'project'; id: ID; section: ProjectView }

function readRoute(): View {
  const hash = location.hash
  if (hash === '#new') return { kind: 'new' }
  if (hash === '#knowledge') return { kind: 'knowledge' }
  if (hash === '#projects') return { kind: 'projects' }
  if (hash === '#clients') return { kind: 'clients' }
  if (hash === '#employees') return { kind: 'employees' }
  if (hash === '#initiations') return { kind: 'list' }
  const project = /^#projects\/([0-9a-f-]{36})(?:\/(onboarding|tasks|team))?$/i.exec(hash)
  if (project) {
    const section = project[2]?.toLowerCase()
    if (section === 'onboarding') return { kind: 'onboarding', id: project[1] }
    return { kind: 'project', id: project[1], section: section === 'tasks' || section === 'team' ? section : 'timeline' }
  }
  const run = /^#initiations\/([0-9a-f-]{36})(?:\/(planning|staffing|clarifications|communication))?$/i.exec(hash)
  if (!run) return { kind: 'dashboard' }
  const stage = run[2]?.toLowerCase()
  const kind = stage === 'staffing' || stage === 'planning' || stage === 'clarifications' || stage === 'communication' ? stage : 'run'
  return { kind, id: run[1] }
}

const titles: Record<View['kind'], string> = {
  dashboard: 'Dashboard', list: 'Initiations', new: 'New initiation', run: 'Contract workspace', planning: 'Project planning',
  knowledge: 'Knowledge base', staffing: 'Staffing and scheduling', projects: 'Projects', project: 'Committed project',
  clarifications: 'Clarifications', communication: 'Communication', onboarding: 'Onboarding report', clients: 'Clients', employees: 'Employees',
}

const navigation: { icon: IconName; route: string; kinds: View['kind'][]; text: string }[] = [
  { icon: 'dashboard', route: '#dashboard', kinds: ['dashboard'], text: 'Dashboard' },
  { icon: 'contracts', route: '#initiations', kinds: ['list', 'run', 'new', 'planning', 'staffing', 'clarifications', 'communication'], text: 'Initiations' },
  { icon: 'projects', route: '#projects', kinds: ['projects', 'project', 'onboarding'], text: 'Projects' },
  { icon: 'clients', route: '#clients', kinds: ['clients'], text: 'Clients' },
  { icon: 'team', route: '#employees', kinds: ['employees'], text: 'Employees' },
  { icon: 'knowledge', route: '#knowledge', kinds: ['knowledge'], text: 'Knowledge base' },
]

export function Workspace({ manager, api, onLogout }: { manager: Manager; api: WorkspaceApi; onLogout: () => void }) {
  const [view, setView] = useState(readRoute)
  const [clients, setClients] = useState<Client[]>([])
  const [issue, setIssue] = useState('')
  const [loading, setLoading] = useState(true)
  const [reload, setReload] = useState(0)
  const [collapsed, setCollapsed] = useState(false)
  const [menu, setMenu] = useState(false)

  useEffect(() => {
    const navigate = () => {
      setView(readRoute())
      setMenu(false)
      window.scrollTo(0, 0)
      document.getElementById('main-content')?.focus({ preventScroll: true })
    }
    window.addEventListener('hashchange', navigate)
    return () => window.removeEventListener('hashchange', navigate)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    readPages(api.clients, controller.signal).then((items) => {
      if (!controller.signal.aborted) { setClients(items); setIssue(''); setLoading(false) }
    }, (error: unknown) => {
      if (!controller.signal.aborted) { setIssue(errorText(error)); setLoading(false) }
    })
    return () => controller.abort()
  }, [api, reload])

  const scope = `${manager.organization_id}:${manager.profile_id}`
  const parent = navigation.find((item) => item.kinds.includes(view.kind))
  const nested = parent && parent.kinds[0] !== view.kind
  return <div className="app-shell" data-collapsed={collapsed}>
    <a className="skip-link" href="#main-content" onClick={(event) => {
      event.preventDefault(); document.getElementById('main-content')?.focus()
    }}>Skip to content</a>
    <aside className="sidebar" data-menu-open={menu} onKeyDown={(event) => {
      if (event.key === 'Escape' && menu) { setMenu(false); document.getElementById('mobile-nav-toggle')?.focus() }
    }}>
      <div className="sidebar-head">
        <a className="brand-link" href="#dashboard" aria-label="ClientLaunch AI home"><Brand /></a>
        <button id="mobile-nav-toggle" className="icon-button mobile-nav-toggle" type="button" aria-label={menu ? 'Close navigation' : 'Open navigation'}
          aria-expanded={menu} aria-controls="workspace-menu" onClick={() => setMenu(!menu)}><Icon name={menu ? 'close' : 'menu'} /></button>
      </div>
      <div id="workspace-menu" className="sidebar-menu">
        <div className="org"><span className="org-avatar" aria-hidden="true">{manager.organization_name.slice(0, 1)}</span>
          <div className="sidebar-label"><strong>{manager.organization_name}</strong><small>Workspace</small></div></div>
        <nav aria-label="Workspace">
          {navigation.map((item) => <a key={item.route} className="nav-item" href={item.route} aria-label={item.text}
            title={collapsed ? item.text : undefined} aria-current={item.kinds.includes(view.kind) ? (item.kinds[0] === view.kind ? 'page' : 'location') : undefined}
            onClick={() => setMenu(false)}><Icon name={item.icon} /><span className="sidebar-label">{item.text}</span></a>)}
        </nav>
        <div className="sidebar-foot"><span className="avatar" aria-hidden="true">{manager.display_name.slice(0, 1)}</span><div className="sidebar-label">
          <strong>{manager.display_name}</strong><small>Manager</small>
        </div><button type="button" className="icon-button" aria-label="Sign out" title="Sign out" onClick={onLogout}><Icon name="logout" /></button></div>
      </div>
    </aside>
    <main id="main-content" className="main" tabIndex={-1}>
      <div className="topbar"><button type="button" className="icon-button desktop-nav-toggle" aria-expanded={!collapsed}
        aria-controls="workspace-menu" aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'} title={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
        onClick={() => setCollapsed(!collapsed)}><Icon name="sidebar" /></button>
        <nav className="breadcrumbs" aria-label="Breadcrumb">
          <a href="#dashboard">Workspace</a><Icon name="next" size={13} />
          {nested && <><a href={parent.route}>{parent.text}</a><Icon name="next" size={13} /></>}
          <span aria-current="page">{view.kind === 'project' && view.section !== 'timeline' ? `Project ${view.section}` : titles[view.kind]}</span>
        </nav>
      </div>
      <div className="content">
        {issue && (view.kind === 'dashboard' || view.kind === 'clients' || view.kind === 'list' || view.kind === 'run' || view.kind === 'new' || view.kind === 'projects')
          && <div className="notice error" role="alert">{issue} <button className="quiet small" onClick={() => setReload(reload + 1)}>Reload directory</button></div>}
        {view.kind === 'dashboard' && <Dashboard api={api} clients={clients} manager={manager} clientCount={!loading && !issue ? clients.length : undefined} />}
        {view.kind === 'clients' && <Clients clients={clients} loading={loading} />}
        {view.kind === 'employees' && <Employees api={api} />}
        {view.kind === 'list' && <RunList api={api} clients={clients} />}
        {view.kind === 'new' && <NewInitiation api={api} scope={scope} clients={clients.filter((client) => client.is_active)} loadingClients={loading} />}
        {view.kind === 'run' && <RunWorkspace key={view.id} id={view.id} scope={scope} api={api} clients={clients} />}
        {view.kind === 'knowledge' && <KnowledgeBase api={api} scope={scope} />}
        {view.kind === 'planning' && <ProjectPlanning key={view.id} id={view.id} api={api} />}
        {view.kind === 'staffing' && <Staffing key={view.id} id={view.id} api={api} />}
        {view.kind === 'projects' && <Projects api={api} clients={clients} />}
        {view.kind === 'project' && <CommittedProject key={view.id} id={view.id} api={api} view={view.section} />}
        {view.kind === 'clarifications' && <Clarifications key={view.id} id={view.id} api={api} scope={scope} />}
        {view.kind === 'communication' && <Communication key={view.id} id={view.id} api={api} />}
        {view.kind === 'onboarding' && <Onboarding key={view.id} id={view.id} api={api} />}
      </div>
    </main>
  </div>
}

function RunList({ api, clients }: { api: WorkspaceApi; clients: Client[] }) {
  const [query, setQuery] = useState('')
  const [stage, setStage] = useState('')
  const [status, setStatus] = useState('')
  const [sort, setSort] = useState('recent')
  const [reload, setReload] = useState(0)
  const { items, issue } = useDirectory(api.initiations, reload)
  const clientById = new Map(clients.map((client) => [client.id, client]))
  const stages = [...new Set([stage, ...(items ?? []).map((run) => run.stage)])].filter(Boolean).sort()
  const statuses = [...new Set([status, ...(items ?? []).map((run) => run.workflow_status)])].filter(Boolean).sort()
  const shown = items?.filter((run) => {
    const client = clientById.get(run.client_id)
    return (!stage || run.stage === stage) && (!status || run.workflow_status === status)
      && matchesSearch(query, client?.name, client?.code, run.id, statusName(run), label(run.stage))
  }).sort((a, b) => (Date.parse(b.updated_at) - Date.parse(a.updated_at)) * (sort === 'recent' ? 1 : -1))

  return <>
    <header className="page-head"><div><h1>Initiations</h1><p>Start a contract review or resume a saved workflow.</p></div>
      <a href="#new" className="primary"><Icon name="plus" />New initiation</a></header>
    <section className="panel" aria-label="Initiation directory">
      <div className="directory-controls">
        <label>Search initiations<input type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Client or reference" /></label>
        <label>Stage<select value={stage} onChange={(event) => setStage(event.target.value)}>
          <option value="">All stages</option>{stages.map((value) => <option key={value} value={value}>{label(value)}</option>)}
        </select></label>
        <label>Status<select value={status} onChange={(event) => setStatus(event.target.value)}>
          <option value="">All statuses</option>{statuses.map((value) => <option key={value} value={value}>{label(value)}</option>)}
        </select></label>
        <label>Sort initiations<select value={sort} onChange={(event) => setSort(event.target.value)}>
          <option value="recent">Recently updated</option><option value="oldest">Least recently updated</option>
        </select></label>
        <button className="quiet" onClick={() => setReload((value) => value + 1)}>Refresh list</button>
      </div>
      {issue ? <p className="notice error inset" role="alert">{issue}</p> : !shown ? <p className="empty" role="status">Loading initiations…</p> :
        !items?.length ? <div className="empty"><h3>No initiations yet</h3><p>Start with a client and a text-based PDF.</p><a href="#new">Create an initiation</a></div> :
          !shown.length ? <p className="empty" role="status">No initiations match these filters.</p> :
            <div className="table-scroll"><table className="responsive-table directory-table initiation-table"><thead><tr>
              <th scope="col">Client and reference</th><th scope="col">Stage</th><th scope="col">Status</th><th scope="col">Updated</th>
            </tr></thead><tbody>{shown.map((run) => {
              const client = clientById.get(run.client_id)
              return <tr key={run.id}>
                <th scope="row"><a href={`#initiations/${run.id}`}>{client?.name ?? 'Contract initiation'}</a>
                  <small>{initiationReference(run.id, client?.code)}</small></th>
                <td data-label="Stage">{label(run.stage)}</td>
                <td data-label="Status"><span className="badge" data-status={run.workflow_status}>{statusName(run)}</span>
                  {run.workflow_status === 'failed' && <><small>{failureText(run)}</small><a href={workflowLink(run)}>Review failure</a></>}
                  {run.pending_action && run.workflow_status !== 'failed' && <small><a href={workflowLink(run)}>{label(run.pending_action)}</a></small>}</td>
                <td data-label="Updated"><time dateTime={run.updated_at}>{dateLabel(run.updated_at)}</time></td>
              </tr>
            })}</tbody></table></div>}
    </section>
  </>
}
