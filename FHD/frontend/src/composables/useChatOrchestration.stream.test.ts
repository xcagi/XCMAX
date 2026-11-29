import { describe, it, expect, vi, beforeEach } from 'vitest'
import { nextTick, ref } from 'vue'
import { setActivePinia, createPinia } from 'pinia'
import { mount } from '@vue/test-utils'
import ChatMessageList from '@/components/chat/ChatMessageList.vue'
import { lastChatModelRoute } from '@/utils/chatModelRoute'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { readDroppedRoundOutcome } from '@/utils/droppedRoundPresentation'

vi.mock('@/components/chat/AgentRunTrace.vue', () => ({ default: { template: '<div />' } }))

const {
  applyPlainTextToMessageIndex,
  pushStreamingAiShell,
  saveMessage,
  sendChatStream,
  resumeChatStream,
  getConversation,
  reconcileTurn,
  readPlannerSseResponse,
  requestChatByModeWithTimeout,
  refreshHistorySessions,
  syncAgentRunFromPayload,
  attachApprovalCardToLastAiMessage,
  attachBusinessResultToLastAiMessage,
  attachAgentRunTraceToLastAiMessage,
  queueVoice, addMessage, addAndSaveMessage, previewMeta, searchProducts, observeTool, getRun, listTasks, listEvents, continueRun, cancelRun, streamMode, modState,
  approvalGetMyRequests, approvalApprove,
} = vi.hoisted(() => ({
  applyPlainTextToMessageIndex: vi.fn(),
  pushStreamingAiShell: vi.fn(() => 0),
  saveMessage: vi.fn().mockResolvedValue(undefined),
  sendChatStream: vi.fn(),
  resumeChatStream: vi.fn(),
  getConversation: vi.fn(),
  reconcileTurn: vi.fn(),
  readPlannerSseResponse: vi.fn(),
  requestChatByModeWithTimeout: vi.fn(),
  refreshHistorySessions: vi.fn().mockResolvedValue(undefined),
  syncAgentRunFromPayload: vi.fn().mockResolvedValue(undefined),
  attachApprovalCardToLastAiMessage: vi.fn(),
  attachBusinessResultToLastAiMessage: vi.fn(),
  attachAgentRunTraceToLastAiMessage: vi.fn(),
  queueVoice: vi.fn(), addMessage: vi.fn(), addAndSaveMessage: vi.fn().mockResolvedValue(undefined), previewMeta: vi.fn(), searchProducts: vi.fn(), observeTool: vi.fn(),
  streamMode: { enabled: true, realShipment: false }, modState: { activeModId: '', mods: [], modsForUi: [], setActiveModId: vi.fn() },
  getRun: vi.fn(), listTasks: vi.fn(), listEvents: vi.fn(), continueRun: vi.fn(), cancelRun: vi.fn(),
  approvalGetMyRequests: vi.fn(), approvalApprove: vi.fn(),
}))

vi.mock('./useChatMessages', async importOriginal => {
  const { ref } = await import('vue')
  const { chatMessageExtrasFromServerRow } = await importOriginal<typeof import('./useChatMessages')>()
  return {
    chatMessageExtrasFromServerRow,
    useChatMessages: () => ({
      messages: ref([]),
      addMessage,
      addAndSaveMessage,
      saveMessage,
      pushStreamingAiShell,
      applyPlainTextToMessageIndex,
      clearMessages: vi.fn(),
      flushMessagesCache: vi.fn(),
      loadMessages: vi.fn(),
      syncFromServer: vi.fn().mockResolvedValue(undefined),
      queueVoice,
      clearVoiceQueue: vi.fn(),
    }),
  }
})
vi.mock('./useChatTaskList', () => ({
  useChatTaskList: () => ({
    taskList: ref([]),
    activeTaskId: ref(''),
    expandedTaskIds: ref([]),
    taskFilter: ref('all'),
    activeTask: ref(null),
    filteredTaskList: ref([]),
    createTaskId: (p: string) => `${p}-1`,
    sortTaskList: vi.fn(),
    upsertTask: vi.fn(),
    finishTask: vi.fn(),
    failTask: vi.fn(),
    cancelTask: vi.fn(),
    retryTask: vi.fn(),
    toggleTaskExpanded: vi.fn(),
    setTaskFilter: vi.fn(),
    clearTaskHistory: vi.fn(),
    jumpToTaskMessage: vi.fn(),
  }),
}))
vi.mock('./useChatPersistence', () => ({
  readPersistedExcelAnalysisContext: vi.fn(() => null),
  persistExcelAnalysisContext: vi.fn(),
  resolveExcelFilePathFromAnalysis: vi.fn(),
  resolveExcelSheetOptionsFromContext: vi.fn(() => []),
  extractLikelyProductQueryKeyword: vi.fn(() => null),
  clearPersistedTaskPanelState: vi.fn(),
  useChatHistoryPersistence: () => ({
    toPlainText: (s: string) => s,
    isWelcomeMessage: () => false,
  }),
  useChatTaskPanelPersistence: () => ({
    persistTaskPanelStateForSession: vi.fn(),
    applyPersistedTaskPanelStateForSession: vi.fn(),
  }),
}))
vi.mock('./useShipmentTask', async importOriginal => {
  const actual = await importOriginal<typeof import('./useShipmentTask')>()
  const { ref } = await import('vue')
  return {
    useShipmentTask: (...args: Parameters<typeof actual.useShipmentTask>) => streamMode.realShipment ? actual.useShipmentTask(...args) : ({
      lastShipmentExecution: ref(null),
      handleModifyCommand: vi.fn(),
      hydrateTaskOrderNumber: vi.fn(),
      enrichShipmentPreviewProducts: vi.fn(),
      getTaskTableColumns: vi.fn(() => []),
      getTaskTableItems: vi.fn(() => []),
      getTaskOrderNumber: vi.fn(() => ''),
      showTaskConfirm: vi.fn(),
      confirmTask: vi.fn(),
      cancelTask: vi.fn(),
      refetchTaskOrderNumber: vi.fn(),
      handleShipmentDownloadClick: vi.fn(),
      startPrintFromTaskCard: vi.fn(),
      handleAutoAction: vi.fn(),
    }),
  }
})
vi.mock('./usePrintService', async () => {
  const { ref } = await import('vue')
  return {
    usePrintService: () => ({
      isPrinting: ref(false),
      executePrintTask: vi.fn(),
      buildPrintSummaryMessage: vi.fn(),
    }),
  }
})
vi.mock('./useChatWorkflowPanel', () => ({
  useChatWorkflowPanel: () => ({
    registerWorkflowPanelWatchers: vi.fn(),
    mountWorkflowPanel: vi.fn(),
    unmountWorkflowPanel: vi.fn(),
  }),
}))
vi.mock('./useChatExcelContext', () => ({
  useChatExcelContext: () => ({
    bindExcelSheetToChat: vi.fn(),
    bindAllExcelSheetsToChat: vi.fn(),
    resolveExcelAnalysisContextForRequest: vi.fn(() => null),
    lastExcelAnalysisContext: ref(null),
    linkedExcelSheet: ref(''),
    linkedExcelAllSheets: ref(false),
    multimodalStaging: ref([]),
    multimodalPendingCount: ref(0),
    excelSheetOptions: ref([]),
    injectExcelContextPayload: vi.fn((p: unknown) => p),
    consumeMultimodalIntoPlannerContext: vi.fn(),
    onMultimodalFileChange: vi.fn(),
  }),
}))
vi.mock('./useChatRequest', () => ({
  useChatRequest: () => ({
    loadingProgressText: ref(''),
    chatBatchQueue: ref([]),
    enqueueChatBatchMessage: vi.fn(),
    cancelPendingChatBatch: vi.fn(),
    buildPlannerChatRequestPayload: vi.fn(() => ({ body: { message: 'hello' }, completeArtifacts: vi.fn() })),
    requestChatByMode: vi.fn(),
    requestChatByModeBatch: vi.fn(),
    getChatBatchDebounceMs: () => 0,
    setLoadingProgress: vi.fn(),
    startWaitProgressTimer: vi.fn(),
    stopLoadingProgress: vi.fn(),
    requestChatByModeWithTimeout,
    requestChatByModeBatchWithTimeout: vi.fn(),
    resolveChatTimeoutMs: () => 90_000,
  }),
}))
vi.mock('./useChatResponseAttach', () => ({
  useChatResponseAttach: () => ({
    getLastAiMessageRef: vi.fn(),
    attachThinkingStepsToLastAiMessage: vi.fn(),
    attachTodoStepsToLastAiMessage: vi.fn(),
    attachWorkflowTraceToLastAiMessage: vi.fn(),
    attachApprovalCardToLastAiMessage,
    attachBusinessResultToLastAiMessage,
    attachAgentRunTraceToLastAiMessage,
    attachContextSummaryToLastAiMessage: vi.fn(),
    syncTaskFromChatResponse: vi.fn(),
  }),
}))
vi.mock('./useAgentRunEvents', async importOriginal => ({
  ...await importOriginal<typeof import('./useAgentRunEvents')>(),
  useAgentRunEventSync: () => ({ syncAgentRunFromPayload }),
}))
vi.mock('./useChatSessionHistory', () => ({
  useChatSessionHistory: () => ({
    showHistory: ref(false),
    historySessions: ref([]),
    historyLoading: ref(false),
    historyError: ref(''),
    refreshHistorySessions,
    showHistoryPanel: vi.fn(),
    loadSession: vi.fn(),
    clearHistorySessions: vi.fn(),
    newConversation: vi.fn(),
    registerHistoryModWatch: vi.fn(),
    generateSessionId: () => 'gen-sid',
  }),
}))
vi.mock('@/stores/tutorial', () => ({ useTutorialStore: () => ({}) }))
vi.mock('@/stores/mods', () => ({
  useModsStore: () => modState,
}))
vi.mock('@/api/chat', () => ({
  default: { sendChatStream, resumeChatStream, getConversation, reconcileTurn },
  parseChatStreamErrorResponse: vi.fn().mockResolvedValue('流式接口错误'),
}))
vi.mock('@/api/shipment', () => ({ shipmentApi: { getProductMetaForPreview: previewMeta, fetchNextOrderNumber: vi.fn() } }))
vi.mock('@/api/products', () => ({ default: { searchProducts } }))
vi.mock('@/api/agentRuns', () => ({ default: { observeTool, getRun, listTasks, listEvents, continueRun, cancelRun } }))
vi.mock('@/api/approval', () => ({
  approvalApi: { getMyRequests: approvalGetMyRequests, approve: approvalApprove },
}))
vi.mock('@/utils/chatSseStream', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/chatSseStream')>()
  return {
    ...actual,
    isChatStreamEnabled: () => streamMode.enabled,
    readPlannerSseResponse,
  }
})
vi.mock('@/utils/shipmentMgmtPostPrint', () => ({
  fetchShipmentRecordsForUnit: vi.fn(),
  summarizeShipmentRecordsForAudit: vi.fn(),
}))
vi.mock('@/workflow/coreWorkflowDispatcher', () => ({ dispatchCoreWorkflowModRun: vi.fn() }))
vi.mock('@/constants/coreWorkflowMod', () => ({ isCoreWorkflowModInstalled: () => false }))

