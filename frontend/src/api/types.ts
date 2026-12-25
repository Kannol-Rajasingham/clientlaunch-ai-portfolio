export type ID = string
export interface Page<T> { items: T[]; limit: number; offset: number; has_more?: boolean }
export interface Manager { profile_id: ID; organization_id: ID; display_name: string; organization_name: string; role: 'manager' }
export interface Client {
  id: ID; code: string; name: string; is_active: boolean
  contact_name?: string | null; contact_email?: string | null; contact_verified_at?: string | null
}
export interface Employee { id: ID; code: string; display_name: string; weekly_capacity_minutes: number; is_active: boolean }
export interface EmployeeDetail extends Employee { skills: { id: ID; slug: string; name: string }[] }
export interface DocumentSummary { id: ID; title: string; created_at: string }
export interface DocumentVersion {
  id: ID; version_no: number; byte_size: number; page_count: number | null
  status: 'uploaded' | 'processing' | 'parsed' | 'failed'; error_code: string | null
}
export interface DocumentDetail { document: DocumentSummary; versions: DocumentVersion[]; offset: number; limit: number }
export interface UploadResult { document_id: ID; version: DocumentVersion }

export interface Initiation {
  id: ID; client_id: ID; sow_version_id: ID; workflow_status: string; stage: string
  pending_action: string | null; advance_attempts: number; advance_id: ID | null; advance_started_at: string | null
  last_error_code: string | null; created_at: string; updated_at: string
  requested_start: string | null; requested_deadline: string | null
}
export interface InitiationDetail extends Initiation { current_revision_id: ID | null }
export interface CreateInitiation { client_id: ID; sow_version_id: ID }
export interface RevisionSummary { id: ID; revision_no: number; source: string; created_at: string }
export interface Revision {
  id: ID; revision_no: number; facts: ContractFacts
  evidence: { sow_version_id: ID; sha256: string; spans: Evidence[] }
}
export type ClaimState = 'stated' | 'missing' | 'not_applicable' | 'conflicting'
export interface Claim { state: ClaimState; value: string | null; evidence_ids: ID[]; alternatives: string[] }
export const identityFields = ['project_name', 'client_name', 'provider_name', 'contract_reference', 'version_label'] as const
export type IdentityField = typeof identityFields[number]
export const factKinds = ['objectives', 'deliverables', 'scope_inclusions', 'scope_exclusions', 'requirements',
  'acceptance_criteria', 'constraints', 'client_information', 'client_responsibilities', 'explicit_skills'] as const
export type FactKind = typeof factKinds[number]
export type Modality = 'required' | 'optional' | 'unspecified'
export interface Fact extends Claim { id: ID; kind: FactKind; modality: Modality; qualifier: string | null; target_id: ID | null }
export interface Timing extends Claim {
  id: ID; relation: string | null; resolved_date: string | null; absolute_date: string | null
  amount: number | null; unit: string | null; target_id: ID | null
  kind?: string | null; anchor?: string | null; direction?: string | null
}
export interface Bound { item_id: ID; metric: string; comparator: string; threshold: number; unit: string; condition: string | null; evidence_ids: ID[] }
export type Gate = 'planning' | 'scheduling' | 'approval'
export interface Issue { code: string; blocks: Gate | null; item_ids: ID[] }
export type DateField = 'commencement' | 'deadline'
export interface ContractFacts {
  identity: Record<IdentityField, Claim>
  manager_inputs: Partial<Record<DateField, string | null>>
  sections: { kind: FactKind | 'timeline'; state: ClaimState }[]
  facts: Fact[]; timeline: Timing[]; bounds: Bound[]
  dependencies: { dependent_id: ID; prerequisite_id: ID | null; phrase: string; required: boolean; evidence_ids: ID[] }[]
  missing_information: Issue[]; contradictions: Issue[]; gates: Record<`${Gate}_blocked`, boolean>
}
export type Evidence = { id: ID; quotation: string } & (
  { source: 'sow'; page: number; start: number; end: number } |
  { source: 'manager_input' | 'recorded_client_reply'; field?: DateField; date_field?: DateField; recorded_at: string;
    clarification_id?: ID; recorded_by?: ID }
)

