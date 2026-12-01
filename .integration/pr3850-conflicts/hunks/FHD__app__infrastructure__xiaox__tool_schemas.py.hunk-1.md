# FHD__app__infrastructure__xiaox__tool_schemas.py hunk 1

- start_line: 194
- symbol: `def mcp_tool_definitions(`
- ours/base/theirs lines: 27/0/15

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,27 @@
+            "evaluate_task_plans",
+            "独立评估原 propose_task_strategies 已登记候选的同一 ID、修订和 schema。"
+            "登记后重新读取 task_recovery_context.selection 中的 context_digest；"
+            "模型不得指定宿主权重或赢家。只读预演不执行业务动作，返回 selection_id 不代表已执行。",
+            {
+                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
+                "candidate_set": {"type": "object"},
+            },
+            ["call_id", "candidate_set"],
+        ),
+        (
+            "revise_task_plan",
+            "在原任务上提交局部替代子图。必须先读取 task_recovery_context 和当前能力契约；"
+            "未知副作用须先对账，权限、审批、预算和目标保持原约束。提交成功不代表业务完成。",
+            {
+                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
+                "attempt_id": {"type": "string", "minLength": 1, "maxLength": 160},
+                "selection_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
+                "strategy_candidate_id": {"type": "string", "minLength": 1, "maxLength": 80},
+                "selection_reason": {"type": "string", "minLength": 1, "maxLength": 4000},
+                "revision": {"type": "object"},
+                "schema_digests": {
+                    "type": "object",
+                    "additionalProperties": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
+                },
+            },
+            ["call_id", "attempt_id"],
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,15 @@
+            "revise_task_plan",
+            "在原任务上提交局部替代子图。必须先读取 task_recovery_context 和当前能力契约；"
+            "未知副作用须先对账，权限、审批、预算和目标保持原约束。提交成功不代表业务完成。",
+            {
+                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
+                "attempt_id": {"type": "string", "minLength": 1, "maxLength": 160},
+                "strategy_candidate_id": {"type": "string", "minLength": 1, "maxLength": 80},
+                "selection_reason": {"type": "string", "minLength": 1, "maxLength": 4000},
+                "revision": {"type": "object"},
+                "schema_digests": {
+                    "type": "object",
+                    "additionalProperties": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
+                },
+            },
+            ["call_id", "attempt_id", "revision", "schema_digests"],
```

