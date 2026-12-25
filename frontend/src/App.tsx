import { useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import { createSession, SessionError } from './api/session'
import { ApiError, createWorkspaceApi, errorText } from './api/workspace'
import type { Manager } from './api/types'
import { Brand } from './workspace/Brand'
import { Workspace } from './workspace/Workspace'
import { Icon } from './workspace/Icon'

const session = __AUTH_CONFIG__ ? createSession(__AUTH_CONFIG__) : null
const backend = new URL(__HEALTH_CONFIG__.healthUrl).origin

function authMessage(error: unknown) {
  if (error instanceof SessionError) {
    if (error.code === 'api_key_rejected') return 'Supabase rejected the workspace publishable key. Check that the key and URL belong to the same project.'
    if (error.code === 'invalid_response') return 'The sign-in service did not return a usable session. Try again.'
    if ([400, 401, 403, 422].includes(error.status)) return 'Sign-in failed or your session expired. Check your manager credentials and try again.'
    if (error.status === 429) return 'Too many authentication requests. Please wait before trying again.'
    if (error.status === 0) return 'Could not reach Supabase Auth. Check your connection and the configured Supabase URL.'
    return 'Supabase Auth could not complete the request. Try again later.'
  }
  if (error instanceof ApiError) {
    if (error.status === 0) return 'Could not reach the workspace API. Check the backend URL, server status and allowed frontend origin.'
    if (error.status === 503) return 'The workspace API could not verify manager access. Check the backend Auth and database configuration.'
  }
  return errorText(error)
}

export default function App() {
  const [manager, setManager] = useState<Manager | null>(null)
  const [loading, setLoading] = useState(() => session?.hasSession() ?? false)
  const [issue, setIssue] = useState('')
  const [blocked, setBlocked] = useState(false)
  const [showPassword, setShowPassword] = useState(false)
  const api = useMemo(() => createWorkspaceApi(backend, () => session!.token(), (status, token) => {
    if (token && !session?.ownsToken(token)) return
    setBlocked(status === 403)
    if (status === 401) session?.clear()
    setManager(null)
    setIssue(status === 401 ? 'Your session expired. Sign in again.' : 'This account has no active manager access.')
  }), [])

  useEffect(() => {
    if (!session?.hasSession()) return
    const controller = new AbortController()
    api.me(controller.signal).then(
      (profile) => { if (!controller.signal.aborted) { setManager(profile); setLoading(false) } },
      (error: unknown) => {
        if (controller.signal.aborted) return
        if (error instanceof ApiError && error.status === 403) setBlocked(true)
        setIssue(authMessage(error)); setLoading(false)
      },
    )
    return () => controller.abort()
  }, [api])

  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!session || loading) return
    const input = new FormData(event.currentTarget)
    setLoading(true); setIssue(''); setShowPassword(false)
    try {
      await session.signIn(String(input.get('email')).trim(), String(input.get('password')))
      setManager(await api.me())
    } catch (error) {
      if (error instanceof ApiError && error.status === 403) setBlocked(true)
      setIssue(authMessage(error))
    } finally { setLoading(false) }
  }

  async function logout() {
    setLoading(true); setManager(null); setIssue(''); setBlocked(false)
    try { await session?.signOut() }
    catch { setIssue('Signed out of this browser. The authentication service could not confirm revocation.') }
    finally { setLoading(false) }
  }

  if (manager) return <Workspace key={manager.profile_id} manager={manager} api={api} onLogout={logout} />

  return <main className="login-layout">
    <section className="login-main">
      <Brand />
      <div className="login-content">
        <p className="eyebrow">Manager workspace</p>
        <h1>Sign in</h1>
        <p className="muted">Sign in with your manager account to continue.</p>
        {issue && <p className="notice error" role="alert">{issue}</p>}
        {!session && <p className="notice error" role="alert">Sign-in is unavailable. Set <code>VITE_SUPABASE_URL</code> and <code>VITE_SUPABASE_PUBLISHABLE_KEY</code> in <code>frontend/.env.local</code> and restart Vite.</p>}
        {blocked ? <button type="button" className="primary" onClick={logout} disabled={loading}>Sign out</button> :
          <form className="stack" onSubmit={login} aria-busy={loading}>
            <label>Email address<input name="email" type="email" autoComplete="username" required disabled={!session || loading} /></label>
            <div className="stack password-control"><label htmlFor="sign-in-password">Password</label><div className="password-field">
              <input id="sign-in-password" name="password" type={showPassword ? 'text' : 'password'} autoComplete="current-password" required disabled={!session || loading} />
              <button type="button" className="icon-button" aria-label={showPassword ? 'Hide password' : 'Show password'}
                disabled={!session || loading} onClick={() => setShowPassword(!showPassword)}><Icon name={showPassword ? 'eyeOff' : 'eye'} /></button>
            </div></div>
            <button type="submit" className="primary" disabled={!session || loading}>{loading ? 'Checking session…' : 'Sign in'}</button>
          </form>}
      </div>
      <p className="login-foot">Authorized managers only</p>
    </section>
    <aside className="login-aside" aria-label="Workspace overview">
      <div className="login-aside-inner">
        <h2>From signed contract to project kickoff</h2>
        <ul className="record-list">
          <li><span className="record-icon"><Icon name="contracts" /></span><span><strong>Contract review</strong><small>Confirm obligations against the original PDF.</small></span></li>
          <li><span className="record-icon"><Icon name="team" /></span><span><strong>Planning and staffing</strong><small>Review tasks, dependencies, skills, and capacity.</small></span></li>
          <li><span className="record-icon"><Icon name="projects" /></span><span><strong>Project handoff</strong><small>Approve the schedule, review the report, and prepare client email.</small></span></li>
        </ul>
      </div>
    </aside>
  </main>
}
