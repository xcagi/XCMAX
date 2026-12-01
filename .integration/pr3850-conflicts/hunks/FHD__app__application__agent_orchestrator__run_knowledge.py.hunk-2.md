# FHD__app__application__agent_orchestrator__run_knowledge.py hunk 2

- start_line: 147
- symbol: `def _propose_recovery_learning(self, run: AgentRun) -> None:`
- ours/base/theirs lines: 44/0/68

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,44 @@
+        """Queue evidence on existing NeuroBus; model training/release stay gated."""
+        from app.application.agent_orchestrator.redecomposition import (
+            RedecompositionBlocked,
+            recovery_learning_candidate,
+        )
+
+        try:
+            committed = self.repository.get(run.run_id)
+            if committed is None or committed.user_id != run.user_id:
+                raise RedecompositionBlocked(
+                    "recovery_source_uncommitted", "恢复来源不属于原 SQL 任务"
+                )
+            candidate = recovery_learning_candidate(committed)
+        except RedecompositionBlocked as exc:
+            run.metadata["recovery_learning"] = {
+                "acceptance": "BLOCKED",
+                "blocked_reason": exc.code,
+                "automatically_applied": False,
+            }
+            return
+        if not candidate:
+            return
+        previous = run.metadata.get("recovery_learning") or {}
+        if previous.get("candidate_id") == candidate["candidate_id"] and previous.get("queued"):
+            return
+        from app.mod_sdk.neuro_bus_runtime import publish_neuro_event_runtime
+
+        try:
+            queued = publish_neuro_event_runtime(
+                "evolution.reflect",
+                {
+                    "action": "propose",
+                    "target": "prompt_template",
+                    "critique": "原 SQL 局部恢复结果需要独立留出复验，尚未证明策略改进",
+                    "proposal": candidate,
+                    "evidence": candidate["source"],
+                },
+                "ai_service",
+            )
+        except RECOVERABLE_ERRORS:
+            queued = False
+            logger.debug("recovery candidate observation remains pending", exc_info=True)
+        # A queue ACK proves candidate intake only; never training or promotion.
+        run.metadata["recovery_learning"] = {
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,68 @@
+        """Observe original evidence and queue the existing NeuroBus proposal."""
+        from app.application.agent_orchestrator.recovery_learning import (
+            observe_recovery_learning,
+        )
+        from app.application.agent_orchestrator.redecomposition import (
+            RedecompositionBlocked,
+            recovery_learning_candidate,
+        )
+        from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository
+
+        try:
+            committed = self.repository.get(run.run_id)
+            if committed is None or committed.user_id != run.user_id:
+                raise RedecompositionBlocked(
+                    "recovery_source_uncommitted", "恢复来源不属于原 SQL 任务"
+                )
+            # A claimed worker may save only its own run. Cross-task advice is
+            # reconciled by the existing dispatcher after it settles this claim.
+            if not isinstance(self.repository, ClaimedRunRepository):
+                observe_recovery_learning(self.repository, committed)
+            committed = self.repository.get(run.run_id)
+            if committed is None:
+                return
+            # The observer's original SQL CAS may have appended qualification or
+            # withdrawal. A later memory save must preserve that durable winner.
+            run.metadata["recovery_learning"] = {
+                **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
+                **copy.deepcopy(committed.metadata.get("recovery_learning") or {}),
+            }
+            committed_ids = {event.event_id for event in committed.events}
+            run.events = [
+                *copy.deepcopy(committed.events),
+                *(event for event in run.events if event.event_id not in committed_ids),
+            ]
+            candidate = recovery_learning_candidate(committed)
+        except RedecompositionBlocked as exc:
+            run.metadata["recovery_learning"] = {
+                **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
+                "acceptance": "BLOCKED",
+                "blocked_reason": exc.code,
+                "automatically_applied": False,
+            }
+            return
+        if not candidate:
+            return
+        previous = run.metadata.get("recovery_learning") or {}
+        if previous.get("candidate_id") == candidate["candidate_id"] and previous.get("queued"):
+            return
+        from app.mod_sdk.neuro_bus_runtime import publish_neuro_event_runtime
+
+        try:
+            queued = publish_neuro_event_runtime(
+                "evolution.reflect",
+                {
+                    "action": "propose",
+                    "target": "prompt_template",
+                    "critique": "原 SQL 局部恢复结果需要独立留出复验，尚未证明策略改进",
+                    "proposal": candidate,
+                    "evidence": candidate["source"],
+                },
+                "ai_service",
+            )
+        except RECOVERABLE_ERRORS:
+            queued = False
+            logger.debug("recovery candidate observation remains pending", exc_info=True)
+        # A queue ACK proves candidate intake only; never training or promotion.
+        run.metadata["recovery_learning"] = {
+            **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
```

