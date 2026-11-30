import { nextTick } from 'vue'
import { useAccountProfileStore } from '@/stores/accountProfile'
import { useModsStore } from '@/stores/mods'
import { useAgentTaskCenterStore } from '@/stores/agentTaskCenter'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import GlobalTaskCenter from './GlobalTaskCenter.vue'

const apiMock = vi.hoisted(() => ({
  listTasks: vi.fn(),
  getTaskRuntime: vi.fn(),
  getTask: vi.fn(),
  getRun: vi.fn(),
  continueRun: vi.fn(),
  pauseRun: vi.fn(),
  cancelRun: vi.fn(),
  resumeRun: vi.fn(),
  retryRun: vi.fn(),
  archiveTask: vi.fn(),
  markTaskRead: vi.fn(),
  taskEventStreamPath: vi.fn(() => '/api/agent/tasks/events/stream'),
}))
vi.mock('@/stores/accountProfile', async () => { const { reactive } = await import('vue'); const state = reactive({ localUserId: 1 }); return { useAccountProfileStore: () => state } })
vi.mock('@/stores/mods', async () => { const { reactive } = await import('vue'); const state = reactive({ activeModId: 'a' }); return { useModsStore: () => state } })
vi.mock('@/api/agentRuns', () => ({ default: apiMock }))
vi.mock('@/api/core', () => ({ buildFullApiUrl: (path: string) => path }))
vi.mock('@/stores/tutorialV2', () => ({
  useTutorialV2Store: () => ({ currentRun: null }),
}))

const approvalWorkspace = {
  task_id: 'task-approval',
  user_id: 'owner',
  title: '客户B销售开票',
  source: 'agent',
  task_type: 'agent',
  status: 'waiting_user',
  attention_state: 'approval_required',
  approval_required: true,
  unread_count: 0,
  attempt: 1,
  run_count: 1,
  active_run_id: 'run-approval',
  conversation_id: 'chat-approval',
  progress: {
    percent: 45,
    completed_units: 1,
    settled_units: 1,
    total_units: 2,
    current_unit: 2,
    stage: '等待审批',
    detail: '确认开票',
    status: 'waiting_user',
    attempt: 1,
    indeterminate: false,
    basis: 'steps',
  },
}
const unreadWorkspace = {
  task_id: 'task-result',
  user_id: 'owner',
  title: '月度经营报告',
  source: 'agent',
  task_type: 'agent',
  status: 'completed',
  attention_state: 'result_unread',
  approval_required: false,
  unread_count: 1,
  attempt: 1,
  run_count: 1,
  active_run_id: 'run-result',
  conversation_id: 'chat-result',
  progress: {
    percent: 100,
    completed_units: 2,
    settled_units: 2,
    total_units: 2,
    current_unit: 2,
    stage: '任务完成',
    detail: '',
    status: 'completed',
    attempt: 1,
    indeterminate: false,
    basis: 'steps',
  },
}

async function mountTaskCenter() {
  const pinia = createPinia()
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: { template: '<div />' } },
    { path: '/workspaces/:taskId', name: 'task-workspace', component: { template: '<div />' } },
  ] })
  await router.push('/')
  await router.isReady()
  const store = useAgentTaskCenterStore(pinia)
  const wrapper = mount(GlobalTaskCenter, {
    global: { plugins: [pinia, router], stubs: { Teleport: true, NotificationInbox: true } },
  })
  await flushPromises()
  return { wrapper, store, router }
}

