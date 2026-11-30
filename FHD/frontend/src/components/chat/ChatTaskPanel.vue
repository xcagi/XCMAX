<template>
  <div class="panel-content panel-content-task" id="taskPanel">
      <div class="task-panel-body">
        <div v-if="taskSyncState?.error" class="task-sync-status" role="status" aria-live="polite">
          <p>{{ taskSyncState.error }}</p>
          <button type="button" class="btn btn-secondary btn-sm" :disabled="taskSyncState.checking" @click="$emit('refresh-tasks')">
            {{ taskSyncState.checking ? '正在核对…' : '重新核对状态' }}
          </button>
        </div>
        <template v-if="currentTask">
          <div class="task-card" :class="{ 'excel-import-task': currentTask?.type === 'excel_import' }">
            <div class="task-header">{{ normalizeTaskDisplayText(currentTask.title) }}</div>
            <div class="task-description">{{ normalizeTaskDisplayText(currentTask.description) }}</div>
            <div v-if="currentTask?.type === 'excel_import' && !currentTask?.completed" class="excel-import-preview">
              <div class="excel-import-stats">
                <div class="stat-item">
                  <span class="stat-label">{{ $t('chat.pendingImportRecords') }}</span>
                  <span class="stat-value">{{ currentTask?.payload?.params?.record_count || 0 }} {{ $t('chat.recordUnit') }}</span>
                </div>
              </div>
              <div class="excel-import-hint" style="margin-top:var(--app-space-sm);color:var(--app-text-caption);font-size:var(--app-font-size-caption);">
                {{ $t('chat.excelImportHint') }}
              </div>
            </div>
            <div
              v-if="currentTask?.type === 'shipment_generate' && !currentTask?.completed"
              class="task-order-number-row"
            >
              <span>{{ $t('chat.orderNumber') }}</span>
              <input
                v-model="customOrderNumberModel"
                type="text"
                class="form-control form-control-sm"
                style="max-width:180px;height:28px;"
                :placeholder="$t('chat.orderNumberPlaceholder')"
              >
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="orderNumberFetching || isExecuting"
                :title="$t('chat.refetchOrderNumberTitle')"
                @click="$emit('refetch-order-number')"
              >
                {{ orderNumberFetching ? $t('chat.fetchingOrderNumber') : $t('chat.fetchOrderNumber') }}
              </button>
            </div>
            <div v-else-if="taskOrderNumber" style="margin-top:6px;color:var(--app-text-secondary);font-size:var(--app-font-size-caption);">
              {{ $t('chat.orderNumber') }}{{ taskOrderNumber }}
            </div>
            <table v-if="currentTask.items && currentTask.items.length > 0" class="data-table" style="margin-top:10px;">
              <thead>
                <tr>
                  <th v-for="(key, idx) in taskTableColumns" :key="idx">
                    {{ key }}
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(item, iIdx) in taskTableItems" :key="iIdx">
                  <td v-for="(key, vIdx) in taskTableColumns" :key="vIdx">
                    {{ item[key] }}
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-if="!currentTask.completed" class="task-actions">
              <button class="btn btn-success btn-sm" data-action="confirm-task" @click="$emit('confirm-task')" :disabled="isExecuting">
                {{ isExecuting ? $t('chat.executing') : (currentTask?.type === 'excel_import' ? $t('chat.confirmImport') : $t('chat.confirmExecute')) }}
              </button>
              <button class="btn btn-secondary btn-sm" data-action="cancel-task" @click="$emit('cancel-task')" :disabled="isExecuting">
                {{ currentTask?.type === 'excel_import' ? $t('chat.cancelImport') : $t('chat.cancel') }}
              </button>
            </div>
            <div v-else class="task-actions">
              <a
                v-if="currentTask.downloadUrl"
                class="btn btn-primary btn-sm"
                :href="currentTask.downloadUrl"
                download
                @click="$emit('shipment-download-click')"
              >
                <FileTypeIcon :name="downloadFileName" :size="14" />
                {{ $t('chat.downloadShipment') }}
              </a>
              <button
                v-if="currentTask?.type === 'shipment_generate'"
                type="button"
                class="btn btn-success btn-sm"
                data-action="start-print"
                @click="$emit('start-print')"
              >
                {{ $t('chat.startPrint') }}
              </button>
              <button
                v-if="currentTask?.type === 'excel_import' && currentTask?.completed"
                type="button"
                class="btn btn-primary btn-sm"
                data-action="view-products"
                @click="$emit('switch-view', 'products')"
              >
                {{ $t('chat.viewProducts') }}
              </button>
              <button class="btn btn-secondary btn-sm" data-action="close-task" @click="$emit('cancel-task')">{{ $t('chat.close') }}</button>
            </div>
          </div>
        </template>
        <template v-if="taskList.length">
          <div class="task-toolbar" :class="{ 'task-toolbar-below-card': !!currentTask }">
            <button class="task-clear" type="button" @click="$emit('clear-task-history')">{{ $t('chat.clearTaskHistory') }}</button>
          </div>
          <div class="task-list" data-tutorial-id="task-workspace-list">
            <div
              v-for="task in filteredTaskList"
              :key="task.id"
              class="task-list-item"
              :class="{ 'task-list-item-active': activeTaskId === task.id }"
            >
              <button
                type="button"
                class="task-list-close"
                aria-label="关闭任务"
                title="关闭任务"
                @click.stop="$emit('remove-task', task.id)"
              >
                ×
              </button>
              <div class="task-list-main-row">
                <button
                  type="button"
                  class="task-list-main"
                  :aria-expanded="expandedTaskIds.includes(task.id)"
                  @click="$emit('select-task', task)"
                >
                  <span
                    class="task-dot"
                    :class="`status-${workflowTaskDotStatusClass(task)}`"
                    :title="normalizeTaskDisplayText(workflowTaskDotTitle(task))"
                  />
                  <span class="task-list-title">{{ normalizeTaskDisplayText(task.title) }}</span>
                  <span class="task-list-time">{{ formatTaskTime(task.updatedAt) }}</span>
                </button>
              </div>
              <div v-if="expandedTaskIds.includes(task.id)" class="task-list-detail">
                <div v-if="task.summary" class="task-summary">{{ normalizeTaskDisplayText(task.summary) }}</div>
                <div v-if="task.error" class="task-error">{{ normalizeTaskDisplayText(task.error) }}</div>
                <AgentTaskRuntimePanel v-if="task.type === 'agent_task'" :task="task" />
                <div
                  v-if="task.type !== 'workflow_employee' && task.type !== 'agent_task'"
                  class="task-actions"
                >
                  <button
                    v-if="task.type === 'shipment_audit_hint'"
                    type="button"
                    class="btn btn-primary btn-sm"
                    @click="$emit('open-shipment-records')"
                  >{{ $t('chat.openShipmentRecords') }}</button>
                  <button class="btn btn-secondary btn-sm" @click="$emit('jump-to-task-message', task)">{{ $t('chat.jumpToMessage') }}</button>
                </div>
              </div>
            </div>
          </div>
        </template>
        <template v-if="!currentTask && !taskList.length && latestAssistantPush">
          <div class="task-card">
            <div class="task-header">{{ $t('chat.assistantPush') }}</div>
            <div style="display:flex;align-items:center;gap:8px;margin-top:8px;">
              <span style="font-size:18px;">🤖</span>
              <span style="font-size:13px;color:var(--app-text-strong);">{{ latestAssistantPush.title || $t('chat.newMessage') }}</span>
            </div>
            <div style="margin-top:var(--app-space-sm);color:var(--app-text-muted);font-size:13px;">
              {{ latestAssistantPush.description || $t('chat.assistantPushHint') }}
            </div>
            <div class="task-actions">
              <button class="btn btn-primary btn-sm" @click="$emit('copy-assistant-push')">
                {{ pushCopied ? $t('chat.pushCopied') : $t('chat.copyPush') }}
              </button>
              <button class="btn btn-secondary btn-sm" @click="$emit('open-assistant-float')">{{ $t('chat.openAssistantFloat') }}</button>
            </div>
          </div>
        </template>
        <div v-else-if="!currentTask && !taskList.length" class="empty-state">{{ $t('chat.noActiveTasks') }}</div>
      </div>
    </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { TaskControlState, TaskSyncState } from '@/composables/useAgentTaskWorkspace'
