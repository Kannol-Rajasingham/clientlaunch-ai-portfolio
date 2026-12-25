import assert from 'node:assert/strict'
import test from 'node:test'
import { resolveHealthConfig } from '../src/api/config.ts'
import { getHealth, HealthTimeoutError } from '../src/api/health.ts'

const api = 'https://clientlaunch-api.example.test'
const config = resolveHealthConfig({ VITE_API_BASE_URL: api }, true)

test('development has a loopback default and production requires HTTPS', () => {
  assert.deepEqual(resolveHealthConfig({}, false), {
    healthUrl: 'http://127.0.0.1:8000/api/v1/health',
    timeoutMs: 8000,
  })
  assert.deepEqual(config, { healthUrl: `${api}/api/v1/health`, timeoutMs: 90_000 })
  for (const url of [undefined, '', 'http://api.example.test', 'https://localhost', 'https://test.localhost',
    'https://127.1', 'https://[::1]', 'https://api.example.test/path/..',
    'https://user:password@api.example.test', 'https://api.example.test?x=1', 'https://api.example.test:0']) {
    assert.throws(() => resolveHealthConfig({ VITE_API_BASE_URL: url }, true), /VITE_API_BASE_URL/)
  }
})

test('timeout accepts only a bounded whole number', () => {
  assert.equal(resolveHealthConfig({ VITE_API_BASE_URL: api, VITE_HEALTH_TIMEOUT_MS: '1000' }, true).timeoutMs, 1000)
  for (const value of ['999', '120001', '1e4', 'Infinity', '2000.5', 'abc']) {
    assert.throws(
      () => resolveHealthConfig({ VITE_API_BASE_URL: api, VITE_HEALTH_TIMEOUT_MS: value }, true),
      /VITE_HEALTH_TIMEOUT_MS/,
    )
  }
})

test('timeout ends one attempt and a manual retry can recover', async (t) => {
  const timer = new AbortController()
  t.mock.method(AbortSignal, 'timeout', () => timer.signal)
  const fetch = t.mock.method(globalThis, 'fetch', (_url, { signal }) =>
    new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }),
  )
  const pending = getHealth(config, new AbortController().signal)
  timer.abort(new DOMException('Timed out', 'TimeoutError'))
  await assert.rejects(pending, HealthTimeoutError)
  assert.equal(fetch.mock.callCount(), 1)

  const retryTimer = new AbortController()
  AbortSignal.timeout.mock.mockImplementation(() => retryTimer.signal)
  fetch.mock.mockImplementation(async () => Response.json({ app_name: 'ClientLaunch AI', status: 'healthy' }))
  assert.deepEqual(await getHealth(config, new AbortController().signal), {
    app_name: 'ClientLaunch AI',
    status: 'healthy',
  })
  assert.equal(fetch.mock.callCount(), 2)
})
