import assert from 'node:assert/strict'
import test from 'node:test'
import { resolveAuthConfig } from '../src/api/config.ts'
import { createSession } from '../src/api/session.ts'
import { ApiError, createWorkspaceApi, errorText } from '../src/api/workspace.ts'
import { canCorrect, distinctTiming, extractionAction, isCurrentReview, rejectedBeforeClaim, requestIntent, statusName } from '../src/workspace/state.ts'

const authOrigin = 'https://abcdefghijklmnopqrst.supabase.co'
const publishableKey = 'sb_publishable_synthetic_browser_key'
const config = { origin: authOrigin, publishableKey }
const apiOrigin = 'https://clientlaunch-api.example.test'
const id = '553de379-66e8-434c-a301-fb70f4a0306a'
const claim = 'ae7cdbb2-4c5c-4d75-89a7-2adecf212dc9'
const revision = 'ff431292-dc43-4a82-8ac7-abe8d8d93822'
const draft = { id, workflow_status: 'draft', stage: 'contract', pending_action: null,
  advance_attempts: 0, advance_id: null, current_revision_id: null }

function storage() {
  const entries = new Map()
  return { getItem: (key) => entries.get(key) ?? null, setItem: (key, value) => entries.set(key, value),
    removeItem: (key) => entries.delete(key), entries }
}

test('only a Supabase project origin and public publishable key are bundled', () => {
  assert.deepEqual(resolveAuthConfig({ VITE_SUPABASE_URL: `${authOrigin}/`, VITE_SUPABASE_PUBLISHABLE_KEY: publishableKey }, true), config)
  assert.equal(resolveAuthConfig({}, true), null)
  for (const env of [{ VITE_SUPABASE_URL: authOrigin }, { VITE_SUPABASE_PUBLISHABLE_KEY: publishableKey }]) {
    assert.throws(() => resolveAuthConfig(env, true), /Set both VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY/)
  }
  for (const key of ['sb_secret_synthetic_private', 'eyJhbGciOi']) {
    assert.throws(() => resolveAuthConfig({ VITE_SUPABASE_URL: authOrigin, VITE_SUPABASE_PUBLISHABLE_KEY: key }, true), /publishable key/)
  }
  for (const url of [`${authOrigin}/auth/v1`, `${authOrigin}.other.test`, 'http://localhost:8200', 'https://user@host.test']) {
    assert.throws(() => resolveAuthConfig({ VITE_SUPABASE_URL: url, VITE_SUPABASE_PUBLISHABLE_KEY: publishableKey }, true), /project origin/)
  }
})

test('session handles sign in, a shared refresh, persisted reload and revocation', async () => {
  const local = storage()
  const seen = []
  const transport = async (url, init) => {
    seen.push([url, init.headers, init.body ? JSON.parse(init.body) : null])
    assert.equal(init.redirect, 'error')
    if (url.includes('logout')) return new Response(null, { status: 204 })
    return Response.json({ access_token: seen.length === 1 ? 'initial' : 'rotated',
      refresh_token: seen.length === 1 ? 'refresh-one' : 'refresh-two', expires_in: seen.length === 1 ? 1 : 3600 })
  }
  const session = createSession(config, local, transport)
  await session.signIn('manager@example.test', 'synthetic-password')
  assert.deepEqual(await Promise.all([session.token(), session.token()]), ['rotated', 'rotated'])
  assert.equal(seen.length, 2)
  assert.equal(seen[1][2].refresh_token, 'refresh-one')
  assert.equal(seen[0][1].apikey, publishableKey)
  assert.equal(seen[0][0], `${authOrigin}/auth/v1/token?grant_type=password`)
  assert.ok(![...local.entries.values()].join('').includes('synthetic-password'))
  const restored = createSession(config, local, transport)
  assert.equal(await restored.token(), 'rotated')
  await restored.signOut()
  assert.equal(seen[2][0], `${authOrigin}/auth/v1/logout?scope=local`)
  assert.equal(seen[2][1].Authorization, 'Bearer rotated')
  assert.equal(local.entries.size, 0)
})

