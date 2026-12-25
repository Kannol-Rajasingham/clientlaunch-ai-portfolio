import { useEffect, useMemo, useState } from 'react'
import type { Client, ID, ProjectDetail } from '../api/types'
import { errorText } from '../api/workspace'
import type { WorkspaceApi } from '../api/workspace'
import { Icon } from './Icon'
import { dateLabel, dateRange, hours } from './state'
import { matchesSearch, useDirectory, useDirectoryDetails } from './directory'
import { TaskDetails, Timeline } from './Timeline'

const projectSections = { timeline: 'Timeline', tasks: 'Tasks', team: 'Team' } as const
export type ProjectView = keyof typeof projectSections

export function Projects({ api, clients }: { api: WorkspaceApi; clients: Client[] }) {
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState('recent')
  const [limit, setLimit] = useState(12)
  const [revision, setRevision] = useState(0)
  const { items, issue } = useDirectory(api.projects, revision)
  const { items: runs, issue: clientIssue } = useDirectory(api.initiations, revision)
  const clientByRun = useMemo(() => {
    const byId = new Map(clients.map((client) => [client.id, client]))
    return new Map(runs?.map((run) => [run.id, byId.get(run.client_id)]))
  }, [clients, runs])
  const shown = useMemo(() => items?.filter((project) => {
    const client = clientByRun.get(project.initiation_id)
    return matchesSearch(query, project.name, client?.name, client?.code, project.id)
  }).sort((a, b) => sort === 'name' ? a.name.localeCompare(b.name)
    : sort === 'deadline' ? a.deadline.localeCompare(b.deadline) : Date.parse(b.created_at) - Date.parse(a.created_at)), [items, clientByRun, query, sort])
  const visible = useMemo(() => shown?.slice(0, limit) ?? null, [shown, limit])
  const details = useDirectoryDetails(visible, api.project, revision)
  return <>
    <header className="page-head"><div><h1>Projects</h1><p>Approved work and reserved capacity</p></div>
      <button className="secondary" onClick={() => setRevision((value) => value + 1)}>Refresh projects</button></header>
    <section className="panel" aria-label="Project directory">
      <div className="directory-controls">
        <label>Search projects<input type="search" value={query} placeholder="Project or client"
          onChange={(event) => { setQuery(event.target.value); setLimit(12) }} /></label>
        <label>Sort projects<select value={sort} onChange={(event) => { setSort(event.target.value); setLimit(12) }}>
          <option value="recent">Recently committed</option><option value="name">Project name A–Z</option><option value="deadline">Earliest deadline</option>
        </select></label>
      </div>
      {clientIssue && <p className="notice error inset" role="alert">Client names could not be loaded. Refresh projects to retry.</p>}
      {issue ? <p className="notice error inset" role="alert">{issue}</p> : !visible ? <p className="empty" role="status">Loading projects…</p> :
        !visible.length ? <p className="empty" role="status">{items?.length ? 'No projects match this search.' : 'No approved projects yet.'}</p> :
          <div className="table-scroll"><table className="responsive-table directory-table project-table"><thead><tr>
            <th scope="col">Project</th><th scope="col">Schedule</th><th scope="col">Team and work</th>
          </tr></thead><tbody>{visible.map((item) => {
            const detail = details?.get(item.id)
            const tasks = detail?.value?.tasks
            const completion = tasks?.map((task) => task.planned_end).sort().at(-1)
            const client = clientByRun.get(item.initiation_id)
            return <tr key={item.id}>
              <th scope="row"><a href={`#projects/${item.id}`}>{item.name}</a>
                <small>{client?.name ?? (runs || clientIssue ? 'Client unavailable' : 'Loading client…')}</small></th>
              <td data-label="Schedule"><span>Deadline {dateLabel(item.deadline)}</span><small>Starts {dateLabel(item.start_date)}</small>
                {completion && <small>Scheduled finish {dateLabel(completion)}</small>}</td>
              <td data-label="Team and work">{tasks ? <>
                {new Set(tasks.map((task) => task.employee_id)).size} assigned · {tasks.length} {tasks.length === 1 ? 'task' : 'tasks'}
                <small>{hours(tasks.reduce((total, task) => total + task.effort_minutes, 0))} scheduled effort</small>
              </> : detail?.issue ? 'Project summary unavailable' : 'Loading project summary…'}</td>
            </tr>
          })}</tbody>
          </table></div>}
      {shown && shown.length > limit && <div className="pagination"><button className="quiet" onClick={() => setLimit(limit + 12)}>Show more projects</button></div>}
    </section>
  </>
}

