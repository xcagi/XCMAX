# FHD__app__application__agent_runtime__instructions.py hunk 1

- start_line: 69
- symbol: `def goal_instructions(system_prompt: str) -> str:`
- ours/base/theirs lines: 5/0/0

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,5 @@
+        "登记完成后重新读取 task_recovery_context，按 selection.candidate_schema 提交 evaluate_task_plans；"
+        "仅引用原已登记候选的同一 ID、完整替代图和 schema 摘要，预测必须说明不确定性。"
+        "独立审查先冻结原始义务，再由宿主核对约束、重算评分及求解；不能自报赢家或改权重。"
+        "取得可行 selection_id 后，以该标识和原 attempt_id 调用 revise_task_plan，"
+        "宿主从原 SQL 取出选中方案；无解或未知时保留原任务、补充证据，不换调用标识绕过。"
```

## base_to_theirs

```diff
```

