import { useEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import type { ProjectDetail } from '../api/types'
import { Icon } from './Icon'
import { dateLabel, dateRange, hours } from './state'

type Task = ProjectDetail['tasks'][number]
type Scale = 'fit' | 'weeks' | 'days'
const day = 86_400_000
const dateTick = new Intl.DateTimeFormat('en', { month: 'short', day: 'numeric', timeZone: 'UTC' })

export function TaskDetails({ task, project }: { task: Task; project: ProjectDetail }) {
  const parents = task.prerequisites.map((id) => project.tasks.find((item) => item.id === id)?.title ?? id)
  return <div className="stack">
    {task.description && <p>{task.description}</p>}
    <dl className="detail-grid">
      <div><dt>Assigned to</dt><dd>{task.employee_name}</dd></div>
      <div><dt>Scheduled work</dt><dd>{dateRange(task.planned_start, task.planned_end)}</dd></div>
      <div><dt>Reserved effort</dt><dd>{hours(task.effort_minutes)}</dd></div>
      <div><dt>Milestone</dt><dd>{project.milestones.find((item) => item.id === task.milestone_id)?.title ?? '—'}</dd></div>
    </dl>
    {parents.length > 0 && <div><h4>Depends on</h4><ul className="plain-list">{parents.map((title, index) => <li key={task.prerequisites[index]}>{title}</li>)}</ul></div>}
    {task.reservations.length > 0 && <details className="disclosure"><summary>Daily capacity reservations</summary>
      <ul className="plain-list">{task.reservations.map((item) => <li key={item.date}>{dateLabel(item.date)} · {hours(item.minutes)}</li>)}</ul>
    </details>}
    {!!(task.requirements.length || task.source_refs.length) && <details className="quiet-disclosure"><summary>Contract and knowledge references</summary>
      {task.requirements.length > 0 && <p>Contract facts <span className="mono">{task.requirements.join(', ')}</span></p>}
      {task.source_refs.length > 0 && <ul className="plain-list mono">{task.source_refs.map((id) => <li key={id}>{id}</li>)}</ul>}
    </details>}
  </div>
}

export function Timeline({ project }: { project: ProjectDetail }) {
  const [scale, setScale] = useState<Scale>('fit')
  const [selected, setSelected] = useState(project.tasks[0]?.id)
  const [employee, setEmployee] = useState('')
  const [edges, setEdges] = useState({ earlier: false, later: false })
  const scroller = useRef<HTMLDivElement>(null)
  const team = [...new Map(project.tasks.map((task) => [task.employee_id, task.employee_name])).entries()]
  const visible = project.tasks.filter((task) => !employee || task.employee_id === employee)
  const active = visible.find((task) => task.id === selected) ?? visible[0]
  const first = Math.min(Date.parse(project.start_date), ...project.tasks.map((task) => Date.parse(task.planned_start)),
    ...project.milestones.map((item) => Date.parse(item.due_date)))
  const start = scale === 'weeks' ? first - (new Date(first).getUTCDay() + 6) % 7 * day : first
  const end = Math.max(Date.parse(project.deadline), ...project.tasks.map((task) => Date.parse(task.planned_end)),
    ...project.milestones.map((item) => Date.parse(item.due_date)))
  const span = Math.max(1, Math.round((end - start) / day) + 1)
  const step = scale === 'days' ? 1 : scale === 'weeks' ? 7 : Math.max(1, Math.ceil(span / 6))
  const ticks = Array.from({ length: Math.ceil(span / step) }, (_, index) => index * step)
  const dayOffset = (date: string) => (Date.parse(date) - start) / day
  const location = (offset: number) => `${offset / span * 100}%`
  const axis = {
    '--axis-min': `${scale === 'days' ? Math.max(490, span * 46) : scale === 'weeks' ? Math.max(410, ticks.length * 112) : 420}px`,
    '--grid-step': location(step),
    '--deadline-position': location(dayOffset(project.deadline) + 0.5),
  } as CSSProperties

  useEffect(() => {
    const area = scroller.current
    const grid = area?.firstElementChild
    if (!area || !grid) return
    function update() {
      if (!area) return
      const earlier = area.scrollLeft > 2
      const later = area.scrollLeft + area.clientWidth < area.scrollWidth - 2
      setEdges((current) => current.earlier === earlier && current.later === later ? current : { earlier, later })
    }
    const observer = new ResizeObserver(update)
    observer.observe(area); observer.observe(grid)
    area.addEventListener('scroll', update)
    return () => { observer.disconnect(); area.removeEventListener('scroll', update) }
  }, [])

  function move(direction: number) {
    const area = scroller.current
    if (area) area.scrollBy({ left: direction * Math.max(160, area.clientWidth * 0.7) })
  }
  function changeScale(next: Scale) {
    setScale(next)
    if (scroller.current) scroller.current.scrollLeft = 0
  }

  return <div className="stack">
    <div className="timeline-toolbar">
      <div className="segmented" role="group" aria-label="Timeline scale">
        {(['fit', 'weeks', 'days'] as const).map((item) => <button type="button" key={item}
          aria-pressed={scale === item} onClick={() => changeScale(item)}>{item === 'fit' ? 'Overview' : item === 'weeks' ? 'Weeks' : 'Days'}</button>)}
      </div>
      <label className="timeline-filter"><span className="sr-only">Filter by assigned employee</span><select value={employee}
        onChange={(event) => setEmployee(event.target.value)}><option value="">All employees</option>
        {team.map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select></label>
      <div className="inline timeline-nav">
        <button className="icon-button" type="button" aria-label="Scroll timeline earlier" disabled={!edges.earlier} onClick={() => move(-1)}><Icon name="previous" /></button>
        <button className="icon-button" type="button" aria-label="Scroll timeline later" disabled={!edges.later} onClick={() => move(1)}><Icon name="next" /></button>
      </div>
    </div>
    <p className="muted timeline-range">{dateLabel(new Date(first).toISOString())} – {dateLabel(new Date(end).toISOString())}</p>
    <div className="timeline-scroll" ref={scroller} tabIndex={0} role="region" aria-label="Project timeline, horizontally scrollable">
      <div className="timeline-grid" style={axis}>
        <div className="timeline-label timeline-head">Task / milestone</div><div className="timeline-axis">
          {ticks.map((tick) => <span key={tick} title={dateLabel(new Date(start + tick * day).toISOString())}
            style={{ left: location(tick), width: location(Math.min(step, span - tick)) }}>
            {dateTick.format(new Date(start + tick * day))}
          </span>)}
        </div>
        {project.milestones.map((milestone) => {
          const tasks = visible.filter((task) => task.milestone_id === milestone.id)
          if (employee && !tasks.length) return null
          return <MilestoneRows key={milestone.id} milestone={milestone} tasks={tasks} active={active?.id}
            onSelect={setSelected} dayOffset={dayOffset} location={location} />
        })}
        {visible.filter((task) => !project.milestones.some((item) => item.id === task.milestone_id)).map((task) =>
          <TimelineTask key={task.id} task={task} active={active?.id === task.id} select={() => setSelected(task.id)}
            dayOffset={dayOffset} location={location} />)}
      </div>
    </div>
    <div className="timeline-legend" aria-label="Timeline legend"><span><i className="legend-bar" />Scheduled task span</span>
      <span><i className="legend-diamond" />Scheduled milestone completion</span>
      <span><i className="legend-deadline" />Deadline on record · {dateLabel(project.deadline)}</span></div>
    {active && <section className="task-inspector stack" aria-label="Selected task details">
      <div aria-live="polite"><h3>{active.title}</h3></div><TaskDetails task={active} project={project} />
    </section>}
  </div>
}

type Axis = { dayOffset: (date: string) => number; location: (offset: number) => string }

function MilestoneRows({ milestone, tasks, active, onSelect, dayOffset, location }: Axis & {
  milestone: ProjectDetail['milestones'][number]; tasks: Task[]; active?: string; onSelect: (id: string) => void
}) {
  return <>
    <div className="timeline-label milestone-label"><strong>{milestone.title}</strong><small>Scheduled finish {dateLabel(milestone.due_date)}</small></div>
    <div className="timeline-track milestone-track"><span className="timeline-diamond" aria-hidden="true" style={{ left: location(dayOffset(milestone.due_date) + 0.5) }} /></div>
    {tasks.map((task) => <TimelineTask key={task.id} task={task} active={active === task.id}
      select={() => onSelect(task.id)} dayOffset={dayOffset} location={location} />)}
  </>
}

function TimelineTask({ task, active, select, dayOffset, location }: Axis & { task: Task; active: boolean; select: () => void }) {
  return <>
    <button className="timeline-label timeline-task" type="button" aria-pressed={active} onClick={select}>
      <strong>{task.title}</strong><small>{task.employee_name} · {dateRange(task.planned_start, task.planned_end)}</small>
    </button>
    <div className="timeline-track" data-active={active}><button type="button" className="timeline-bar" tabIndex={-1} onClick={select}
      aria-pressed={active} aria-label={`${task.title}, ${task.employee_name}, ${dateRange(task.planned_start, task.planned_end)}`}
      style={{ left: location(dayOffset(task.planned_start)), width: location(dayOffset(task.planned_end) - dayOffset(task.planned_start) + 1) }} /></div>
  </>
}
