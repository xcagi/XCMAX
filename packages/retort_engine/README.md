# Retort Engine

Retort is a blackhole-style external evolution engine.

Product clarification landing (Modstore): when strategy intent is missing or
misaligned, `retort_clarification_gate` opens blocking questions, accepts human
answers, re-assesses intent, and sweeps TTL / max-open sessions so queues never
pile up. APIs live under `/api/xcmax/strategic/council/clarifications*`.

MODstore declares this integration in its `governance` dependency extra and
loads it through `integrations.repository_packages`. Immutable releases install
the pinned checkout's package into their own venv before promotion. Source
checkouts can resolve the same local package; a missing or broken engine keeps
the existing governance gate closed. The CLI/UI remain separate author tools;
this dependency does not add them to the FHD host startup.

Install from the same repository checkout before using the CLI or governance extra:

```bash
python -m pip install -e ./FHD/packages/retort_dispatch_contracts \
  -e './packages/retort_engine[web,evolution]'
```

The shared `retort-dispatch-contracts`
0.1.0 source is supplied explicitly; it is not resolved from a public index.
This Apache-2.0 package contains only held-out evaluation contracts reused by
Retort and host dispatch. Existing SciPy (BSD-3-Clause, locked by each host)
provides calibration/statistical primitives; no second learner or task store is
installed. Release/CI install commands include both local packages.

- Main project: local folder.
- Absorption source: GitHub URL or local folder.
- Workflow: collect evidence, ask PaiBi LLM to score with the Retort prompt, clone/read the external project, generate absorption tasks, run the real `retort apply-absorption` CLI to change project code, then require another completed PaiBi LLM deep review before any score is shown.
- UI: dependency-free local blackhole interface.

Run:

```bash
PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli ui --host 127.0.0.1 --port 8790
```

Run one absorption cycle:

```bash
PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli absorb \
  --own-project packages/retort_engine \
  --github https://github.com/alibaba/open-code-review \
  --run-local-gates \
  --json

PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli self-evolve \
  --project packages/retort_engine \
  --run-local-gates
```

`absorb` is intentionally synchronous: the blackhole UI keeps running until the CLI has changed files and gates have returned. Use `--no-execute-absorption` only for dry task generation.

```bash
PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli apply-absorption \
  --payload-file packages/retort_engine/.retort/execution_requests/example.json \
  --json
```

Run a structured PR diff review from absorbed capabilities:

```bash
PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli review-diff \
  --diff-file /path/to/change.diff \
  --previous-diff-file /path/to/previous.diff \
  --json
```

When `--previous-diff-file` is supplied, Retort keeps only newly added changes for the current review and records how many old changes were skipped. This is the first executable PR loop absorbed from external code-review projects.

Run a real public PR dry-run and keep the report:

```bash
PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli review-pr \
  --url https://github.com/villesau/ai-codereviewer/pull/138 \
  --max-bytes 2000000 \
  --output packages/retort_engine/docs/retort_pr_dry_run_report.json \
  --json

PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli publish-pr-dry-run \
  --review-file packages/retort_engine/docs/retort_pr_dry_run_report.json \
  --output packages/retort_engine/docs/retort_pr_publish_dry_run.json \
  --json

PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli publish-pr-sandbox \
  --dry-run-file packages/retort_engine/docs/retort_pr_publish_dry_run.json \
  --output packages/retort_engine/docs/retort_pr_publish_sandbox.json \
  --json

PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli cross-project-replay \
  --project packages/retort_engine \
  --output packages/retort_engine/docs/retort_cross_project_replay.json \
  --json

PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli task-prioritization-report \
  --project packages/retort_engine \
  --output packages/retort_engine/docs/retort_task_prioritization_report.json \
  --json
```

Retort does not treat self-questioning as completed absorption. Local code no longer produces scores; all scores must come from a completed PaiBi LLM deep review using the Retort prompt:

```bash
PYTHONPATH=packages/retort_engine FHD/.venv/bin/python -m retort_engine.cli record-proof \
  --project packages/retort_engine \
  --branch-diff-verified \
  --employee-execution-verified \
  --post-absorption-tests-passed \
  --merge-verified \
  --external-advantage-reassessed \
  --evidence "branch diff, employee result, post-merge gates, and external reassessment"
```
