## Imported Claude Cowork project instructions

## Product mainline and delivery

`origin/main` is the shared product baseline. For product implementation and delivery requests:

Customer customization belongs in versioned Mods with account-scoped entitlement and data ownership. All customers use the shared host built from `main`; do not maintain customer-specific host branches or installers containing a divergent product runtime. A short-lived review branch is not a customer delivery channel. Verify that a shared host update preserves and can update the customer's authorized Mods.

1. Before editing, inspect the current checkout, active worktrees, and relevant prior feature commits. Preserve existing work. If a user says an earlier feature disappeared, trace its commit and actual mainline inclusion instead of reimplementing an older design.
2. Use one integration PR for the active product delivery. Track required historical changes as included, adapted with a replacement commit, or explicitly outstanding. Do not merge unrelated dependency upgrades or other agents' unfinished work merely to unify branches.
3. Passing local tests or building a branch candidate is intermediate progress. Complete the required checks and merge the authorized product change into `main` before describing it as integrated or delivered. Never bypass branch protection. If a check or external dependency prevents merging, report the exact pending condition and keep the work identifiable.
4. Build the delivery artifact from an exact commit already present on `origin/main`. Verify the artifact's `build-info`, running backend identity, and visible UI against that same commit. Label branch builds as acceptance candidates; do not substitute them for the installed or published product.
5. Before handoff, report the integration PR, mainline commit, tested artifact or installed identity, and any remaining mismatch. Preserve active worktrees and uncommitted changes when refreshing the local checkout.

Read-only reviews, design proposals, and requests explicitly limited to a draft do not require merging or releasing.

## Shared engineering state

