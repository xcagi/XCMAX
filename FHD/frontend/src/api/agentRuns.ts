import { api } from './core'
import type { ApiResponse } from '@/types/api'
import { getActiveExtensionModHeaders } from '@/utils/apiBase'

/** Shared observation fields; identifiers are diagnostic, never authorization. */
export interface ExecutionObservation {
  trace_id?: string
  span_id?: string
  parent_span_id?: string
  request_id?: string
  task_id?: string
  run_id?: string
  step_id?: string
  node_id?: string
  call_id?: string
  attempt?: number
  duration_ms?: number
  error_code?: string
  error_type?: string
}

export interface AgentRunEvent extends ExecutionObservation {
  event_id: string
  run_id: string
  event_type: string
  message?: string
  data?: Record<string, unknown>
  created_at?: string
  sequence?: number
}

export interface AgentRunStep {
  step_id: string
  node_id: string
  tool_id: string
  action: string
  params?: Record<string, unknown>
  risk?: string
  idempotent?: boolean
  description?: string
  depends_on?: string[]
  status?: string
  output?: Record<string, unknown>
  error?: string
  started_at?: string
  finished_at?: string
  duration_ms?: number
  attempt_count?: number
}

export interface AgentToolCall {
  call_id: string
  step_id?: string
  node_id?: string
  tool_id?: string
  action?: string
  status?: string
  started_at?: string
  finished_at?: string
  duration_ms?: number
  cost_units?: number
  metadata?: Record<string, unknown>
  output?: Record<string, unknown>
}

export interface AgentArtifact {
  artifact_id: string
  run_id?: string
  artifact_type?: string
  name?: string
  source?: string
  uri?: string
  mime_type?: string
  summary?: string
  created_at?: string
  metadata?: Record<string, unknown>
}

/** Independent observations from the original task ledger; never authorization. */
export interface AgentStateDimensions {
  execution_status?: string
  approval_status?: string
  verification_status?: string
  delivery_status?: string
}

export interface AgentRun extends AgentStateDimensions {
  run_id: string
  user_id: string
  message: string
  status: string
  plan_id?: string
  intent?: string
  steps?: AgentRunStep[]
  tool_calls?: AgentToolCall[]
  artifacts?: AgentArtifact[]
  events?: AgentRunEvent[]
  final_output?: Record<string, unknown>
  error?: string
  metadata?: Record<string, unknown>
  created_at?: string
  updated_at?: string
}

export interface AgentRunEventsResponse {
  success: boolean
  data: AgentRunEvent[]
  count?: number
  message?: string
}

export interface CreateAgentRunPayload {
  message: string
  runtime_context?: Record<string, unknown>
  auto_execute?: boolean
}

export interface ContinueAgentRunPayload {
  approval_grant: string
  runtime_context?: Record<string, unknown>
}

export interface ObserveAgentToolPayload {
  message: string
  tool_id: string
  action: string
  params: Record<string, unknown>
  output: Record<string, unknown>
  response?: string
  source?: string
  runtime_context?: Record<string, unknown>
}

export interface AgentRunReference {
  run_id: string
  status: string
  task_id: string
}

export interface AgentTaskCapabilities {
  pause: boolean
  cancel: boolean
  retry: boolean
  approve: boolean
  resume: boolean
  evidence: boolean
}

export interface AgentApprovalGrant {
  grant: string
  run_id: string
  step_id: string
  tool_id: string
  action: string
  expires_at: number
}

export type AgentVerificationStatus = 'verified' | 'failed' | 'inconclusive' | 'pending' | 'not_required' | 'not_verified'

export interface AgentVerificationReport {
  protocol?: string
  status: AgentVerificationStatus
  accepted: boolean
  independently_verified_steps?: number
  contract_only_steps?: number
  steps: Array<Record<string, unknown>>
}

export interface AgentRunResponse extends ApiResponse<AgentRun> {
  approval?: AgentApprovalGrant
  capabilities?: AgentTaskCapabilities
  control_command?: AgentTaskControlCommand
  execution?: AgentTaskExecution
  verification?: AgentVerificationReport
  deduplicated?: boolean
}

export interface AgentTaskControlCommand {
  command_id: string
  task_id: string
  run_id: string
  action: 'pause' | 'cancel' | 'resume'
  status: 'requested' | 'applied' | 'superseded' | 'rejected'
  requested_by?: string
  created_at?: string
  applied_at?: string
}

