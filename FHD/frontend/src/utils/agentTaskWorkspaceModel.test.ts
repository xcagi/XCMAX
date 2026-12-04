import { describe, expect, it } from 'vitest'
import type { AgentRun, AgentTaskSummary } from '@/api/agentRuns'
import type { TaskItem } from '@/composables/useChatPersistence'
import { activeRunIdOfTask, conversationIdOfTask, groupAgentRunsIntoTasks, retainTaskHistory, taskSummariesToTaskItems } from './agentTaskWorkspaceModel'

function run(overrides: Partial<AgentRun> = {}): AgentRun {
  return {
    run_id: 'run-1',
    user_id: '7',
    message: '核对销售数据',
    status: 'completed',
    created_at: '2026-08-10T08:00:00Z',
    updated_at: '2026-08-10T08:01:00Z',
    metadata: {
      task_context: {
        task_id: 'conversation-sales',
        title: '销售核对',
        conversation_id: 'conversation-sales',
        root_run_id: 'run-1',
        attempt: 1,
        workspace_id: 'sales',
        isolation: 'business_workspace',
      },
    },
    steps: [],
    tool_calls: [],
    events: [],
    artifacts: [],
    ...overrides,
  }
}

describe('groupAgentRunsIntoTasks', () => {
  it('retains every ongoing or uncertain task while limiting only terminal history', () => {
    const tasks: TaskItem[] = [
      { id: 'running', status: 'running', updatedAt: 1 },
      { id: 'success', status: 'success', updatedAt: 9 },
      { id: 'paused', status: 'paused', updatedAt: 3 },
      { id: 'failed', status: 'failed', updatedAt: 5 },
      { id: 'uncertain', status: 'blocked', updatedAt: 0 },
      { id: 'cancelled', status: 'cancelled', updatedAt: 4 },
    ].map(task => ({ type: 'agent', title: task.id, source: 'agent', startedAt: 2, ...task } as TaskItem))
    const originalOrder = tasks.map(task => task.id)
    expect(retainTaskHistory(tasks, 4).map(task => task.id)).toEqual(['paused', 'uncertain', 'running', 'success'])
    expect(retainTaskHistory(tasks, 1).map(task => task.id)).toEqual(['paused', 'uncertain', 'running'])
    expect(retainTaskHistory(tasks, -1).map(task => task.id)).toEqual(['paused', 'uncertain', 'running'])
    expect(retainTaskHistory(tasks, 10).map(task => task.id)).toEqual(['paused', 'uncertain', 'running', 'success', 'failed', 'cancelled'])
    expect(tasks.map(task => task.id)).toEqual(originalOrder)
    expect(retainTaskHistory([], 4)).toEqual([])
  })

  it('groups multiple runs in one conversation into one durable task', () => {
    const first = run()
    const second = run({
      run_id: 'run-2',
      message: '继续生成报告',
      status: 'waiting_user',
      created_at: '2026-08-10T08:02:00Z',
      updated_at: '2026-08-10T08:03:00Z',
      steps: [
        {
          step_id: 'step-1',
          node_id: 'query',
          tool_id: 'sales',
          action: 'query',
          status: 'completed',
        },
        {
          step_id: 'step-2',
          node_id: 'write',
          tool_id: 'report',
          action: 'create',
          status: 'waiting_user',
        },
      ],
      tool_calls: [{ call_id: 'call-1', tool_id: 'sales', action: 'query', status: 'completed' }],
      metadata: {
        task_context: {
          task_id: 'conversation-sales',
          title: '继续生成报告',
          conversation_id: 'conversation-sales',
          root_run_id: 'run-2',
          attempt: 1,
          workspace_id: 'sales',
          isolation: 'business_workspace',
        },
      },
    })

    const tasks = groupAgentRunsIntoTasks([first, second])

    expect(tasks).toHaveLength(1)
    expect(tasks[0].id).toBe('agent_task_conversation-sales')
    expect(tasks[0].title).toBe('销售核对')
    expect(tasks[0].status).toBe('blocked')
    expect(tasks[0].progress).toBe(50)
    expect(tasks[0].payload?.runCount).toBe(2)
    expect(activeRunIdOfTask(tasks[0])).toBe('run-2')
    expect(conversationIdOfTask(tasks[0])).toBe('conversation-sales')
  })

  it('keeps different conversations isolated', () => {
    const tasks = groupAgentRunsIntoTasks([
      run(),
      run({
        run_id: 'run-other',
        metadata: {
          task_context: {
            task_id: 'conversation-stock',
            title: '库存任务',
            conversation_id: 'conversation-stock',
          },
        },
      }),
    ])

    expect(tasks.map((task) => task.id).sort()).toEqual(['agent_task_conversation-sales', 'agent_task_conversation-stock'])
  })

  it('does not invent a percentage when a task has no explicit steps', () => {
    const [task] = groupAgentRunsIntoTasks([run()])

    expect(task.status).toBe('success')
    expect(task.progress).toBeUndefined()
  })

  it('carries the current run dimensions without turning a waiting input into approval', () => {
    const phases = { execution_status: 'completed', approval_status: 'approved', verification_status: 'failed', delivery_status: 'withheld' }
    const [task] = groupAgentRunsIntoTasks([run({ ...phases, status: 'blocked' })])
    expect(task.payload?.stateDimensions).toEqual(phases)
    expect(task.payload?.capabilities).toMatchObject({ approve: false })
    const [waiting] = groupAgentRunsIntoTasks([run({ status: 'waiting_user' })])
    expect(waiting.payload?.capabilities).toMatchObject({ approve: false })
    const [approval] = groupAgentRunsIntoTasks([run({ status: 'waiting_user', approval_status: 'pending' })])
    expect(approval.payload?.capabilities).toMatchObject({ approve: true })
  })

  it('maps every runtime lifecycle state to a stable task state and stage', () => {
    const cases = [
      ['queued', 'queued', '排队中'],
      ['planning', 'running', '正在生成执行计划'],
      ['running', 'running', '执行中'],
      ['retrying', 'running', '正在重试'],
      ['waiting_user', 'blocked', '等待审批或用户确认'],
      ['blocked', 'blocked', '等待依赖解除'],
      ['paused', 'paused', '已暂停，可继续'],
      ['completed', 'success', '任务完成'],
      ['failed', 'failed', '执行失败'],
      ['cancelled', 'cancelled', '已中断'],
      ['unknown', 'blocked', '结果待核对，请查看原任务回执'],
      ['future_state', 'blocked', '状态待同步'],
    ] as const
    const runs = cases.map(([status], index) =>
      run({
        run_id: `run-${status}`,
        status,
        metadata: {
          task_context: {
            task_id: `task-${index}`,
            title: status,
            conversation_id: `conversation-${index}`,
          },
        },
      }),
    )

    const tasks = groupAgentRunsIntoTasks(runs)

    cases.forEach(([rawStatus, expectedStatus, expectedStage], index) => {
      const task = tasks.find((candidate) => candidate.id === `agent_task_task-${index}`)
      expect(task?.title).toBe(rawStatus)
      expect(task?.status).toBe(expectedStatus)
      expect(task?.stage).toBe(expectedStage)
    })
  })

  it('keeps an uncertain completion out of success and disables replay controls', () => {
    const [task] = groupAgentRunsIntoTasks([run({
      final_output: { node_outputs: { write: { success: true, requires_reconciliation: true } } },
    })])
    expect(task.status).toBe('blocked')
    expect(task.payload).toMatchObject({ rawRunStatus: 'unknown', capabilities: { retry: false, approve: false, evidence: true } })
    expect(task.summary).not.toContain('已完成')
  })

  it('uses safe runtime fallbacks, keeps evidence, and ignores invalid run identities', () => {
    const taskless = run({
      run_id: 'run-runtime-only',
      message: '运行时兜底任务',
      status: 'failed',
      error: '',
      created_at: 'invalid-date',
      updated_at: 'invalid-date',
      artifacts: [{ artifact_id: 'artifact-1', name: 'test-report' }],
      metadata: {
        runtime_context: {
          session_id: 'session-runtime',
          workspace: 'workspace-runtime',
          worktree_path: '/tmp/runtime-worktree',
        },
        delivery_evidence: { kind: 'test', passed: true },
      },
    })
    const ignored = run({ run_id: '   ' })

    const [task] = groupAgentRunsIntoTasks([ignored, taskless])

    expect(task.id).toBe('agent_task_run-runtime-only')
    expect(task.title).toBe('运行时兜底任务')
    expect(task.status).toBe('failed')
    expect(task.error).toBe('任务执行失败')
    expect(task.startedAt).toBeGreaterThan(0)
    expect(task.updatedAt).toBeGreaterThan(0)
    expect(task.payload?.conversationId).toBe('session-runtime')
    expect(task.payload?.workspaceId).toBe('workspace-runtime')
    expect(task.payload?.workspacePath).toBe('/tmp/runtime-worktree')
    expect(task.payload?.workspaceIsolation).toBe('business_workspace')
    expect(task.payload?.artifactCount).toBe(1)
    expect(task.payload?.deliveryEvidence).toEqual([{ kind: 'test', passed: true }])
  })

  it('keeps array delivery evidence and settles completed, failed, and skipped steps', () => {
    const [task] = groupAgentRunsIntoTasks([
      run({
        metadata: {
          task_context: {
            task_id: '',
            title: '',
            conversation_id: '',
            attempt: 0,
          },
          delivery: [{ kind: 'commit' }, { kind: 'test' }],
        },
        steps: [
          {
            step_id: 'done',
            node_id: 'one',
            tool_id: 'git',
            action: 'commit',
            status: 'completed',
          },
          { step_id: 'failed', node_id: 'two', tool_id: 'test', action: 'run', status: 'failed' },
          {
            step_id: 'skipped',
            node_id: 'three',
            tool_id: 'pr',
            action: 'open',
            status: 'skipped',
          },
          { step_id: 'running', node_id: 'four', tool_id: 'ci', action: 'wait', status: 'running' },
        ],
      }),
    ])

    expect(task.id).toBe('agent_task_run-1')
    expect(task.title).toBe('核对销售数据')
    expect(task.progress).toBe(75)
    expect(task.payload?.attempt).toBe(1)
    expect(task.payload?.deliveryEvidence).toEqual([{ kind: 'commit' }, { kind: 'test' }])
  })

  it('shows a durable cooperative control request until the worker applies it', () => {
    const active = run({ status: 'running' })
    const [task] = taskSummariesToTaskItems([
      {
        task_id: 'conversation-sales',
        user_id: '7',
        title: '销售核对',
        source: 'agent',
        task_type: 'agent',
        status: 'running',
        attempt: 1,
        run_count: 1,
        active_run_id: active.run_id,
        runs: [active],
        active_run: active,
        control_command: {
          command_id: 'taskcmd-1',
          task_id: 'conversation-sales',
          run_id: active.run_id,
          action: 'pause',
          status: 'requested',
        },
      },
    ])

    expect(task.status).toBe('running')
    expect(task.stage).toBe('正在请求暂停')
    expect(task.payload?.controlCommand).toMatchObject({
      command_id: 'taskcmd-1',
      status: 'requested',
    })
  })

  it.each(['metadata-only', 'current-run-history'])('keeps %s uncertain receipts out of completion without replay controls', (source) => {
    const summary: AgentTaskSummary = {
      task_id: 'uncertain-summary', user_id: '7', title: '原回执待核对', source: 'agent', task_type: 'agent',
      status: 'completed', attempt: 1, run_count: 1, active_run_id: 'run-1',
      metadata: source === 'metadata-only' ? { reconciliation_required: true } : {},
      runs: source === 'current-run-history' ? [run({ final_output: { reconciliation_required: true } })] : undefined,
      progress: { percent: 100, stage: '任务完成' } as AgentTaskSummary['progress'],
      capabilities: { approve: true, pause: true, resume: true, cancel: true, retry: true, evidence: true },
    }
    const [item] = taskSummariesToTaskItems([summary])
    expect(item.status).toBe('blocked')
    expect(item.stage).toBe('结果待核对，请查看原任务回执')
    expect(item.progress).toBe(100)
    expect(item.payload).toMatchObject({
      rawRunStatus: 'unknown',
      capabilities: { approve: false, pause: false, resume: false, cancel: false, retry: false, evidence: true },
    })
  })

  it('does not let a prior uncertain run override the verified current run', () => {
    const [item] = taskSummariesToTaskItems([{
      task_id: 'reconciled-summary', user_id: '7', title: '已核验结果', source: 'agent', task_type: 'agent',
      status: 'completed', attempt: 2, run_count: 2, active_run_id: 'run-2',
      metadata: { reconciliation_required: false },
      runs: [run({ final_output: { reconciliation_required: true } }), run({ run_id: 'run-2' })],
    }])
    expect(item.status).toBe('success')
    expect(item.payload?.rawRunStatus).toBe('completed')
  })

  it('uses canonical server progress when a lightweight snapshot has no run payload', () => {
    const [task] = taskSummariesToTaskItems([
      {
        task_id: 'server-progress',
        user_id: '7',
        title: '服务端进度',
        source: 'agent',
        task_type: 'agent',
        status: 'running',
        attempt: 1,
        run_count: 1,
        progress: {
          percent: 42,
          completed_units: 2,
          settled_units: 2,
          total_units: 5,
          current_unit: 3,
          stage: '执行中',
          detail: '生成报表',
          status: 'running',
          attempt: 1,
          indeterminate: false,
          basis: 'steps',
        },
      },
    ])

    expect(task.progress).toBe(42)
    expect(task.payload?.serverBacked).toBe(true)
  })

  it('orders independent server task snapshots by their own update without inferring completion', () => {
    const base = { user_id: '7', source: 'agent', task_type: 'agent', attempt: 1, run_count: 1 }
    const tasks = taskSummariesToTaskItems([
      { ...base, task_id: 'older', title: '较早结果', status: 'completed', updated_at: '2026-08-10T08:00:00Z' },
      { ...base, task_id: 'newer', title: '待核对结果', status: 'unknown', updated_at: '2026-08-10T09:00:00Z' },
    ])
    expect(tasks.map(task => [task.id, task.status])).toEqual([
      ['agent_task_newer', 'blocked'], ['agent_task_older', 'success'],
    ])
    expect(tasks[0].payload?.rawRunStatus).toBe('unknown')
    expect(tasks[0].payload?.stateDimensions).toEqual({
      execution_status: 'unknown', approval_status: 'unknown', verification_status: 'unknown', delivery_status: 'unknown',
    })
  })

  it('keeps task files from a lightweight snapshot that has no run payload', () => {
    const artifact = {
      artifact_id: 'xlsx_1', artifact_type: 'file', name: '发货单.xlsx',
      uri: '/api/agent/runs/run-child/artifacts/xlsx_1',
      metadata: { run_id: 'run-child', sha256: 'a'.repeat(64) },
    }
    const [task] = taskSummariesToTaskItems([{
      task_id: 'task-files', user_id: '7', title: '生成发货单', source: 'agent', task_type: 'agent',
      status: 'completed', attempt: 1, run_count: 1, active_run_id: 'run-parent',
      metadata: { business_result: { summary: '发货单已生成' }, artifacts: [artifact] },
    }])
    expect(task.payload?.artifacts).toEqual([artifact])
  })
})
