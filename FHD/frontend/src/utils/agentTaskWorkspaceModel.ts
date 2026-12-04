import type { AgentArtifact, AgentRun, AgentRunEvent, AgentRunStep, AgentTaskSummary, AgentToolCall } from '@/api/agentRuns'
import type { TaskItem, TaskStatus } from '@/composables/useChatPersistence'
import { asArray, asRecord, asString } from '@/utils/typeGuards'
import { runHasUncertainReceipt, taskHasUncertainReceipt } from '@/utils/agentRunExecution'
import { taskStateDimensions } from '@/utils/taskWorkspacePresentation'

export interface AgentTaskContext {
  task_id: string
  turn_id: string
  title: string
  conversation_id: string
  root_run_id: string
  parent_run_id: string
  attempt: number
  workspace_id: string
  workspace_path: string
  isolation: string
}

function timestamp(value: unknown): number {
  const parsed = Date.parse(asString(value))
  return Number.isFinite(parsed) ? parsed : 0
}

export function retainTaskHistory(tasks: TaskItem[], limit: number): TaskItem[] {
  const terminal = new Set<TaskStatus>(['success', 'failed', 'cancelled'])
  const recent = [...tasks].sort((a, b) => (b.updatedAt || b.startedAt || 0) - (a.updatedAt || a.startedAt || 0))
  const ongoing = recent.filter((task) => !terminal.has(task.status))
  return [...ongoing, ...recent.filter((task) => terminal.has(task.status)).slice(0, Math.max(0, limit - ongoing.length))]
}

function taskContextOf(run: AgentRun): AgentTaskContext {
  const metadata = asRecord(run.metadata)
  const raw = asRecord(metadata.task_context)
  const runtime = asRecord(metadata.runtime_context)
  const conversationId = asString(raw.conversation_id || runtime.conversation_id || runtime.session_id).trim()
  return {
    task_id: asString(raw.task_id || run.run_id).trim(),
    turn_id: asString(raw.turn_id || runtime.turn_id).trim(),
    title: asString(raw.title || run.message).trim(),
    conversation_id: conversationId,
    root_run_id: asString(raw.root_run_id || run.run_id).trim(),
    parent_run_id: asString(raw.parent_run_id).trim(),
    attempt: Math.max(1, Number(raw.attempt || 1) || 1),
    workspace_id: asString(raw.workspace_id || runtime.workspace_id || runtime.workspace).trim(),
    workspace_path: asString(raw.workspace_path || runtime.worktree_path || runtime.workspace_path || runtime.cwd).trim(),
    isolation: asString(raw.isolation || 'business_workspace').trim(),
  }
}

function displayStatus(raw: string): TaskStatus {
  if (['planning', 'running', 'retrying'].includes(raw)) return 'running'
  if (raw === 'paused') return 'paused'
  if (['waiting_user', 'waiting_approval', 'blocked'].includes(raw)) return 'blocked'
  if (raw === 'completed') return 'success'
  if (raw === 'failed') return 'failed'
  if (raw === 'cancelled') return 'cancelled'
  return raw === 'queued' || raw === 'accepted' ? 'queued' : 'blocked'
}

function stageOf(raw: string): string {
  const labels: Record<string, string> = {
    queued: '排队中',
    planning: '正在生成执行计划',
    running: '执行中',
    retrying: '正在重试',
    waiting_user: '等待审批或用户确认',
    waiting_approval: '等待审批或用户确认',
    waiting_input: '等待补充信息',
    waiting_auth: '等待授权',
    accepted: '已受理，等待执行',
    unknown: '结果待核对，请查看原任务回执',
    blocked: '等待依赖解除',
    paused: '已暂停，可继续',
    completed: '任务完成',
    failed: '执行失败',
    cancelled: '已中断',
  }
  return labels[raw] || '状态待同步'
}

function latestRun(runs: AgentRun[]): AgentRun {
  const sorted = [...runs].sort((left, right) => {
    const updated = timestamp(right.updated_at) - timestamp(left.updated_at)
    if (updated !== 0) return updated
    return right.run_id.localeCompare(left.run_id)
  })
  const active = sorted.find((run) =>
    ['planning', 'running', 'retrying', 'waiting_user', 'blocked', 'paused', 'queued'].includes(asString(run.status)),
  )
  return active || sorted[0]
}