export interface AgentTaskExecution {
  run_id: string
  task_id: string
  user_id: string
  tenant_id?: string
  state: 'queued' | 'claimed' | 'paused' | 'blocked' | 'completed' | 'failed' | 'cancelled'
  priority: number
  available_at?: string
  lease_owner?: string
  lease_expires_at?: string
  heartbeat_at?: string
  execution_count: number
  recovery_count: number
  requested_by?: string
  last_error_code?: string
  created_at?: string
  updated_at?: string
  finished_at?: string
}

export interface AgentTaskRuntime {
  running: boolean
  max_workers: number
  active_count: number
  progress?: AgentTaskProgressOverview
  executor?: { host: string; workspace_root: string; engine: string }
}

export interface AgentTaskProgress {
  percent: number
  completed_units: number
  settled_units: number
  total_units: number
  current_unit: number
  stage: string
  detail: string
  status: string
  attempt: number
  indeterminate: boolean
  basis: 'steps' | 'status' | 'files'
  updated_at?: string
}

export interface AgentTaskProgressOverview {
  task_count: number
  active_count: number
  attention_count: number
  completed_count: number
  overall_percent: number
}

export interface AgentTaskSummary extends AgentStateDimensions {
  task_id: string
  user_id: string
  tenant_id?: string
  title: string
  source: string
  task_type: string
  status: string
  attention_state?: string
  unread_count?: number
  approval_required?: boolean
  active_run_id?: string
  root_run_id?: string
  conversation_id?: string
  workspace_id?: string
  workspace_path?: string
  workspace_isolation?: string
  attempt: number
  run_count: number
  progress?: AgentTaskProgress
  archived_at?: string
  metadata?: Record<string, unknown>
  created_at?: string
  updated_at?: string
  runs?: AgentRun[]
  active_run?: AgentRun
  capabilities?: AgentTaskCapabilities
  control_command?: AgentTaskControlCommand
  execution?: AgentTaskExecution
}

export interface AgentTaskListResponse extends ApiResponse<AgentTaskSummary[]> {
  count?: number
}

export interface AgentTaskResponse extends ApiResponse<AgentTaskSummary> {}

export interface AgentDeliveryManifest {
  protocol: 'xcagi.delivery.v1'
  run_id: string
  task_id: string
  scope: { user_id: string; tenant_id: string; mod_id: string }
  goal_digest: string
  verification_report_digest: string
  evidence_digest: string
  response_digest: string
  result_digest: string
  generation: number
  artifacts: { run_id: string; artifact_id: string; sha256: string; name: string; uri: string }[]
  manifest_sha256: string
}

export interface AgentDeliveryAcceptance {
  decision: 'accept' | 'reject'
  request_id: string
  manifest_sha256: string
  result_digest: string
  decided_by: string
  decided_at: string
  notes: string
  repair_requested: boolean
  repair_blocked_reason?: string
}

export interface AgentDeliveryReview {
  manifest: AgentDeliveryManifest
  acceptance: AgentDeliveryAcceptance | null
}

export interface AgentDeliveryDecision {
  decision: 'accept' | 'reject'
  request_id: string
  manifest_sha256: string
  notes: string
}

export interface CreateAgentTaskPayload {
  task_id: string
  title: string
  message?: string
  tool_id: string
  action: string
  params: Record<string, unknown>
  runtime_context?: Record<string, unknown>
}

