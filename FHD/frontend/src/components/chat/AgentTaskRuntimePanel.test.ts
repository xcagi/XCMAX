import { createHash } from 'node:crypto'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AgentTaskRuntimePanel from './AgentTaskRuntimePanel.vue'
import agentRunsApi, { type AgentTaskSummary } from '@/api/agentRuns'
import { downloadBlob } from '@/utils'

vi.mock('@/utils', () => ({ downloadBlob: vi.fn() }))

const task = {
  id: 'agent_task_task-1',
  type: 'agent_task',
  title: '月度库存核对',
  source: 'agent' as const,
  status: 'success' as const,
  startedAt: 1,
  updatedAt: 2,
  payload: { taskId: 'task-1' },
}

function artifact(runId: string, content: string) {
  return {
    artifact_id: 'xlsx-1',
    artifact_type: 'file',
    name: '销售报表.xlsx',
    uri: `/api/agent/runs/${runId}/artifacts/xlsx-1`,
    metadata: { run_id: runId, sha256: createHash('sha256').update(content).digest('hex'), size_bytes: content.length },
  }
}

function artifactResponse(content: string): Response {
  return new Response(content, { headers: {
    'X-Artifact-SHA256': createHash('sha256').update(content).digest('hex'),
    'X-Artifact-Size': String(content.length),
  } })
}

describe('AgentTaskRuntimePanel', () => {
  afterEach(() => { vi.restoreAllMocks(); vi.mocked(downloadBlob).mockClear() })

  const mountTask = (overrides: Record<string, unknown> = {}) =>
    mount(AgentTaskRuntimePanel, {
      props: { task: { ...task, ...overrides } },
      global: { mocks: { $t: (key: string) => key } },
    })

  it('shows the business result summary and its facts', () => {
    const wrapper = mountTask({
      payload: {
        taskId: 'task-1',
        finalOutput: {
          business_result: { summary: '订单创建成功', facts: { order_id: 41, order_number: 'SO-0041' } },
          node_outputs: { order: { message: '内部节点文本' } },
        },
      },
    })
    const summary = wrapper.get('.agent-result-summary').text()
    expect(summary).toContain('订单创建成功')
    expect(summary).toContain('订单 ID：41')
    expect(summary).toContain('业务单号：SO-0041')
    expect(summary).not.toContain('内部节点文本')
  })

  it('falls back to the Xiaox reply text as the result', () => {
    const wrapper = mountTask({
      payload: { taskId: 'task-1', finalOutput: { xiaox_result: { output: '发货单已生成。' } } },
    })
    expect(wrapper.get('.agent-result-summary').text()).toContain('发货单已生成。')
  })

  it('shows only a compact status when a task has no result or files yet', () => {
    const wrapper = mountTask({ status: 'running', payload: { taskId: 'task-1' } })
    expect(wrapper.get('.agent-task-status').text()).toBe('执行中')
    expect(wrapper.find('.agent-artifact-downloads').exists()).toBe(false)
    expect(wrapper.find('.agent-task-facts').exists()).toBe(false)
    expect(wrapper.find('.agent-result-verification').exists()).toBe(false)
  })

  it('loads child tool artifacts from the task detail and downloads them by their own run', async () => {
    const content = 'spreadsheet bytes'
    const childRun = 'run-child'
    vi.spyOn(agentRunsApi, 'getTask').mockResolvedValue({
      success: true,
      data: { task_id: 'task-1', runs: [], active_run: { run_id: 'run-parent', artifacts: [artifact(childRun, content)] } } as unknown as AgentTaskSummary,
    })
    const download = vi.spyOn(agentRunsApi, 'downloadArtifact').mockResolvedValue(artifactResponse(content))
    const wrapper = mountTask()
    await vi.waitFor(() => expect(wrapper.findAll('.agent-artifact-file')).toHaveLength(1))
    expect(wrapper.get('.agent-artifact-name').text()).toBe('销售报表.xlsx')
    const downloadButton = wrapper.findAll('.agent-artifact-file button').find(button => button.text() === '下载')!
    await downloadButton.trigger('click')
    await vi.waitFor(() => expect(downloadBlob).toHaveBeenCalledOnce())
    expect(download).toHaveBeenCalledWith(childRun, 'xlsx-1')
    expect(vi.mocked(downloadBlob).mock.calls[0]?.[1]).toBe('销售报表.xlsx')
  })

  it('previews a text artifact inline and closes the preview', async () => {
    const content = 'hello preview'
    vi.spyOn(agentRunsApi, 'downloadArtifact').mockResolvedValue(artifactResponse(content))
    const wrapper = mountTask({
      payload: {
        taskId: 'task-1',
        artifacts: [{ ...artifact('run-1', content), name: '说明.txt', uri: '/api/agent/runs/run-1/artifacts/xlsx-1' }],
      },
    })
    const preview = wrapper.findAll('.agent-artifact-file button').find(button => button.text() === '预览')!
    await preview.trigger('click')
    await vi.waitFor(() => expect(wrapper.get('.agent-preview-text').text()).toBe(content))
    await wrapper.get('.agent-preview-close').trigger('click')
    expect(wrapper.find('.agent-preview-mask').exists()).toBe(false)
    expect(downloadBlob).not.toHaveBeenCalled()
  })

  it('reports a download failure without delivering bytes', async () => {
    vi.spyOn(agentRunsApi, 'downloadArtifact').mockRejectedValueOnce(new Error('expired session'))
    const content = 'bytes'
    const wrapper = mountTask({
      payload: { taskId: 'task-1', artifacts: [artifact('run-1', content)] },
    })
    const download = wrapper.findAll('.agent-artifact-file button').find(button => button.text() === '下载')!
    await download.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('下载失败')
    expect(downloadBlob).not.toHaveBeenCalled()
  })
})
