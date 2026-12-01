# FHD__app__application__agent_orchestrator__run_knowledge.py hunk 1

- start_line: 78
- symbol: `def remember_run_outcome_for(self, run: AgentRun) -> None:`
- ours/base/theirs lines: 8/0/0

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,8 @@
+            # Recovery observations use the original durable evidence and NeuroBus
+            # automatically. Optional memory/RAG rollout does not control them.
+            self._propose_recovery_learning(run)
+            from app.application.agent_orchestrator.plan_selection_feedback import (
+                propose_selection_learning,
+            )
+
+            propose_selection_learning(self.repository, run)
```

## base_to_theirs

```diff
```

