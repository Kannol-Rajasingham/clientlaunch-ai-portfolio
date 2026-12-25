interface HealthEnv {
  VITE_API_BASE_URL?: string
  VITE_HEALTH_TIMEOUT_MS?: string
}

export interface HealthConfig {
  healthUrl: string
  timeoutMs: number
}

export function resolveHealthConfig(env: HealthEnv, production: boolean): HealthConfig {
  const configuredUrl = env.VITE_API_BASE_URL?.trim()
  const baseUrl = configuredUrl || (production ? '' : 'http://127.0.0.1:8000')

  if (!/^https?:\/\/[^/@?#\\\s]+\/?$/i.test(baseUrl)) {
    throw new Error('VITE_API_BASE_URL must be an absolute HTTP(S) origin without a path.')
  }

  let url: URL
  try {
    url = new URL(baseUrl)
  } catch {
    throw new Error('VITE_API_BASE_URL must be a valid backend origin.')
  }
  const hostname = url.hostname
  const localHost = hostname === 'localhost' || hostname.endsWith('.localhost') || hostname.endsWith('.local')
  const domain = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/
  if (production && (url.protocol !== 'https:' || localHost || !domain.test(hostname))) {
    throw new Error('VITE_API_BASE_URL must use a non-local HTTPS hostname for production.')
  }
  if (url.port === '0') {
    throw new Error('VITE_API_BASE_URL must use a valid backend port.')
  }

  const configuredTimeout = env.VITE_HEALTH_TIMEOUT_MS?.trim()
  const timeoutMs = configuredTimeout ? Number(configuredTimeout) : production ? 90_000 : 8_000
  if ((configuredTimeout && !/^\d+$/.test(configuredTimeout)) || timeoutMs < 1_000 || timeoutMs > 120_000) {
    throw new Error('VITE_HEALTH_TIMEOUT_MS must be a whole number from 1000 to 120000.')
  }
  return { healthUrl: `${url.origin}/api/v1/health`, timeoutMs }
}

interface AuthEnv {
  VITE_SUPABASE_URL?: string
  VITE_SUPABASE_PUBLISHABLE_KEY?: string
}

export interface AuthConfig {
  origin: string
  publishableKey: string
}

export function resolveAuthConfig(env: AuthEnv, production: boolean): AuthConfig | null {
  const origin = env.VITE_SUPABASE_URL?.trim().replace(/\/$/, '') || ''
  const publishableKey = env.VITE_SUPABASE_PUBLISHABLE_KEY?.trim() || ''
  if (!origin && !publishableKey) return null
  if (!origin || !publishableKey) {
    throw new Error('Set both VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY for the same Supabase project.')
  }
  const hosted = /^https:\/\/[a-z0-9]{20}\.supabase\.co$/.test(origin)
  const loopback = !production && /^http:\/\/(127\.0\.0\.1|localhost):[1-9]\d{0,4}$/.test(origin)
    && Number(origin.split(':').at(-1)) <= 65535
  if (!hosted && !loopback) throw new Error('VITE_SUPABASE_URL must be the HTTPS Supabase project origin.')
  if (!/^sb_publishable_[A-Za-z0-9_-]{12,150}$/.test(publishableKey)) {
    throw new Error('VITE_SUPABASE_PUBLISHABLE_KEY must be a Supabase publishable key.')
  }
  return { origin, publishableKey }
}
