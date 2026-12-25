import type {
  Client, Correction, CreateInitiation, DocumentDetail, DocumentSummary, Employee, EmployeeDetail, ID, Initiation, InitiationDetail,
  KnowledgeDetail, KnowledgeHit, KnowledgePassage, KnowledgeVersion, Manager, Page, PlanningStatus,
  Assignment, Availability, Project, ProjectDetail, ReviewResult, Revision, RevisionSummary, StaffedProposal, StaffingStatus, UploadResult,
} from './types.ts'
import type {
  ClarificationStatus, CommunicationStatus, EmailDelivery, EmailDraft, OnboardingReport,
  Presentation, Reconciliation, Reply, SavedQuestion, Slot,
} from './communication.ts'
import { SessionError } from './session.ts'

export class ApiError extends Error {
  readonly status: number
  readonly code: string
  constructor(status: number, code: string) {
    super('Workspace request failed.'); this.status = status; this.code = code
  }
}

const messages: Record<string, string> = {
  application_access_denied: 'This account has no active manager access.',
  not_found: 'This record is unavailable. Refresh the workspace to see your accessible records.',
  execution_busy: 'A workflow is still running. Check the current status before trying again.',
  execution_recovery_required: 'An unfinished workflow must be reconciled before another can start.',
  stale_execution_claim: 'This execution has changed. Refresh the status before recovering it.',
  attempt_changed: 'The attempt has changed. The current status was refreshed.',
  extraction_attempts_exhausted: 'The extraction attempt limit has been reached.',
  extraction_not_ready: 'The current workflow state does not allow that extraction action.',
  execution_interrupted: 'The execution was interrupted. Check its saved status.',
  revision_changed: 'A newer revision exists. Review the current revision before submitting again.',
  contract_review_not_ready: 'Review is unavailable in the current workflow state.',
  invalid_evidence: 'The quotation could not be verified on the selected PDF page.',
  invalid_fact_edit: 'The requested change does not match the current contract fact.',
  ambiguous_fact_edit: 'This edit could change the meaning of the source. Keep the original wording and check the quotation.',
  unresolved_contract_issue: 'This correction would remove or alter an existing obligation.',
  invalid_project_duration: 'Enter a signed statement of the project duration. A recorded project duration cannot be replaced here.',
  no_contract_change: 'The correction did not change this revision.',
  idempotency_conflict: 'This request key already belongs to a different submission.',
  model_timeout: 'The analysis timed out. Review the saved status before retrying.',
  model_unavailable: 'The analysis service could not complete this attempt.',
  model_configuration: 'The analysis service is unavailable. Contact the workspace operator.',
  upload_too_large: 'Select a PDF no larger than 10 MB.',
  invalid_pdf: 'The PDF could not be read. Check the file and try again.',
  empty_pdf: 'The PDF has no readable text.',
  encrypted_pdf: 'Select a PDF without password protection.',
  parser_busy: 'PDF processing is busy. Check the saved version before replaying the upload.',
  processing_recovery_expired: 'This upload needs operator review before recovery.',
  storage_unconfirmed: 'The private object could not be confirmed. Check Versions or ask the operator to reconcile the upload.',
  knowledge_index_busy: 'Indexing is still running or the recovery window has not opened. Check the saved version.',
  knowledge_version_changed: 'The document changed while this request was being processed. Refresh its versions.',
  knowledge_embedding_profile: 'This version requires a different embedding configuration.',
  knowledge_source_not_found: 'This source is unavailable.',
  knowledge_search_busy: 'Knowledge search is busy. Try again shortly.',
  too_many_knowledge_chunks: 'This PDF has too many sections or chunks. Upload a shorter version.',
  embedding_unavailable: 'The embedding service is unavailable. Check the workspace configuration and retry.',
  invalid_embedding: 'The embedding service returned an unusable vector.',
  source_unavailable: 'The private PDF could not be retrieved.',
  source_integrity_failed: 'The retrieved PDF did not match the saved version.',
  planning_not_ready: 'Planning requires the current confirmed contract revision with a clear planning gate.',
  planning_blocked: 'The contract readiness gates block planning.',
  planning_insufficient_knowledge: 'The planner found insufficient usable knowledge. Index relevant sources before retrying.',
  planning_retrieval_unavailable: 'The planner could not retrieve knowledge. Check the Knowledge Base before retrying.',
  planning_invalid_draft: 'The draft did not satisfy the validation rules for coverage, references or dependencies.',
  planning_attempts_exhausted: 'No planning attempts remain.',
  planning_input_limit: 'The confirmed contract exceeds the current planning input limit.',
  planning_unavailable: 'The planning service is unavailable. Check the configured planning model.',
  allocation_unavailable: 'The allocation service is unavailable. Assign employees manually or review the saved status before retrying.',
  allocation_invalid_output: 'The staffing recommendation could not be validated.',
  allocation_invalid_tool: 'The staffing agent requested an unsupported directory or availability operation.',
  staffing_not_ready: 'Staffing requires the current grounded plan. Refresh the saved workflow.',
  staffing_attempts_exhausted: 'No allocation attempts remain. Assign employees manually.',
  invalid_staffing_assignment: 'Choose an active employee with the required skills for each task.',
  proposal_changed: 'The proposal has changed. Review the latest saved revision.',
  proposal_evidence_changed: 'A cited knowledge source is unavailable or changed. Review the grounded plan before approving.',
  approval_blocked: 'This proposal cannot be approved. Check feasibility and the contract readiness gates.',
  capacity_conflict: 'Capacity changed before approval. Review availability and save a new proposal.',
  clarification_not_ready: 'Clarification requires a confirmed contract before project creation.',
  clarification_changed: 'The question no longer applies to the current revision. Refresh the saved status.',
  clarification_value_unsupported: 'Use an exact answer excerpt and a supported resolution. Record the reply alone if the issue remains unresolved.',
  communication_not_ready: 'Open a current clarification question or a committed project first.',
  communication_unavailable: 'The Communication Agent is unavailable. You can prepare a draft using the saved sources.',
  email_contact_unavailable: 'This client needs an active verified primary contact.',
  email_recipient_blocked: 'The verified contact is outside the configured test allowlist.',
  email_draft_changed: 'Review the latest exact draft and verified recipient.',
  email_already_claimed: 'A send has already been claimed for this communication. Check delivery history.',
  email_not_approved: 'Approve this exact draft before sending.',
  email_configuration: 'Sending prerequisites blocked dispatch. The approved intent remains unclaimed.',
  email_delivery_changed: 'Delivery status changed. Refresh it before taking another action.',
  email_reconciliation_invalid: 'Use evidence for the exact delivery and its current status.',
}

