/**
 * 工具/动作的人类可读标签。
 *
 * 与 AgentRunTrace 共用，避免两套渲染各写一份映射后逐渐漂移。
 */
/** 运行时 MCP 工具精确映射，优先于正则，避免 execute_action 等被 /exec/ 误判为“终端”。 */
const EXACT_TOOL_LABELS: Record<string, string> = {
  capability_search: '能力搜索',
  capability_describe: '能力查询',
  execute_action: '执行动作',
  execute_employee: '执行员工',
  execute_excel_read: '读取表格',
  execute_excel_structure: '分析表格结构',
  task_evidence: '任务证据',
  request_input: '请求补充',
  shipment_orders: '发货单',
  shipment_records: '发货记录',
  sales_orders: '销售订单',
  purchase_orders: '采购订单',
  employees: '员工',
  suppliers: '供应商',
  inventory: '库存',
  knowledge: '知识库',
  finance: '财务',
  conversation_history: '会话记录',
  sales: '销售',
  purchase: '采购',
  reports: '报表',
  business_db: '业务数据库',
  business_event: '业务事件',
  employee: '员工执行',
  dataset_rag: '知识数据',
  memory_v2: '对话记忆',
  enterprise_cognition: '企业认知',
  xcmax: '企业能力',
}

const TOOL_LABELS: Array<[RegExp, string]> = [
  [/elt|导入/i, '数据对接'],
  [/business[_-]?db|database|sql/i, '业务数据库'],
  [/browser|web/i, '浏览器'],
  [/search/i, '搜索'],
  [/shell|terminal|command|exec/i, '终端'],
  [/customer/i, '客户资料'],
  [/file|document|word|pdf/i, '文档'],
  [/excel|sheet/i, '表格'],
  [/mail|message|wechat|wecom/i, '消息'],
  [/approval|approve/i, '审批中心'],
  [/product|material|inventory/i, '业务资料'],
]

const ACTION_LABELS: Record<string, string> = {
  describe: '查询',
  structure: '解析结构',
  capability_search: '能力搜索',
  capability_describe: '能力查询',
  execute_action: '执行动作',
  execute_employee: '执行员工',
  task_evidence: '任务证据',
  request_input: '请求补充',
  write: '写入',
  create: '创建',
  update: '更新',
  delete: '删除',
  query: '查询',
  list: '读取列表',
  search: '搜索',
  read: '读取',
  import: '导入',
  export: '导出',
  execute: '执行',
  send: '发送',
  approve: '审批',
}

export function toolDisplayName(toolId: string): string {
  const raw = String(toolId || '').trim()
  const exact = EXACT_TOOL_LABELS[raw.toLowerCase()]
  if (exact) return exact
  const match = TOOL_LABELS.find(([pattern]) => pattern.test(raw))
  return match?.[1] || raw.replace(/[_-]+/g, ' ') || '工具'
}

export function actionDisplayName(action: string): string {
  const raw = String(action || '').trim().toLowerCase()
  return ACTION_LABELS[raw] || raw.replace(/[_-]+/g, ' ') || '执行'
}

export function toolIconClass(toolId: string, action = ''): string {
  const raw = `${toolId} ${action}`
  if (/business[_-]?db|database|sql|customer|product|material|inventory/i.test(raw)) return 'fa-database'
  if (/browser|web/i.test(raw)) return 'fa-globe'
  if (/search|query|find/i.test(raw)) return 'fa-search'
  if (/shell|terminal|command|exec|code/i.test(raw)) return 'fa-terminal'
  if (/excel|sheet|table/i.test(raw)) return 'fa-table'
  if (/file|document|word|pdf/i.test(raw)) return 'fa-file-text-o'
  if (/mail|message|wechat|wecom|send/i.test(raw)) return 'fa-envelope-o'
  if (/approval|approve/i.test(raw)) return 'fa-check-square-o'
  if (/upload|import/i.test(raw)) return 'fa-upload'
  return 'fa-wrench'
}