test('session reports key rejection and malformed responses without exposing provider messages', async () => {
  const cases = [
    [() => Response.json({ message: 'Invalid API key' }, { status: 401 }), 401, 'api_key_rejected'],
    [() => Response.json({ error_code: 'invalid_credentials', message: 'private detail' }, { status: 400 }), 400, undefined],
    [() => new Response('unusable provider response'), 200, 'invalid_response'],
  ]
  for (const [respond, status, code] of cases) {
    const session = createSession(config, storage(), async () => respond())
    await assert.rejects(session.signIn('manager@example.test', 'synthetic-password'), {
      status, code, message: 'Authentication request failed.',
    })
    assert.equal(session.hasSession(), false)
  }
})

test('session starts and can sign in when browser storage access throws', async () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
  Object.defineProperty(globalThis, 'sessionStorage', {
    configurable: true, get() { throw new DOMException('Storage unavailable', 'SecurityError') },
  })
  try {
    const session = createSession(config, undefined, async () => Response.json({
      access_token: 'synthetic-access', refresh_token: 'synthetic-refresh', expires_in: 3600,
    }))
    assert.equal(session.hasSession(), false)
    await session.signIn('manager@example.test', 'synthetic-password')
    assert.equal(await session.token(), 'synthetic-access')
  } finally {
    if (descriptor) Object.defineProperty(globalThis, 'sessionStorage', descriptor)
    else delete globalThis.sessionStorage
  }
})

test('an aborted manager profile check does not overwrite current session state', async () => {
  const controller = new AbortController()
  const api = createWorkspaceApi(apiOrigin, async () => 'synthetic-bearer',
    () => assert.fail('The abandoned request must not change session state'), async () => {
      controller.abort()
      return Response.json({}, { status: 401 })
    })
  await assert.rejects(api.me(controller.signal), { status: 401 })
})

test('business calls use FastAPI with exact version, idempotency and recovery fences', async () => {
  const seen = []
  const api = createWorkspaceApi(apiOrigin, async () => 'synthetic-bearer', () => assert.fail('Unexpected auth failure'),
    async (url, init) => { seen.push([url, init]); return Response.json({}) })
  await api.create({ client_id: id, sow_version_id: revision }, claim)
  await api.advance(draft, 'start')
  await api.status(id)
  await api.advance({ ...draft, advance_attempts: 1 }, 'retry')
  await api.advance({ ...draft, advance_attempts: 2, advance_id: claim }, 'recover')
  await api.revisions(id, 20)
  await api.correct(id, revision, { manager_dates: { commencement: '2027-04-05' } }, claim)
  await api.confirm(id, revision, claim)
  for (const [url, init] of seen) {
    assert.ok(url.startsWith(`${apiOrigin}/api/v1/`))
    assert.deepEqual([init.headers.Authorization, init.redirect, init.cache, init.credentials], ['Bearer synthetic-bearer', 'error', 'no-store', 'omit'])
  }
  assert.equal(seen[0][1].headers['Idempotency-Key'], claim)
  const body = (index) => JSON.parse(seen[index][1].body)
  assert.deepEqual(body(1), { expected_attempt: 0 })
  assert.equal(seen[2][1].method, 'GET')
  assert.deepEqual(body(3), { expected_attempt: 1 })
  assert.deepEqual(body(4), { expected_attempt: 2, abandoned_advance_id: claim })
  assert.match(seen[5][0], /revisions\?limit=20&offset=20$/)
  assert.deepEqual(body(6), { expected_revision_id: revision, correction: { manager_dates: { commencement: '2027-04-05' } } })
  assert.deepEqual(body(7), { expected_revision_id: revision, confirm: true })
})

