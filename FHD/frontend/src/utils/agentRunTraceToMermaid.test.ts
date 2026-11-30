import { describe, expect, it } from 'vitest'
import { traceToMermaid } from './agentRunTraceToMermaid'
import { buildAgentRunTraceFromEvents, type AgentRunTraceData } from './agentRunTraceModel'

function graph(overrides: Record<string, unknown> = {}) {
  return { plan_id: 'p', revision: 1, sequence: 1,
    nodes: ['a', 'b', 'c'].map(node_id => ({ node_id, label: `任务 ${node_id}`, status: 'pending', join: 'all_success' })),
    edges: [{ source: 'a', target: 'c', kind: 'dependency' }, { source: 'b', target: 'c', kind: 'dependency' }],
    decisions: {}, critical_path: { nodes: ['a', 'c'], uncertainty: 'unknown' }, ...overrides }
}
function trace(value = graph()): AgentRunTraceData {
  return buildAgentRunTraceFromEvents([{ event_id: 'graph1', run_id: 'r', event_type: 'workflow.dependencies', data: value }], 'r')
}

describe('traceToMermaid: persisted dependency graph', () => {
  it('does not invent dependency arrows from chronology', () => {
    const phases = ['a', 'b'].map((node_id, i) => ({ event_id: `e${i}`, run_id: 'r', event_type: 'tool.started', data: { node_id, tool_id: 'read', action: 'get' } }))
    expect(traceToMermaid(buildAgentRunTraceFromEvents(phases, 'r'))).toBe('')
    expect(traceToMermaid(null)).toBe('')
    expect(traceToMermaid(undefined)).toBe('')
  })
  it('shows a pending graph before the first tool call', () => {
    const source = traceToMermaid(trace())
    expect(source).toContain('flowchart TD')
    expect(source).toContain('n0["任务 a"]')
    expect(source).toContain('n0 -->|依赖| n2')
    expect(source).toContain('n1 -->|依赖| n2')
    expect(source).not.toContain('n0 -->|依赖| n1')
  })
  it('shows explicit condition and containment relations separately', () => {
    const source = traceToMermaid(trace(graph({ edges: [
      { source: 'a', target: 'b', kind: 'condition' }, { source: 'a', target: 'c', kind: 'contains' },
    ] })))
    expect(source).toContain('n0 -->|条件| n1')
    expect(source).toContain('n0 -.->|包含| n2')
  })
  it('shows the original blocker and critical-path emphasis', () => {
    const source = traceToMermaid(trace(graph({ decisions: { c: { state: 'waiting', reasons: ['等待验收回执'] } } })))
    expect(source).toContain('等待验收回执')
    expect(source).toContain('class n0 critical')
    expect(source).toContain('class n2 st-waiting')
    for (const status of ['running', 'success', 'failed', 'waiting', 'blocked']) expect(source).toContain(`classDef st-${status}`)
  })
  it('keeps a newly invalidated business fact visible after its earlier successful execution', () => {
    const value = trace(graph({ decisions: { a: { state: 'invalid', reasons: ['原业务事实失效'] } } }))
    value.phases.push({ kind: 'tool', status: 'success', node_id: 'a', tool_id: 'db', action: 'read',
      started_event_id: 'old', title: 'old success', observations: [], waiting_approval: false, retries: 0, repair_history: [] })
    const source = traceToMermaid(value)
    expect(source).toContain('class n0 st-failed')
    expect(source).toContain('原业务事实失效')
  })
  it('escapes hostile labels and never uses external IDs as Mermaid code', () => {
    const value = graph()
    value.nodes[0].label = '"] --> bad[<script>'
    value.nodes[0].node_id = 'id;click bad'
    value.edges[0].source = 'id;click bad'
    const source = traceToMermaid(trace(value))
    expect(source).toContain('#quot;')
    expect(source).not.toContain('<script>')
    expect(source).not.toContain('id;click bad')
    expect(source).toContain('n0 -->|依赖| n2')
  })
  it('rejects foreign node references and duplicate node identities', () => {
    expect(trace(graph({ edges: [{ source: 'foreign', target: 'a', kind: 'dependency' }] })).dependency_graph).toBeUndefined()
    const value = graph(); value.nodes[1].node_id = 'a'
    expect(trace(value).dependency_graph).toBeUndefined()
  })
  it('ignores delayed older graph versions and duplicate events', () => {
    const events = [graph({ revision: 2, sequence: 5 }), graph({ revision: 1, sequence: 9 }), graph({ revision: 2, sequence: 4 })]
      .map((data, index) => ({ event_id: `e${index}`, run_id: 'r', event_type: 'workflow.dependencies', data }))
    const result = buildAgentRunTraceFromEvents([...events, events[0]], 'r')
    expect(result.dependency_graph?.revision).toBe(2)
    expect(result.dependency_graph?.sequence).toBe(5)
  })
  it('uses live tool observations for current node status', () => {
    const result = buildAgentRunTraceFromEvents([
      { event_id: 'g', run_id: 'r', event_type: 'workflow.dependencies', data: graph() },
      { event_id: 's', run_id: 'r', event_type: 'tool.started', data: { node_id: 'a', tool_id: 'read' } },
      { event_id: 'f', run_id: 'r', event_type: 'tool.failed', data: { node_id: 'a', error: 'failed' } },
    ], 'r')
    expect(traceToMermaid(result)).toContain('class n0 st-failed')
  })
})
