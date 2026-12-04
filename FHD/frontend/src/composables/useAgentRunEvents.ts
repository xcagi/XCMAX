import type { AgentRun, AgentRunEvent } from '@/api/agentRuns'
import agentRunsApi from '@/api/agentRuns'
import type { TaskItem } from './useChatPersistence'
import { asArray, asRecord, asString } from '@/utils/typeGuards'
import { normalizeTaskDisplayText } from '@/utils/chatTaskLabels'
import { hasAgentRunExecutionEvidence, hasConfirmedAgentRunExecution } from '@/utils/agentRunExecution'
import { groupAgentRunsIntoTasks } from '@/utils/agentTaskWorkspaceModel'
import { bindPendingFirstAiTaskRun, completeFirstAiTaskFromRun } from '@/constants/productFlow'
import { resolveChatIdentity } from '@/utils/chatStorageKeys'

type UpsertTask = (item: Partial<TaskItem> & { id: string; title: string; source: TaskItem['source']; type: string }) => void

export interface UseAgentRunEventSyncOptions {
  upsertTask: UpsertTask
  removeTask?: (id: string) => void
  getLastAiMessageRef?: () => string
}

const TERMINAL_EVENT_STATUS = new Map([['run.completed', 'completed'], ['run.failed', 'failed'], ['planner.blocked', 'failed']])
const OBSERVED_STATUSES: Record<string, TaskItem['status']> = {
  queued: 'queued', planning: 'running', running: 'running', retrying: 'running',
  completed: 'success', failed: 'failed', blocked: 'blocked', waiting_user: 'queued',
  paused: 'paused', cancelled: 'cancelled', rejected: 'blocked',
}
const OBSERVED_TERMINAL = new Set(['completed', 'failed', 'cancelled', 'rejected'])
/** Observation stops here; none of these may be turned into a resubmission. */
const FOLLOW_TERMINAL = new Set([...OBSERVED_TERMINAL, 'blocked', 'waiting_user', 'paused', 'unknown'])
const FOLLOW_INTERVAL_MS = 2000

/** 视为「只读查询」的工具 action（答案优先，不创建任务面板行）。 */
const READONLY_QUERY_ACTIONS = new Set(['query', 'list', 'search', 'read', 'get', 'count'])

/** 会改动模板库的工具；对话里改完模板后，已打开的模板库页必须刷新。 */
const TEMPLATE_MUTATING_TOOLS = new Set(['document_template', 'elt_import', 'template_preview'])
const TEMPLATE_MUTATING_ACTIONS = new Set([
  'create',
  'update',
  'delete',
  'clear',
  'save',
  'import',
  'execute',
  'replace',
  'upload',
])

function isTemplateMutationEvent(event: AgentRunEvent): boolean {
  if (event.event_type !== 'tool.completed') return false
  const data = asRecord(event.data)
  const toolId = asString(data.tool_id).trim().toLowerCase()
  if (!TEMPLATE_MUTATING_TOOLS.has(toolId)) return false
  const action = asString(data.action).trim().toLowerCase()
  return !action || TEMPLATE_MUTATING_ACTIONS.has(action)
}

/**
 * 单次只读查询工具（如 customers.query）成功后，不创建「智能任务」任务面板行。
 * 与 agentRunTraceModel.isTrivialChatTrace 语义对齐：答案正文为主，避免剧场抢视线。
 */
function isTrivialReadOnlyQueryRun(events: AgentRunEvent[]): boolean {
  const toolStarted = events.filter((event) => event.event_type === 'tool.started')
  if (toolStarted.length !== 1) return false
  const data = asRecord(toolStarted[0].data)
  const action = asString(data.action).trim().toLowerCase()
  if (!READONLY_QUERY_ACTIONS.has(action)) return false
  const blocked = events.some((event) => ['tool.failed', 'step.blocked', 'step.waiting_user', 'planner.blocked'].includes(event.event_type)
    || (event.event_type === 'run.observed' && ['failed', 'blocked', 'waiting_user', 'paused', 'cancelled', 'rejected'].includes(asString(event.data?.status))))
  return !blocked
}

