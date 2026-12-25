import { useEffect, useState } from 'react'
import type { Client, Initiation, Manager, Project } from '../api/types'
import { errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { Icon } from './Icon'
import type { IconName } from './Icon'
import { readPages } from './directory'
import { dateLabel, failureText, initiationReference, label, statusName, workflowLink } from './state'

export function Dashboard({ api, clients, manager, clientCount }: {
  api: WorkspaceApi; clients: Client[]; manager: Manager; clientCount?: number
}) {
  const [data, setData] = useState<{ runs: Initiation[]; projects: Project[] } | null>(null)
  const [issue, setIssue] = useState('')
  const [refresh, setRefresh] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    Promise.all([readPages(api.initiations, controller.signal), readPages(api.projects, controller.signal)]).then(
      ([runs, projects]) => { if (!controller.signal.aborted) {
        setData({ runs: runs.sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at)),
          projects: projects.sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)) }); setIssue('')
      } },
      (error: unknown) => { if (!controller.signal.aborted) setIssue(errorText(error)) },
    )
    return () => controller.abort()
  }, [api, refresh])
  const pending = data?.runs.filter((run) => run.pending_action)
  const failures = data?.runs.filter((run) => run.workflow_status === 'failed' && !run.pending_action)
  const active = data?.runs.filter((run) => ['draft', 'ready', 'running', 'waiting'].includes(run.workflow_status)
    && run.stage !== 'communication')
  const metrics: { label: string; icon: IconName; value?: number; href?: string; note?: string }[] = [
    { label: 'Active initiations', icon: 'contracts', value: active?.length, href: '#initiations' },
    { label: 'Pending actions', icon: 'clock', value: pending?.length },
    { label: 'Committed projects', icon: 'projects', value: data?.projects.length, href: '#projects' },
    { label: 'Verified client contacts', icon: 'clients', href: '#clients',
      value: clientCount === undefined ? undefined : clients.filter((client) => client.contact_verified_at).length,
      note: clientCount === undefined ? undefined : `of ${clientCount} active clients` },
  ]
  const visibleActive = active?.slice(0, 6) ?? []
  const clientName = (id: string) => clients.find((client) => client.id === id)?.name ?? 'Contract initiation'
  return <>
    <header className="page-head"><div><h1>Dashboard</h1><p>{manager.organization_name} · Project initiation overview</p></div>
      <a className="primary" href="#new"><Icon name="plus" />New initiation</a></header>
    {issue ? <div className="notice error inline" role="alert">{issue}
      <button className="secondary small" onClick={() => setRefresh((n) => n + 1)}>Retry dashboard</button></div>
      : !data && <p className="notice" role="status">Loading workspace activity…</p>}
    <div className="metrics-grid" aria-label="Workspace totals">
      {metrics.map((item) => {
        const content = <><span className="metric-label"><span className="metric-icon"><Icon name={item.icon} /></span>{item.label}</span>
          <span><strong>{item.value ?? '—'}</strong>{item.note && <small className="metric-note">{item.note}</small>}</span><Icon name="next" size={15} /></>
        return item.href ? <a className="metric" href={item.href} key={item.label}>{content}</a>
          : <button className="metric" type="button" key={item.label} onClick={() => document.getElementById('pending-actions')?.focus()}>{content}</button>
      })}
    </div>
    <div className="dashboard-grid">
      <section className="panel dashboard-active" aria-labelledby="active-heading">
        <div className="panel-head"><h2 id="active-heading">Active initiations</h2><a className="quiet small" href="#initiations">View all <Icon name="arrow" size={15} /></a></div>
        {data && (visibleActive.length ? <ul className="record-list">
          {visibleActive.map((run) => <li key={run.id}><a className="record-link" href={workflowLink(run)}>
            <span className="record-icon"><Icon name="contracts" /></span>
            <span><strong>{clientName(run.client_id)}</strong><small>{label(run.stage)} · {dateLabel(run.updated_at)}</small></span>
            <span className="badge" data-status={run.workflow_status}>{statusName(run)}</span>
          </a></li>)}</ul> : <p className="empty">No active initiations.</p>)}
      </section>
      <section className="panel" id="pending-actions" tabIndex={-1} aria-labelledby="pending-heading">
        <div className="panel-head"><h2 id="pending-heading">Pending actions</h2></div>
        {data && (pending?.length ? <ul className="record-list">{pending.slice(0, 6).map((run) => <li key={run.id}>
          <a className="record-link" href={workflowLink(run)}>
            <span className="record-icon amber"><Icon name="clock" /></span><span><strong>{label(run.pending_action ?? '')}</strong>
              <small>{clientName(run.client_id)}</small></span><Icon name="next" size={15} />
          </a></li>)}</ul> : <p className="empty">No recorded pending actions.</p>)}
        {(pending?.length ?? 0) > 6 && <div className="panel-body"><a href="#initiations">See all initiations</a></div>}
        {failures && failures.length > 0 && <div className="attention-list">
          <h3>Failed initiations ({failures.length})</h3>
          <ul className="record-list">{failures.slice(0, 3).map((run) => <li key={run.id}>
            <a className="record-link" href={workflowLink(run)}><span className="record-icon amber"><Icon name="contracts" /></span>
              <span><strong>{clientName(run.client_id)} · {label(run.stage)}</strong>
                <small>{initiationReference(run.id, clients.find((client) => client.id === run.client_id)?.code)}</small><small>{failureText(run)}</small></span>
              <Icon name="next" size={15} /></a></li>)}</ul>
          {failures.length > 3 && <div className="panel-body"><a href="#initiations">Review all initiations</a></div>}
        </div>}
      </section>
      <section className="panel dashboard-projects" aria-labelledby="recent-projects">
        <div className="panel-head"><h2 id="recent-projects">Recently committed projects</h2><a className="quiet small" href="#projects">View projects <Icon name="arrow" size={15} /></a></div>
        {data && (data.projects.length ? <ul className="record-list">{data.projects.slice(0, 5).map((project) => <li key={project.id}>
          <a className="record-link" href={`#projects/${project.id}`}><span className="record-icon"><Icon name="projects" /></span>
            <span><strong>{project.name}</strong><small>Starts {dateLabel(project.start_date)} · Deadline {dateLabel(project.deadline)}</small></span>
            <Icon name="next" size={15} />
          </a></li>)}</ul> : <p className="empty">No committed projects yet.</p>)}
      </section>
    </div>
  </>
}
