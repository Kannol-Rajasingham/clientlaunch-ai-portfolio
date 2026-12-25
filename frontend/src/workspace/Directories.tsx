import { Fragment, useState } from 'react'
import type { Client, Employee, ID } from '../api/types'
import type { WorkspaceApi } from '../api/workspace'
import { matchesSearch, useDirectory, useDirectoryDetails } from './directory'
import { dateLabel, hours } from './state'

export function Clients({ clients, loading }: { clients: Client[]; loading: boolean }) {
  const [query, setQuery] = useState('')
  const [verification, setVerification] = useState('all')
  const shown = clients.filter((client) => {
    const status = client.contact_verified_at ? 'verified' : client.contact_email ? 'unverified' : 'missing'
    return matchesSearch(query, client.name, client.code) && (verification === 'all' || verification === status)
  })
  return <>
    <header className="page-head"><div><h1>Clients</h1><p>Client directory and primary contact verification</p></div></header>
    <section className="panel" aria-label="Client directory">
      <div className="directory-controls">
        <label>Search clients<input type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Name or client code" /></label>
        <label>Contact verification<select value={verification} onChange={(event) => setVerification(event.target.value)}>
          <option value="all">All contacts</option><option value="verified">Verified</option>
          <option value="unverified">Unverified</option><option value="missing">No contact email</option>
        </select></label>
      </div>
      {loading ? <p className="empty" role="status">Loading clients…</p>
        : !shown.length ? <p className="empty" role="status">{clients.length ? 'No clients match these filters.' : 'No active clients.'}</p>
        : <div className="table-scroll"><table className="responsive-table">
          <thead><tr><th scope="col">Client</th><th scope="col">Primary contact</th><th scope="col">Verification</th></tr></thead>
          <tbody>{shown.map((client) => <tr key={client.id}><th scope="row">{client.name}<small>{client.code}</small></th>
            <td data-label="Primary contact">{client.contact_name ?? 'No primary contact'}
              {client.contact_email && <small>{client.contact_email}</small>}</td>
            <td data-label="Verification"><span className="badge" data-status={client.contact_verified_at ? 'completed' : 'waiting'}>
              {client.contact_verified_at ? 'Verified' : client.contact_email ? 'Unverified' : 'No contact email'}</span>
              {client.contact_verified_at && <small>{dateLabel(client.contact_verified_at)}</small>}</td>
          </tr>)}</tbody></table></div>}
    </section>
  </>
}

export function Employees({ api }: { api: WorkspaceApi }) {
  const [reload, setReload] = useState(0)
  const [query, setQuery] = useState('')
  const [skill, setSkill] = useState('')
  const [sort, setSort] = useState('name')
  const [selected, setSelected] = useState<ID | null>(null)
  const { items, issue } = useDirectory(api.employees, reload)
  const details = useDirectoryDetails(items, api.employee, reload)
  const profiles = Array.from(details?.values() ?? [])
  const skills = [...new Map(profiles.flatMap(({ value }) =>
    value?.skills.map((entry) => [entry.id, entry.name] as const) ?? []))].sort((a, b) => a[1].localeCompare(b[1]))
  const pending = items?.some(({ id }) => !details?.has(id))
  const failed = profiles.some((result) => result.issue)
  const byName = (a: Employee, b: Employee) => a.display_name.localeCompare(b.display_name)
  const shown = items?.filter((employee) => matchesSearch(query, employee.display_name, employee.code, employee.id)
    && (!skill || details?.get(employee.id)?.value?.skills.some((entry) => entry.id === skill))).sort((a, b) =>
    (sort === 'high' ? b.weekly_capacity_minutes - a.weekly_capacity_minutes
      : sort === 'low' ? a.weekly_capacity_minutes - b.weekly_capacity_minutes : 0) || byName(a, b) * (sort === 'reverse' ? -1 : 1))

  return <>
    <header className="page-head"><div><h1>Employees</h1><p>Team roster, skills, and configured weekly capacity</p></div>
      <button className="secondary" onClick={() => setReload((n) => n + 1)}>Refresh roster</button></header>
    <section className="panel" aria-label="Team roster">
      <div className="directory-controls">
        <label>Search employees<input type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Name or employee ID" /></label>
        <label>Skill<select value={skill} onChange={(event) => setSkill(event.target.value)} aria-describedby="roster-skill-status">
          <option value="">All skills</option>{skill && !skills.some(([id]) => id === skill) && <option value={skill}>Selected skill</option>}
          {skills.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select></label>
        <label>Sort employees<select value={sort} onChange={(event) => setSort(event.target.value)}>
          <option value="name">Name A–Z</option><option value="reverse">Name Z–A</option>
          <option value="high">Highest capacity</option><option value="low">Lowest capacity</option>
        </select></label>
      </div>
      <p className="directory-note">Weekly capacity is the configured limit. For remaining capacity after reservations, check the task and date window in Staffing.</p>
      <div id="roster-skill-status" role="status">
        {pending && <p className="directory-note">Loading roster skills…</p>}
        {failed && <p className="notice error inset">Some employee skills could not be loaded. Refresh the roster to retry.</p>}
      </div>
      {issue ? <p className="notice error inset" role="alert">{issue}</p>
        : !shown ? <p className="empty" role="status">Loading employees…</p>
        : !shown.length ? <p className="empty" role="status">{items?.length
          ? pending && skill ? 'Checking the remaining skill profiles…' : 'No employees match these filters.' : 'No active employees.'}</p>
        : <div className="table-scroll"><table className="responsive-table directory-table employee-table"><thead><tr>
          <th scope="col">Employee</th><th scope="col">Key skills</th><th scope="col">Configured per week</th><th scope="col">Profile</th>
        </tr></thead><tbody>{shown.map((employee) => {
          const result = details?.get(employee.id)
          const list = result?.value?.skills ?? []
          const expanded = selected === employee.id
          const detailId = `employee-${employee.id}`
          return <Fragment key={employee.id}><tr data-selected={expanded}>
            <th scope="row">{employee.display_name}<small>{employee.code}</small></th>
            <td data-label="Key skills">{list.length ? <ul className="tag-list">{list.slice(0, 3).map((entry) =>
              <li key={entry.id} className="badge">{entry.name}</li>)}{list.length > 3 && <li className="badge">+{list.length - 3} more</li>}</ul>
              : result?.issue ? 'Unavailable' : result ? 'No skills recorded' : 'Loading skills…'}</td>
            <td data-label="Configured per week">{hours(employee.weekly_capacity_minutes)}</td>
            <td><button type="button" className="quiet small" aria-expanded={expanded} aria-controls={detailId}
              aria-label={`${expanded ? 'Hide details' : 'Details'} for ${employee.display_name}`}
              onClick={() => setSelected(expanded ? null : employee.id)}>{expanded ? 'Hide details' : 'Details'}</button></td>
          </tr><tr id={detailId} className="directory-expanded" hidden={!expanded}><td colSpan={4}>
            {expanded && <dl className="detail-grid"><div><dt>Employee ID</dt><dd className="mono">{employee.id}</dd></div>
              <div><dt>All skills</dt><dd>{list.map((entry) => entry.name).join(', ') || (result?.issue || (result ? 'No skills recorded.' : 'Loading skills…'))}</dd></div></dl>}
          </td></tr></Fragment>
        })}</tbody></table></div>}
    </section>
  </>
}
