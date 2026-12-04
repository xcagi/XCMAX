import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import TaskWorkspaceContextBar from './TaskWorkspaceContextBar.vue'

describe('TaskWorkspaceContextBar', () => {
  it('renders the canonical workspace state, unified progress and attention signals', async () => {
    const wrapper = mount(TaskWorkspaceContextBar, {
      props: {
        title: '客户B销售开票',
        status: 'waiting_user',
        stage: '等待审批',
        detail: '13/21 份已完成 · 已确认写入 141 行',
        progress: 45,
        unreadCount: 1,
        approvalRequired: true,
        attempt: 2,
        runCount: 3,
        capabilities: { approve: true, pause: true, cancel: true },
      },
    })

    expect(wrapper.text()).toContain('客户B销售开票')
    expect(wrapper.text()).toContain('等待审批')
    expect(wrapper.text()).toContain('13/21 份已完成 · 已确认写入 141 行')
    expect(wrapper.text()).toContain('待审批')
    expect(wrapper.text()).toContain('1 未读')
    expect(wrapper.text()).toContain('第 2 次尝试 · 3 次运行')
    expect(wrapper.text()).toContain('审批并执行')
    expect(wrapper.text()).toContain('暂停')
    await wrapper.get('.chat-workspace-context__actions button').trigger('click')
    expect(wrapper.emitted('control')).toEqual([['approve']])
    expect(wrapper.get('[aria-label="客户B销售开票工作区统一进度"]').attributes('aria-valuenow')).toBe('45')
    wrapper.unmount()
  })

  it('derives resume, retry and cancel controls from canonical status fallbacks', async () => {
    const paused = mount(TaskWorkspaceContextBar, {
      props: { title: '暂停任务', status: 'paused' },
    })
    expect(paused.text()).toContain('已暂停')
    expect(paused.text()).toContain('恢复')
    expect(paused.text()).toContain('取消')
    expect(paused.findAll('.chat-workspace-context__actions button').map((button) => button.text())).toEqual(['恢复', '取消'])
    await paused.findAll('.chat-workspace-context__actions button')[0].trigger('click')
    expect(paused.emitted('control')).toEqual([['resume']])

    const failed = mount(TaskWorkspaceContextBar, {
      props: { title: '失败任务', status: 'failed' },
    })
    expect(failed.text()).toContain('重试')
    expect(failed.findAll('.chat-workspace-context__actions button').map((button) => button.text())).toEqual(['重试'])
    await failed.findAll('.chat-workspace-context__actions button')[0].trigger('click')
    expect(failed.emitted('control')).toEqual([['retry']])
  })

  it('honors explicit disabled capabilities instead of status fallbacks', () => {
    const wrapper = mount(TaskWorkspaceContextBar, {
      props: {
        title: '已锁定工作区',
        status: 'waiting_user',
        capabilities: { approve: false, pause: false, cancel: false, resume: false, retry: false },
      },
    })

    expect(wrapper.find('.chat-workspace-context__actions').exists()).toBe(false)
    expect(wrapper.find('.chat-workspace-context__signals .is-approval').exists()).toBe(false)
    expect(wrapper.find('.chat-workspace-context__signals .is-unread').exists()).toBe(false)
  })

  it('prevents duplicate controls while an action is pending and allows pause and cancel after settlement', async () => {
    const wrapper = mount(TaskWorkspaceContextBar, {
      props: { title: '运行中的任务', status: 'running', actionPending: 'pause' },
    })
    const [pause, cancel] = wrapper.findAll('.chat-workspace-context__actions button')
    expect([pause.text(), cancel.text()]).toEqual(['暂停', '取消'])
    expect([pause.attributes('disabled'), cancel.attributes('disabled')]).toEqual(['', ''])
    await pause.trigger('click')
    await cancel.trigger('click')
    expect(wrapper.emitted('control')).toBeUndefined()

    await wrapper.setProps({ actionPending: '' })
    await pause.trigger('click')
    await wrapper.setProps({ actionPending: 'pause' })
    await cancel.trigger('click')
    expect(wrapper.emitted('control')).toEqual([['pause']])
    await wrapper.setProps({ actionPending: '' })
    await cancel.trigger('click')
    expect(wrapper.emitted('control')).toEqual([['pause'], ['cancel']])
    wrapper.unmount()
  })

  it.each(['waiting_user', 'waiting_input'])('does not infer approval from %s without an approval signal', (status) => {
    const wrapper = mount(TaskWorkspaceContextBar, { props: { title: '补充订单信息', status } })
    const actions = wrapper.findAll('.chat-workspace-context__actions button').map(button => button.text())
    expect(actions).toEqual(['暂停', '取消'])
    expect(wrapper.text()).not.toContain('审批并执行')
  })

  it('renders completed execution, failed verification and withheld delivery together', () => {
    const wrapper = mount(TaskWorkspaceContextBar, { props: {
      title: '原文件核验', status: 'blocked', capabilities: { approve: false, retry: false },
      stateDimensions: { execution_status: 'completed', approval_status: 'approved', verification_status: 'failed', delivery_status: 'withheld' },
    } })
    expect(wrapper.findAll('[data-dimension]').map(item => item.text())).toEqual([
      '执行：已完成', '审批：已批准', '核验：未通过', '交付：暂缓',
    ])
    expect(wrapper.text()).not.toContain('审批并执行')
  })

  it('keeps legacy dimensions unknown and does not authorize actions from badges', async () => {
    const wrapper = mount(TaskWorkspaceContextBar, { props: { title: '历史结果', status: 'completed' } })
    expect(wrapper.findAll('[data-dimension]').map(item => item.text())).toEqual([
      '执行：未确定', '审批：未确定', '核验：未确定', '交付：未确定',
    ])
    await wrapper.setProps({ status: 'waiting_user', stateDimensions: { approval_status: 'pending' } })
    expect(wrapper.get('[data-dimension="approval_status"]').text()).toBe('审批：待审批')
    expect(wrapper.text()).not.toContain('审批并执行')
  })
})