export const agentRunsApi = {
  downloadArtifact(runId: string, artifactId: string): Promise<Response> {
    return api.download(`/api/agent/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}`)
  },

  downloadArtifactUrl(uri: string): Promise<Response> {
    return api.download(uri)
  },

  createRun(payload: CreateAgentRunPayload): Promise<ApiResponse<AgentRun>> {
    return api.post<ApiResponse<AgentRun>>('/api/agent/runs', payload)
  },

  createTask(payload: CreateAgentTaskPayload): Promise<AgentRunResponse> {
    return api.post<AgentRunResponse>('/api/agent/tasks', payload)
  },

  listTasks(params: { limit?: number; include_archived?: boolean } = {}): Promise<AgentTaskListResponse> {
    // 冷启动期任务列表（limit=200 约 340KB）常超过 8s；放宽上限并静默降级，避免启动期误报警。
    return api.get<AgentTaskListResponse>('/api/agent/tasks', params, { timeoutMs: 30_000, quiet: true })
  },

  getTask(taskId: string): Promise<AgentTaskResponse> {
    return api.get<AgentTaskResponse>(`/api/agent/tasks/${encodeURIComponent(taskId)}`)
  },

  markTaskRead(taskId: string): Promise<AgentTaskResponse> {
    return api.post<AgentTaskResponse>(`/api/agent/tasks/${encodeURIComponent(taskId)}/read`, {})
  },

  getTaskDelivery(taskId: string): Promise<ApiResponse<AgentDeliveryReview>> {
    const url = `/api/agent/tasks/${encodeURIComponent(taskId)}/delivery`
    return api.get<ApiResponse<AgentDeliveryReview>>(url, {}, { timeoutMs: 30_000, quiet: true, headers: getActiveExtensionModHeaders(url) })
  },

  decideTaskDelivery(taskId: string, decision: AgentDeliveryDecision): Promise<ApiResponse<AgentDeliveryReview>> {
    const url = `/api/agent/tasks/${encodeURIComponent(taskId)}/delivery`
    return api.post<ApiResponse<AgentDeliveryReview>>(url, decision, { timeoutMs: 30_000, quiet: true, headers: getActiveExtensionModHeaders(url) })
  },

  getTaskRuntime(): Promise<ApiResponse<AgentTaskRuntime>> {
    return api.get<ApiResponse<AgentTaskRuntime>>('/api/agent/task-runtime')
  },

  taskEventStreamPath(): string {
    return '/api/agent/tasks/events/stream'
  },

  archiveTask(taskId: string): Promise<AgentTaskResponse> {
    return api.post<AgentTaskResponse>(`/api/agent/tasks/${encodeURIComponent(taskId)}/archive`, {})
  },

  observeTool(payload: ObserveAgentToolPayload): Promise<ApiResponse<AgentRunReference>> {
    return api.post<ApiResponse<AgentRunReference>>('/api/agent/runs/observed-tool', payload)
  },

  continueRun(runId: string, payload: ContinueAgentRunPayload, activeModId?: string): Promise<AgentRunResponse> {
    const url = `/api/agent/runs/${encodeURIComponent(runId)}/continue`
    return activeModId
      ? api.post<AgentRunResponse>(url, payload, { headers: { 'X-XCAGI-Active-Mod-Id': activeModId } })
      : api.post<AgentRunResponse>(url, payload)
  },

  answerClarification(runId: string, payload: { step_id: string; parameters: Record<string, unknown> }): Promise<AgentRunResponse> {
    return api.post<AgentRunResponse>(`/api/agent/runs/${encodeURIComponent(runId)}/clarification`, payload)
  },

  pauseRun(runId: string): Promise<ApiResponse<AgentRun>> {
    return api.post<ApiResponse<AgentRun>>(`/api/agent/runs/${encodeURIComponent(runId)}/pause`, {}, { timeoutMs: 15000 })
  },

  cancelRun(runId: string): Promise<ApiResponse<AgentRun>> {
    return api.post<ApiResponse<AgentRun>>(`/api/agent/runs/${encodeURIComponent(runId)}/cancel`, {}, { timeoutMs: 15000 })
  },

  resumeRun(runId: string, runtimeContext: Record<string, unknown> = {}): Promise<ApiResponse<AgentRun>> {
    return api.post<ApiResponse<AgentRun>>(`/api/agent/runs/${encodeURIComponent(runId)}/resume`, {
      runtime_context: runtimeContext,
    }, { timeoutMs: 15000 })
  },

  retryRun(runId: string): Promise<ApiResponse<AgentRunReference>> {
    return api.post<ApiResponse<AgentRunReference>>(`/api/agent/runs/${encodeURIComponent(runId)}/retry`, {}, { timeoutMs: 15000 })
  },

  verifyRun(runId: string): Promise<AgentRunResponse> {
    const url = `/api/agent/runs/${encodeURIComponent(runId)}/verify`
    return api.post<AgentRunResponse>(url, {}, { timeoutMs: 30_000, quiet: true, headers: getActiveExtensionModHeaders(url) })
  },

  getRun(runId: string, signal?: AbortSignal): Promise<AgentRunResponse> {
    return api.get<AgentRunResponse>(`/api/agent/runs/${encodeURIComponent(runId)}`, {}, { timeoutMs: 30_000, quiet: true, ...(signal ? { signal } : {}) })
  },

  listRuns(params: { limit?: number } = {}): Promise<ApiResponse<AgentRun[]>> {
    return api.get<ApiResponse<AgentRun[]>>('/api/agent/runs', params, { timeoutMs: 30_000, quiet: true })
  },

  listEvents(runId: string, params: { after_event_id?: string } = {}): Promise<AgentRunEventsResponse> {
    return api.get<AgentRunEventsResponse>(`/api/agent/runs/${encodeURIComponent(runId)}/events`, params, { timeoutMs: 30_000, quiet: true })
  },

  eventStreamPath(runId: string, afterEventId?: string): string {
    const base = `/api/agent/runs/${encodeURIComponent(runId)}/events/stream`
    return afterEventId ? `${base}?after_event_id=${encodeURIComponent(afterEventId)}` : base
  },
}

export default agentRunsApi
