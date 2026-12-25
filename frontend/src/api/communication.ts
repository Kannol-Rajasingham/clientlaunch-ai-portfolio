import type { Evidence, Fact, Gate, ID, ProjectDetail } from './types'

export type Resolution = 'record_only' | 'commencement' | 'deadline' | 'objective' | 'scope' | 'timing' | 'term' | 'alternative' | 'prerequisite'
export type ReplySource = 'manager_input' | 'recorded_client_reply'

export type Question = {
  key: string
  issue: { code: string; blocks: Gate | null; item_ids: string[] }
  question: string
  evidence_ids: ID[]
  resolutions: Resolution[]
}

export type SavedQuestion = {
  id: ID; contract_revision_id: ID; answer_revision_id: ID | null; supersedes_id: ID | null
  question: Question; state: 'open' | 'answered' | 'cancelled'
  response: string | null; response_source: ReplySource | null; recorded_by: ID | null
  recorded_at: string | null; created_at: string
}

export type ClarificationStatus = {
  contract_revision_id: ID; can_record: boolean; questions: Question[]; history: SavedQuestion[]; stage: string
}

export type Reply = { source: ReplySource; response: string; resolution: Resolution; value?: string; confirm: true }
export type Purpose = 'clarification' | 'project_confirmation' | 'kickoff'
export type ReportSection = 'requirements' | 'milestones' | 'assignments'
export type Presentation = { tone: 'standard' | 'formal'; detail: 'summary' | 'detailed'; first: ReportSection }
export type Slot = { key: string; purpose: Purpose; clarification_id: ID | null; question: string | null; latest_draft_id: ID | null }
export type EmailDraft = {
  id: ID; contract_revision_id: ID; clarification_id: ID | null; project_id: ID | null; purpose: Purpose
  slot_key: string; revision_no: number; recipient: string; subject: string; body: string
  selection: Presentation; created_at: string; decision: 'approve' | 'skip' | null
}

export type DeliveryState = 'pending' | 'dispatching' | 'provider_accepted' | 'delivered' | 'failed' | 'uncertain'
export type EmailDelivery = {
  id: ID; draft_id: ID; approval_id: ID; slot_key: string; status: DeliveryState
  dispatch_claimed_at: string | null; provider_message_id: string | null; accepted_at: string | null; delivered_at: string | null
  last_error_code: string | null; updated_at: string
}
export type CommunicationStatus = {
  contract_revision_id: ID; project_id: ID | null; recipient: string | null; drafting_available: boolean
  slots: Slot[]; drafts: EmailDraft[]; deliveries: EmailDelivery[]; delivery_events: DeliveryEvent[]
  history_offset: number; has_more: boolean
}
export type DeliveryEvent = { id: ID; delivery_id: ID; draft_id: ID; event: string; status: string | null; evidence: string | null; created_at: string }
export type Reconciliation = {
  delivery_id: ID; expected_status: DeliveryState; outcome: 'uncertain' | 'provider_accepted' | 'delivered' | 'failed'
  evidence: 'execution_stopped' | 'provider_activity' | 'recipient_confirmation'; provider_message_id?: string; confirm: true
}
export type OnboardingReport = {
  project: ProjectDetail; contract_revision_id: ID; contract_revision_no: number
  evidence: { sow_version_id: ID; spans: Evidence[] }
  requirements: Fact[]; sections: ReportSection[]
}