export function errorText(error: unknown): string {
  if (!(error instanceof ApiError)) return 'The service could not complete this request. Check your session and try again.'
  if (error.status === 401) return 'Your session expired. Sign in again.'
  if (Object.hasOwn(messages, error.code)) return messages[error.code]
  if (error.status === 403) return messages.application_access_denied
  if (error.status === 0) return 'The server response could not be confirmed. Check the saved status before submitting again.'
  if (error.status === 422) return 'The submission could not be validated. Check the selected source and entered values.'
  return 'The request could not be completed. Check the saved status before trying again.'
}

export function createWorkspaceApi(origin: string, token: () => Promise<string>, unauthorized: (status: 401 | 403, token?: string) => void,
                                   transport = globalThis.fetch) {
  async function request<T>(path: string, options: { body?: object | FormData; key?: string; timeout?: number;
    signal?: AbortSignal; acceptUpload?: boolean } = {}): Promise<T> {
    let access: string
    try { access = await token() }
    catch (error) {
      if (!options.signal?.aborted && error instanceof SessionError && error.code !== 'api_key_rejected'
        && [400, 401, 403].includes(error.status)) unauthorized(401)
      throw error
    }
    const headers: Record<string, string> = { Authorization: `Bearer ${access}` }
    const form = options.body instanceof FormData
    if (options.body && !form) headers['Content-Type'] = 'application/json'
    if (options.key) headers['Idempotency-Key'] = options.key
    const timeout = AbortSignal.timeout(options.timeout ?? 20_000)
    const signal = options.signal ? AbortSignal.any([timeout, options.signal]) : timeout
    let response: Response
    try {
      response = await transport(`${origin}/api/v1${path}`, {
        method: options.body ? 'POST' : 'GET', headers, signal, credentials: 'omit', cache: 'no-store', redirect: 'error',
        body: form ? options.body as FormData : options.body ? JSON.stringify(options.body) : undefined,
      })
    } catch { throw new ApiError(0, 'unconfirmed') }
    if (!signal.aborted && (response.status === 401 || response.status === 403)) unauthorized(response.status, access)
    let data
    try { data = await response.json() } catch { throw new ApiError(response.status, 'unconfirmed') }
    if (response.ok || (options.acceptUpload && [422, 503].includes(response.status) && data?.version?.id
      && typeof data.document_id === 'string')) return data as T
    const code = typeof data?.detail?.code === 'string' ? data.detail.code : 'request_failed'
    throw new ApiError(response.status, code)
  }

  const initiation = (id: ID) => `/initiations/${encodeURIComponent(id)}`
  const document = (id: ID) => `/documents/${encodeURIComponent(id)}`
  const page = (offset: number) => `?limit=20&offset=${offset}`
  const knowledge = (id: ID) => `/knowledge/${encodeURIComponent(id)}`
  const communication = (id: ID) => `${initiation(id)}/communication`
  const emailDraft = (id: ID, draft: ID) => `${communication(id)}/drafts/${encodeURIComponent(draft)}`
  const report = (id: ID) => `/projects/${encodeURIComponent(id)}/onboarding-report`

  return {
    me: (signal?: AbortSignal) => request<Manager>('/auth/me', { signal }),
    clients: (offset = 0, signal?: AbortSignal) => request<Page<Client>>(`/clients${page(offset)}`, { signal }),
    employees: (offset = 0, signal?: AbortSignal) => request<Page<Employee>>(`/employees${page(offset)}`, { signal }),
    employee: (id: ID, signal?: AbortSignal) => request<EmployeeDetail>(`/employees/${encodeURIComponent(id)}`, { signal }),
    documents: (offset = 0, signal?: AbortSignal) => request<Page<DocumentSummary>>(`/documents${page(offset)}`, { signal }),
    document: (id: ID, offset = 0, signal?: AbortSignal) => request<DocumentDetail>(`${document(id)}${page(offset)}`, { signal }),
    upload: (body: FormData, key: string, parent: ID | null, reconcileOnly = false) => request<UploadResult>(
      `${parent ? `${document(parent)}/versions` : '/documents'}${reconcileOnly ? '?reconcile_only=true' : ''}`,
      { body, key, timeout: 150_000, acceptUpload: true },
    ),
    initiations: (offset = 0, signal?: AbortSignal) => request<Page<Initiation>>(`/initiations${page(offset)}`, { signal }),
    create: (body: CreateInitiation, key: string) => request<Initiation>('/initiations', { body, key }),
    status: (id: ID, signal?: AbortSignal) => request<InitiationDetail>(initiation(id), { signal }),
    advance: (run: InitiationDetail, action: 'start' | 'retry' | 'recover') => request<InitiationDetail>(
      `${initiation(run.id)}/${action === 'start' ? 'start' : 'retry'}`,
      { body: { expected_attempt: run.advance_attempts, ...(action === 'recover' ? { abandoned_advance_id: run.advance_id } : {}) },
        timeout: 165_000 },
    ),
    revisions: (id: ID, offset = 0, signal?: AbortSignal) => request<Page<RevisionSummary>>(
      `${initiation(id)}/revisions${page(offset)}`, { signal },
    ),
    revision: (id: ID, revision: ID, signal?: AbortSignal) => request<Revision>(
      `${initiation(id)}/revisions/${encodeURIComponent(revision)}`, { signal },
    ),
    correct: (id: ID, revision: ID, correction: Correction, key: string) => request<ReviewResult>(
      `${initiation(id)}/revisions`, { body: { expected_revision_id: revision, correction }, key, timeout: 60_000 },
    ),
    confirm: (id: ID, revision: ID, key: string) => request<ReviewResult>(
      `${initiation(id)}/review`, { body: { expected_revision_id: revision, confirm: true }, key, timeout: 60_000 },
    ),
    knowledgeList: (offset: number, signal?: AbortSignal) =>
      request<Page<DocumentSummary>>(`/knowledge${page(offset)}`, { signal }),
    knowledgeDetail: (id: ID, offset: number, signal?: AbortSignal) =>
      request<KnowledgeDetail>(`${knowledge(id)}${page(offset)}`, { signal }),
    knowledgeUpload: (body: FormData, key: ID, parent: ID | null, reconcileOnly: boolean) =>
      request<{ document_id: ID; version: KnowledgeVersion }>(
        `${parent ? `${knowledge(parent)}/versions` : '/knowledge'}${reconcileOnly ? '?reconcile_only=true' : ''}`,
        { body, key, timeout: 100_000 },
      ),
    indexKnowledge: (documentId: ID, version: KnowledgeVersion, activeId: ID | null, recover: boolean) =>
      request<KnowledgeVersion>(`${knowledge(documentId)}/versions/${encodeURIComponent(version.id)}/index`, {
        body: { observed_at: version.updated_at, expected_active_id: activeId, recover }, timeout: 225_000,
      }),
    searchKnowledge: (query: string) => request<KnowledgeHit[]>('/knowledge/search', { body: { query }, timeout: 45_000 }),
    knowledgePassage: (id: ID, signal?: AbortSignal) =>
      request<KnowledgePassage>(`/knowledge/chunks/${encodeURIComponent(id)}`, { signal }),
    planning: (id: ID, signal?: AbortSignal) => request<PlanningStatus>(`${initiation(id)}/planning`, { signal }),
    startPlanning: (id: ID, contractRevision: ID, attempt: number, recovery: ID | null) =>
      request<PlanningStatus>(`${initiation(id)}/planning`, {
        body: { expected_revision_id: contractRevision, expected_attempt: attempt, abandoned_advance_id: recovery },
        timeout: 220_000,
      }),
    staffing: (id: ID, signal?: AbortSignal) => request<StaffingStatus>(`${initiation(id)}/staffing`, { signal }),
    startStaffing: (id: ID, revision: ID, attempt: number, recovery: ID | null) =>
      request<StaffingStatus>(`${initiation(id)}/staffing`, {
        body: { expected_revision_id: revision, expected_attempt: attempt, abandoned_advance_id: recovery }, timeout: 225_000,
      }),
    staffAvailability: (id: ID, revision: ID, task: number, start: string, signal?: AbortSignal) =>
      request<Availability[]>(`${initiation(id)}/staffing/availability?${new URLSearchParams({
        expected_revision_id: revision, task: String(task), ...(start ? { start } : {}),
      })}`, { signal }),
    proposal: (id: ID, revision: ID, signal?: AbortSignal) =>
      request<StaffedProposal>(`${initiation(id)}/proposals/${encodeURIComponent(revision)}`, { signal }),
    saveStaffing: (id: ID, revision: ID, assignments: Assignment[]) => request<StaffedProposal>(`${initiation(id)}/proposals`, {
      body: { expected_revision_id: revision, assignments },
    }),
    decideProposal: (id: ID, revision: ID, decision: 'approve' | 'reject') =>
      request<{ proposal_revision_id: ID; decision: 'approve' | 'reject'; project_id: ID | null }>(`${initiation(id)}/decision`, {
        body: { expected_revision_id: revision, decision },
      }),
    projects: (offset = 0, signal?: AbortSignal) => request<Page<Project>>(`/projects${page(offset)}`, { signal }),
    project: (id: ID, signal?: AbortSignal) => request<ProjectDetail>(`/projects/${encodeURIComponent(id)}`, { signal }),
    clarifications: (id: ID, signal?: AbortSignal) => request<ClarificationStatus>(`${initiation(id)}/clarifications`, { signal }),
    saveQuestion: (id: ID, revision: ID, questionKey: string) => request<SavedQuestion>(`${initiation(id)}/clarifications/questions`,
      { body: { expected_revision_id: revision, question_key: questionKey } }),
    recordReply: (id: ID, revision: ID, question: ID, reply: Reply, correct: boolean, key: ID) => request<SavedQuestion>(
      `${initiation(id)}/clarifications/${encodeURIComponent(question)}/reply`, { body: { expected_revision_id: revision, reply, correct }, key }),
    onboarding: (id: ID, signal?: AbortSignal) => request<OnboardingReport>(report(id), { signal }),
    generateOnboarding: (id: ID, revision: ID) => request<OnboardingReport>(report(id),
      { body: { expected_revision_id: revision }, timeout: 55_000 }),
    communications: (id: ID, offset = 0, signal?: AbortSignal) => request<CommunicationStatus>(`${communication(id)}?offset=${offset}`, { signal }),
    saveEmail: (id: ID, revision: ID, slot: Slot, selection?: Presentation) => request<EmailDraft>(`${communication(id)}/drafts`, {
      body: { expected_revision_id: revision, expected_draft_id: slot.latest_draft_id, purpose: slot.purpose,
        clarification_id: slot.clarification_id, ...(selection ? { selection } : {}) }, timeout: 55_000,
    }),
    reviewEmail: (id: ID, draft: ID, decision: 'approve' | 'skip') => request<{ draft_id: ID; delivery: EmailDelivery | null }>(
      `${emailDraft(id, draft)}/decision`, { body: { decision, confirm: true } }),
    sendEmail: (id: ID, draft: ID) => request<EmailDelivery>(`${emailDraft(id, draft)}/send`, { body: { confirm: true }, timeout: 45_000 }),
    reconcileEmail: (id: ID, draft: ID, body: Reconciliation) => request<EmailDelivery>(`${emailDraft(id, draft)}/reconcile`, { body }),
  }
}

export type WorkspaceApi = ReturnType<typeof createWorkspaceApi>
