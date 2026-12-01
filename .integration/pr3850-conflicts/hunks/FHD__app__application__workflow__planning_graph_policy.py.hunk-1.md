# FHD__app__application__workflow__planning_graph_policy.py hunk 1

- start_line: 141
- symbol: `def effective_execution_policy(`
- ours/base/theirs lines: 2/0/8

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,2 @@
+        from app.application.agent_orchestrator.verification_workbook import trusted_workbook_reader
+
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,8 @@
+        from app.application.agent_orchestrator.verification_development import (
+            development_execution_policy,
+        )
+        from app.application.agent_orchestrator.verification_workbook import trusted_workbook_reader
+
+        development = development_execution_policy(params)
+        if development is not None:
+            return normalize_workflow_risk(development[0], default="high"), development[1]
```