import { useChatOrchestration } from './useChatOrchestration'
import { setRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import { extractLikelyProductQueryKeyword } from './useChatPersistence'
import { authApi } from '@/api/auth'
import { useApprovalMode } from './useApprovalMode'

describe('useChatOrchestration stream', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.clearAllMocks()
    getRun.mockReset()
    listTasks.mockReset().mockResolvedValue({ success: true, data: [] })
    applyPlainTextToMessageIndex.mockReset()
    productReadAccountEpoch.value++
    streamMode.enabled = true
    streamMode.realShipment = false
    modState.activeModId = ''
    setRuntimeTenantStorageScopeInput({ tenantId: 1, localUserId: 1 })
    vi.mocked(extractLikelyProductQueryKeyword).mockReturnValue(null)
    syncAgentRunFromPayload.mockResolvedValue(undefined)
    pushStreamingAiShell.mockReturnValue(0)
    sendChatStream.mockResolvedValue({ ok: true, body: {} })
    resumeChatStream.mockReset().mockResolvedValue({ ok: false, status: 404, body: {} })
    getConversation.mockReset().mockResolvedValue({ success: true, messages: [] })
    readPlannerSseResponse.mockReset().mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '你' })
      onEvent({ type: 'done', result: { success: true, response: '你好' } })
    })
  })

  it('sendMessage uses SSE stream when enabled', async () => {
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('hello')
    expect(sendChatStream).toHaveBeenCalled()
    expect(readPlannerSseResponse).toHaveBeenCalled()
    expect(applyPlainTextToMessageIndex).toHaveBeenCalled()
    expect(refreshHistorySessions).toHaveBeenCalledOnce()
    expect(saveMessage).not.toHaveBeenCalled()
    expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
  })

  it.each(['ready', 'offline', 'pending'])('follows the original queued run through a %s receipt and renders only its persisted reply', async state => {
    vi.useFakeTimers()
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox',
        run_id: 'queued-original', execution_state: 'queued' } })
    })
    const api = useChatOrchestration({ sessionId: ref('queued-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    if (state === 'offline') getConversation.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    if (state === 'pending') getConversation.mockResolvedValueOnce({ success: true, durable: true, messages: [] })
    getConversation.mockImplementation((_sid, params) => Promise.resolve({ success: true, durable: true,
      turn_receipt: { turn_id: params.turn_id, run_id: 'queued-original', message_id: 7,
        status: 'completed', durable: true, receipt_kind: 'run' },
      messages: [{ id: 7, role: 'assistant', content: '任务已完成并保存回执' }],
    }))
    applyPlainTextToMessageIndex.mockImplementation((index, text, extras) => {
      Object.assign(api.messages.value[index], { content: text }, extras)
    })
    try {
      await api.sendMessage('整理订单')
      await vi.advanceTimersByTimeAsync(15_000)
      await api.refreshTasks()
      await nextTick()
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '任务已完成并保存回执', expect.objectContaining({
        workflowAction: 'completed', serverMessageId: 7, persistence: { id: 'server:7', status: 'saved', durable: true },
      }))
      expect(applyPlainTextToMessageIndex.mock.calls.filter(([, text]) => text === '任务已完成并保存回执')).toHaveLength(1)
      expect(getConversation).toHaveBeenCalledTimes(state === 'ready' ? 1 : 2)
      expect(getRun).not.toHaveBeenCalled()
      expect(resumeChatStream).not.toHaveBeenCalled()
      expect(saveMessage).not.toHaveBeenCalled()
      expect(sendChatStream).toHaveBeenCalledOnce()
      expect(continueRun).not.toHaveBeenCalled()
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    } finally { api.stopReply(); vi.useRealTimers() }
  })

  it('does not publish a queued reply that returns after the account switches', async () => {
    getConversation.mockImplementationOnce(async (_sid, params) => {
      productReadAccountEpoch.value++
      return { success: true, durable: true,
        turn_receipt: { turn_id: params.turn_id, run_id: 'old-run', status: 'completed', message_id: 8 },
        messages: [{ id: 8, role: 'assistant', content: '旧账号结果' }],
      }
    })
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox',
        run_id: 'old-run', execution_state: 'queued' } })
    })
    const api = useChatOrchestration({ sessionId: ref('old-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('整理订单')
    await vi.waitFor(() => expect(getConversation).toHaveBeenCalledOnce())
    await nextTick()
    expect(saveMessage).not.toHaveBeenCalled()
    expect(addMessage.mock.calls.some(([text]) => text === '旧账号结果')).toBe(false)
    expect(continueRun).not.toHaveBeenCalled()
  })

  it.each(['offline', 'forbidden'])('bounds receipt retries and stops showing queued after %s delivery reads', async mode => {
    vi.useFakeTimers()
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox', run_id: 'original', execution_state: 'queued' } })
    })
    getConversation.mockRejectedValue(Object.assign(new Error('unavailable'), { status: mode === 'forbidden' ? 403 : 0 }))
    const api = useChatOrchestration({ sessionId: ref('receipt-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    applyPlainTextToMessageIndex.mockImplementation((index, text, extras) => Object.assign(api.messages.value[index], { content: text }, extras))
    try {
      await api.sendMessage('整理订单')
      await vi.advanceTimersByTimeAsync(2_000)
      await api.refreshTasks()
      await vi.advanceTimersByTimeAsync(30_000)
      await api.refreshTasks()
      await nextTick()
      expect(getConversation).toHaveBeenCalledTimes(mode === 'forbidden' ? 1 : 3)
      expect(api.messages.value[0].workflowAction).toBe(mode === 'forbidden' ? 'waiting_auth' : 'unknown')
      expect(api.messages.value[0].content).not.toContain('等待后台执行')
      expect(saveMessage).not.toHaveBeenCalled()
      expect(sendChatStream).toHaveBeenCalledOnce()
      expect(continueRun).not.toHaveBeenCalled()
    } finally { api.stopReply(); vi.useRealTimers() }
  })

  it.each(['owner', 'session', 'stop'])('discards a persisted queued reply after a %s change during receipt lookup', async change => {
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox', run_id: 'original', execution_state: 'queued' } })
    })
    let resolveReceipt!: (value: unknown) => void
    getConversation.mockImplementationOnce(() => new Promise(resolve => { resolveReceipt = resolve }))
    const sessionId = ref('receipt-session')
    const api = useChatOrchestration({ sessionId })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('整理订单')
    await vi.waitFor(() => expect(getConversation).toHaveBeenCalledOnce())
    const turnId = api.messages.value[0].turnId
    if (change === 'owner') productReadAccountEpoch.value++
    else if (change === 'session') sessionId.value = 'other-session'
    else api.stopReply()
    resolveReceipt({ success: true, durable: true,
      turn_receipt: { turn_id: turnId, run_id: 'original', status: 'completed', message_id: 8, durable: true, receipt_kind: 'run' },
      messages: [{ id: 8, role: 'assistant', content: '迟到的交付结果' }],
    })
    await nextTick()
    expect(applyPlainTextToMessageIndex.mock.calls.some(([, text]) => text === '迟到的交付结果')).toBe(false)
    expect(saveMessage).not.toHaveBeenCalled()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('renders a Xiaox input wait as waiting despite success=false and keeps its continuation', async () => {
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '请补充客户名称', runtime: 'xiaox',
        execution_state: 'waiting_user', needs_user_input: true,
        runtime_context_update: { agent_runtime_run_id: 'parent', conversation_id: 's' } } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('处理订单')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '请补充客户名称', expect.objectContaining({
      workflowAction: 'waiting_user', runtimeContinuation: { runId: 'parent', status: 'waiting_user', sessionId: 's' },
    }))
    expect(api.isLoading.value).toBe(false)
  })

  it('keeps the full Xiaox answer when verification cannot finish', async () => {
    const response = '当前欠款 1,147.00 元。\n\n往年尾款 963,427.00 元。\n\n> **答复待核验**　核验引用无效。'
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response, runtime: 'xiaox',
        execution_state: 'blocked', verification_pending: true } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('汇总欠款')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, response, expect.objectContaining({
      workflowAction: 'blocked',
    }))
    expect(api.isLoading.value).toBe(false)
  })

  it('sends an answer to a waiting runtime without taking the product fast path', async () => {
    vi.mocked(extractLikelyProductQueryKeyword).mockReturnValue('customer-supplied-model')
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.messages.value = [{ role: 'ai', content: '请补充型号', time: '',
      runtimeContinuation: { runId: 'parent', status: 'waiting_user', sessionId: 's' } }]
    await api.sendMessage('查询 customer-supplied-model')
    expect(searchProducts).not.toHaveBeenCalled()
    expect(sendChatStream).toHaveBeenCalledOnce()
  })

  it('does not implicitly approve a runtime child when legacy automatic mode is enabled', async () => {
    const approval = useApprovalMode()
    const original = { ...approval.state }
    approval.state.enabled = true
    approval.state.mode = 'auto'
    try {
      const api = useChatOrchestration({ sessionId: ref('s') })
      api.messages.value = [{ role: 'ai', content: '等待审批', time: '',
        runtimeContinuation: { runId: 'parent', status: 'waiting_approval', sessionId: 's' },
        approvalCard: { kind: 'approval_pending', run_id: 'child', status: 'pending' } }]
      await nextTick()
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
    } finally { Object.assign(approval.state, original) }
  })

  it('checks the official session immediately after an SSE 401', async () => {
    const validate = vi.spyOn(authApi, 'validateSession').mockResolvedValueOnce({ valid: false })
    const events = vi.spyOn(window, 'dispatchEvent')
    try {
      sendChatStream.mockResolvedValueOnce({ ok: false, status: 401, body: {} })
      await useChatOrchestration({ sessionId: ref('expired-session') }).sendMessage('hello')
      await vi.waitFor(() => expect(validate).toHaveBeenCalledOnce())
      expect(events).toHaveBeenCalledWith(expect.objectContaining({ type: 'xcagi:enterprise-session-invalid' }))
    } finally { validate.mockRestore(); events.mockRestore() }
  })

  it.each([
    [{ success: true }, 'completed', '已保存的最终答复'],
    [{ success: false, status: 'completed' }, 'failed', '已保存的最终答复'],
    [{}, 'unknown', '未标记为成功'],
  ])('reconciles a dropped stream using its persisted turn outcome', async (summary, status, text) => {
    const api = useChatOrchestration({ sessionId: ref('dropped-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    sendChatStream.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    getConversation.mockImplementationOnce(async () => ({ success: true, messages: [{
      role: 'assistant', content: '已保存的最终答复', metadata: JSON.stringify({
        summary: { ...summary, turn_id: api.messages.value[0].turnId },
      }),
    }] }))
    await api.sendMessage('hello')
    const turnId = api.messages.value[0].turnId
    expect(turnId).toMatch(/^turn_/)
    expect(getConversation).toHaveBeenCalledWith('dropped-session', { turn_id: turnId })
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, expect.stringContaining(text))
    expect(api.messages.value[0].workflowAction).toBe(status)
  })

  it('keeps a terminal planning failure when the connection closes after the receipt', async () => {
    const error = '规划请求超过上下文预算。本次没有执行任何业务操作。'
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: error } })
      throw new TypeError('Failed to fetch')
    })
    const api = useChatOrchestration({ sessionId: ref('planning-failure') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('hello')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, error, { workflowAction: 'failed' })
    expect(api.messages.value[0].workflowAction).toBe('failed')
    expect(getConversation).not.toHaveBeenCalled()
  })

  it('keeps a replayed terminal failure when that connection also closes after the receipt', async () => {
    const error = '规划请求超过上下文预算。本次没有执行任何业务操作。'
    resumeChatStream.mockResolvedValueOnce({ ok: true, body: {} })
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run-budget' })
      throw new TypeError('Failed to fetch')
    }).mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: error } })
      throw new TypeError('Failed to fetch')
    })
    const api = useChatOrchestration({ sessionId: ref('planning-failure') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('hello')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, error, { workflowAction: 'failed' })
    expect(api.messages.value[0].workflowAction).toBe('failed')
    expect(getConversation).not.toHaveBeenCalled()
    expect(getRun).not.toHaveBeenCalled()
  })

  it('preserves a blocked active turn before consulting an older run failure', async () => {
    getConversation.mockResolvedValueOnce({ active_turn: {
      turn_id: 'turn-blocked', run_id: 'run-blocked', status: 'blocked', message: '请先核对原任务的回执。',
    } })
    const presentation = await readDroppedRoundOutcome('session-blocked', 'turn-blocked', 'run-blocked', () => true)
    expect(presentation).toMatchObject({
      status: 'unknown', workflowAction: 'blocked', activeTurn: { turnId: 'turn-blocked', status: 'blocked' },
    })
    expect(getRun).not.toHaveBeenCalled()
  })

  it('reads the original run failure when the stream and history lack a receipt', async () => {
    const error = '系统指令和工具定义超过模型的上下文预算。'
    resumeChatStream.mockResolvedValueOnce({ ok: true, body: {} })
    const api = useChatOrchestration({ sessionId: ref('planning-failure') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run-budget' })
      throw new TypeError('Failed to fetch')
    }).mockRejectedValueOnce(new TypeError('Failed to fetch'))
    getRun.mockResolvedValueOnce({ success: true, data: { run_id: 'run-budget', status: 'failed', error } })
    await api.sendMessage('hello')
    expect(getRun).toHaveBeenCalledWith('run-budget')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, error)
    expect(api.messages.value[0].workflowAction).toBe('failed')
  })

  it('reads the original durable result when legacy replay lacks an authorization scope', async () => {
    readPlannerSseResponse.mockImplementationOnce(async (_res, onEvent) => {
      onEvent({ type: 'error', code: 'REPLAY_SCOPE_UNAVAILABLE', message: '原回放范围不可用' })
    })
    const api = useChatOrchestration({ sessionId: ref('legacy-scope') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    getConversation.mockImplementationOnce(async (_sid, params) => ({ success: true,
      turn_receipt: { turn_id: params.turn_id, run_id: 'original', status: 'completed', message: '服务端保存的原任务结果' },
    }))
    await api.sendMessage('核对订单')
    expect(api.messages.value[0].workflowAction).toBe('completed')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '服务端保存的原任务结果')
    expect(sendChatStream).toHaveBeenCalledOnce()
    expect(continueRun).not.toHaveBeenCalled()
    expect(saveMessage).not.toHaveBeenCalled()
  })

  it.each(['owner', 'conversation', 'stop'])('discards dropped-stream history after a %s change', async action => {
    const sessionId = ref('dropped-session')
    const api = useChatOrchestration({ sessionId })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    sendChatStream.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    let finish!: (value: unknown) => void
    getConversation.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const pending = api.sendMessage('hello')
    await vi.waitFor(() => expect(getConversation).toHaveBeenCalledOnce())
    const turnId = api.messages.value[0].turnId
    if (action === 'owner') productReadAccountEpoch.value += 1
    else if (action === 'conversation') sessionId.value = 'another-session'
    else api.stopReply()
    applyPlainTextToMessageIndex.mockClear()
    finish({ success: true, messages: [{ role: 'assistant', content: '旧账号结果', metadata: {
      summary: { turn_id: turnId, success: true },
    } }] })
    await pending
    expect(applyPlainTextToMessageIndex).not.toHaveBeenCalled()
  })

  it.each([
    { workflowAction: 'unknown' },
    { execution: { idempotencyKey: 'workflow', intent: 'import', committed: false, effect: 'unknown' } },
    { execution: { idempotencyKey: 'workflow', intent: 'import', committed: true, effect: 'committed', outcome: 'partial' } },
  ])('preserves recorded workflow effects if a legacy lookup has no matching receipt %#', async recorded => {
    const api = useChatOrchestration({ sessionId: ref('import-session') })
    const message = { role: 'ai' as const, content: '请核对原任务', time: '', turnId: 'turn_import', ...recorded }
    api.messages.value = [message]
    reconcileTurn.mockResolvedValueOnce({ success: true, execution: { committed: false, effect: 'none', records: 0 } })

    expect(await api.reconcileTurnMessage(0)).toEqual({ ok: false, message: '本轮幂等记录不足以确认业务结果，请在原任务中核对。' })
    expect(reconcileTurn).toHaveBeenCalledWith('turn_import')
    expect(api.messages.value[0]).toEqual(message)
  })

  it('reads the original blocked execution before consulting write evidence', async () => {
    const api = useChatOrchestration({ sessionId: ref('blocked-session') })
    api.messages.value = [{ role: 'ai', content: '结果未知', time: '', turnId: 'turn_blocked', workflowAction: 'unknown' }]
    const reason = '模型网关拒绝验收请求。'
    getConversation.mockResolvedValueOnce({ id: 'blocked-session', durable: true, active_turn: {
      turn_id: 'turn_blocked', run_id: 'run_blocked', status: 'blocked', message: reason,
    } })

    expect(await api.reconcileTurnMessage(0)).toEqual({ ok: false, message: reason })
    expect(getConversation).toHaveBeenCalledWith('blocked-session', { turn_id: 'turn_blocked' })
    expect(reconcileTurn).not.toHaveBeenCalled()
  })

  it('can confirm no writes on a failed turn without a recorded uncertain workflow effect', async () => {
    const api = useChatOrchestration({ sessionId: ref('failed-session') })
    api.messages.value = [{ role: 'ai', content: '请求失败', time: '', turnId: 'turn_failed', workflowAction: 'failed' }]
    reconcileTurn.mockResolvedValueOnce({ success: true, execution: { committed: false, effect: 'none', records: 1 } })

    expect(await api.reconcileTurnMessage(0)).toEqual({ ok: true })
    expect(api.messages.value[0].execution).toMatchObject({ committed: false, effect: 'none' })
  })

  it('never speaks typed progress or split legacy tool markers, but speaks the full answer once', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'tool_progress', phase: 'running', text: '[正在调用工具: 搜索]' })
      onEvent({ type: 'token', text: '第一句。\n[正在' })
      onEvent({ type: 'token', text: '调用工具: 搜索]\n（正在生成 Word 文档（.docx），请稍候。）\n' })
      onEvent({ type: 'token', text: '[工具已返回结果，正在生成下一条回复…]\n第二句。' })
      onEvent({ type: 'done', result: { success: true, response: '第一句。\n第二句。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledExactlyOnceWith('第一句。\n第二句。')
  })

  it('filters legacy markers from a final-only reply before speaking', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'done', result: { success: true, response: '[正在调用工具: 搜索]\n最终答案。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledWith('最终答案。')
  })

  it('does not speak a legacy waiting hint split inside nested parentheses', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '（正在生成 Word 文档（.docx）' })
      onEvent({ type: 'token', text: '，通常需数分钟。' })
      onEvent({ type: 'token', text: '请稍候。）\n最终答案。' })
      onEvent({ type: 'done', result: { success: true, response: '最终答案。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice.mock.calls.map(call => call[0]).join('')).toBe('最终答案。')
  })

  it('speaks the remaining final answer when a legacy marker is incomplete', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '第一句。\n[正在调用工具: 搜索' })
      onEvent({ type: 'done', result: { success: true, response: '第一句。\n第二句。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledExactlyOnceWith('第一句。\n第二句。')
  })

  it('speaks the revised final answer when streamed text is replaced', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '初稿答案。' })
      expect(queueVoice).not.toHaveBeenCalled()
      onEvent({ type: 'done', result: { success: true, response: '修订后的最终答案。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledTimes(1)
    expect(queueVoice).toHaveBeenCalledWith('修订后的最终答案。')
  })

  it('does not speak partial output when the stream fails', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '未完成初稿。' })
      onEvent({ type: 'error', message: '连接失败' })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).not.toHaveBeenCalled()
  })

  it.each(['eof', 'authorization', 'failed receipt'])('does not speak a draft after %s', async outcome => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '未完成初稿。' })
      if (outcome === 'authorization') onEvent({ type: 'requires_token', token_name: 'DB_WRITE' })
      if (outcome === 'failed receipt') onEvent({ type: 'done', result: { success: false, response: '未执行' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).not.toHaveBeenCalled()
  })

  it('keeps the stream alive when buffered model activity arrives', async () => {
    vi.useFakeTimers()
    try {
      let aborted = true
      readPlannerSseResponse.mockImplementation(async (_res, onEvent, signal) => {
        await vi.advanceTimersByTimeAsync(30_000)
        onEvent({ type: 'model_activity' })
        await vi.advanceTimersByTimeAsync(20_000)
        aborted = Boolean(signal?.aborted)
        onEvent({ type: 'done', result: { success: true, response: '完成' } })
      })
      await useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
      expect(aborted).toBe(false)
    } finally { vi.useRealTimers() }
  })

  it('shows tool progress after answer text has removed the streaming shell', async () => {
    const api = useChatOrchestration({ sessionId: ref('s') })
    let visible = ''
    pushStreamingAiShell.mockImplementation(() => {
      api.messages.value.push({ role: 'ai', content: '', time: '', streamingShell: true })
      return api.messages.value.length - 1
    })
    applyPlainTextToMessageIndex.mockImplementation((index, text) => {
      api.messages.value[index].content = text
      delete api.messages.value[index].streamingShell
    })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '已开始。' })
      onEvent({ type: 'tool_progress', phase: 'running', text: '正在搜索资料' })
      const wrapper = mount(ChatMessageList, { props: {
        messages: api.messages.value, isLoading: true, isStreamingReply: true, loadingProgressText: '',
        messageHeights: new Map(), latestAiMessageIndex: api.messages.value.length - 1, playingMsgIdx: -1,
        isMessageCollapsed: () => false, canSpeakMessage: () => false,
      } })
      try { visible = wrapper.text() } finally { wrapper.unmount() }
      onEvent({ type: 'done', result: { success: true, response: '完成。' } })
    })
    await api.sendMessage('hello')
    expect(visible).toContain('正在搜索资料')
  })

  it.each(['stream', 'json'])('records only server route receipts for a %s response', async mode => {
    const route = { provider: 'xiaomi', model: 'flash', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'revision-a', route_state: 'completed' }
    streamMode.enabled = mode === 'stream'
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: '完成', route_metadata: route })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'route_metadata', route_metadata: { ...route, route_state: 'selected', route_token: 'synthetic-private-token', api_key: 'synthetic-never-render' } })
      onEvent({ type: 'done', result: { success: true, response: '完成', route_metadata: route } })
    })
    await useChatOrchestration({ sessionId: ref('route-receipt') }).sendMessage('hello')
    expect(lastChatModelRoute('route-receipt')).toEqual(route)
  })

  it('keeps the selected model unconfirmed and shows stop on the original turn', async () => {
    const selected = { provider: 'xiaomi', model: 'request-model', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'a', route_state: 'selected' }
    let finish!: () => void
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'route_metadata', route_metadata: selected })
      await new Promise<void>(resolve => { finish = resolve })
    })
    const api = useChatOrchestration({ sessionId: ref('selected-stop') })
    const pending = api.sendMessage('hello')
    await vi.waitFor(() => expect(lastChatModelRoute('selected-stop')).toEqual(selected))
    api.stopReply()
    expect(api.stoppedTurnId.value).toBe(addMessage.mock.calls[0][2].turnId)
    expect(addMessage.mock.calls.every(call => call[1] === 'user')).toBe(true)
    finish(); await pending
    expect(lastChatModelRoute('selected-stop')).toEqual(selected)
  })

  it.each(['upstream', 'timeout'])('keeps %s failure distinguishable from an actual model return', async kind => {
    const selected = { provider: 'xiaomi', model: 'request-model', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'a', route_state: 'selected' }
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'route_metadata', route_metadata: selected })
      if (kind === 'upstream') onEvent({ type: 'error', message: '上游401', route_metadata: { ...selected, route_state: 'failed' } })
      else throw new DOMException('timeout', 'AbortError')
    })
    await useChatOrchestration({ sessionId: ref('failed-receipt') }).sendMessage('hello')
    expect(lastChatModelRoute('failed-receipt')?.route_state).toBe(kind === 'upstream' ? 'failed' : 'selected')
  })

  it('retains the failed model identity on a synchronous HTTP error without treating it as a model return', async () => {
    streamMode.enabled = false
    const route = { provider: 'xiaomi', model: 'failed-model', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'a', route_state: 'failed' }
    requestChatByModeWithTimeout.mockRejectedValue({ status: 401, message: '上游授权失败', data: { detail: { route_metadata: route } } })
    await useChatOrchestration({ sessionId: ref('sync-failed-receipt') }).sendMessage('hello')
    expect(lastChatModelRoute('sync-failed-receipt')).toEqual(route)
    expect(addMessage.mock.calls.find(call => String(call[0]).includes('处理失败'))?.[2]).toMatchObject({ workflowAction: 'failed', routeMetadata: route })
  })

  it('sendMessage stream handles requires_token event', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({
        type: 'requires_token',
        token_name: 'PAYMENT_TOKEN',
        token_description: '支付授权',
      })
      onEvent({ type: 'done', result: { success: true, response: '' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('发起支付')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '\n[需要授权：支付授权]\n')
    expect(attachBusinessResultToLastAiMessage).not.toHaveBeenCalled()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('keeps the stream open while execution progress continues', async () => {
    vi.useFakeTimers()
    try {
      readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
        await vi.advanceTimersByTimeAsync(20_000)
        onEvent({ type: 'tool_progress', label: '正在执行' })
        await vi.advanceTimersByTimeAsync(20_000)
        expect(sendChatStream.mock.calls[0][1].signal.aborted).toBe(false)
        onEvent({ type: 'done', result: { success: true, response: '完成' } })
      })
      await useChatOrchestration({ sessionId: ref('s') }).sendMessage('EXPORT INVENTORY')
    } finally { vi.useRealTimers() }
  })

  it('keeps an accepted task distinguishable from failure after a stream timeout', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run_export', label: '正在处理任务' })
      throw new DOMException('timeout', 'AbortError')
    })
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('EXPORT INVENTORY')
    expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, expect.stringContaining('请到任务工作区核对结果'))
    expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
  })

  it('keeps partial text and marks an abnormal real SSE EOF as incomplete', async () => {
    const actual = await vi.importActual<typeof import('@/utils/chatSseStream')>('@/utils/chatSseStream')
    readPlannerSseResponse.mockImplementation(actual.readPlannerSseResponse)
    sendChatStream.mockResolvedValue(new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"tool_progress","run_id":"unfinished-run"}\n\ndata: {"type":"token","text":"已收到部分内容"}\n\n'))
      controller.close()
    } })))
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('查看任务进度')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, expect.stringContaining('已收到部分内容\n\n[回复未完成]'))
    expect(attachApprovalCardToLastAiMessage).not.toHaveBeenCalled()
    expect(attachBusinessResultToLastAiMessage).not.toHaveBeenCalled()
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'unfinished-run' }, '查看任务进度', expect.any(Function))
    expect(api.isLoading.value).toBe(false)
    expect(api.isStreamingReply.value).toBe(false)
  })

  it('retains a real authorization pause without reporting success or truncated transport', async () => {
    const actual = await vi.importActual<typeof import('@/utils/chatSseStream')>('@/utils/chatSseStream')
    readPlannerSseResponse.mockImplementation(actual.readPlannerSseResponse)
    sendChatStream.mockResolvedValue(new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"requires_token","token_name":"DB_WRITE","token_description":"写入授权","run_id":"waiting-run"}\n\n'))
      controller.close()
    } })))
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('等待写入授权')
    expect(continueRun).not.toHaveBeenCalled()
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '\n[需要授权：写入授权]\n')
    expect(attachApprovalCardToLastAiMessage).not.toHaveBeenCalled()
    expect(attachBusinessResultToLastAiMessage).not.toHaveBeenCalled()
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'waiting-run' }, '等待写入授权', expect.any(Function))
    expect(api.isLoading.value).toBe(false)
  })

  function approvalHost(run = true) {
    const sessionId = ref('s')
    const api = useChatOrchestration({ sessionId })
    api.messages.value = ['A', 'B'].map(id => ({ role: 'ai', content: `计划 ${id}`, time: '12:00',
      approvalCard: { id: `card-${id}`, plan_id: `plan-${id}`, ...(run ? { run_id: `run-${id}` } : {}), status: 'pending' },
    }))
    const wrapper = mount(ChatMessageList, { props: {
      messages: api.messages.value, isLoading: false, isStreamingReply: false, loadingProgressText: '',
      messageHeights: new Map(), latestAiMessageIndex: 1, playingMsgIdx: -1,
      isMessageCollapsed: () => false, canSpeakMessage: () => false,
    } })
    return { api, sessionId, wrapper, first: api.messages.value[0].approvalCard!, second: api.messages.value[1].approvalCard! }
  }

  it('a real earlier approval button targets its own run and waits for the receipt', async () => {
    let resolve!: (value: unknown) => void
    getRun.mockResolvedValue({ success: true, approval: { grant: 'grant-A' } })
    continueRun.mockReturnValue(new Promise(r => { resolve = r }))
    const test = approvalHost()
    try {
      await test.wrapper.findAll('.approval-btn--primary')[0].trigger('click')
      expect(test.wrapper.emitted('approval-confirm')).toEqual([['card-A']])
      const operation = test.api.confirmWorkflowFromCard('card-A')
      await vi.waitFor(() => expect(continueRun).toHaveBeenCalledOnce())
      expect(getRun).toHaveBeenCalledWith('run-A')
      expect(continueRun).toHaveBeenCalledWith('run-A', expect.objectContaining({ approval_grant: 'grant-A' }))
      expect(test.first.status).toBe('pending')
      expect(test.first.submitting).toBe(true)
      await test.api.confirmWorkflowFromCard('card-A')
      expect(continueRun).toHaveBeenCalledOnce()
      resolve({ success: true, data: { run_id: 'run-A', status: 'queued' } })
      await operation
      expect(test.first.status).toBe('confirmed')
      expect(test.second.status).toBe('pending')
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    } finally { test.wrapper.unmount() }
  })

  it('keeps the runtime parent on a child approval receipt for an explicit later continuation', async () => {
    getRun.mockResolvedValue({ success: true, approval: { grant: 'child-grant' } })
    continueRun.mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'queued' } })
    const test = approvalHost()
    const continuation = { runId: 'parent', status: 'waiting_approval', sessionId: 's' }
    test.api.messages.value[0].runtimeContinuation = continuation
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(continueRun).toHaveBeenCalledWith('run-A', expect.objectContaining({ approval_grant: 'child-grant' }))
      expect(addAndSaveMessage).toHaveBeenCalledWith(expect.stringContaining('任务已提交执行'), 'ai', { runtimeContinuation: continuation }, expect.objectContaining({ sessionId: 's' }))
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    } finally { test.wrapper.unmount() }
  })

  it('rejects a stale approval card that points to a runtime parent', async () => {
    const test = approvalHost()
    test.api.messages.value[0].runtimeContinuation = { runId: 'run-A', status: 'waiting_approval', sessionId: 's' }
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
      expect(test.first.error).toContain('业务子任务')
      expect(test.first.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it('failed approval remains visible and can be retried with a fresh grant', async () => {
    getRun.mockResolvedValue({ success: true, approval: { grant: 'fresh' } })
    continueRun.mockRejectedValueOnce(new Error('网络失败')).mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'queued' } })
    const test = approvalHost()
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(test.first.status).toBe('pending')
      expect(test.first.submitting).toBe(false)
      expect(test.wrapper.find('[role="alert"]').text()).toContain('网络失败')
      expect(test.wrapper.findAll('.approval-btn--primary')[0].attributes('disabled')).toBeUndefined()
      await test.api.confirmWorkflowFromCard('card-A')
      expect(getRun).toHaveBeenCalledTimes(2)
      expect(test.first.status).toBe('confirmed')
    } finally { test.wrapper.unmount() }
  })

  it('plan-only approval includes its selected plan and rejects a stale or wrong receipt', async () => {
    requestChatByModeWithTimeout.mockResolvedValueOnce({ success: false, response: '此确认卡对应的计划已失效', data: { action: 'workflow_confirmation_stale', data: { plan_id: 'plan-A' } } })
      .mockResolvedValueOnce({ success: true, response: 'wrong plan', data: { action: 'workflow_done', data: { plan_id: 'plan-B' } } })
      .mockResolvedValue({ success: true, response: '完成', data: { action: 'workflow_done', data: { plan_id: 'plan-A' } } })
    const test = approvalHost(false)
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(requestChatByModeWithTimeout).toHaveBeenCalledWith('确认', 90_000, { expectedWorkflowPlanId: 'plan-A' }, expect.objectContaining({ sessionId: 's' }))
      expect(test.first.status).toBe('pending')
      expect(test.first.error).toContain('失效')
      await test.api.confirmWorkflowFromCard('card-A')
      expect(test.first.status).toBe('pending')
      await test.api.confirmWorkflowFromCard('card-A')
      expect(test.first.status).toBe('confirmed')
      expect(test.second.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it('falls back to plan confirmation when a plan-level card has no approval grant', async () => {
    getRun.mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'waiting_user' } })
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: '完成', data: { action: 'workflow_done', data: { plan_id: 'plan-A' } } })
    const test = approvalHost()
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(getRun).toHaveBeenCalledWith('run-A')
      expect(requestChatByModeWithTimeout).toHaveBeenCalledWith('确认', 90_000, { expectedWorkflowPlanId: 'plan-A' }, expect.objectContaining({ sessionId: 's' }))
      expect(test.first.status).toBe('confirmed')
    } finally { test.wrapper.unmount() }
  })

  it('auto mode approves the created workflow request after plan confirmation', async () => {
    const { useApprovalMode } = await import('./useApprovalMode')
    const mode = useApprovalMode()
    mode.setEnabled(true)
    mode.setMode('auto')
    getRun.mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'waiting_user' } })
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: '已提交审批请求', data: { action: 'approval_pending', data: { plan_id: 'plan-A', approval_request_ids: ['req-1'] } } })
    approvalGetMyRequests.mockResolvedValue({ success: true, data: { requests: [{ id: 41, request_no: 'req-1', status: 'pending', applicant_id: 1, business_type: 'workflow_tool' }] } })
    approvalApprove.mockResolvedValue({ success: true, data: { id: 41, request_no: 'req-1', status: 'approved' } })
    const test = approvalHost()
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(approvalGetMyRequests).toHaveBeenCalledWith(1)
      expect(approvalApprove).toHaveBeenCalledWith(41, 1, expect.stringContaining('自动审批模式'))
    } finally {
      mode.setEnabled(false)
      mode.setMode('manual')
      test.wrapper.unmount()
    }
  })

  it('cancellation is bound to the clicked card and waits for cancelled status', async () => {
    cancelRun.mockResolvedValueOnce({ success: true, data: { run_id: 'run-A', status: 'running' } })
      .mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'cancelled' } })
    const test = approvalHost()
    try {
      await test.wrapper.findAll('.approval-btn--ghost')[0].trigger('click')
      expect(test.wrapper.emitted('approval-cancel')).toEqual([['card-A']])
      await test.api.cancelWorkflowFromCard('card-A')
      expect(test.first.status).toBe('pending')
      expect(test.first.error).toContain('尚未确认取消')
      await test.api.cancelWorkflowFromCard('card-A')
      expect(cancelRun).toHaveBeenLastCalledWith('run-A')
      expect(test.first.status).toBe('cancelled')
      expect(test.second.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it('does not continue after switching conversation while fetching an approval grant', async () => {
    let resolve!: (value: unknown) => void
    getRun.mockReturnValue(new Promise(r => { resolve = r }))
    const test = approvalHost()
    try {
      const operation = test.api.confirmWorkflowFromCard('card-A')
      test.sessionId.value = 'other'
      resolve({ success: true, approval: { grant: 'old-grant' } })
      await operation
      expect(continueRun).not.toHaveBeenCalled()
      expect(test.first.status).toBe('pending')
      expect(test.first.submitting).toBe(false)
    } finally { test.wrapper.unmount() }
  })

  it.each(['http', 'sse'])('surfaces %s errors, unlocks sending and permits retry', async (kind) => {
    sendChatStream.mockResolvedValue({ ok: kind !== 'http', status: 502, body: {} })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'error', message: '模型不可用' }))
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('hello')
    expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, expect.stringContaining(kind === 'http' ? '未标记为成功' : '处理失败'))
    expect(api.isLoading.value).toBe(false)
    expect(api.isStreamingReply.value).toBe(false)
    sendChatStream.mockResolvedValue({ ok: true, body: {} })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'done', result: { success: true, response: '恢复成功' } }))
    await api.sendMessage('hello')
    expect(sendChatStream).toHaveBeenCalledTimes(2)
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '恢复成功')
  })

  it.each(['pending', 'rejected'])('unlocks a real SSE iteration failure while run tracking is %s', async state => {
    syncAgentRunFromPayload.mockImplementation(() => state === 'pending' ? new Promise<void>(() => {}) : Promise.reject(new Error('tracking unavailable')))
    syncAgentRunFromPayload.mockResolvedValueOnce(undefined)
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run_iterations' })
      onEvent({ type: 'error', message: '对话达到最大迭代次数，未完成。' })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    let sendError: unknown
    const sending = api.sendMessage('先聊聊每日摘要').catch(error => { sendError = error })
    await vi.waitFor(() => {
      expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, '处理失败：对话达到最大迭代次数，未完成。')
      expect(api.isLoading.value).toBe(false)
      expect(api.isStreamingReply.value).toBe(false)
    }, { timeout: 1000 })
    await sending
    expect(sendError).toBeUndefined()
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'run_iterations' }, '先聊聊每日摘要', expect.any(Function))
  })

  it.each([false, true])('shows approval before tracking resolves and guards a later reply: %s', async laterReply => {
    let finishTracking!: () => void
    syncAgentRunFromPayload.mockImplementation(() => new Promise<void>(resolve => { finishTracking = resolve }))
    const payload = { run_id: 'approval-run', response: '等待确认', data: { action: 'approval_pending', data: { approval_request_ids: ['approval-1'] } } }
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'done', result: payload }))
    const api = useChatOrchestration({ sessionId: ref('s') })
    const sending = api.sendMessage('读取已登记应用')
    await vi.waitFor(() => {
      expect(attachApprovalCardToLastAiMessage).toHaveBeenCalledWith(payload)
      expect(attachBusinessResultToLastAiMessage).toHaveBeenCalledWith(payload)
      expect(api.isLoading.value).toBe(false)
    }, { timeout: 1000 })
    await sending
    if (laterReply) api.messages.value.push({ role: 'ai', content: '下一轮回复', time: 'later' })
    finishTracking()
    await Promise.resolve()
    expect(attachAgentRunTraceToLastAiMessage).toHaveBeenCalledTimes(laterReply ? 0 : 1)
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith(payload, '读取已登记应用', expect.any(Function))
  })

  it('retains the run id carried only by a terminal error', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'error', run_id: 'run_terminal', message: '未完成' }))
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('先聊聊每日摘要')
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'run_terminal' }, '先聊聊每日摘要', expect.any(Function))
  })

  const switchIdentity = (kind: string) => {
    if (kind === 'owner') setRuntimeTenantStorageScopeInput({ tenantId: 1, localUserId: 2 })
    else modState.activeModId = 'another-mod'
  }

  it.each(['owner', 'mod'])('discards stream callbacks and tail speech after a %s switch', async kind => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      switchIdentity(kind)
      onEvent({ type: 'token', text: 'private answer' })
      onEvent({ type: 'requires_token', token_name: 'DB_WRITE', token_description: '写入' })
      onEvent({ type: 'tool_progress', run_id: 'old-run' })
      onEvent({ type: 'done', result: { success: true, response: 'private answer' } })
    })
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
    expect(applyPlainTextToMessageIndex).not.toHaveBeenCalled()
    expect(queueVoice).not.toHaveBeenCalled()
    expect(syncAgentRunFromPayload).not.toHaveBeenCalled()
    expect(sendChatStream.mock.calls[0][1].signal.aborted).toBe(true)
  })

  it('does not start an old request after its asynchronous prehandlers switch owner', async () => {
    const sending = useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
    switchIdentity('owner')
    await sending
    expect(sendChatStream).not.toHaveBeenCalled()
  })

  it.each(['owner', 'mod', 'conversation'])('handles a detached JSON result after a %s switch', async kind => {
    streamMode.enabled = false
    const sid = ref('original')
    requestChatByModeWithTimeout.mockImplementation(async () => {
      if (kind === 'conversation') sid.value = 'new-session'
      else switchIdentity(kind)
      return { success: true, response: 'original private answer' }
    })
    await useChatOrchestration({ sessionId: sid }).sendMessage('hello')
    if (kind === 'conversation') {
      expect(saveMessage).toHaveBeenCalledWith('ai', 'original private answer', 'original')
    } else expect(saveMessage).not.toHaveBeenCalled()
    expect(addMessage).toHaveBeenCalledTimes(1)
    expect(syncAgentRunFromPayload).not.toHaveBeenCalled()
  })

  it.each(['owner', 'mod'])('does not record or save an old product query under the next %s', async kind => {
    vi.mocked(extractLikelyProductQueryKeyword).mockReturnValue('synthetic')
    searchProducts.mockImplementation(async () => {
      switchIdentity(kind)
      return { success: true, data: [{ id: 1, name: 'private result' }] }
    })
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('query synthetic')
    expect(observeTool).not.toHaveBeenCalled()
    expect(saveMessage).not.toHaveBeenCalled()
    expect(sendChatStream).not.toHaveBeenCalled()
  })

  it.each(['owner', 'mod'])('does not attach a late JSON task trace after a %s switch', async kind => {
    streamMode.enabled = false
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: 'pending' })
    syncAgentRunFromPayload.mockImplementation(async () => switchIdentity(kind))
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
    expect(attachAgentRunTraceToLastAiMessage).not.toHaveBeenCalled()
  })

  it.each(['stop', 'correct'])('fences late tokens, authorization, results and cleanup after %s', async action => {
    const callbacks: Array<(event: unknown) => void> = []
    const finishes: Array<() => void> = []
    readPlannerSseResponse.mockImplementation((_res, onEvent) => {
      callbacks.push(onEvent)
      return new Promise<void>(resolve => finishes.push(resolve))
    })
    const api = useChatOrchestration({ sessionId: ref('same-session') })
    const old = api.sendMessage('old synthetic request')
    await vi.waitFor(() => expect(callbacks).toHaveLength(1))
    const oldSignal = sendChatStream.mock.calls[0][1].signal
    let current: Promise<void> | undefined
    if (action === 'stop') api.stopReply()
    else {
      current = api.sendMessage('corrected synthetic request')
      await vi.waitFor(() => expect(callbacks).toHaveLength(2))
    }
    expect(oldSignal.aborted).toBe(true)
    expect(Boolean(api.stoppedTurnId.value)).toBe(action === 'stop')
    if (action === 'stop') expect(api.stoppedTurnId.value).toBe(addMessage.mock.calls[0][2].turnId)
    callbacks[0]({ type: 'route_metadata', route_metadata: { provider: 'old', model: 'stale', route_source: 'preference', key_source: 'user_override', config_revision: 'old' } })
    callbacks[0]({ type: 'token', text: 'late old answer' })
    callbacks[0]({ type: 'requires_token', token_name: 'DB_WRITE' })
    callbacks[0]({ type: 'done', result: { success: true, response: 'late old answer' } })
    finishes[0]()
    await old
    expect(applyPlainTextToMessageIndex).not.toHaveBeenCalled()
    expect(queueVoice).not.toHaveBeenCalled()
    expect(api.isLoading.value).toBe(action === 'correct')
    expect(lastChatModelRoute('same-session')).toBeNull()
    if (current) {
      callbacks[1]({ type: 'done', result: { success: true, response: 'correct answer' } })
      finishes[1]()
      await current
      expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, 'correct answer')
    }
    expect(api.isLoading.value).toBe(false)
  })

  it('a follow-up send supersedes the in-flight stream without a stop banner', async () => {
    const finishes: Array<() => void> = []
    readPlannerSseResponse.mockImplementation((_res, onEvent) => new Promise<void>((resolve) => {
      finishes.push(() => {
        onEvent({ type: 'done', result: { success: true, response: 'late' } })
        resolve()
      })
    }))
    const api = useChatOrchestration({ sessionId: ref('rapid') })
    const first = api.sendMessage('查今天的订单')
    await vi.waitFor(() => expect(sendChatStream).toHaveBeenCalledTimes(1))
    const second = api.sendMessage('再查库存')
    await vi.waitFor(() => expect(sendChatStream).toHaveBeenCalledTimes(2))
    expect(sendChatStream.mock.calls[0][1].signal.aborted).toBe(true)
    expect(addMessage.mock.calls.some(call => String(call[0]).includes('已停止接收'))).toBe(false)
    expect(api.isLoading.value).toBe(true)
    finishes.forEach(finish => finish())
    await first
    await second
    expect(api.isLoading.value).toBe(false)
    expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, 'late')
  })

  it('turns a silent thinking stream into a recoverable timeout', async () => {
    vi.useFakeTimers()
    try {
      readPlannerSseResponse.mockImplementation(async (_res, onEvent, signal) => {
        onEvent({ type: 'tool_progress', phase: 'started', label: '正在处理任务' })
        onEvent({ type: 'tool_progress', phase: 'accepted', label: '模型服务', text: '模型服务已接收任务，正在思考…' })
        onEvent({ type: 'token', text: '\n（仍在处理中，已等待 12 秒，请稍候…）\n', ephemeral: true })
        await vi.advanceTimersByTimeAsync(41_000)
        if (signal?.aborted) throw new DOMException('stall', 'AbortError')
      })
      const api = useChatOrchestration({ sessionId: ref('stall') })
      await api.sendMessage('今天发了多少货')
      expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, expect.stringContaining('请求超时（>40s）'))
      expect(applyPlainTextToMessageIndex.mock.calls.some(call => String(call[1]).includes('仍在处理中'))).toBe(false)
      expect(api.isLoading.value).toBe(false)
      expect(api.isStreamingReply.value).toBe(false)
      readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
        onEvent({ type: 'done', result: { success: true, response: '可以重试' } })
      })
      await api.sendMessage('今天发了多少货')
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '可以重试')
    } finally { vi.useRealTimers() }
  })

  it.each(['complete', 'deadline'])('preserves the reply budget during a silent tool execution: %s', async outcome => {
    vi.useFakeTimers()
    try {
      readPlannerSseResponse.mockImplementation(async (_res, onEvent, signal) => {
        onEvent({ type: 'tool_progress', phase: 'started', run_id: 'tool-run' })
        onEvent({ type: 'token', text: '\n[正在调用工具: Excel 导入]\n' })
        await vi.advanceTimersByTimeAsync(50_000)
        onEvent({ type: 'token', text: '仍在执行工具…', ephemeral: true })
        expect(signal?.aborted).toBe(false)
        if (outcome === 'deadline') {
          await vi.advanceTimersByTimeAsync(41_000)
          expect(signal?.aborted).toBe(true)
          throw new DOMException('deadline', 'AbortError')
        }
        onEvent({ type: 'done', result: { success: true, response: '导入完成' } })
      })
      const api = useChatOrchestration({ sessionId: ref('long-tool') })
      await api.sendMessage('导入 Excel')
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0,
        outcome === 'complete' ? '导入完成' : expect.stringContaining('任务可能仍在执行'))
      expect(api.isLoading.value).toBe(false)
      expect(api.isStreamingReply.value).toBe(false)
    } finally { vi.useRealTimers() }
  })

  it('discards a stopped non-stream response even if transport ignores abort', async () => {
    streamMode.enabled = false
    let finish!: (value: unknown) => void
    requestChatByModeWithTimeout.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const api = useChatOrchestration({ sessionId: ref('s') })
    const sending = api.sendMessage('synthetic request')
    await vi.waitFor(() => expect(requestChatByModeWithTimeout).toHaveBeenCalled())
    api.stopReply()
    finish({ success: true, response: 'late answer', requires_token: true, token_name: 'DB_WRITE' })
    await sending
    expect(addMessage.mock.calls.some(call => call[0] === 'late answer')).toBe(false)
    expect(syncAgentRunFromPayload).not.toHaveBeenCalled()
  })

  it.each(['correct', 'stop', 'session', 'return-session', 'owner', 'mod'])('fences the real local shipment helper after %s', async change => {
    streamMode.realShipment = true
    const sid = ref('original')
    const api = useChatOrchestration({ sessionId: sid })
    api.currentTask.value = { type: 'shipment_generate', payload: { params: { products: [] } } }
    const originalTask = api.currentTask.value
    let finish!: (value: unknown) => void
    previewMeta.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    previewMeta.mockResolvedValue({ success: true, data: [{ model_number: 'B002', name: 'B' }] })
    const old = api.sendMessage('再加 1桶 A001 规格10')
    await vi.waitFor(() => expect(finish).toBeTypeOf('function'))
    if (change === 'correct') await api.sendMessage('再加 1桶 B002 规格10')
    else if (change === 'stop') api.stopReply()
    else if (change.includes('session')) { sid.value = 'other'; if (change === 'return-session') sid.value = 'original' }
    else switchIdentity(change)
    finish({ success: true, data: [{ model_number: 'A001', name: 'A' }] })
    await old
    expect(originalTask.payload?.params?.products?.map(product => product.model_number)).toEqual(change === 'correct' ? ['B002'] : [])
    expect(addAndSaveMessage.mock.calls.some(call => String(call[0]).includes('A001'))).toBe(false)
    expect(sendChatStream).not.toHaveBeenCalled()
  })

})