test('lost write response is surfaced after one send and raw errors stay hidden', async () => {
  let sends = 0
  const api = createWorkspaceApi(apiOrigin, async () => 'synthetic', () => {}, async () => {
    sends++; throw new Error('private provider detail')
  })
  await assert.rejects(api.advance(draft, 'start'), (error) => error.status === 0 && !errorText(error).includes('private'))
  assert.equal(sends, 1)
  assert.match(errorText(new ApiError(409, 'revision_changed')), /newer revision/)
  assert.equal(rejectedBeforeClaim(409, 'execution_busy'), true)
  assert.equal(rejectedBeforeClaim(409, 'execution_interrupted'), false)
  assert.equal(rejectedBeforeClaim(200, 'unconfirmed'), false)
  assert.equal(rejectedBeforeClaim(401, 'request_failed'), false)
})

test('upload recovery uses same identity in reconcile-only mode and reports validated result', async () => {
  const payload = new FormData()
  payload.set('file', new File(['%PDF-1.4'], 'synthetic.pdf'))
  const api = createWorkspaceApi(apiOrigin, async () => 'synthetic', () => {}, async (url, init) => {
    assert.ok(url.endsWith(`/documents/${id}/versions?reconcile_only=true`))
    assert.equal(init.headers['Content-Type'], undefined)
    assert.equal(init.headers['Idempotency-Key'], claim)
    assert.equal(init.body, payload)
    return Response.json({ document_id: id, version: { id: revision, status: 'failed', error_code: 'empty_pdf' } }, { status: 422 })
  })
  assert.equal((await api.upload(payload, claim, id, true)).version.error_code, 'empty_pdf')
})

test('request intent is stable across repeats and does not retain the payload', async () => {
  const saved = storage()
  Object.defineProperty(globalThis, 'sessionStorage', { value: saved, configurable: true })
  try {
    const payload = { quotation: 'synthetic private wording' }
    const first = await requestIntent(id, 'correct', payload)
    const replay = await requestIntent(id, 'correct', payload)
    assert.equal(first.replay, false)
    assert.equal(replay.replay, true)
    assert.equal(first.key, replay.key)
    assert.ok(![...saved.entries.keys()].join('').includes('private'))
    assert.notEqual((await requestIntent(claim, 'correct', payload)).key, first.key)
    replay.complete()
    assert.notEqual((await requestIntent(id, 'correct', payload)).key, first.key)
  } finally { delete globalThis.sessionStorage }
})

test('M4 commands fence versions, recovery and attempts using only the authenticated API', async () => {
  const seen = []
  const api = createWorkspaceApi(apiOrigin, async () => 'synthetic-bearer', () => assert.fail('Unexpected auth failure'),
    async (url, init) => { seen.push([url, init]); return Response.json({}) })
  const updated_at = '2026-12-11T00:00:00.123456Z'
  const form = new FormData()
  form.set('file', new File(['%PDF-1.4'], 'synthetic.pdf'))
  await api.knowledgeUpload(form, claim, id, true)
  await api.indexKnowledge(id, { id: revision, updated_at }, null, true)
  await api.searchKnowledge('test acceptance evidence')
  await api.knowledgePassage(revision)
  await api.startPlanning(id, revision, 1, claim)
  assert.deepEqual(seen.map(([url]) => url), [
    apiOrigin + '/api/v1/knowledge/' + id + '/versions?reconcile_only=true',
    apiOrigin + '/api/v1/knowledge/' + id + '/versions/' + revision + '/index',
    apiOrigin + '/api/v1/knowledge/search',
    apiOrigin + '/api/v1/knowledge/chunks/' + revision,
    apiOrigin + '/api/v1/initiations/' + id + '/planning',
  ])
  assert.equal(seen[0][1].headers['Idempotency-Key'], claim)
  for (const [, init] of seen) assert.equal(init.headers.Authorization, 'Bearer synthetic-bearer')
  assert.deepEqual(JSON.parse(seen[1][1].body), { observed_at: updated_at, expected_active_id: null, recover: true })
  assert.deepEqual(JSON.parse(seen[4][1].body), {
    expected_revision_id: revision, expected_attempt: 1, abandoned_advance_id: claim,
  })
})

