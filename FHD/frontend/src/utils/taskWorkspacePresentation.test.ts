import { describe, expect, it } from 'vitest'
import type { AgentTaskSummary } from '@/api/agentRuns'
import { taskNeedsApproval, taskProgressPercent, taskStateDimensions, taskStateLabels, taskStatusLabel, taskStatusOf, taskUnreadCount } from './taskWorkspacePresentation'

function task(overrides: Partial<AgentTaskSummary> = {}): AgentTaskSummary {
  return {
    task_id: 'task-1',
    user_id: 'owner',
    title: '统一工作区',
    source: 'agent',
    task_type: 'agent',
    status: 'completed',
    attempt: 1,
    run_count: 1,
    ...overrides,
  }
}

describe('taskWorkspacePresentation', () => {
  it('normalizes progress, unread and approval signals for every workspace surface', () => {
    expect(taskProgressPercent(task({ progress: { percent: 145 } as never }))).toBe(100)
    expect(taskUnreadCount(task({ attention_state: 'result_unread' }))).toBe(1)
    expect(taskNeedsApproval(task({ status: 'waiting_user', approval_status: 'pending' }))).toBe(true)
    expect(taskStatusLabel('paused')).toBe('已暂停')
  })

  it('fails closed and applies deterministic fallbacks for sparse task snapshots', () => {
    expect(taskUnreadCount(null)).toBe(0)
    expect(taskUnreadCount(task({ unread_count: -3 }))).toBe(0)
    expect(taskUnreadCount(task({ unread_count: 4 }))).toBe(4)
    expect(taskUnreadCount(task({ unread_count: Number.NaN }))).toBe(0)

    expect(taskNeedsApproval(undefined)).toBe(false)
    expect(taskNeedsApproval(task({ approval_required: true }))).toBe(true)
    expect(taskNeedsApproval(task({ attention_state: 'approval_required' }))).toBe(true)
    expect(taskNeedsApproval(task({ status: 'running' }))).toBe(false)
    expect(taskNeedsApproval(task({ status: 'waiting_user' }))).toBe(false)
    expect(taskStatusLabel('waiting_user')).toBe('等待处理')

    expect(taskProgressPercent(undefined)).toBe(0)
    expect(taskProgressPercent(task({ progress: { percent: -12 } as never }))).toBe(0)
    expect(taskProgressPercent(task({ progress: { percent: Number.NaN } as never }))).toBe(100)
    expect(taskProgressPercent(task({ status: 'running', progress: undefined }))).toBe(0)
    expect(taskStatusLabel('custom_state')).toBe('custom_state')
    expect(taskStatusLabel(undefined)).toBe('未知')
  })

  it('keeps metadata-only uncertain receipts out of approval and inferred completion', () => {
    const uncertain = task({ metadata: { reconciliation_required: true }, approval_required: true })
    expect(taskStatusOf(uncertain)).toBe('unknown')
    expect(taskNeedsApproval(uncertain)).toBe(false)
    expect(taskProgressPercent(uncertain)).toBe(0)
    expect(taskProgressPercent({ ...uncertain, progress: { percent: 100 } as never })).toBe(100)
  })

  it('distinguishes approval from missing input and child execution waits', () => {
    expect(taskStatusOf(task({ status: 'waiting_user', attention_state: 'input_required' }))).toBe('waiting_input')
    expect(taskNeedsApproval(task({ status: 'waiting_user', attention_state: 'input_required' }))).toBe(false)
    expect(taskStatusOf(task({ status: 'running', execution_status: 'waiting', approval_status: 'not_required' }))).toBe('running')
    const approval = task({ status: 'waiting_user', metadata: { state_dimensions: { approval_status: 'pending' } } })
    expect(taskNeedsApproval(approval)).toBe(true)
    expect(taskStatusOf(approval)).toBe('waiting_approval')
  })

  it.each([
    ['running', 'withheld', 'verifying', '核验中'],
    ['pending', 'withheld', 'waiting_verification', '等待核验'],
    ['blocked', 'withheld', 'waiting_verification', '等待核验'],
    ['inconclusive', 'withheld', 'waiting_verification', '等待核验'],
    ['failed', 'withheld', 'verification_failed', '核验未通过'],
    ['passed', 'ready', 'waiting_delivery', '等待交付'],
    ['passed', 'pending', 'waiting_delivery', '等待交付'],
    ['passed', 'failed', 'delivery_failed', '交付失败'],
    ['passed', 'delivered', 'completed', '已完成'],
  ])('shows execution complete with verification=%s and delivery=%s independently', (verification, delivery, expected, label) => {
    const snapshot = task({
      execution_status: 'completed', approval_status: 'not_required',
      verification_status: verification, delivery_status: delivery,
    })
    expect(taskStatusOf(snapshot)).toBe(expected)
    expect(taskStatusLabel(taskStatusOf(snapshot))).toBe(label)
    expect(taskProgressPercent(snapshot)).toBe(100)
    expect(snapshot.status).toBe('completed')
  })

  it('retains uncertain effects and cancellation ahead of phase presentation', () => {
    const phase = { execution_status: 'completed', verification_status: 'passed', delivery_status: 'ready' }
    expect(taskStatusOf(task({ ...phase, metadata: { reconciliation_required: true } }))).toBe('unknown')
    expect(taskStatusOf(task({ ...phase, status: 'cancelled' }))).toBe('cancelled')
    expect(taskStatusOf(task({ metadata: { state_dimensions: phase } }))).toBe('waiting_delivery')
  })

  it('shows the verification wait for a completed execution with a blocked lifecycle', () => {
    const pending = task({
      status: 'blocked', execution_status: 'completed', approval_status: 'not_required',
      verification_status: 'blocked', delivery_status: 'withheld',
    })
    expect(taskStatusLabel(taskStatusOf(pending))).toBe('等待核验')
    expect(taskNeedsApproval(pending)).toBe(false)
    expect(taskStatusOf({ ...pending, metadata: { reconciliation_required: true } })).toBe('unknown')
  })

  it('labels four concurrent facts and never infers missing dimensions from completed', () => {
    const source = task({ execution_status: 'completed', approval_status: 'approved', verification_status: 'failed', delivery_status: 'withheld' })
    expect(taskStateLabels(source).map(phase => `${phase.title}：${phase.value}`)).toEqual([
      '执行：已完成', '审批：已批准', '核验：未通过', '交付：暂缓',
    ])
    expect(taskStateLabels(task()).map(phase => phase.value)).toEqual(Array(4).fill('未确定'))
    expect(Object.values(taskStateDimensions(null))).toEqual(Array(4).fill('unknown'))
    expect(taskStateLabels({ delivery_status: 'pending' }).find(phase => phase.key === 'delivery_status')?.value).toBe('待交付')
    expect(taskStateLabels({ delivery_status: 'delivered' }).find(phase => phase.key === 'delivery_status')?.value).toBe('已写入会话')
  })
})
