import type { HealthConfig } from './config'

export interface HealthResponse {
  app_name: string
  status: 'healthy'
}

export class HealthTimeoutError extends Error {}

export async function getHealth(config: HealthConfig, signal: AbortSignal): Promise<HealthResponse> {
  const timeout = AbortSignal.timeout(config.timeoutMs)
  let body: unknown
  try {
    const response = await fetch(config.healthUrl, {
      cache: 'no-store',
      signal: AbortSignal.any([signal, timeout]),
    })

    if (!response.ok) {
      throw new Error(`Health request failed (HTTP ${response.status}).`)
    }
    body = await response.json()
  } catch (error) {
    if (timeout.aborted && !signal.aborted) {
      throw new HealthTimeoutError('The health request timed out.')
    }
    throw error
  }

  if (
    typeof body !== 'object' ||
    body === null ||
    !('app_name' in body) ||
    typeof body.app_name !== 'string' ||
    !('status' in body) ||
    body.status !== 'healthy'
  ) {
    throw new Error('Unexpected health response.')
  }

  return { app_name: body.app_name, status: body.status }
}