test('identical deadline descriptions keep both evidence references and distinct terms', () => {
  const timing = {
    id: 'T001', state: 'stated', value: 'Report due in five weeks', alternatives: [], evidence_ids: ['E001'],
    relation: 'due', amount: 5, unit: 'weeks', target_id: 'D001', absolute_date: null, resolved_date: null,
  }
  const repeated = { ...timing, id: 'T002', evidence_ids: ['E002'] }
  const distinct = { ...timing, id: 'T003', target_id: 'D002' }
  assert.deepEqual(distinctTiming([timing, repeated, distinct]),
    [{ ...timing, evidence_ids: ['E001', 'E002'] }, distinct])
})

test('staffing uses exact proposal IDs to recover, reschedule and commit after a capacity conflict', async () => {
  const seen = []
  const api = createWorkspaceApi(apiOrigin, async () => 'synthetic-staffing', () => assert.fail('Unexpected auth error'),
    async (url, init) => {
      seen.push([url, init])
      if (url.endsWith('/decision') && seen.filter(([path]) => path.endsWith('/decision')).length === 1) {
        return Response.json({ detail: { code: 'capacity_conflict' } }, { status: 409 })
      }
      return Response.json({ project_id: claim })
    })
  await api.startStaffing(id, revision, 1, claim)
  await api.staffAvailability(id, revision, 2, '2027-04-05')
  await assert.rejects(api.decideProposal(id, revision, 'approve'), (error) => {
    assert.match(errorText(error), /Capacity changed/)
    return error.status === 409 && seen.length === 3
  })
  await api.staffing(id)
  await api.saveStaffing(id, revision, [{ task: 2, employee_id: claim }])
  await api.proposal(id, claim)
  await api.decideProposal(id, claim, 'approve')
  await api.project(claim)
  const path = `${apiOrigin}/api/v1/initiations/${id}`
  assert.deepEqual(seen.map(([url]) => url), [
    `${path}/staffing`, `${path}/staffing/availability?expected_revision_id=${revision}&task=2&start=2027-04-05`,
    `${path}/decision`, `${path}/staffing`, `${path}/proposals`, `${path}/proposals/${claim}`, `${path}/decision`,
    `${apiOrigin}/api/v1/projects/${claim}`,
  ])
  assert.deepEqual(JSON.parse(seen[0][1].body), { expected_revision_id: revision, expected_attempt: 1, abandoned_advance_id: claim })
  assert.deepEqual(JSON.parse(seen[4][1].body), { expected_revision_id: revision, assignments: [{ task: 2, employee_id: claim }] })
  assert.deepEqual(JSON.parse(seen[6][1].body), { expected_revision_id: claim, decision: 'approve' })
  assert.equal(seen[7][1].method, 'GET')
  assert.ok(seen.every(([, request]) => request.headers.Authorization === 'Bearer synthetic-staffing'))
})

test('retries, abandoned claim reconciliation and review actions follow saved state', () => {
  assert.equal(extractionAction(draft), 'start')
  assert.equal(extractionAction({ ...draft, workflow_status: 'failed', advance_attempts: 1 }), 'retry')
  assert.equal(extractionAction({ ...draft, workflow_status: 'failed', advance_attempts: 2 }), null)
  assert.equal(extractionAction({ ...draft, workflow_status: 'running', advance_attempts: 2, advance_id: claim }), 'recover')
  const waiting = { ...draft, workflow_status: 'waiting', pending_action: 'contract_review', current_revision_id: revision }
  assert.equal(extractionAction(waiting), null)
  assert.equal(isCurrentReview(waiting, revision), true)
  assert.equal(isCurrentReview(waiting, claim), false)
  const released = { ...waiting, workflow_status: 'ready', stage: 'planning', pending_action: null }
  assert.equal(statusName(released), 'Ready for planning')
  assert.equal(isCurrentReview(released, revision), false)
  assert.equal(canCorrect(released, revision), true)
  assert.equal(canCorrect(released, claim), false)
})
