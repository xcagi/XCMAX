import dagre from '@dagrejs/dagre'
import { Position, type Node, type Edge } from '@vue-flow/core'
import type { DependencyGraphView } from '@/utils/agentRunTraceModel'
import type { AgentRunStep } from '@/api/agentRuns'
import { taskStatusLabel } from '@/utils/taskWorkspacePresentation'

/** Layout is delegated to Dagre; topology and states come only from persisted steps. */
export function executionGraph(originalSteps: AgentRunStep[], dependency?: DependencyGraphView): { nodes: Node<{ step: AgentRunStep }>[]; edges: Edge[] } {
  const steps: AgentRunStep[] = dependency ? dependency.nodes.map(node => {
    const current = originalSteps.find(step => (step.node_id || step.step_id) === node.node_id)
    const decision = dependency.decisions[node.node_id]
    return { ...current, step_id: current?.step_id || node.node_id, node_id: node.node_id,
      tool_id: current?.tool_id || '', action: current?.action || '', description: node.label,
      status: decision?.state === 'invalid' ? 'failed' : current?.status || node.status,
      error: decision?.reasons.join('；') || current?.error }
  }) : originalSteps
  const critical = new Set(dependency?.critical_path.nodes || [])
  const layout = new dagre.graphlib.Graph()
  layout.setGraph({ rankdir: 'LR', nodesep: 40, ranksep: 70 })
  layout.setDefaultEdgeLabel(() => ({}))
  const ids = new Set(steps.map((s) => s.node_id || s.step_id))
  const edges: Edge[] = []
  for (const step of steps) layout.setNode(step.node_id || step.step_id, { width: 252, height: 100 })
  const relations = dependency?.edges || steps.flatMap(step => [...new Set(step.depends_on || [])].map(source => ({
    source, target: step.node_id || step.step_id, kind: 'dependency',
  })))
  for (const relation of relations) {
    const { source, target, kind } = relation
    if (!ids.has(source) || !ids.has(target) || source === target) continue
    layout.setEdge(source, target)
    edges.push({ id: `${source}:${target}:${kind}`, source, target, type: 'smoothstep', markerEnd: 'arrowclosed',
      label: ({ contains: '包含', condition: '条件', default: '默认' } as Record<string, string>)[kind],
      style: kind === 'contains' ? { strokeDasharray: '5 4' } : undefined,
      animated: steps.find(step => (step.node_id || step.step_id) === target)?.status === 'running',
    })
  }
  dagre.layout(layout)
  return {
    nodes: steps.map((step) => {
      const id = step.node_id || step.step_id
      const point = layout.node(id) || { x: 126, y: 50 }
      const title = step.description || `${step.tool_id}.${step.action}`
      const color =
        (
          { completed: '#22a06b', failed: '#dc4545', running: '#5268e5', waiting_user: '#d59a23', blocked: '#d59a23' } as Record<
            string,
            string
          >
        )[step.status || ''] || '#cbd5e1'
      return {
        id,
        type: 'default',
        position: { x: point.x - 126, y: point.y - 50 },
        sourcePosition: Position.Right,
        targetPosition: Position.Left,
        label: `${title.length > 42 ? `${title.slice(0, 42)}…` : title}\n${taskStatusLabel(step.status)}`,
        style: { borderColor: color, borderWidth: critical.has(id) ? '3px' : '1px' },
        data: { step },
      }
    }),
    edges,
  }
}