function exactProgress(steps: AgentRunStep[], status: string): number | undefined {
  if (!steps.length) return undefined
  const settled = steps.filter((step) => ['completed', 'failed', 'skipped'].includes(asString(step.status))).length
  const percent = Math.round((settled / steps.length) * 100)
  return status === 'completed' ? percent : Math.min(99, percent)
}

function evidenceOf(runs: AgentRun[]) {
  const artifacts = runs.flatMap((run) => asArray<AgentArtifact>(run.artifacts))
  const metadataEvidence = runs.flatMap((run) => {
    const metadata = asRecord(run.metadata)
    const evidence = metadata.delivery_evidence || metadata.delivery
    return Array.isArray(evidence) ? evidence : evidence ? [evidence] : []
  })
  return {
    artifacts,
    delivery: metadataEvidence,
    artifact_count: artifacts.length,
    event_count: runs.reduce((count, run) => count + asArray(run.events).length, 0),
    completed_tool_count: runs.reduce(
      (count, run) => count + asArray<AgentToolCall>(run.tool_calls).filter((call) => asString(call.status) === 'completed').length,
      0,
    ),
  }
}

function capabilitiesOf(run: AgentRun) {
  const status = asString(run.status)
  if (runHasUncertainReceipt(run)) return { approve: false, pause: false, resume: false, cancel: false, retry: false, evidence: true }
  return {
    approve: status === 'waiting_user' && taskStateDimensions(run).approval_status === 'pending',
    pause: ['queued', 'planning', 'running', 'retrying', 'waiting_user'].includes(status),
    resume: status === 'paused',
    cancel: ['queued', 'planning', 'running', 'retrying', 'waiting_user', 'paused', 'blocked'].includes(status),
    retry: ['failed', 'cancelled', 'blocked'].includes(status) && !asRecord(run.metadata).non_retryable,
    evidence: true,
  }
}

export function groupAgentRunsIntoTasks(runs: AgentRun[]): TaskItem[] {
  const groups = new Map<string, AgentRun[]>()
  asArray<AgentRun>(runs).forEach((run) => {
    if (!asString(run.run_id).trim()) return
    const context = taskContextOf(run)
    const key = context.task_id || run.run_id
    groups.set(key, [...(groups.get(key) || []), run])
  })

  return [...groups.entries()]
    .map(([taskId, groupedRuns]) => {
      const ordered = [...groupedRuns].sort((left, right) => timestamp(left.created_at) - timestamp(right.created_at))
      const current = latestRun(ordered)
      const context = taskContextOf(current)
      const firstContext = taskContextOf(ordered[0])
      const steps = asArray<AgentRunStep>(current.steps)
      const toolCalls = ordered.flatMap((run) => asArray<AgentToolCall>(run.tool_calls))
      const events = ordered.flatMap((run) => asArray<AgentRunEvent>(run.events))
      const evidence = evidenceOf(ordered)
      const rawStatus = runHasUncertainReceipt(current) ? 'unknown' : asString(current.status)
      const status = displayStatus(rawStatus)
      const title = firstContext.title || context.title || asString(ordered[0].message) || taskId
      const error = status === 'failed' ? asString(current.error || '任务执行失败') : ''
      return {
        id: `agent_task_${taskId}`,
        type: 'agent_task',
        source: 'agent' as const,
        title,
        status,
        progress: exactProgress(steps, rawStatus),
        stage: stageOf(rawStatus),
        summary:
          status === 'success'
            ? `任务已完成 · ${ordered.length} 次运行 · ${toolCalls.length} 次工具调用`
            : `${ordered.length} 次运行 · ${toolCalls.length} 次工具调用`,
        error,
        startedAt: timestamp(ordered[0].created_at) || Date.now(),
        updatedAt: timestamp(current.updated_at) || Date.now(),
        payload: {
          serverBacked: true,
          taskId,
          turnId: context.turn_id || firstContext.turn_id,
          conversationId: context.conversation_id || firstContext.conversation_id,
          activeRunId: current.run_id,
          rootRunId: context.root_run_id,
          parentRunId: context.parent_run_id,
          attempt: context.attempt,
          workspaceId: context.workspace_id || firstContext.workspace_id,
          workspacePath: context.workspace_path || firstContext.workspace_path,
          workspaceIsolation: context.isolation || firstContext.isolation,
          runIds: ordered.map((run) => run.run_id),
          runCount: ordered.length,
          steps,
          toolCalls,
          agentEvents: events,
          artifacts: evidence.artifacts,
          deliveryEvidence: evidence.delivery,
          artifactCount: evidence.artifact_count,
          eventCount: evidence.event_count,
          completedToolCount: evidence.completed_tool_count,
          finalOutput: current.final_output || {},
          capabilities: capabilitiesOf(current),
          rawRunStatus: rawStatus,
          stateDimensions: taskStateDimensions(current),
        },
      }
    })
    .sort((left, right) => right.updatedAt - left.updatedAt)
}