/**
 * Observe the durable run status independently of its diagnostic event feed.
 * Reads only; a dropped observer never creates or resumes the run.
 */
export async function waitForAgentRunTerminal(
  runId: string,
  isCurrent: () => boolean = () => true,
  timeoutMs = 30 * 60 * 1000,
): Promise<AgentRun | null> {
  const normalized = String(runId || '').trim()
  if (!normalized) return null
  const started = Date.now()
  while (isCurrent() && Date.now() - started < timeoutMs) {
    try {
      const run = (await agentRunsApi.getRun(normalized))?.data
      if (!isCurrent()) return null
      if (run?.run_id === normalized && FOLLOW_TERMINAL.has(String(run.status))) return run
    } catch {
      // Retry a transient status read while the original view still owns it.
    }
    await new Promise((resolve) => setTimeout(resolve, FOLLOW_INTERVAL_MS))
  }
  return null
}

export function extractAgentRunId(payload: unknown): string {
  const root = asRecord(payload)
  const data = asRecord(root.data)
  const rootAgentRun = asRecord(root.agent_run)
  const dataAgentRun = asRecord(data.agent_run)
  const run = asRecord(root.run || data.run)
  const candidates = [root.run_id, root.agent_run_id, data.run_id, data.agent_run_id, rootAgentRun.run_id, dataAgentRun.run_id, run.run_id]
  for (const raw of candidates) {
    const runId = asString(raw).trim()
    if (runId) return runId
  }
  return ''
}

function eventLabel(event: AgentRunEvent): string {
  if (event.event_type === 'run.observed') {
    const labels: Record<string, string> = { completed: '智能任务执行完成', failed: '智能任务执行失败',
      blocked: '任务已阻断', waiting_user: '等待用户确认', paused: '任务已暂停', cancelled: '任务已取消', rejected: '任务已拒绝' }
    if (labels[asString(event.data?.status)]) return labels[asString(event.data?.status)]
  }
  const message = asString(event.message).trim()
  if (message) return normalizeTaskDisplayText(message)
  const type = asString(event.event_type).trim()
  const labels: Record<string, string> = {
    'run.created': '智能任务已创建',
    'planner.started': '正在生成执行计划',
    'planner.completed': '执行计划生成完成',
    'planner.blocked': '执行计划无法继续',
    'tool.started': '正在执行工具',
    'tool.completed': '工具执行完成',
    'tool.failed': '工具执行失败',
    'step.waiting_user': '等待用户确认',
    'step.blocked': '步骤依赖未满足',
    'run.completed': '智能任务执行完成',
    'run.failed': '智能任务执行失败',
  }
  return labels[type] || '执行状态已更新'
}

function statusFromEvents(events: AgentRunEvent[], runStatus: string): TaskItem['status'] {
  if (OBSERVED_STATUSES[runStatus]) {
    return runStatus === 'completed' && !hasConfirmedAgentRunExecution(events) ? 'failed' : OBSERVED_STATUSES[runStatus]
  }
  if (events.some((event) => ['run.failed', 'tool.failed', 'planner.blocked', 'step.blocked'].includes(event.event_type))) {
    return 'failed'
  }
  if (events.some((event) => event.event_type === 'step.waiting_user')) return 'queued'
  return events.length ? 'running' : 'queued'
}

function progressFromEvents(events: AgentRunEvent[], runStatus: string): number {
  if (OBSERVED_TERMINAL.has(runStatus)) return 100
  if (runStatus === 'waiting_user') return 85
  if (events.some((event) => event.event_type === 'step.waiting_user')) return 85
  if (events.some((event) => event.event_type === 'tool.completed')) return 80
  if (events.some((event) => event.event_type === 'tool.started')) return 55
  if (events.some((event) => event.event_type === 'planner.completed')) return 35
  if (events.some((event) => event.event_type === 'planner.started')) return 15
  return 10
}

