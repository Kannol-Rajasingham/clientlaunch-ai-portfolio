import assert from 'node:assert/strict'
import test from 'node:test'
import { createWorkspaceApi } from '../src/api/workspace.ts'

const run = '10000000-0000-4000-8000-000000000001'
const revision = '10000000-0000-4000-8000-000000000002'
const question = '10000000-0000-4000-8000-000000000003'
const draft = '10000000-0000-4000-8000-000000000004'
const key = '10000000-0000-4000-8000-000000000005'
const delivery = '10000000-0000-4000-8000-000000000006'
const project = '10000000-0000-4000-8000-000000000007'

test('clarification journey preserves current revision, provenance and retry identity', async () => {
  const trace = []
  const api = createWorkspaceApi('http://127.0.0.1:8000', async () => 'fixture-bearer', () => {}, async (url, init) => {
    trace.push({ path: new URL(url).pathname, method: init.method, headers: init.headers, body: init.body && JSON.parse(init.body) })
    return Response.json({ id: question })
  })
  await api.clarifications(run)
  await api.saveQuestion(run, revision, 'a'.repeat(64))
  const reply = { source: 'recorded_client_reply', response: 'We confirm 2027-04-05.',
    resolution: 'commencement', value: '2027-04-05', confirm: true }
  await api.recordReply(run, revision, question, reply, false, key)
  await api.clarifications(run)
  assert.deepEqual(trace.map(({ method }) => method), ['GET', 'POST', 'POST', 'GET'])
  assert.equal(trace[2].path, `/api/v1/initiations/${run}/clarifications/${question}/reply`)
  assert.equal(trace[2].headers['Idempotency-Key'], key)
  assert.deepEqual(trace[2].body, { expected_revision_id: revision, reply, correct: false })
})

test('onboarding and email review separate approval, explicit sending and uncertain reconciliation', async () => {
  const trace = []
  const api = createWorkspaceApi('http://127.0.0.1:8000', async () => 'fixture-bearer', () => {}, async (url, init) => {
    const path = new URL(url).pathname
    trace.push([path.split('/').at(-1), init.method, init.body && JSON.parse(init.body)])
    return Response.json(path.endsWith('/send') ? { status: 'uncertain', id: delivery } : { id: draft })
  })
  await api.onboarding(project)
  await api.generateOnboarding(project, revision)
  await api.communications(run)
  await api.saveEmail(run, revision, { purpose: 'kickoff', clarification_id: null, latest_draft_id: draft },
    { tone: 'formal', detail: 'detailed', first: 'assignments' })
  await api.reviewEmail(run, draft, 'approve')
  const result = await api.sendEmail(run, draft)
  assert.equal(result.status, 'uncertain')
  await api.communications(run)
  await api.reconcileEmail(run, draft, { delivery_id: delivery, expected_status: 'uncertain',
    evidence: 'provider_activity', outcome: 'delivered', provider_message_id: '<synthetic@example.test>', confirm: true })
  assert.equal(trace.filter(([action]) => action === 'send').length, 1)
  assert.deepEqual(trace.slice(4).map(([action]) => action), ['decision', 'send', 'communication', 'reconcile'])
  assert.deepEqual(trace[4][2], { decision: 'approve', confirm: true })
  assert.equal(trace[3][2].expected_draft_id, draft)
})
