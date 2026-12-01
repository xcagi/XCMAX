import { describe, expect, it, vi, beforeEach } from 'vitest'

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  download: vi.fn(),
}))

vi.mock('./core', () => ({
  api: apiMock,
}))

import agentRunsApi from './agentRuns'
import { writeActiveExtensionModIdToStorage } from '@/utils/xcagiStorageKeys'

describe('agentRunsApi', () => {
  it('downloads artifacts through the authenticated client with encoded identities', async () => {
    await agentRunsApi.downloadArtifact('run/1', 'file/2')
    expect(apiMock.download).toHaveBeenCalledWith('/api/agent/runs/run%2F1/artifacts/file%2F2')
  })
  beforeEach(() => {
    apiMock.get.mockReset().mockResolvedValue({ success: true })
    apiMock.post.mockReset().mockResolvedValue({ success: true })
    writeActiveExtensionModIdToStorage('')
  })

  it('creates an agent run', async () => {
    await agentRunsApi.createRun({
      message: '查产品',
      runtime_context: { source: 'test' },
    })

    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs', {
      message: '查产品',
      runtime_context: { source: 'test' },
    })
  })

  it('records an observed low-risk tool run', async () => {
    const payload = {
      message: '查产品',
      tool_id: 'products',
      action: 'query',
      params: { keyword: '5003' },
      output: { success: true, data: [] },
    }
    await agentRunsApi.observeTool(payload)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/observed-tool', payload)
  })

  it('continues an agent run', async () => {
    await agentRunsApi.continueRun('run/1', {
      approval_grant: 'signed-grant',
      runtime_context: { source: 'test' },
    })

    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/continue', {
      approval_grant: 'signed-grant',
      runtime_context: { source: 'test' },
    })
  })

  it('keeps Mod approval and clarification bound to the original encoded run', async () => {
    const approval = { approval_grant: 'fresh-grant' }
    await agentRunsApi.continueRun('run/1', approval, 'business-mod')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/continue', approval, {
      headers: { 'X-XCAGI-Active-Mod-Id': 'business-mod' },
    })
    const clarification = { step_id: 'step-1', parameters: { customer: 'Acme' } }
    const denied = new Error('clarification rejected')
    apiMock.post.mockRejectedValueOnce(denied)
    await expect(agentRunsApi.answerClarification('run/1', clarification)).rejects.toBe(denied)
    expect(apiMock.post).toHaveBeenLastCalledWith('/api/agent/runs/run%2F1/clarification', clarification)
    expect(apiMock.post).toHaveBeenCalledTimes(2)
  })

  it('reads run detail, list, and events', async () => {
    await agentRunsApi.getRun('run/1')
    await agentRunsApi.listRuns({ limit: 10 })
    await agentRunsApi.listEvents('run/1', { after_event_id: 'evt_1' })

    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs/run%2F1', {}, { timeoutMs: 30_000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs', { limit: 10 }, { timeoutMs: 30_000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs/run%2F1/events', {
      after_event_id: 'evt_1',
    }, { timeoutMs: 30_000, quiet: true })
    expect(agentRunsApi.eventStreamPath('run/1', 'evt/1')).toBe('/api/agent/runs/run%2F1/events/stream?after_event_id=evt%2F1')
  })

  it('reads and archives durable tasks', async () => {
    await agentRunsApi.listTasks({ limit: 25, include_archived: false })
    await agentRunsApi.getTask('task-1')
    await agentRunsApi.markTaskRead('task/1')
    await agentRunsApi.getTaskRuntime()
    await agentRunsApi.archiveTask('task-1')

    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/tasks', {
      limit: 25,
      include_archived: false,
    }, { timeoutMs: 30000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/tasks/task-1')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks/task%2F1/read', {})
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/task-runtime')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks/task-1/archive', {})
    expect(agentRunsApi.taskEventStreamPath()).toBe('/api/agent/tasks/events/stream')
  })

  it('binds delivery review and explicit acceptance to one version and the current Mod', async () => {
    writeActiveExtensionModIdToStorage('customer-mod')
    const url = '/api/agent/tasks/task%2F1/delivery'
    const body = { decision: 'reject' as const, request_id: 'acceptance-1', manifest_sha256: 'a'.repeat(64), notes: '缺少库存明细' }
    await agentRunsApi.getTaskDelivery('task/1')
    await agentRunsApi.decideTaskDelivery('task/1', body)
    const options = { timeoutMs: 30_000, quiet: true, headers: { 'X-XCAGI-Active-Mod-Id': 'customer-mod' } }
    expect(apiMock.get).toHaveBeenCalledWith(url, {}, options)
    expect(apiMock.post).toHaveBeenCalledExactlyOnceWith(url, body, options)
    expect(apiMock.post.mock.calls.some(([path]) => String(path).endsWith('/read'))).toBe(false)
  })

  it('preserves empty filters and resumes without fabricating a context or stream cursor', async () => {
    await agentRunsApi.listTasks()
    await agentRunsApi.listRuns()
    await agentRunsApi.listEvents('run/1')
    await agentRunsApi.resumeRun('run/1')
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/tasks', {}, { timeoutMs: 30000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs', {}, { timeoutMs: 30000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs/run%2F1/events', {}, { timeoutMs: 30000, quiet: true })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/resume', { runtime_context: {} }, { timeoutMs: 15000 })
    expect(agentRunsApi.eventStreamPath('run/1')).toBe('/api/agent/runs/run%2F1/events/stream')
  })

  it('preserves queued admission and rejected clarification receipts without resubmitting', async () => {
    const admission = { success: true, data: { task_id: 'task-1', status: 'queued', approval_status: 'pending' } }
    const rejected = { success: false, message: 'Original run was cancelled' }
    apiMock.post.mockResolvedValueOnce(admission).mockResolvedValueOnce(rejected)
    const payload = {
      task_id: 'task-1', title: '订单核对', tool_id: 'orders', action: 'query', params: { order_id: 'order-1' },
      runtime_context: { source: 'workspace' },
    }
    expect(await agentRunsApi.createTask(payload)).toBe(admission)
    const answer = { step_id: 'step/1', parameters: { customer_id: 'customer-1' } }
    expect(await agentRunsApi.answerClarification('run/1', answer)).toBe(rejected)
    expect(apiMock.post.mock.calls).toEqual([
      ['/api/agent/tasks', payload],
      ['/api/agent/runs/run%2F1/clarification', answer],
    ])
  })

  it('controls agent run lifecycle', async () => {
    await agentRunsApi.pauseRun('run/1')
    await agentRunsApi.resumeRun('run/1', { source: 'resume-test' })
    await agentRunsApi.retryRun('run/1')
    await agentRunsApi.cancelRun('run/1')

    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/pause', {}, { timeoutMs: 15000 })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/resume', {
      runtime_context: { source: 'resume-test' },
    }, { timeoutMs: 15000 })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/retry', {}, { timeoutMs: 15000 })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/cancel', {}, { timeoutMs: 15000 })
  })

  it('requests read-only result verification without treating transport success as acceptance', async () => {
    const response = { success: true, verification: { status: 'inconclusive', accepted: false, steps: [] } }
    apiMock.post.mockResolvedValueOnce(response)

    expect(await agentRunsApi.verifyRun('run/1')).toBe(response)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/verify', {}, { timeoutMs: 30_000, quiet: true, headers: {} })
    expect(apiMock.post).toHaveBeenCalledTimes(1)
  })

  it('binds a verification request to the current Mod through the existing authenticated client', async () => {
    writeActiveExtensionModIdToStorage('business-mod')
    await agentRunsApi.verifyRun('run-1')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run-1/verify', {}, {
      timeoutMs: 30_000, quiet: true, headers: { 'X-XCAGI-Active-Mod-Id': 'business-mod' },
    })
  })

  it('covers artifact url download, task creation, read marking, and clarification submission', async () => {
    await agentRunsApi.downloadArtifactUrl('/api/agent/runs/r1/artifacts/a1')
    await agentRunsApi.createTask({ title: 't', tool_id: 'orders', action: 'create', params: {} })
    await agentRunsApi.markTaskRead('task/1')
    await agentRunsApi.answerClarification('run/1', { step_id: 's1', parameters: { ok: true } })

    expect(apiMock.download).toHaveBeenCalledWith('/api/agent/runs/r1/artifacts/a1')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks', {
      title: 't', tool_id: 'orders', action: 'create', params: {},
    })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks/task%2F1/read', {})
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/clarification', {
      step_id: 's1', parameters: { ok: true },
    })
  })
})