export function buildAgentRunTaskUpdate(params: {
  runId: string
  userText?: string
  events?: AgentRunEvent[]
  messageRef?: string
}): (Partial<TaskItem> & { id: string; title: string; source: TaskItem['source']; type: string }) | null {
  const events = asArray<AgentRunEvent>(params.events)
  if (!hasAgentRunExecutionEvidence(events)) return null
  if (isTrivialReadOnlyQueryRun(events)) return null
  const last = events[events.length - 1]
  const stateEvent = [...events].reverse().find(event => TERMINAL_EVENT_STATUS.has(event.event_type)
    || (event.event_type === 'run.observed' && OBSERVED_STATUSES[asString(event.data?.status)]))
  const runStatus = stateEvent?.event_type === 'run.observed' ? asString(stateEvent.data?.status)
    : TERMINAL_EVENT_STATUS.get(stateEvent?.event_type || '') ?? ''
  const status = statusFromEvents(events, runStatus)
  const unconfirmedCompletion = runStatus === 'completed' && status === 'failed'
  const stage = unconfirmedCompletion ? '未确认执行结果' : last ? eventLabel(last) : '等待执行状态'
  const errorEvent = [...events]
    .reverse()
    .find((event) => ['run.failed', 'tool.failed', 'planner.blocked', 'step.blocked'].includes(event.event_type))
  const userTitle = asString(params.userText).trim().slice(0, 30)
  return {
    id: `agent_${params.runId}`,
    type: 'agent_run',
    source: 'agent',
    title: `智能任务：${userTitle || params.runId}`,
    status,
    progress: progressFromEvents(events, runStatus),
    stage,
    summary: status === 'success' ? '智能任务执行完成' : stage,
    error: status === 'success' ? '' : errorEvent ? eventLabel(errorEvent) : status === 'failed' ? '未收到可确认的工具执行结果' : '',
    messageRef: params.messageRef,
    payload: {
      agentRunId: params.runId,
      agentEvents: events,
      lastAgentEventId: asString(last?.event_id),
      terminal: OBSERVED_TERMINAL.has(runStatus),
    },
  }
}

