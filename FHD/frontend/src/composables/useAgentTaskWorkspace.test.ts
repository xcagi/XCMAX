vi.mock('@/utils/authenticatedEventStream', () => ({ AuthenticatedEventStream: class { constructor(url: string) { return new EventSource(url) } } }))
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, onMounted, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import type { AgentRun } from '@/api/agentRuns'
import type { TaskItem } from './useChatPersistence'
import { bindPendingFirstAiTaskRun, isFirstAiTaskPending, queueFirstAiTaskPrompt, readProductFlowCompleted } from '@/constants/productFlow'

const apiMock = vi.hoisted(() => ({
  listTasks: vi.fn(),
  listRuns: vi.fn(),
  archiveTask: vi.fn(),
  pauseRun: vi.fn(),
  resumeRun: vi.fn(),
  cancelRun: vi.fn(),
  retryRun: vi.fn(),
  getRun: vi.fn(),
  continueRun: vi.fn(),
  markTaskRead: vi.fn(),
  taskEventStreamPath: vi.fn(),
}))

vi.mock('@/api/agentRuns', () => ({ default: apiMock }))

import { useAgentTaskWorkspace } from './useAgentTaskWorkspace'

function serverRun(status = 'running'): AgentRun {
  return {
    run_id: 'run-1',
    user_id: '7',
    message: '生成月报',
    status,
    created_at: '2026-08-10T08:00:00Z',
    updated_at: '2026-08-10T08:01:00Z',
    metadata: {
      task_context: {
        task_id: 'conversation-monthly',
        title: '生成月报',
        conversation_id: 'conversation-monthly',
      },
    },
    steps: [],
    events: [],
  }
}

function serverTask(status = 'running') {
  const run = serverRun(status)
  return {
    task_id: 'conversation-monthly',
    user_id: '7',
    title: '生成月报',
    source: 'agent',
    task_type: 'agent',
    status,
    attempt: 1,
    run_count: 1,
    active_run_id: run.run_id,
    created_at: run.created_at,
    updated_at: run.updated_at,
    runs: [run],
    active_run: run,
  }
}