All agents must read the [product charter](specs/product-lines-3-plus-2.md) and follow the single [shared engineering state and PR lifecycle contract](docs/CI_SSOT.md#共享工程状态与-pr-生命周期) when starting or resuming work, editing, committing, publishing, integrating or closing work.

## AI-first recognition (2026-11-15)

Excel/table ingestion and file-type or field-semantics judgement are AI-first: the model infers structure, column meaning and destination, and the data lands in a schema-flexible store. Do not propose a new hardcoded target table, keyword whitelist or per-file adapter as the primary path; that answer was explicitly rejected. Deterministic code is limited to guardrails (tenant isolation, dedupe fingerprints, transactions/rollback, value parsing) and to fallback when no model is available. Existing rule lanes stay as fallback only. A template-library record that holds no business data is not a completed import.

## 故障排查先定位并修复根因

故障排查先复现原场景，核对实际运行版本、日志和请求链路，找到第一个失败环节。区分已证实的根因、后续症状和待验证的推断。用户只要求排查或询问解决方法时，先报告证据和修复点。

修复针对现有链路中已证实的原因，并用原场景验证该环节恢复。禁止为了让界面看起来正常而更换组件、绕开原流程、增加兜底或吞掉错误。已有兜底生效只说明业务还能继续，不能作为原链路修复的证据。成熟组件复用规则不改变这个顺序。

## Mature component reuse (2026-11-17 user rule)

For any component, capability or interaction that needs to be built, migrate a mature and maintained open-source implementation instead of writing it from scratch: identify the reference repository first, pin the version, record the selection and license in the project README, and keep only thin product-side glue (tenant isolation, permissions, styling, control plane) in our own code. Self-development is acceptable only when no mature implementation covers the need, and that reason must be stated in the PR. This covers chat UI/streaming, document preview, settings and panel layouts, ingestion/parsing, workflow orchestration and similar building blocks. Every such change is then delivered closed-loop: commit, CI green, merge to `main`, deploy, and verify the running product against that commit.

Version/release/download/client-update changes must follow `FHD/docs/architecture/PRODUCT_VERSION_SSOT.md`: edit the existing `FHD/config/download_release.json` catalog, regenerate derived views, and run `ssot_cli.py check version product-lines`. Count evolution records, not tags or version suffixes; preserve historical acceptance and each platform/channel artifact identity. Server/site deploys must never promote desktop candidates or replace their source SHA. Record unresolved evidence instead of inventing publication status.

## 合入顺序与快车道（2026-10-19 03:37 用户定）

超级员工可以评审主序列和快车道候选 PR，并记录代码、架构和 CI 的评审结论。

主序列 PR 按终极员工排定的顺序串行合入。快车道：小修复类 PR 可不进主序列串行合入，可优先于主序列其他 PR 合入。条件（全部满足）：

1. CI 全绿；
2. 与最新 `main` 无冲突或冲突已解；
3. 变更范围限于修复、净变更小，只动修复逻辑，不引入新模块/新车道/新接口，不触发架构方向判断。

快车道 PR 合入后同样走安全扫描 + 配对校验 + 部署流程；由终极员工（Grok Bot / Dot）判定是否符合快车道，超级员工不得自行认定或合入。叠在架构改造 PR 上、离不开其新代码的修复不算快车道。其余规则不变：CI 全绿才合、不强推、hotfix 专项规则照旧。CI 与发布链路见 [docs/CI_SSOT.md](docs/CI_SSOT.md#branch-protectionmain)。

## Audit standards

For a new XCMAX capability, maturity, or competitive audit, read
`FHD/config/audit_benchmark_ssot.json` and its generated reading view
`FHD/docs/AUDIT_BENCHMARK_SSOT.md` before assigning scores. Use all 18 domains,
three commercial references per domain for the 90-point anchor, and the selected
open-source reference for the 60-point qualification anchor. Apply the catalog's
scope mappings, evidence requirements, unknown-state rules, and version policy.

The catalog is the sole maintained source for this standard; generate the reading
view with `python scripts/dev/audit_benchmark_ssot.py generate` from `FHD/`.
Run `python scripts/dev/ssot_cli.py check audit-benchmark` after changes.
Catalog validation does not mean the product passed an audit. Keep historical
reports immutable: the old 73.3 and 77.1 internal-review scores cannot be converted
into the new external-anchor scale without a new evidence-backed assessment.

## Documentation and net-deletion governance

Documentation is a liability once it drifts. Keep a small set of living
documents; everything else is archived out of the workspace, not retained as a
second stale copy inside it.

1. Living documents only. Every maintained document is registered in the SSOT
   (`FHD/config/ssot.yaml` and `FHD/docs/SSOT_INDEX.md`). Historical snapshots and
   untracked drafts are not a source of truth, and cross-links inside a dead tree
   do not make a document living. When a document is superseded, archive it out of
   the workspace (see `ARCHIVE_POINTER.md`) instead of leaving a duplicate.
2. Every iteration must delete more than it adds. A change is not complete until
   it shows a net reduction in maintained lines (code and docs combined). The
   ratchet baseline is `FHD/metrics/line_baseline.json`, enforced by
   `python scripts/dev/check_net_deletion.py` (SSOT domain `net-deletion`, run by
   the blocking `ssot-drift-gate` job). Net-deleting lowers the baseline with
   `--update`; raising it requires `--update --force --reason <why>`.
3. Use AI to review, delete, and reconcile, not to generate more prose. Prefer
   audits, deduplication, and reconciliation against the SSOT over producing new
   documents. A new document must justify why an existing one cannot be updated.

## Pre-push self-check

Before any `git push` or PR (Para/devfleet fix agents included), commit, then run
`python scripts/dev/push_preflight.py --fix` from `FHD/` until it passes. It runs
the CI changelog, capability-center and net-deletion gates in about 20 seconds.
Commit any capability pages it regenerates. If it reports a net increase, raise the
baseline with `check_net_deletion.py --update --force --reason` and explain why in
the PR body. Never raise the baseline without a new reason.

## Mandatory end-of-task cleanup

Before reporting a task complete:

1. Run `python3 scripts/dev/clean_agent_workspace.py` from the repository root.
2. Remove only temporary files, directories, and worktrees created by the current task after verifying they are no longer in use.
3. Preserve every pre-existing dirty change, active worktree, runtime data file, secret, and durable artifact. Never use `git clean -fdx`, broad recursive deletion, or `git add -A` as cleanup.
4. For large generated artifacts that may still be useful, move them to a recoverable archive and verify the copy before removing the source.
5. Include the cleanup result and remaining disk-space status in the final handoff. If cleanup cannot be completed safely, report the exact retained path and reason instead of silently leaving it behind.
