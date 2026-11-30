import assert from 'node:assert/strict';
import { existsSync, readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import {
  AI_REVIEW_CHUNK_MAX_CHARS,
  AI_REVIEW_MAX_CHUNKS,
  AUTO_PR_LABELS,
  BOT_MERGE_WATCHDOG_STALE_MS,
  CI_TIMEOUT_POLICY,
  CI_WAIT_MODE,
  CI_WAIT_TIMEOUT_MS,
  INDETERMINATE_REVIEW_RECOVERY_MAX_AGE_MS,
  INITIAL_PR_LABELS,
  TASK_CONCURRENCY,
  automaticProductionDeploymentDecision,
  awaitingMainIntegration,
  botMergeCheckArgs,
  botMergeWatchdogDecision,
  buildMergeConflictPayload,
  blockingMergePollReason,
  chunkReviewDiff,
  decodeSelfUpdatePayload,
  forbiddenAutoMergePaths,
  extractSelfMaintenanceRunId,
  gitBlobSha,
  githubIssueLabelEndpoint,
  githubIssueLabelsEndpoint,
  isProcessTimeoutError,
  isRecoverableIndeterminateReviewRecord,
  isTransientMergeFailure,
  mergeFailuresAreRetryable,
  mergeRetryDelayMs,
  nextMergeRetryState,
  parseMergePollSnapshot,
  parseGithubRepo,
  parseReviewVerdict,
  requiredLabelsPresent,
  requestParaSession,
  readIntegratedMainSha,
  reviewDiffInChunks,
  resolveReviewWithFallback,
  runTaskQueueFairly,
  selectMatchingWorkflowRun,
  selectTaskMergeBase,
  selfUpdateTemporaryPath,
  taskHasRecoverableIndeterminateReviewConflict,
  usesOrderedMainIntegration,
  withinMainIntegrationWindow,
} from './merge_worker.mjs';

test('ordered task failures take precedence over pending sibling integration', () => {
  const merged = { merged: true, sha: 'a'.repeat(40) };
  const pending = { merged: false, pendingIntegration: true };
  assert.equal(awaitingMainIntegration([merged, pending]), true);
  for (const failure of [
    { merged: false, vetoed: true, reason: 'pr-closed-without-merge' },
    { merged: false, conflict: true, reason: 'merge conflict' },
    { error: 'GitHub read failed' },
  ]) {
    assert.equal(awaitingMainIntegration([merged, pending, failure]), false);
  }
});

test('the final main receipt contains every PR even when subtask order differs', async () => {
  const first = 'a'.repeat(40), last = 'b'.repeat(40), current = 'c'.repeat(40);
  const reads = [];
  const read = async (path) => {
    reads.push(path);
    if (path === 'git/ref/heads/main') return { object: { sha: current } };
    return { status: 'ahead' };
  };
  const result = await readIntegratedMainSha('42433422/XCMAX', [
    { prNumber: 2, sha: last }, { prNumber: 1, sha: first },
  ], read);
  assert.equal(result, current);
  assert.deepEqual(reads, [
    'git/ref/heads/main', `compare/${last}...${current}`, `compare/${first}...${current}`,
  ]);
});

test('a missing merge ancestor or malformed main never produces a completion receipt', async () => {
  const sha = 'a'.repeat(40);
  for (const status of ['behind', 'diverged', undefined]) {
    await assert.rejects(readIntegratedMainSha('42433422/XCMAX', [{ prNumber: 1, sha }],
      async (path) => path === 'git/ref/heads/main' ? { object: { sha } } : { status }),
    /merge-not-on-main/);
  }
  await assert.rejects(readIntegratedMainSha('42433422/XCMAX', [{ prNumber: 1, sha }],
    async () => ({ object: { sha: 'invalid' } })), /invalid-integrated-main-receipt/);
});

test('Para uses the Shanghai integration window for the canonical XCMAX main only', () => {
  for (const repository of ['xcagi/XCMAX', 'XCAGI/xcmax', '42433422/XCMAX']) {
    assert.equal(usesOrderedMainIntegration(repository), true, repository);
    for (const base of ['release', 'feature', 'main-other', '']) {
      assert.equal(usesOrderedMainIntegration(repository, base), false, `${repository}:${base}`);
    }
  }
  for (const repository of ['another/XCMAX', 'xcagi/XCMAX-fork', 'evil/xcagi/XCMAX', '', null]) {
    assert.equal(usesOrderedMainIntegration(repository), false, String(repository));
  }
  for (const [time, expected] of [
    ['2026-11-19T17:59:59Z', false],
    ['2026-11-19T18:00:00Z', true],
    ['2026-11-19T20:59:59Z', true],
    ['2026-11-19T21:00:00Z', false],
  ]) {
    assert.equal(withinMainIntegrationWindow(Date.parse(time)), expected, time);
  }
});

test('automatic merge never bypasses the security release orchestrator by default', () => {
  assert.deepEqual(automaticProductionDeploymentDecision(false), {
    allowed: false,
    reason: 'release_orchestrator_security_evidence_required',
  });
  assert.deepEqual(automaticProductionDeploymentDecision(true), {
    allowed: true,
    reason: 'explicitly_enabled',
  });
});

test('self-update accepts only the exact GitHub blob for the merge worker source', () => {
  const source = Buffer.from(
    '#!/usr/bin/env node\n// Para /api/tasks/merge-queue test fixture\n',
    'utf8',
  );
  const payload = {
    content: source.toString('base64'),
    encoding: 'base64',
    sha: gitBlobSha(source),
  };
  const decoded = decodeSelfUpdatePayload(payload);
  assert.deepEqual(decoded.source, source);
  assert.equal(decoded.blobSha, payload.sha);
  assert.match(decoded.digest, /^[0-9a-f]{64}$/);
});

test('self-update rejects tampered or unrelated GitHub content', () => {
  const source = Buffer.from(
    '#!/usr/bin/env node\n// Para /api/tasks/merge-queue test fixture\n',
    'utf8',
  );
  assert.throws(
    () => decodeSelfUpdatePayload({
      content: Buffer.from(`${source.toString('utf8')}tampered`).toString('base64'),
      encoding: 'base64',
      sha: gitBlobSha(source),
    }),
    /self-update-blob-sha-mismatch/,
  );
  const unrelated = Buffer.from('#!/usr/bin/env node\nconsole.log("other")\n', 'utf8');
  assert.throws(
    () => decodeSelfUpdatePayload({
      content: unrelated.toString('base64'),
      encoding: 'base64',
      sha: gitBlobSha(unrelated),
    }),
    /self-update-source-identity-invalid/,
  );
});

test('self-update syntax-check temporary file preserves the mjs extension', () => {
  assert.equal(
    selfUpdateTemporaryPath('/runtime/merge-worker.mjs', 24906),
    '/runtime/merge-worker.mjs.self-update.24906.mjs',
  );
});


test('merge review veto uses the Para merge-conflict API contract', () => {
  assert.deepEqual(
    buildMergeConflictPayload(
      {
        subTasks: [{ branch_name: 'devfleet/codex/fix-1' }],
        workspace_path: '/tmp/task-1',
      },
      'REJECT: unsafe behavior',
      'ai-review-veto',
    ),
    {
      branch_name: 'devfleet/codex/fix-1',
      detail: 'REJECT: unsafe behavior',
      source: 'ai-review-veto',
      workspace_path: '/tmp/task-1',
    },
  );
});


test('veto labels use the issue labels REST endpoint', () => {
  assert.equal(
    githubIssueLabelsEndpoint('42433422/XCMAX', '555'),
    'repos/42433422/XCMAX/issues/555/labels',
  );
  assert.equal(
    githubIssueLabelEndpoint('42433422/XCMAX', '555', 'hold-merge'),
    'repos/42433422/XCMAX/issues/555/labels/hold-merge',
  );
});

test('label writes are idempotent when the remote state already satisfies the gate', () => {
  assert.equal(
    requiredLabelsPresent(
      [{ name: 'risk:r0' }, { name: 'hold-merge' }],
      ['hold-merge'],
    ),
    true,
  );
  assert.equal(requiredLabelsPresent(['risk:r0'], ['risk:r0', 'hold-merge']), false);
});


test('loop-approved PRs use the immediate bot-gated lane', () => {
  assert.deepEqual(AUTO_PR_LABELS, ['risk:r0']);
  assert.deepEqual(INITIAL_PR_LABELS, ['hold-merge']);
  assert.equal(AUTO_PR_LABELS.includes('ai-generated'), false);
});


test('parseGithubRepo accepts SSH and HTTPS origins', () => {
  assert.equal(parseGithubRepo('git@github.com:owner/repo.git'), 'owner/repo');
  assert.equal(parseGithubRepo('https://github.com/owner/repo.git'), 'owner/repo');
});


test('forbiddenAutoMergePaths blocks governance and secret surfaces', () => {
  assert.deepEqual(
    forbiddenAutoMergePaths([
      'FHD/app/safe.py',
      '.github/workflows/release.yml',
      'service/.env.production',
      'service/alembic/versions/001.py',
      'frontend/package-lock.json',
    ]),
    [
      '.github/workflows/release.yml',
      'service/.env.production',
      'service/alembic/versions/001.py',
      'frontend/package-lock.json',
    ],
  );
});


test('ordinary implementation and tests remain auto-merge eligible', () => {
  assert.deepEqual(
    forbiddenAutoMergePaths(['FHD/app/service.py', 'FHD/tests/test_service.py']),
    [],
  );
});


test('merge retries use bounded exponential backoff', () => {
  assert.equal(mergeRetryDelayMs(1, 1_000, 8_000), 1_000);
  assert.equal(mergeRetryDelayMs(4, 1_000, 8_000), 8_000);
  assert.equal(mergeRetryDelayMs(8, 1_000, 8_000), 8_000);

  const retry = nextMergeRetryState({ attempts: 1 }, 'HTTP 503', 1_000);
  assert.equal(retry.status, 'retrying');
  assert.equal(retry.attempts, 2);
  assert.equal(retry.reason, 'HTTP 503');
  assert.ok(Date.parse(retry.next_retry_at) > 1_000);
});

test('merge task queue uses bounded concurrency without head-of-line blocking', async () => {
  let releaseFirst;
  const firstBlocked = new Promise((resolve) => {
    releaseFirst = resolve;
  });
  let firstStarted = false;
  let secondCompleted = false;

  const run = runTaskQueueFairly(
    ['first', 'second', 'third'],
    async (item) => {
      if (item === 'first') {
        firstStarted = true;
        await firstBlocked;
      }
      if (item === 'second') secondCompleted = true;
      return item;
    },
    2,
  );

  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(firstStarted, true);
  assert.equal(secondCompleted, true);
  releaseFirst();
  const results = await run;
  assert.deepEqual(results.map((result) => result.value), ['first', 'second', 'third']);
  assert.ok(TASK_CONCURRENCY >= 1 && TASK_CONCURRENCY <= 8);
});

test('merge task queue never exceeds the configured concurrency', async () => {
  let active = 0;
  let peak = 0;
  const results = await runTaskQueueFairly(
    [1, 2, 3, 4, 5],
    async (item) => {
      active += 1;
      peak = Math.max(peak, active);
      await new Promise((resolve) => setTimeout(resolve, 5));
      active -= 1;
      return item * 2;
    },
    2,
  );
  assert.equal(peak, 2);
  assert.deepEqual(results.map((result) => result.value), [2, 4, 6, 8, 10]);
});

test('bot merge watchdog dispatches only for stale or missing workflow runs', () => {
  const nowMs = Date.parse('2026-07-28T12:30:00Z');
  assert.equal(
    botMergeWatchdogDecision(
      [{ status: 'completed', createdAt: '2026-07-28T12:00:01Z' }],
      { nowMs, staleAfterMs: 45 * 60 * 1000 },
    ).dispatch,
    false,
  );
  assert.deepEqual(
    botMergeWatchdogDecision(
      [{ status: 'completed', createdAt: '2026-07-28T11:00:00Z' }],
      { nowMs, staleAfterMs: 45 * 60 * 1000 },
    ),
    {
      dispatch: true,
      reason: 'workflow-stale',
      latest_run_at: '2026-07-28T11:00:00.000Z',
    },
  );
  assert.equal(botMergeWatchdogDecision([], { nowMs }).reason, 'workflow-missing');
  assert.ok(BOT_MERGE_WATCHDOG_STALE_MS >= 30 * 60 * 1000);
});

test('bot merge watchdog respects active runs and dispatch cooldown', () => {
  const nowMs = Date.parse('2026-07-28T12:30:00Z');
  assert.equal(
    botMergeWatchdogDecision(
      [{ status: 'in_progress', createdAt: '2026-07-28T10:00:00Z' }],
      { nowMs, staleAfterMs: 45 * 60 * 1000 },
    ).reason,
    'workflow-active',
  );
  assert.equal(
    botMergeWatchdogDecision(
      [{ status: 'completed', createdAt: '2026-07-28T10:00:00Z' }],
      {
        nowMs,
        staleAfterMs: 45 * 60 * 1000,
        lastDispatchAtMs: nowMs - 5 * 60 * 1000,
        dispatchCooldownMs: 30 * 60 * 1000,
      },
    ).reason,
    'dispatch-cooldown',
  );
});

test('bot merge watchdog uses the workflow-runs REST API instead of gh workflow resolution', () => {
  const source = readFileSync(
    new URL('./merge_worker.mjs', import.meta.url),
    'utf8',
  );
  assert.match(source, /actions\/workflows\/\$\{BOT_MERGE_WORKFLOW\}\/runs/);
  assert.match(source, /payload\.workflow_runs/);
  assert.doesNotMatch(source, /'run', 'list',[\s\S]*'--workflow', BOT_MERGE_WORKFLOW/);
});


test('operational failures retry but explicit review and identity vetoes are terminal', () => {
  assert.equal(isTransientMergeFailure('HTTP 503 service unavailable'), true);
  assert.equal(isTransientMergeFailure('update-branch failed: network timeout'), true);
  assert.equal(
    isTransientMergeFailure(
      'indeterminate-review: {"primary":"timeout","fallback":"minimax-key-unavailable"}',
    ),
    true,
  );
  assert.equal(isTransientMergeFailure('REJECT: unsafe behavior'), false);
  assert.equal(isTransientMergeFailure('GitHub actor mismatch: expected=bot actual=user'), false);
  assert.equal(isTransientMergeFailure('forbidden-auto-merge-paths: .env'), false);
  assert.equal(isTransientMergeFailure('manual-veto-active: PR #730 has hold-merge label'), false);
  assert.equal(isTransientMergeFailure('post-dispatch-check-failed: PR #730 checks=test'), false);
  assert.equal(isTransientMergeFailure('ci-wait-timeout-fail: required checks'), false);
  assert.equal(isTransientMergeFailure('ci-wait-timeout-needs-human: escalate'), false);
  assert.equal(isTransientMergeFailure('ci-wait-timeout-retry: checks still queued'), true);
  assert.equal(isTransientMergeFailure('bot merge checks failed or unavailable'), false);
  assert.equal(
    isTransientMergeFailure(
      'update-branch failed: Cannot update PR branch due to conflicts',
    ),
    false,
  );
});

test('structured indeterminate reviews retry even when diagnostics quote REJECT syntax', () => {
  const diagnostic = [
    'indeterminate-review:',
    '{"primary":"Command failed: trae-cli prompt says REJECT: <reason>","fallback":"empty"}',
  ].join(' ');
  assert.equal(isTransientMergeFailure(diagnostic), false);
  assert.equal(
    mergeFailuresAreRetryable([
      {
        branch: 'devfleet/cursor/example',
        reason: diagnostic,
        retryable: true,
        vetoed: false,
      },
    ]),
    true,
  );
  assert.equal(
    mergeFailuresAreRetryable([
      {
        branch: 'devfleet/cursor/example',
        reason: 'REJECT: unsafe behavior',
        retryable: false,
        vetoed: true,
      },
    ]),
    false,
  );
});

test('only recent structured merge-worker indeterminate conflicts are recovered', () => {
  const now = Date.parse('2026-07-30T00:00:00Z');
  const record = {
    status: 'ai_rejected',
    at: new Date(now - 60_000).toISOString(),
    reason: 'devfleet/cursor/example: indeterminate-review: {"primary":"timeout"}',
    attempts: 1,
  };
  assert.equal(isRecoverableIndeterminateReviewRecord(record, now), true);
  assert.equal(
    isRecoverableIndeterminateReviewRecord(
      { ...record, reason: 'devfleet/cursor/example: REJECT: unsafe behavior' },
      now,
    ),
    false,
  );
  assert.equal(
    isRecoverableIndeterminateReviewRecord(
      {
        ...record,
        at: new Date(now - INDETERMINATE_REVIEW_RECOVERY_MAX_AGE_MS - 1).toISOString(),
      },
      now,
    ),
    false,
  );
  assert.equal(
    isRecoverableIndeterminateReviewRecord({ ...record, exhausted: true }, now),
    false,
  );
  assert.equal(
    isRecoverableIndeterminateReviewRecord({ ...record, attempts: 999 }, now),
    false,
  );

  const task = {
    status: 'merge_conflict',
    merge_conflict: {
      source: 'merge-worker',
      detail: 'devfleet/cursor/example: indeterminate-review: {"fallback":"empty"}',
    },
  };
  assert.equal(taskHasRecoverableIndeterminateReviewConflict(task), true);
  assert.equal(
    taskHasRecoverableIndeterminateReviewConflict({ status: 'merge_conflict' }),
    false,
  );
  assert.equal(
    taskHasRecoverableIndeterminateReviewConflict({
      ...task,
      merge_conflict: { ...task.merge_conflict, source: 'ai-review-veto' },
    }),
    false,
  );
  assert.equal(
    taskHasRecoverableIndeterminateReviewConflict({
      ...task,
      merge_conflict: { ...task.merge_conflict, detail: 'REJECT: unsafe behavior' },
    }),
    false,
  );
});

test('child process timeout detection includes killed and signal metadata', () => {
  assert.equal(
    isProcessTimeoutError({
      message: 'Command failed: gh pr checks 816 --watch',
      killed: true,
      signal: 'SIGTERM',
    }),
    true,
  );
  assert.equal(
    isProcessTimeoutError({
      message: 'Command failed: gh pr checks 816 --watch',
      killed: false,
      signal: null,
      code: 1,
    }),
    false,
  );
});

test('merge polling stops for a restored human veto or terminal check failure', () => {
  assert.equal(
    blockingMergePollReason(
      {
        labels: [{ name: 'risk:r0' }, { name: 'hold-merge' }],
        statusCheckRollup: [],
      },
      730,
    ),
    'manual-veto-active: PR #730 has hold-merge label',
  );
  assert.equal(
    blockingMergePollReason(
      {
        labels: [{ name: 'risk:r0' }],
        statusCheckRollup: [
          { name: 'review', conclusion: 'SUCCESS' },
          { name: 'modstore-backend-test', conclusion: 'FAILURE' },
        ],
      },
      730,
    ),
    'post-dispatch-check-failed: PR #730 checks=modstore-backend-test',
  );
  assert.equal(
    blockingMergePollReason(
      {
        labels: [{ name: 'risk:r0' }],
        statusCheckRollup: [
          { name: 'review', conclusion: 'SUCCESS' },
          { name: 'backend-test', conclusion: '' },
        ],
      },
      730,
    ),
    '',
  );
});

test('merge polling preserves the parsed PR snapshot for post-fetch policy checks', () => {
  const snapshot = parseMergePollSnapshot(JSON.stringify({
    state: 'OPEN',
    mergeCommit: null,
    labels: [{ name: 'hold-merge' }],
    statusCheckRollup: [],
  }));
  assert.equal(snapshot.prState, 'OPEN');
  assert.equal(snapshot.mergeOid, '');
  assert.equal(
    blockingMergePollReason(snapshot.pr, 761),
    'manual-veto-active: PR #761 has hold-merge label',
  );
});

test('self-maintenance deployment correlation requires the explicit loop run marker', () => {
  assert.equal(
    extractSelfMaintenanceRunId({
      description: "task text LOOP_RUN_ID='02b3e3c8-1dc7-4449-a348-b375694be9a8'",
    }),
    '02b3e3c8-1dc7-4449-a348-b375694be9a8',
  );
  assert.equal(
    extractSelfMaintenanceRunId({
      description: 'unrelated uuid 02b3e3c8-1dc7-4449-a348-b375694be9a8',
    }),
    '',
  );
});

test('workflow correlation selects the newest run for the exact merge SHA', () => {
  assert.deepEqual(
    selectMatchingWorkflowRun(
      [
        {
          databaseId: 1,
          headSha: 'a'.repeat(40),
          createdAt: '2026-07-27T00:00:00Z',
        },
        {
          databaseId: 2,
          headSha: 'b'.repeat(40),
          createdAt: '2026-07-27T00:02:00Z',
        },
        {
          databaseId: 3,
          headSha: 'a'.repeat(40),
          createdAt: '2026-07-27T00:01:00Z',
        },
      ],
      'a'.repeat(40),
    )?.databaseId,
    3,
  );
});


test('CI wait policy is explicit in code', () => {
  assert.equal(CI_WAIT_MODE, 'bot-merge-gate');
  assert.equal(CI_WAIT_TIMEOUT_MS >= 60 * 60 * 1000, true);
  assert.equal(['retry', 'fail', 'human'].includes(CI_TIMEOUT_POLICY), true);
  const args = botMergeCheckArgs(801, '42433422/XCMAX');
  assert.equal(args.includes('--required'), false);
  assert.deepEqual(args.slice(0, 3), ['pr', 'checks', '801']);
  assert.deepEqual(args.slice(-2), ['--repo', '42433422/XCMAX']);
});


test('review verdict parser accepts strict lines and structured JSON', () => {
  assert.equal(parseReviewVerdict('analysis\nAPPROVE')?.verdict, 'approve');
  assert.equal(parseReviewVerdict('VERDICT: APPROVE')?.verdict, 'approve');
  assert.equal(
    parseReviewVerdict('{"verdict":"reject","reason":"business_logic=data loss"}')?.reason,
    'REJECT: business_logic=data loss',
  );
  assert.equal(parseReviewVerdict('looks good but no protocol'), null);
});


test('indeterminate Trae review falls back to MiniMax', async () => {
  const result = await resolveReviewWithFallback({
    primary: async () => 'analysis without a verdict',
    fallback: async () => '{"verdict":"approve","reason":"all dimensions pass"}',
  });
  assert.equal(result.verdict, 'approve');
  assert.equal(result.provider, 'minimax');
});


test('review remains fail-closed when Trae and MiniMax are unavailable', async () => {
  const result = await resolveReviewWithFallback({
    primary: async () => { throw new Error('timeout'); },
    fallback: async () => { throw new Error('minimax-key-unavailable'); },
  });
  assert.equal(result.verdict, 'reject');
  assert.equal(result.reason, 'indeterminate-review');
  assert.match(result.diagnostics.primary, /timeout/);
  assert.match(result.diagnostics.fallback, /minimax-key-unavailable/);
});

test('large diffs are completely partitioned into bounded review chunks', () => {
  const diff = `${'a'.repeat(12_345)}\n${'b'.repeat(12_345)}\n${'c'.repeat(12_345)}`;
  const chunks = chunkReviewDiff(diff, 10_000);
  assert.equal(chunks.join(''), diff);
  assert.equal(chunks.length, 4);
  assert.equal(chunks.every((chunk) => chunk.length <= 10_000), true);
  assert.equal(AI_REVIEW_CHUNK_MAX_CHARS >= 8_000, true);
  assert.equal(AI_REVIEW_MAX_CHUNKS >= 1, true);
});


test('large diff approval requires every review chunk to approve', async () => {
  const reviewed = [];
  const result = await reviewDiffInChunks(
    'x'.repeat(31_435),
    async (chunk, position) => {
      reviewed.push({ length: chunk.length, ...position });
      return { verdict: 'approve', provider: 'test' };
    },
    { maxChars: 20_000, maxChunks: 3 },
  );
  assert.equal(result.verdict, 'approve');
  assert.equal(result.reviewed_chunks, 2);
  assert.deepEqual(reviewed.map((item) => item.number), [1, 2]);
  assert.equal(reviewed.reduce((total, item) => total + item.length, 0), 31_435);
});


test('one rejected review chunk vetoes the whole diff', async () => {
  const result = await reviewDiffInChunks(
    'x'.repeat(31_435),
    async (_chunk, position) => (
      position.number === 2
        ? { verdict: 'reject', reason: 'REJECT: security=unsafe input' }
        : { verdict: 'approve', provider: 'test' }
    ),
    { maxChars: 20_000, maxChunks: 3 },
  );
  assert.equal(result.verdict, 'reject');
  assert.equal(result.reason, 'chunk 2/2: REJECT: security=unsafe input');
});


test('review chunk count remains bounded and fail-closed', async () => {
  let calls = 0;
  const result = await reviewDiffInChunks(
    'x'.repeat(31),
    async () => {
      calls += 1;
      return { verdict: 'approve', provider: 'test' };
    },
    { maxChars: 10, maxChunks: 3 },
  );
  assert.equal(result.verdict, 'reject');
  assert.equal(result.reason, 'diff-too-large:31:chunks=4:limit=3');
  assert.equal(calls, 0);
});


test('review remediation branches are promoted to the rejected PR canonical base', () => {
  const task = {
    branch: 'devfleet/codex/rejected-candidate',
    description: 'context\n=== EXTERNAL MERGE REVIEW REMEDIATION ===\nexact findings',
  };
  assert.equal(selectTaskMergeBase(task, 'main'), 'main');
  assert.throws(
    () => selectTaskMergeBase(task, ''),
    /remediation-parent-base-unavailable/,
  );
  assert.equal(selectTaskMergeBase({ branch: 'release/1', description: 'ordinary' }), 'release/1');
});


test('self-maintenance continuation branches always merge to canonical main', () => {
  const task = {
    branch: 'devfleet/cursor/previous-remediation',
    description: (
      'Run a real MODstore self-maintenance improvement task. '
      + '=== SELF_MAINTENANCE_CANONICAL_MERGE_BASE:main ==='
    ),
  };
  assert.equal(selectTaskMergeBase(task, ''), 'main');
});


test('installer repairs stale Node paths and reloads the LaunchAgent definition', () => {
  const installer = readFileSync(
    new URL('./install_merge_worker.sh', import.meta.url),
    'utf8',
  );
  assert.match(installer, /configured_node=.*ProgramArguments:0/);
  assert.match(installer, /NODE_BIN=.*command -v node/);
  assert.match(installer, /Set :ProgramArguments:0 \$NODE_BIN/);
  assert.match(installer, /MERGE_WORKER_SELF_UPDATE string 1/);
  assert.match(installer, /MERGE_WORKER_SELF_UPDATE_BRANCH string main/);
  assert.match(installer, /launchctl bootout "\$target"/);
  assert.match(installer, /bootstrap_agent\(\)/);
  assert.match(installer, /for attempt in 1 2 3/);
  assert.match(installer, /bootstrap_agent/);
  assert.match(installer, /trap .*EXIT/);
});


test('managed Para login preserves owner and never falls back to guest', async () => {
  const directory = mkdtempSync(join(tmpdir(), 'para-merge-session-'));
  const credentialFile = join(directory, 'credentials.json');
  writeFileSync(credentialFile, JSON.stringify({ email: 'managed@devfleet.local', password: 'fixture-only', owner_id: 'owner-1' }), { mode: 0o600 });
  let calls = 0;
  try {
    assert.equal(await requestParaSession({ credentialFile, fetchImpl: async (url, options) => {
      calls += 1;
      assert.ok(url.endsWith('/api/auth/login'));
      assert.deepEqual(JSON.parse(options.body), { email: 'managed@devfleet.local', password: 'fixture-only' });
      return { ok: true, json: async () => ({ token: 'fixture-token', user: { id: 'owner-1' } }) };
    } }), 'fixture-token');
    await assert.rejects(requestParaSession({ credentialFile, fetchImpl: async () => {
      calls += 1; return { ok: false, status: 401 };
    } }), (err) => /para auth 401 managed_para_credentials_rejected/.test(err.message)
      && err.message.includes('PARA_MANAGED_CREDENTIALS_401.md') && !err.message.includes('fixture-only'));
    assert.equal(calls, 2);
    await assert.rejects(requestParaSession({ credentialFile, fetchImpl: async () => ({ ok: true, json: async () => ({ token: 'wrong-owner', user: { id: 'owner-2' } }) }) }), /identity_mismatch/);
    await assert.rejects(requestParaSession({ credentialFile: join(directory, 'missing'), fetchImpl: async () => { throw new Error('must not fetch guest'); } }), /managed_para_credentials_unavailable/);
    assert.equal(await requestParaSession({ credentialFile: '', fetchImpl: async (url) => {
      assert.ok(url.endsWith('/api/auth/guest'));
      return { ok: true, json: async () => ({ token: 'legacy-fixture' }) };
    } }), 'legacy-fixture');
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test('Para 401 只在首次和每 10 分钟记一条带恢复手册的日志，其它异常照常输出', async () => {
  const { paraAuthFailureLogLine, AUTH_FAIL_STATE_FILE, clearParaAuthFailClosedMarker } = await import('./merge_worker.mjs');
  clearParaAuthFailClosedMarker();
  const state = {};
  const err = new Error('para auth 401 managed_para_credentials_rejected: /x 恢复步骤见 FHD/docs/autonomy/PARA_MANAGED_CREDENTIALS_401.md');
  assert.match(paraAuthFailureLogLine(err, state, 1_000), /FAIL-CLOSED Para 鉴权失败，合并队列停摆（连续 1 次）.*PARA_MANAGED_CREDENTIALS_401/);
  assert.equal(paraAuthFailureLogLine(err, state, 31_000), '');
  assert.match(paraAuthFailureLogLine(err, state, 1_000 + 10 * 60 * 1000), /连续 3 次/);
  assert.match(paraAuthFailureLogLine(new Error('para auth 401'), {}, 0), /FAIL-CLOSED.*guest 模式/);
  assert.equal(existsSync(AUTH_FAIL_STATE_FILE), true);
  clearParaAuthFailClosedMarker();
  assert.equal(existsSync(AUTH_FAIL_STATE_FILE), false);
  assert.equal(paraAuthFailureLogLine(new Error('merge-queue 500'), state, 0), '轮询异常：Error: merge-queue 500'.replace('Error: ', ''));
});