export function taskSummariesToTaskItems(tasks: AgentTaskSummary[]): TaskItem[] {
  return asArray<AgentTaskSummary>(tasks)
    .map((summary) => {
      const runs = asArray<AgentRun>(summary.runs)
      const activeRun = summary.active_run
      const base = groupAgentRunsIntoTasks(runs.length ? runs : activeRun ? [activeRun] : [])[0]
      const uncertain = taskHasUncertainReceipt(summary)
      const rawStatus = uncertain ? 'unknown' : asString(summary.status || activeRun?.status || 'unknown')
      const capabilities = uncertain ? { approve: false, pause: false, resume: false, cancel: false, retry: false, evidence: true } : summary.capabilities
      const controlCommand = summary.control_command
      const pendingControl = controlCommand?.status === 'requested' ? controlCommand.action : ''
      const taskStage = uncertain
        ? stageOf('unknown')
        : pendingControl === 'pause'
          ? '正在请求暂停'
          : pendingControl === 'cancel'
            ? '正在请求取消'
            : summary.progress?.stage || stageOf(rawStatus)
      const updatedAt = timestamp(summary.updated_at || activeRun?.updated_at) || Date.now()
      const canonicalProgress = Number(summary.progress?.percent)
      const hasCanonicalProgress = Number.isFinite(canonicalProgress)
      const summaryMetadata = asRecord(summary.metadata)
      const summaryArtifacts = asArray<AgentArtifact>(summaryMetadata.artifacts)
      if (!base) {
        const businessResult = asRecord(summaryMetadata.business_result)
        return {
          id: `agent_task_${summary.task_id}`,
          type: 'agent_task',
          source: 'agent' as const,
          title: asString(summary.title || summary.task_id),
          status: displayStatus(rawStatus),
          progress: hasCanonicalProgress ? canonicalProgress : undefined,
          stage: taskStage,
          summary: `${Number(summary.run_count || 0)} 次运行`,
          startedAt: timestamp(summary.created_at) || updatedAt,
          updatedAt,
          payload: {
            serverBacked: true,
            taskId: summary.task_id,
            conversationId: summary.conversation_id,
            workspaceId: summary.workspace_id,
            workspacePath: summary.workspace_path,
            workspaceIsolation: summary.workspace_isolation,
            activeRunId: summary.active_run_id,
            runCount: Number(summary.run_count || 0),
            attentionState: summary.attention_state || '',
            controlCommand,
            execution: summary.execution,
            capabilities: capabilities || {},
            rawRunStatus: rawStatus,
            stateDimensions: taskStateDimensions(summary),
            artifacts: summaryArtifacts,
            finalOutput: Object.keys(businessResult).length ? { business_result: businessResult } : {},
          },
        }
      }
      return {
        ...base,
        id: `agent_task_${summary.task_id}`,
        title: asString(summary.title || base.title),
        status: displayStatus(rawStatus),
        progress: hasCanonicalProgress ? canonicalProgress : base.progress,
        stage: taskStage,
        updatedAt,
        payload: {
          ...(base.payload || {}),
          serverBacked: true,
          taskId: summary.task_id,
          activeRunId: summary.active_run_id || activeRun?.run_id,
          runCount: Number(summary.run_count || runs.length),
          attentionState: summary.attention_state || '',
          controlCommand,
          execution: summary.execution,
          capabilities: capabilities || asRecord(base.payload).capabilities || {},
          rawRunStatus: rawStatus,
          stateDimensions: taskStateDimensions(summary),
          artifacts: asRecord(base.payload).artifacts && asArray(asRecord(base.payload).artifacts).length
            ? asRecord(base.payload).artifacts
            : summaryArtifacts,
        },
      }
    })
    .sort((left, right) => right.updatedAt - left.updatedAt)
}

export function activeRunIdOfTask(task: TaskItem): string {
  return asString(asRecord(task.payload).activeRunId).trim()
}

export function conversationIdOfTask(task: TaskItem): string {
  return asString(asRecord(task.payload).conversationId).trim()
}
