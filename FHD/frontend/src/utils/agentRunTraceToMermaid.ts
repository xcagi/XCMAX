/** Render only persisted PlanGraph relations; phase chronology is a separate timeline. */
import type { AgentRunTraceData } from './agentRunTraceModel'
import { shouldShowAgentRunPlanGraph } from './agentRunTraceModel'

function label(text: string): string {
  return text.replace(/&/g, '#38;').replace(/"/g, '#quot;').replace(/</g, '#60;')
    .replace(/>/g, '#62;').replace(/\n/g, ' ').replace(/\r/g, ' ').slice(0, 100)
}

const statusClass: Record<string, string> = {
  running: 'running', retrying: 'running', completed: 'success', succeeded: 'success', success: 'success',
  failed: 'failed', invalid: 'failed', waiting_user: 'waiting', waiting: 'waiting', pending: 'waiting', queued: 'waiting',
  blocked: 'blocked', skipped: 'blocked', cancelled: 'blocked', paused: 'waiting',
}

export function traceToMermaid(trace: AgentRunTraceData | null | undefined): string {
  if (!trace || !shouldShowAgentRunPlanGraph(trace) || !trace.dependency_graph) return ''
  const graph = trace.dependency_graph
  const ids = new Map(graph.nodes.map((node, index) => [node.node_id, `n${index}`]))
  const critical = new Set(graph.critical_path.nodes)
  const lines = ['flowchart TD']
  for (const node of graph.nodes) {
    const id = ids.get(node.node_id)!
    const latest = [...trace.phases].reverse().find(phase => phase.kind === 'tool' && phase.node_id === node.node_id)
    const decision = graph.decisions[node.node_id]?.state
    const state = decision === 'invalid' ? 'invalid' : latest?.status || decision || node.status
    const reason = graph.decisions[node.node_id]?.reasons[0]
    const text = `${node.label}${reason && ['waiting', 'blocked', 'invalid'].includes(state) ? ` · ${reason}` : ''}`
    lines.push(`  ${id}["${label(text)}"]`, `  class ${id} st-${statusClass[state] || 'waiting'}`)
    if (critical.has(node.node_id)) lines.push(`  class ${id} critical`)
  }
  for (const edge of graph.edges) {
    const source = ids.get(edge.source), target = ids.get(edge.target)
    if (!source || !target) continue
    const relations: Record<string, string> = { contains: '包含', condition: '条件', default: '默认' }
    const relation = relations[edge.kind] || '依赖'
    lines.push(`  ${source} ${edge.kind === 'contains' ? '-.->' : '-->'}|${relation}| ${target}`)
  }
  lines.push('  classDef st-running fill:#dbeafe,stroke:#3b82f6,color:#1e40af')
  lines.push('  classDef st-success fill:#d1fae5,stroke:#10b981,color:#065f46')
  lines.push('  classDef st-failed fill:#fee2e2,stroke:#ef4444,color:#991b1b')
  lines.push('  classDef st-waiting fill:#fef3c7,stroke:#f59e0b,color:#92400e')
  lines.push('  classDef st-blocked fill:#f3f4f6,stroke:#9ca3af,color:#4b5563')
  lines.push('  classDef critical stroke-width:3px')
  return lines.join('\n')
}