export interface SourceEdit { value: string; quotation: { page: number; text: string } }
export type Correction = { manager_dates: Partial<Record<DateField, string | null>> }
  | { facts: (SourceEdit & { kind: FactKind; item_id?: ID; modality: Modality })[] }
  | { identity: (SourceEdit & { field: IdentityField })[] }
  | { project_duration: SourceEdit['quotation'] }

export interface ReviewResult { revision_id: ID; revision_no: number; stage: string; pending_action: string | null }

export interface KnowledgeVersion extends Omit<DocumentVersion, 'status'> {
  status: 'uploaded' | 'processing' | 'indexed' | 'failed'
  is_active: boolean; updated_at: string; recovery_available: boolean
}
export interface KnowledgeDetail extends Page<KnowledgeVersion> { document: DocumentSummary; active_id: ID | null }
export interface KnowledgeSource {
  chunk_id: ID; document_id: ID; version_id: ID; version_no: number; title: string
  page_start: number; page_end: number; section: string | null
}
export interface KnowledgePassage extends KnowledgeSource { text: string }
export interface KnowledgeHit extends KnowledgePassage { similarity: number }
export interface PlanTask {
  title: string; outcome: string; milestone: number; prerequisites: number[]; effort_minutes: number
  skills: string[]; requirements: ID[]; sources: number[]
}
export interface SavedPlan {
  id: ID; contract_revision_id: ID; revision_no: number
  draft: {
    objectives: Fact[]; requirements: Fact[]; bounds: Bound[]; timeline: Timing[]; contract_issues: Issue[]
    gates: ContractFacts['gates']; milestones: string[]; tasks: PlanTask[]; assumptions: string[]
    questions: string[]; sources: KnowledgeSource[]
  }
  validation: { coverage: Record<ID, number[]>; topological_order: number[]; retrieval_calls: number; repair_rounds: number }
}
export interface PlanningStatus {
  contract_revision_id: ID | null; available: boolean; workflow_status: string; stage: string; attempts: number
  advance_id: ID | null; error_code: string | null; plan: SavedPlan | null
}

export interface WorkWindow { start: string; deadline: string }
export interface Assignment { task: number; employee_id: ID }
export interface DayMinutes { date: string; minutes: number }
export interface Availability {
  id: ID; name: string; skills: string[]; weekly_minutes: number; remaining: DayMinutes[]
}
export interface Schedule {
  window: WorkWindow | null
  tasks: (Assignment & { start: string; end: string; reservations: DayMinutes[] })[]
  milestone_dates: Record<string, string>
  issues: { code: string; task: number | null }[]
}
export interface StaffedSummary { id: ID; revision_no: number; validation_status: string; source: string }
export interface StaffedProposal {
  id: ID; revision_no: number; contract_revision_id: ID; source: string; approvable: boolean
  needs_reschedule: boolean
  decision: 'approve' | 'reject' | null
  employee_names: Record<ID, string>
  task_outcomes: { task: number; employee_id: ID | null; unassigned_reason: string | null }[]
  plan: { base_plan_id: ID; preceding_revision_id: ID; draft: SavedPlan['draft']; assignments: Assignment[]; schedule: Schedule }
  validation: SavedPlan['validation']
}
export interface StaffingStatus {
  workflow_status: string; stage: string; attempts: number; advance_id: ID | null; error_code: string | null
  base_plan: SavedPlan | null; window: WorkWindow | null; latest: StaffedProposal | null; history: StaffedSummary[]
  project_id: ID | null; can_assign: boolean; can_allocate: boolean
}
export interface Project {
  id: ID; initiation_id: ID; proposal_revision_id: ID; name: string; start_date: string; deadline: string; created_at: string
}
export interface ProjectDetail extends Project {
  milestones: { id: ID; local_key: string; title: string; due_date: string }[]
  tasks: {
    id: ID; local_key: string; milestone_id: ID; title: string; description: string | null
    effort_minutes: number; planned_start: string; planned_end: string; requirements: ID[]; source_refs: ID[]
    employee_id: ID; employee_name: string; prerequisites: ID[]; reservations: DayMinutes[]
  }[]
}