describe('GlobalTaskCenter', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useAccountProfileStore().localUserId = 1
    useModsStore().activeModId = 'a'
    apiMock.listTasks.mockResolvedValue({
      success: true,
      data: [approvalWorkspace, unreadWorkspace],
    })
    apiMock.getTaskRuntime.mockResolvedValue({
      success: true,
      data: {
        running: true,
        max_workers: 4,
        active_count: 0,
        progress: {
          task_count: 2,
          active_count: 1,
          attention_count: 1,
          completed_count: 1,
          overall_percent: 73,
        },
      },
    })
    apiMock.markTaskRead.mockResolvedValue({
      success: true,
      data: { ...unreadWorkspace, attention_state: '', unread_count: 0 },
    })
  })

  it('renders the task center as a workspace list with status, progress, unread and approval', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'chat', component: { template: '<div />' } },
        { path: '/workspaces/:taskId', name: 'task-workspace', component: { template: '<div />' } },
      ],
    })
    await router.push('/')
    await router.isReady()
    const wrapper = mount(GlobalTaskCenter, {
      global: { plugins: [createPinia(), router], stubs: { Teleport: true } },
    })
    await flushPromises()

    await wrapper.get('.task-center-trigger').trigger('click')
    await flushPromises()
    expect(apiMock.listTasks).toHaveBeenCalled()
    expect(wrapper.text()).toContain('工作区')
    expect(wrapper.text()).toContain('2 个工作区')
    expect(wrapper.text()).toContain('客户B销售开票')
    expect(wrapper.text()).toContain('月度经营报告')
    expect(wrapper.text()).toContain('待审批')
    expect(wrapper.text()).toContain('1 未读')
    expect(wrapper.text()).toContain('统一进度 73%')
    expect(wrapper.text()).toContain('完成 1/2')
    expect(wrapper.get('[aria-label="全部工作区统一进度"]').attributes('aria-valuenow')).toBe('73')
    expect(wrapper.get('[aria-label="客户B销售开票工作区进度"]').attributes('aria-valuenow')).toBe('45')

    const unreadFilter = wrapper.findAll('.task-center-filters button').find((button) => button.text().includes('未读'))
    await unreadFilter!.trigger('click')
    expect(wrapper.findAll('.task-center-item')).toHaveLength(1)

    await wrapper.get('.task-center-item').trigger('click')
    await flushPromises()
    expect(apiMock.markTaskRead).toHaveBeenCalledWith('task-result')
    expect(router.currentRoute.value.name).toBe('task-workspace')
    expect(router.currentRoute.value.params.taskId).toBe('task-result')
    expect(router.currentRoute.value.query.conversation).toBe('chat-result')
    expect(wrapper.find('.task-center-drawer').exists()).toBe(false)

    wrapper.unmount()
  })

  it('shows all four task facts together and preserves unknown legacy dimensions', async () => {
    apiMock.listTasks.mockResolvedValue({ success: true, data: [
      { ...unreadWorkspace, title: '已执行待核验', status: 'blocked', execution_status: 'completed', approval_status: 'approved', verification_status: 'failed', delivery_status: 'withheld' },
      { ...unreadWorkspace, task_id: 'legacy', title: '历史任务' },
    ] })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div />' } }] })
    await router.push('/')
    const wrapper = mount(GlobalTaskCenter, { global: { plugins: [createPinia(), router], stubs: { Teleport: true } } })
    await flushPromises()
    await wrapper.get('.task-center-trigger').trigger('click')
    const items = wrapper.findAll('.task-center-item')
    expect(items[0].findAll('[data-dimension]').map(item => item.text())).toEqual([
      '执行：已完成', '审批：已批准', '核验：未通过', '交付：暂缓',
    ])
    expect(items[1].findAll('[data-dimension]').map(item => item.text())).toEqual([
      '执行：未确定', '审批：未确定', '核验：未确定', '交付：未确定',
    ])
    expect(items[0].find('.workspace-approval-state').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps filtered pages reachable when snapshots shrink and derives progress without a runtime aggregate', async () => {
    const running = Array.from({ length: 60 }, (_, index) => ({
      ...unreadWorkspace, task_id: `running-${index}`, title: `后台任务 ${index + 1}`, status: 'running',
      attention_state: '', unread_count: 0,
      updated_at: index === 1 ? 'invalid-server-time' : '2026-11-29T09:00:00Z',
      progress: { ...unreadWorkspace.progress, percent: 50 },
    }))
    apiMock.listTasks.mockResolvedValue({ success: true, data: [...running, approvalWorkspace] })
    apiMock.getTaskRuntime.mockResolvedValue({ success: true, data: { running: true, max_workers: 4, active_count: 0 } })
    const { wrapper, store, router } = await mountTaskCenter()
    try {
      await wrapper.get('.task-center-trigger').trigger('click')
      await flushPromises()
      expect(wrapper.findAll('.task-center-item')).toHaveLength(60)
      expect(wrapper.text()).toContain('统一进度 50%')
      expect(wrapper.text()).toContain('完成 0/61')
      expect(wrapper.findAll('.task-center-item')[0].text()).toContain('2026')
      expect(wrapper.findAll('.task-center-item')[1].text()).toContain('invalid-server-time')
      const page = () => wrapper.get('[aria-label="工作区分页"]')
      expect(page().findAll('button')[0].attributes('disabled')).toBe('')
      await page().findAll('button')[1].trigger('click')
      expect(wrapper.findAll('.task-center-item').map(item => item.text())).toEqual([expect.stringContaining('客户B销售开票')])
      expect(page().findAll('button')[1].attributes('disabled')).toBe('')
      await page().findAll('button')[0].trigger('click')
      expect(wrapper.findAll('.task-center-item')).toHaveLength(60)
      await page().findAll('button')[1].trigger('click')
      const filter = (label: string) => wrapper.get('[aria-label="工作区筛选"]').findAll('button').find(button => button.text().startsWith(label))!
      await filter('待审批').trigger('click')
      expect(wrapper.findAll('.task-center-item')).toHaveLength(1)
      expect(wrapper.find('[aria-label="工作区分页"]').exists()).toBe(false)
      await filter('执行中').trigger('click')
      expect(wrapper.findAll('.task-center-item')).toHaveLength(60)
      expect(wrapper.text()).not.toContain('客户B销售开票')
      await filter('全部').trigger('click')
      await page().findAll('button')[1].trigger('click')
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{
        ...unreadWorkspace, unread_count: 0, attention_state: '', updated_at: '',
      }] })
      await store.refresh()
      await nextTick()
      expect(wrapper.findAll('.task-center-item')).toHaveLength(1)
      expect(wrapper.text()).toContain('月度经营报告')
      expect(wrapper.text()).toContain('统一进度 100%')
      expect(wrapper.text()).toContain('完成 1/1')
      expect(wrapper.find('[aria-label="工作区分页"]').exists()).toBe(false)
      await wrapper.get('.task-center-item').trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.params.taskId).toBe('task-result')
      expect(router.currentRoute.value.query.conversation).toBe('chat-result')
      expect(apiMock.markTaskRead).not.toHaveBeenCalled()
      expect(wrapper.find('.task-center-drawer').exists()).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it('recovers a failed read without executing tasks and dismisses notifications when scope changes', async () => {
    apiMock.listTasks.mockRejectedValue(new Error('任务状态暂不可用'))
    const { wrapper } = await mountTaskCenter()
    try {
      await wrapper.get('.task-center-trigger').trigger('click')
      await flushPromises()
      expect(wrapper.get('.task-center-error').text()).toContain('任务状态暂不可用')
      expect(wrapper.findAll('.task-center-item')).toHaveLength(0)
      apiMock.listTasks.mockResolvedValue({ success: true, data: [unreadWorkspace] })
      const requests = apiMock.listTasks.mock.calls.length
      await wrapper.get('.task-center-error button').trigger('click')
      await flushPromises()
      expect(apiMock.listTasks).toHaveBeenCalledTimes(requests + 1)
      expect(wrapper.find('.task-center-error').exists()).toBe(false)
      expect(wrapper.findAll('.task-center-item')).toHaveLength(1)
      const tabs = () => wrapper.get('[aria-label="工作区与通知"]').findAll('button')
      await tabs()[1].trigger('click')
      expect(wrapper.find('notification-inbox-stub').exists()).toBe(true)
      expect(wrapper.find('.task-center-list').exists()).toBe(false)
      await tabs()[0].trigger('click')
      expect(wrapper.find('notification-inbox-stub').exists()).toBe(false)
      await tabs()[1].trigger('click')
      useModsStore().activeModId = 'another-mod'
      await flushPromises()
      expect(wrapper.find('notification-inbox-stub').exists()).toBe(false)
      expect(wrapper.find('.task-center-list').exists()).toBe(true)

      await wrapper.get('.task-center-trigger').trigger('click')
      expect(wrapper.find('.task-center-drawer').exists()).toBe(false)
      await wrapper.get('.task-center-trigger').trigger('click')
      await wrapper.get('.task-center-close').trigger('click')
      expect(wrapper.find('.task-center-drawer').exists()).toBe(false)
      await wrapper.get('.task-center-trigger').trigger('click')
      await wrapper.get('.task-center-drawer').trigger('click')
      expect(wrapper.find('.task-center-drawer').exists()).toBe(true)
      await wrapper.get('.task-center-overlay').trigger('click')
      expect(wrapper.find('.task-center-drawer').exists()).toBe(false)
      for (const action of [apiMock.continueRun, apiMock.pauseRun, apiMock.resumeRun, apiMock.retryRun, apiMock.cancelRun]) {
        expect(action).not.toHaveBeenCalled()
      }
    } finally {
      wrapper.unmount()
    }
  })

  it.each([false, true])('gates polling on shell readiness and removes listeners (ready=%s)', async (ready) => {
    const shell = document.createElement('div')
    shell.id = 'app'
    shell.dataset.startupReady = 'false'
    document.body.append(shell)
    const { wrapper } = await mountTaskCenter()
    try {
      expect(apiMock.listTasks).not.toHaveBeenCalled()
      useAccountProfileStore().localUserId = 2
      await nextTick()
      expect(apiMock.listTasks).not.toHaveBeenCalled()
      if (ready) {
        shell.dataset.startupReady = 'true'
        window.dispatchEvent(new Event('xcagi:startup-ready'))
        await flushPromises()
        expect(apiMock.listTasks).toHaveBeenCalledTimes(1)
      }
    } finally {
      wrapper.unmount()
      shell.remove()
    }
    window.dispatchEvent(new Event('xcagi:startup-ready'))
    await flushPromises()
    expect(apiMock.listTasks).toHaveBeenCalledTimes(ready ? 1 : 0)
  })
})

it('resumes task polling when remounted with the user id already set', async () => {
  const pinia = createPinia()
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div />' } }] })
  await router.push('/')
  const store = useAgentTaskCenterStore(pinia)
  store.stop()
  const resume = vi.spyOn(store, 'resumeAfterLogin')
  useAccountProfileStore().localUserId = 9
  const wrapper = mount(GlobalTaskCenter, { global: { plugins: [pinia, router], stubs: { Teleport: true } } })
  expect(resume).toHaveBeenCalled()
  useAccountProfileStore().localUserId = 1
  wrapper.unmount()
})

it('restarts scope synchronously on account and Mod changes', async () => {
  const pinia = createPinia()
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div />' } }] })
  await router.push('/')
  const store = useAgentTaskCenterStore(pinia)
  const restart = vi.spyOn(store, 'restartForScope')
  const wrapper = mount(GlobalTaskCenter, { global: { plugins: [pinia, router], stubs: { Teleport: true } } })
  useModsStore().activeModId = 'b'
  expect(restart).toHaveBeenCalledTimes(1)
  useAccountProfileStore().localUserId = 2
  expect(restart).toHaveBeenCalledTimes(2)
  await nextTick()
  wrapper.unmount()
})