describe('useAgentTaskWorkspace', () => {
  const originalEventSource = globalThis.EventSource

  beforeEach(() => {
    localStorage.clear()
    Object.values(apiMock).forEach((mock) => mock.mockReset().mockResolvedValue({ success: true }))
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask()] })
    apiMock.listRuns.mockResolvedValue({ success: true, data: [serverRun()] })
    apiMock.getRun.mockResolvedValue({
      success: true,
      data: serverRun('waiting_user'),
      approval: { grant: 'bound-grant' },
    })
    apiMock.taskEventStreamPath.mockReturnValue('/api/agent/tasks/events/stream')
  })

  afterEach(() => {
    globalThis.EventSource = originalEventSource
    vi.useRealTimers()
  })

  function setup() {
    const taskList = ref<TaskItem[]>([])
    const activeTaskId = ref('')
    const expandedTaskIds = ref<string[]>([])
    const sortTaskList = vi.fn()
    const onOpenConversation = vi.fn().mockImplementation(async () => {
      expandedTaskIds.value = []
    })
    const workspace = useAgentTaskWorkspace({
      taskList,
      activeTaskId,
      expandedTaskIds,
      sortTaskList,
      onOpenConversation,
    })
    return { taskList, activeTaskId, expandedTaskIds, sortTaskList, onOpenConversation, workspace }
  }

  it('hydrates a server-backed task and restores its conversation', async () => {
    const state = setup()

    await state.workspace.refreshTasks()
    const task = state.taskList.value[0]
    await state.workspace.selectTask(task)

    expect(task.id).toBe('agent_task_conversation-monthly')
    expect(state.activeTaskId.value).toBe(task.id)
    expect(state.expandedTaskIds.value).toContain(task.id)
    expect(state.onOpenConversation).toHaveBeenCalledWith('conversation-monthly')
    expect(apiMock.markTaskRead).toHaveBeenCalledWith('conversation-monthly')
  })

  it('controls the exact active run and refreshes the durable snapshot', async () => {
    const state = setup()
    await state.workspace.refreshTasks()

    await state.workspace.controlTask('agent_task_conversation-monthly', 'pause')
    await state.workspace.controlTask('agent_task_conversation-monthly', 'cancel')

    expect(apiMock.pauseRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.cancelRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.listTasks).toHaveBeenCalledTimes(3)
  })

  it('archives completed tasks in the server SSOT without deleting a run', async () => {
    apiMock.listTasks
      .mockResolvedValueOnce({ success: true, data: [serverTask('completed')] })
      .mockResolvedValue({ success: true, data: [] })
    const state = setup()
    await state.workspace.refreshTasks()

    await state.workspace.archiveCompletedTasks()
    await state.workspace.refreshTasks()

    expect(state.taskList.value).toHaveLength(0)
    expect(apiMock.archiveTask).toHaveBeenCalledWith('conversation-monthly')
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
  })

  it('approves through a fresh action-bound grant and refreshes evidence', async () => {
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask('waiting_user')] })
    const state = setup()
    await state.workspace.refreshTasks()

    await state.workspace.controlTask('agent_task_conversation-monthly', 'approve')

    expect(apiMock.getRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.continueRun).toHaveBeenCalledWith('run-1', {
      approval_grant: 'bound-grant',
    })
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
  })

  it('uses the refreshed durable task snapshot to close the bound first-order onboarding', async () => {
    queueFirstAiTaskPrompt('这是我的新手第一单，请创建演示出货单')
    bindPendingFirstAiTaskRun('run-1', '这是我的新手第一单，请创建演示出货单')
    const completedRun = serverRun('completed')
    completedRun.intent = 'onboarding_first_order'
    completedRun.steps = [
      {
        step_id: 's1',
        node_id: 'n1',
        tool_id: 'business_db',
        action: 'read',
        status: 'completed',
        params: { entity: 'customers' },
        output: { success: true },
      },
      {
        step_id: 's2',
        node_id: 'n2',
        tool_id: 'business_db',
        action: 'read',
        status: 'completed',
        params: { entity: 'products' },
        output: { success: true },
      },
      {
        step_id: 's3',
        node_id: 'n3',
        tool_id: 'business_db',
        action: 'write',
        status: 'completed',
        params: { entity: 'shipment_records' },
        output: { success: true },
      },
    ]
    const task = serverTask('completed')
    task.runs = [completedRun]
    task.active_run = completedRun
    apiMock.listTasks.mockResolvedValue({ success: true, data: [task] })

    await setup().workspace.refreshTasks()

    expect(readProductFlowCompleted()).toBe(true)
    expect(isFirstAiTaskPending()).toBe(false)
  })

  it.each(['tasks', 'runs', 'failure'] as const)('keeps newer stream evidence when an earlier %s read settles and retains slow polling', async (source) => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      readonly listeners = new Map<string, (event: MessageEvent) => void>()
      onerror: (() => void) | null = null
      closed = false

      constructor(readonly url: string) {
        FakeEventSource.instances.push(this)
      }

      addEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
        this.listeners.set(type, listener as (event: MessageEvent) => void)
      }

      emit(type: string, payload: unknown): void {
        this.listeners.get(type)?.({ data: JSON.stringify(payload) } as MessageEvent)
      }

      close(): void {
        this.closed = true
      }
    }

    globalThis.EventSource = FakeEventSource as unknown as typeof EventSource
    vi.useFakeTimers()
    let settle!: () => void
    const pending = new Promise((resolve, reject) => {
      settle = source === 'failure'
        ? () => reject(new Error('late read failure'))
        : () => resolve({ success: true, data: [source === 'runs' ? serverRun() : serverTask()] })
    })
    if (source === 'runs') {
      apiMock.listTasks.mockRejectedValueOnce(new Error('task list unavailable'))
      apiMock.listRuns.mockReturnValueOnce(pending)
    } else apiMock.listTasks.mockReturnValueOnce(pending)
    const state = setup()
    state.workspace.start()
    await vi.advanceTimersByTimeAsync(0)

    expect(FakeEventSource.instances[0]?.url).toContain('/api/agent/tasks/events/stream')
    const completed = { ...serverTask('completed'), updated_at: '2026-08-10T08:02:00Z' }
    FakeEventSource.instances[0]?.emit('task.snapshot', [completed])
    expect(state.taskList.value[0]?.status).toBe('success')
    const verified = { ...state.workspace.taskSyncState.value }
    settle()
    await vi.advanceTimersByTimeAsync(0)
    expect(state.taskList.value[0]?.status).toBe('success')
    expect(state.workspace.taskSyncState.value).toEqual(verified)
    expect(apiMock.listRuns).toHaveBeenCalledTimes(source === 'runs' ? 1 : 0)

    await vi.advanceTimersByTimeAsync(14_999)
    expect(apiMock.listTasks).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)

    state.workspace.stop()
    expect(FakeEventSource.instances[0]?.closed).toBe(true)
  })
  it('discards an in-flight refresh after the workspace stops', async () => {
    let resolve!: (value: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(new Promise((r) => { resolve = r }))
    const state = setup()
    const pending = state.workspace.refreshTasks()
    state.workspace.stop()
    resolve({ success: true, data: [serverTask()] })
    await pending
    expect(state.taskList.value).toEqual([])
    expect(apiMock.listRuns).not.toHaveBeenCalled()
  })

  it('does not approve an old task after the workspace is stopped', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    let resolve!: (value: unknown) => void
    apiMock.getRun.mockReturnValueOnce(new Promise((r) => { resolve = r }))
    const pending = state.workspace.controlTask(state.taskList.value[0].id, 'approve')
    state.workspace.stop()
    resolve({ success: true, approval: { grant: 'old-grant' } })
    await pending
    expect(apiMock.continueRun).not.toHaveBeenCalled()
  })

  it('rejects conflicting controls while a request is pending and unlocks after readback', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    let release!: (value: unknown) => void
    apiMock.pauseRun.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask('paused')] })
    const pending = state.workspace.controlTask(id, 'pause')
    expect(state.workspace.taskControlStates.value[id].pending).toBe('pause')
    await state.workspace.controlTask(id, 'pause')
    await state.workspace.controlTask(id, 'cancel')
    expect(apiMock.pauseRun).toHaveBeenCalledTimes(1)
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
    release({ success: true })
    await pending
    await flushPromises()
    expect(state.taskList.value[0].status).toBe('paused')
    expect(state.workspace.taskControlStates.value[id].pending).toBeUndefined()
  })

  it('shows uncertain control failures and blocks another mutation until a successful status check', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    apiMock.cancelRun.mockRejectedValueOnce(new Error('503'))
    await state.workspace.controlTask(id, 'cancel')
    expect(state.workspace.taskControlStates.value[id]).toMatchObject({ needsVerification: true, error: expect.stringContaining('取消未确认成功') })
    expect(state.workspace.taskSyncState.value.stale).toBe(true)
    await state.workspace.controlTask(id, 'retry')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    await state.workspace.refreshTasks()
    expect(state.workspace.taskControlStates.value[id].needsVerification).toBe(false)
    expect(state.workspace.taskControlStates.value[id].error).toBe('')
    expect(state.workspace.taskControlStates.value[id].message).toContain('已重新核对')
  })

  it('preserves the last verified snapshot on outage and does not label acknowledged control as applied', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    const lastVerifiedAt = state.workspace.taskSyncState.value.lastVerifiedAt
    apiMock.listTasks.mockRejectedValue(new Error('503'))
    apiMock.listRuns.mockRejectedValue(new Error('offline'))
    await state.workspace.controlTask(id, 'pause')
    expect(state.taskList.value[0].status).toBe('running')
    expect(state.workspace.taskSyncState.value).toMatchObject({ stale: true, lastVerifiedAt, checking: false })
    expect(state.workspace.taskControlStates.value[id].error).toContain('请求已提交，但当前结果无法核实')
    expect(state.workspace.taskControlStates.value[id].message).toBeUndefined()
    state.workspace.stop()
    expect(state.workspace.taskControlStates.value).toEqual({})
    expect(state.workspace.taskSyncState.value.lastVerifiedAt).toBe(0)
  })

  it('stops the task poll and event stream when a cached chat page is left', async () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      closed = false
      onerror: (() => void) | null = null
      constructor(readonly url: string) { FakeEventSource.instances.push(this) }
      addEventListener(): void {}
      close(): void {
        if (this.closed) return
        this.closed = true
        this.onerror?.()
      }
    }
    globalThis.EventSource = FakeEventSource as unknown as typeof EventSource
    vi.useFakeTimers()
    const visible = ref(true)
    const Child = defineComponent({
      setup() {
        const workspace = useAgentTaskWorkspace({
          taskList: ref<TaskItem[]>([]),
          activeTaskId: ref(''),
          expandedTaskIds: ref<string[]>([]),
          sortTaskList: () => undefined,
        })
        onMounted(() => workspace.start())
        ;(globalThis as { __sectionDWorkspace?: { start: () => void } }).__sectionDWorkspace = workspace
        return () => h('div')
      },
    })
    const Root = defineComponent({
      setup() { return { visible } },
      components: { Child },
      template: '<keep-alive><Child v-if="visible" /></keep-alive>',
    })
    const wrapper = mount(Root)
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(apiMock.listTasks).toHaveBeenCalled()
    const stream = FakeEventSource.instances[0]
    expect(stream?.closed).toBe(false)
    await vi.advanceTimersByTimeAsync(15_000)
    const whileVisible = apiMock.listTasks.mock.calls.length
    expect(whileVisible).toBeGreaterThan(1)

    visible.value = false
    await wrapper.vm.$nextTick()
    expect(stream?.closed).toBe(true)
    const whileHidden = apiMock.listTasks.mock.calls.length
    const streamsWhileHidden = FakeEventSource.instances.length
    const hiddenWorkspace = (globalThis as { __sectionDWorkspace?: { start: () => void } }).__sectionDWorkspace
    expect(hiddenWorkspace).toBeTruthy()
    hiddenWorkspace?.start()
    await vi.advanceTimersByTimeAsync(45_000)
    expect(apiMock.listTasks.mock.calls.length).toBe(whileHidden)
    expect(FakeEventSource.instances.length).toBe(streamsWhileHidden)

    visible.value = true
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(15_000)
    expect(apiMock.listTasks.mock.calls.length).toBeGreaterThan(whileHidden)
    wrapper.unmount()
  })

  it('stops an orphaned chat workspace poll when the visible chat page leaves', async () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      closed = false
      onerror: (() => void) | null = null
      constructor(readonly url: string) { FakeEventSource.instances.push(this) }
      addEventListener(): void {}
      close(): void {
        if (this.closed) return
        this.closed = true
        this.onerror?.()
      }
    }
    globalThis.EventSource = FakeEventSource as unknown as typeof EventSource
    vi.useFakeTimers()
    const visible = ref(true)
    const Child = defineComponent({
      setup() {
        const workspace = useAgentTaskWorkspace({
          taskList: ref<TaskItem[]>([]),
          activeTaskId: ref(''),
          expandedTaskIds: ref<string[]>([]),
          sortTaskList: () => undefined,
        })
        onMounted(() => workspace.start())
        return () => h('div')
      },
    })
    const Root = defineComponent({
      setup() { return { visible } },
      components: { Child },
      template: '<div><keep-alive><Child v-if="visible" /></keep-alive><Child /></div>',
    })
    const wrapper = mount(Root)
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(FakeEventSource.instances).toHaveLength(2)
    visible.value = false
    await wrapper.vm.$nextTick()
    expect(FakeEventSource.instances.every((stream) => stream.closed)).toBe(true)
    const whileHidden = apiMock.listTasks.mock.calls.length
    const streamsWhileHidden = FakeEventSource.instances.length
    await vi.advanceTimersByTimeAsync(45_000)
    expect(apiMock.listTasks.mock.calls.length).toBe(whileHidden)
    expect(FakeEventSource.instances.length).toBe(streamsWhileHidden)
    wrapper.unmount()
  })

})
