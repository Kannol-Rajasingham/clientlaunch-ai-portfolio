import type { AuthConfig } from './config.ts'

interface Session { access_token: string; refresh_token: string; expires_at: number }

export class SessionError extends Error {
  readonly status: number
  readonly code?: 'api_key_rejected' | 'invalid_response'
  constructor(status: number, code?: SessionError['code']) {
    super('Authentication request failed.')
    this.status = status
    this.code = code
  }
}

function parseSession(value: unknown, now: number): Session | null {
  if (!value || typeof value !== 'object') return null
  const data = value as Partial<Session> & { expires_in?: number }
  const expires = data.expires_at ?? (typeof data.expires_in === 'number' && data.expires_in > 0 ? now + data.expires_in : 0)
  if (typeof data.access_token !== 'string' || !data.access_token || typeof data.refresh_token !== 'string'
    || !data.refresh_token || !Number.isFinite(expires) || expires <= 0) return null
  return { access_token: data.access_token, refresh_token: data.refresh_token, expires_at: expires }
}

export function createSession(config: AuthConfig, storage?: Storage, transport = globalThis.fetch) {
  const key = `clientlaunch.session:${config.origin}`
  const now = () => Math.floor(Date.now() / 1000)
  let current: Session | null = null
  try {
    storage ??= globalThis.sessionStorage
    current = parseSession(JSON.parse(storage.getItem(key) ?? 'null'), now())
  } catch { /* storage unavailable */ }
  let refresh: Promise<string> | null = null
  let generation = 0

  function save(value: Session | null) {
    current = value
    try {
      if (value) storage?.setItem(key, JSON.stringify(value))
      else storage?.removeItem(key)
    } catch { /* retain the in-memory session */ }
  }

  async function auth(path: string, body?: object, accessToken?: string) {
    const headers: Record<string, string> = { apikey: config.publishableKey }
    if (body) headers['Content-Type'] = 'application/json'
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`
    let response: Response
    try {
      response = await transport(`${config.origin}/auth/v1/${path}`, {
        method: 'POST', headers, body: body ? JSON.stringify(body) : undefined,
        credentials: 'omit', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(15_000),
      })
    } catch { throw new SessionError(0) }
    if (!response.ok) {
      const gatewayCode = response.headers.get('sb-error-code') ?? ''
      const rejection = response.status === 401 || response.status === 403
        ? await response.json().catch(() => null)
        : null
      const keyRejected = (gatewayCode.startsWith('UNAUTHORIZED_') && gatewayCode.includes('API_KEY'))
        || rejection?.message === 'Invalid API key' || rejection?.message === 'No API key found in request'
      throw new SessionError(response.status, keyRejected ? 'api_key_rejected' : undefined)
    }
    return response
  }

  async function exchange(grant: 'password' | 'refresh_token', body: object) {
    const version = generation
    const response = await auth(`token?grant_type=${grant}`, body)
    const result = parseSession(await response.json().catch(() => null), now())
    if (version !== generation) throw new SessionError(401)
    if (!result) throw new SessionError(response.status, 'invalid_response')
    save(result)
    return result.access_token
  }

  function clear() { generation++; refresh = null; save(null) }

  return {
    hasSession: () => current !== null,
    ownsToken: (token: string) => current?.access_token === token,
    signIn(email: string, password: string) { return exchange('password', { email, password }) },
    token(): Promise<string> {
      if (!current) return Promise.reject(new SessionError(401))
      if (current.expires_at > now() + 30) return Promise.resolve(current.access_token)
      if (refresh) return refresh
      const version = generation
      refresh = exchange('refresh_token', { refresh_token: current.refresh_token }).catch((error: unknown) => {
        if (version === generation && error instanceof SessionError && error.code !== 'api_key_rejected'
          && [400, 401, 403].includes(error.status)) clear()
        throw error
      }).finally(() => { if (version === generation) refresh = null })
      return refresh
    },
    clear,
    async signOut() {
      // Remove local access before the revocation request can be interrupted by navigation.
      const access = current?.access_token
      clear()
      if (access) await auth('logout?scope=local', undefined, access)
    },
  }
}