import type { ShipmentTask } from '@/composables/useShipmentTask'
import type { TaskFilter, TaskItem } from '@/composables/useChatPersistence'
import AgentTaskRuntimePanel from './AgentTaskRuntimePanel.vue'
import FileTypeIcon from '@/components/common/FileTypeIcon.vue'
import { normalizeTaskDisplayText } from '@/utils/chatTaskLabels'
useI18n()
const props = defineProps<{
  currentTask: ShipmentTask | null
  taskControlStates?: Record<string, TaskControlState>
  taskSyncState?: TaskSyncState
  taskList: TaskItem[]
  filteredTaskList: TaskItem[]
  activeTaskId: string; expandedTaskIds: string[]
  taskFilter: TaskFilter
  latestAssistantPush: { title: string; description: string } | null
  pushCopied: boolean
  orderNumberFetching: boolean
  isExecuting: boolean
  taskTableColumns: string[]
  taskTableItems: Array<Record<string, unknown>>
  taskOrderNumber: string
  formatTaskTime: (ts: number) => string
  formatTaskSourceLabel: (source: string) => string
  workflowTaskDotStatusClass: (task: TaskItem) => string
  workflowTaskDotTitle: (task: TaskItem) => string
}>()
/** 下载链接只用来判断文件类型，展示层仍用按钮文案。 */
const downloadFileName = computed(() => {
  const url = String(props.currentTask?.downloadUrl || '')
  const path = url.split(/[?#]/)[0]
  const name = path.split('/').pop() || ''
  try { return decodeURIComponent(name) } catch { return name }
})
const emit = defineEmits<{
  'refresh-tasks': []
  'confirm-task': []
  'cancel-task': []
  'refetch-order-number': []
  'set-custom-order-number': [value: string]
  'shipment-download-click': []
  'start-print': []
  'switch-view': [view: string]
  'set-task-filter': [filter: TaskFilter]
  'clear-task-history': []
  'remove-task': [id: string]
  'toggle-task-expanded': [id: string]
  'select-task': [task: TaskItem]
  'open-shipment-records': []
  'jump-to-task-message': [task: TaskItem]
  'retry-task': [id: string]
  'pause-task': [id: string]; 'resume-task': [id: string]
  'approve-task': [id: string]
  'cancel-task-by-id': [id: string]
  'copy-assistant-push': []
  'open-assistant-float': []
}>()
const customOrderNumberModel = computed({
  get: () => props.currentTask?.customOrderNumber ?? '',
  set: (value: string) => emit('set-custom-order-number', value),
})
</script>
<style scoped src="./ChatTaskPanel.css"></style>