export function CommittedProject({ api, id, view }: { api: WorkspaceApi; id: ID; view: ProjectView }) {
  const [project, setProject] = useState<ProjectDetail | null>(null)
  const [revision, setRevision] = useState(0)
  const [issue, setIssue] = useState('')
  const [taskQuery, setTaskQuery] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    api.project(id, controller.signal).then((value) => {
      if (!controller.signal.aborted) { setProject(value); setIssue('') }
    }, (error: unknown) => { if (!controller.signal.aborted) setIssue(errorText(error)) })
    return () => controller.abort()
  }, [api, id, revision])

  const team = project ? [...new Map(project.tasks.map((task) => [task.employee_id, task.employee_name])).entries()] : []
  const lastScheduled = project?.tasks.map((task) => task.planned_end).sort().at(-1)
  const visibleTasks = project?.tasks.filter((task) => matchesSearch(taskQuery, task.title, task.employee_name, task.description)) ?? []
  return <>
    <header className="page-head"><div><h1>{project?.name ?? 'Project details'}</h1>
      {project && <p>Committed project plan · {project.tasks.length} {project.tasks.length === 1 ? 'task' : 'tasks'}</p>}</div>
      {project && <div className="inline"><a className="secondary" href={`#projects/${id}/onboarding`}><Icon name="report" />Onboarding report</a>
        <a className="secondary" href={`#initiations/${project.initiation_id}/communication`}><Icon name="mail" />Communication</a></div>}</header>
    {issue && <div className="notice error" role="alert">{issue} <button className="secondary small"
      onClick={() => setRevision((value) => value + 1)}>Reload project</button></div>}
    {!project && !issue && <p role="status">Loading project…</p>}
    {project && <>
      <dl className="project-summary detail-grid">
        <div><dt>Commencement</dt><dd>{dateLabel(project.start_date)}</dd></div>
        <div><dt>Scheduled completion</dt><dd>{lastScheduled ? dateLabel(lastScheduled) : '—'}</dd></div>
        <div><dt>Deadline on record</dt><dd>{dateLabel(project.deadline)}</dd></div>
        <div><dt>Assigned team</dt><dd>{team.length} {team.length === 1 ? 'employee' : 'employees'}</dd></div>
      </dl>
      <section className="panel"><div className="panel-head">
        <nav className="section-tabs" aria-label="Project view">
          {(Object.keys(projectSections) as ProjectView[]).map((item) =>
            <a href={`#projects/${id}${item === 'timeline' ? '' : `/${item}`}`} aria-current={item === view ? 'page' : undefined} key={item}>{projectSections[item]}</a>)}
        </nav>
        <a className="quiet small" href={`#initiations/${project.initiation_id}/staffing`}>View approved proposal <Icon name="arrow" size={15} /></a>
      </div><div className="panel-body stack">
        {view === 'timeline' && <Timeline project={project} />}
        {view === 'tasks' && <><label className="filter">Search tasks<input type="search" value={taskQuery} placeholder="Task or assignee"
          onChange={(event) => setTaskQuery(event.target.value)} /></label>
          {visibleTasks.length ? visibleTasks.map((task) =>
          <details className="disclosure project-task" key={task.id}><summary><strong>{task.title}</strong>
            <small>{task.employee_name} · {dateRange(task.planned_start, task.planned_end)}</small></summary>
            <TaskDetails task={task} project={project} /></details>) : <p role="status">{project.tasks.length ? 'No tasks match this search.' : 'No scheduled tasks.'}</p>}</>}
        {view === 'team' && (team.length ? <div className="table-scroll"><table className="responsive-table"><thead><tr>
          <th scope="col">Employee</th><th scope="col">Assigned tasks</th><th scope="col">Reserved effort</th></tr></thead>
          <tbody>{team.map(([employee, name]) => {
            const tasks = project.tasks.filter((task) => task.employee_id === employee)
            return <tr key={employee}><th scope="row">{name}</th><td data-label="Assigned tasks"><ul className="plain-list">
              {tasks.map((task) => <li key={task.id}>{task.title}</li>)}</ul></td>
              <td data-label="Reserved effort">{hours(tasks.reduce((sum, task) => sum + task.effort_minutes, 0))}</td></tr>
          })}</tbody></table></div> : <p>No employees assigned.</p>)}
      </div></section>
    </>}
  </>
}