export function useAgentRunEventSync(options: UseAgentRunEventSyncOptions) {
  const lastEventByRunId = new Map<string, string>()
  const eventsByRunId = new Map<string, AgentRunEvent[]>()
  const observations = new Map<string, symbol>()
  // 模板库页可能一直开着；对话里改了模板就通知它刷新一次，已通知过的事件不重复触发。
  const notifiedTemplateEvents = new Set<string>()
  let lastIdentity = ''

  function mergeEvents(runId: string, incoming: AgentRunEvent[]): AgentRunEvent[] {
    const known = eventsByRunId.get(runId) || []
    const seen = new Set(known.map((event) => asString(event.event_id).trim()).filter(Boolean))
    const merged = [...known]
    incoming.forEach((event) => {
      const eventId = asString(event.event_id).trim()
      if (eventId && seen.has(eventId)) return
      if (eventId) seen.add(eventId)
      merged.push(event)
    })
    eventsByRunId.set(runId, merged)
    return merged
  }

  function notifyTemplateMutation(incoming: AgentRunEvent[]): void {
    let changed = false
    for (const event of incoming) {
      if (!isTemplateMutationEvent(event)) continue
      const key = asString(event.event_id).trim() || `${event.event_type}:${event.message || ''}`
      if (notifiedTemplateEvents.has(key)) continue
      notifiedTemplateEvents.add(key)
      changed = true
    }
    if (changed && typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('xcagi:templates-updated', { detail: { source: 'agent-run' } }))
    }
  }

  function syncTaskPanel(runId: string, userText: string, events: AgentRunEvent[], messageRef: string): void {
    const update = buildAgentRunTaskUpdate({
      runId,
      userText,
      events,
      messageRef,
    })
    if (update) options.upsertTask(update)
    else options.removeTask?.(`agent_${runId}`)
  }

  async function syncAgentRunEvents(runId: string, userText = '', isGenerationCurrent: () => boolean = () => true): Promise<void> {
    const identity = resolveChatIdentity()
    const messageRef = options.getLastAiMessageRef?.() || ''
    if (lastIdentity !== identity) {
      lastEventByRunId.clear()
      eventsByRunId.clear()
      observations.clear()
      notifiedTemplateEvents.clear()
      lastIdentity = identity
    }
    const normalizedRunId = String(runId || '').trim()
    if (!normalizedRunId) return
    const observation = Symbol()
    observations.set(normalizedRunId, observation)
    const isCurrent = () => isGenerationCurrent() && identity === resolveChatIdentity()
      && observations.get(normalizedRunId) === observation
    const afterEventId = lastEventByRunId.get(normalizedRunId)
    let run: AgentRun | undefined
    let snapshotRevision = 0
    const publish = () => {
      if (!isCurrent()) return
      const events = eventsByRunId.get(normalizedRunId) || []
      const durableTask = run ? groupAgentRunsIntoTasks([{ ...run, events }])[0] : null
      if (durableTask) {
        options.removeTask?.(`agent_${normalizedRunId}`)
        options.upsertTask({ ...durableTask, messageRef })
      } else {
        syncTaskPanel(normalizedRunId, userText, events, messageRef)
      }
    }
    // Either read may fail or stall. Publish the authoritative status as soon as
    // it arrives, and retain the last known task when diagnostics are unavailable.
    await Promise.all([
      (async () => {
        const revision = snapshotRevision
        const response = await agentRunsApi.getRun(normalizedRunId).catch(() => undefined)
        if (!isCurrent() || revision !== snapshotRevision || response?.data?.run_id !== normalizedRunId) return
        run = response.data
        completeFirstAiTaskFromRun(run)
        publish()
      })(),
      (async () => {
        const response = await agentRunsApi.listEvents(normalizedRunId, afterEventId ? { after_event_id: afterEventId } : {}).catch(async (error: unknown) => {
          const failure = asRecord(error)
          if (!isCurrent() || failure.status !== 409 || asRecord(failure.data).error_code !== 'observation_cursor_expired') return
          const revision = ++snapshotRevision
          const snapshot = (await agentRunsApi.getRun(normalizedRunId).catch(() => undefined))?.data
          if (!isCurrent() || revision !== snapshotRevision || snapshot?.run_id !== normalizedRunId || !Array.isArray(snapshot.events)) return
          if (snapshot.events.some(event => event.run_id !== normalizedRunId || !event.event_id)) return
          run = snapshot
          // Rebuild the view from the original ledger. Historical events are a
          // baseline, not fresh tool notifications or permission to resubmit.
          const baseline = asArray<AgentRunEvent>(snapshot.events).filter(event => event.run_id === normalizedRunId && event.event_id)
          eventsByRunId.set(normalizedRunId, baseline)
          for (const event of baseline) notifiedTemplateEvents.add(event.event_id)
          const cursor = baseline.at(-1)?.event_id
          if (cursor) lastEventByRunId.set(normalizedRunId, cursor)
          else lastEventByRunId.delete(normalizedRunId)
          publish()
          return agentRunsApi.listEvents(normalizedRunId, cursor ? { after_event_id: cursor } : {}).catch(() => undefined)
        })
        if (!isCurrent()) return
        const incoming = Array.isArray(response?.data) ? response.data : []
        if (!incoming.length) return
        mergeEvents(normalizedRunId, incoming)
        notifyTemplateMutation(incoming)
        const last = incoming[incoming.length - 1]
        if (last?.event_id) lastEventByRunId.set(normalizedRunId, last.event_id)
        publish()
      })(),
    ])
  }

  async function syncAgentRunFromPayload(payload: unknown, userText = '', isCurrent: () => boolean = () => true): Promise<void> {
    const runId = extractAgentRunId(payload)
    if (!runId || !isCurrent()) return
    bindPendingFirstAiTaskRun(runId, userText)
    await syncAgentRunEvents(runId, userText, isCurrent)
  }

  return {
    syncAgentRunEvents,
    syncAgentRunFromPayload,
  }
}
