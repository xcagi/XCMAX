import 'dart:io';

import 'package:drift/native.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/data/offline/mobile_offline_store.dart';
import 'package:xcagi_flutter_poc/src/models/conversation.dart';

void main() {
  late MobileOfflineStore store;

  setUp(() async {
    store = MobileOfflineStore.forExecutor(NativeDatabase.memory());
    await store.ensureReady();
  });

  tearDown(() async {
    await store.close();
  });

  Map<String, Object?> message(int ts, String body, {String role = 'user'}) => {
        'id': 'm-$ts',
        'conversation_id': 'c1',
        'role': role,
        'body': body,
        'time_text': 't$ts',
        'ts': ts,
        'has_employee_profile': role == 'assistant',
        'status': 'sent',
      };

  test('separate account/backend scopes never share messages or queued sends',
      () async {
    final first = await MobileOfflineStore.open(
        namespace: 'userA_backend1', executor: NativeDatabase.memory());
    final second = await MobileOfflineStore.open(
        namespace: 'userB_backend1', executor: NativeDatabase.memory());
    final otherBackend = await MobileOfflineStore.open(
        namespace: 'userA_backend2', executor: NativeDatabase.memory());
    try {
      await first.appendMessage('c1', message(1, 'private'));
      await first.enqueueMessage(
          conversationId: 'c1',
          conversationType: ConversationType.pinnedAssistant,
          title: '小C',
          body: 'private pending',
          authGeneration: 0);
      expect(await first.pendingMessageCount(), 1);
      expect(await second.cachedMessages('c1'), isEmpty);
      expect(await otherBackend.cachedMessages('c1'), isEmpty);
      expect((await first.cachedMessages('c1')).single['body'], 'private');
      expect(await second.pendingMessageCount(), 0);
      expect(await otherBackend.pendingMessageCount(), 0);
    } finally {
      await first.close();
      await second.close();
      await otherBackend.close();
    }
  });

  test('uncertain approvals persist until original server terminal is reconciled',
      () async {
    expect(await store.hasUnknownApprovalOutcome(42), isFalse);
    final claims = await Future.wait([
      store.markUnknownApprovalOutcome(42),
      store.markUnknownApprovalOutcome(42),
    ]);
    expect(claims.where((claimed) => claimed), hasLength(1));
    expect(await store.hasUnknownApprovalOutcome(42), isTrue);
    // Merely reading or reopening the screen must not release the guard.
    expect(await store.hasUnknownApprovalOutcome(42), isTrue);
    await store.clearUnknownApprovalOutcome(42);
    expect(await store.hasUnknownApprovalOutcome(42), isFalse);
    expect(await store.markUnknownApprovalOutcome(42), isTrue);
  });

  test('composer drafts recover text but no authorization or upload credentials',
      () async {
    await store.saveChatDraft('chat/a', '库存检查',
        attachmentNames: ['report.xlsx', 'invoice.pdf']);
    final restored = await store.readChatDraft('chat/a');
    expect(restored['text'], '库存检查');
    expect(restored['attachment_names'], ['report.xlsx', 'invoice.pdf']);
    expect(restored.containsKey('upload_id'), isFalse);
    expect(await store.readChatDraft('chat/b'), isEmpty);
    await store.saveChatDraft('chat/a', '');
    expect(await store.readChatDraft('chat/a'), isEmpty);
  });

  test('消息按时间顺序读取并返回旧缓存结构', () async {
    await store.appendMessage('c1', message(2, '第二条'));
    await store.appendMessage('c1', message(1, '第一条'));

    final rows = await store.cachedMessages('c1');

    expect(rows.map((row) => row['body']), ['第一条', '第二条']);
    expect(rows.first['id'], 'm-1');
    expect(rows.first['conversation_id'], 'c1');
    expect(rows.first['has_employee_profile'], isFalse);
  });

  test('equal timestamps retain turn groups and legacy message order', () async {
    const expected = [
      ['legacy-a', 'assistant', ''],
      ['legacy-z', 'user', ''],
      ['turn-a', 'assistant', ''],
      ['turn-a-user', 'user', 'a'],
      ['turn-a-assistant', 'assistant', 'a'],
      ['turn-b-user', 'user', 'b'],
      ['turn-b-assistant', 'assistant', 'b'],
    ];
    for (final row in expected.reversed) {
      await store.appendMessage('c1', {
        ...message(7, row[0], role: row[1]),
        'id': row[0],
        'turn_id': row[2],
      });
    }

    final rows = await store.cachedMessages('c1');
    expect(rows.map((row) => [row['id'], row['role'], row['turn_id']]), expected);
    expect((await store.latestMessagePreviews())['c1']?['body'],
        'turn-b-assistant');

    // The 80-row limit uses the same order when it cuts through a tied turn.
    for (var i = 0; i < 79; i++) {
      await store.appendMessage('c1', message(8 + i, 'later $i'));
    }
    final retained = await store.cachedMessages('c1');
    expect(retained, hasLength(80));
    expect(retained.first['id'], 'turn-b-assistant');
    expect(retained.last['id'], 'm-86');
  });

  test('expired display cache preserves unresolved execution identities', () async {
    var now = DateTime.utc(2026, 11, 25, 12);
    final cache = MobileOfflineStore.forExecutor(NativeDatabase.memory(),
        clock: () => now);
    try {
      await cache.ensureReady();
      await cache.appendMessage('c1', message(1, 'old confirmed'));
      await cache.appendMessage('c1', {
        ...message(2, 'unresolved', role: 'assistant'),
        'status': 'pending',
        'turn_id': 'original-turn',
      });
      await cache.saveConversationState('c1', preview: 'old preview', timestampMs: 2);
      await cache.setInflightTaskId('c1', 'original-task');
      await cache.enqueueMessage(
        conversationId: 'c1',
        conversationType: ConversationType.pinnedAssistant,
        title: '小C',
        body: 'unresolved write',
        authGeneration: 1,
        idempotencyKey: 'original-turn',
        requiresReconciliation: true,
      );
      expect(await cache.cachedMessages('c1'), hasLength(2));
      expect((await cache.latestMessagePreviews())['c1']?['body'], 'unresolved');
      expect(await cache.conversationState('c1'), isNotNull);
      now = now.add(MobileOfflineStore.displayCacheLifetime);
      expect((await cache.cachedMessages('c1')).single['turn_id'], 'original-turn');
      expect(await cache.latestMessagePreviews(), isEmpty);
      expect(await cache.conversationState('c1'), isNull);
      expect(await cache.inflightTaskId('c1'), 'original-task');
      expect((await cache.pendingMessages()).single.requiresReconciliation, isTrue);
      await cache.appendMessage('c1', message(1, 'refetched history'));
      expect((await cache.cachedMessages('c1')).first['body'], 'refetched history');
      expect((await cache.latestMessagePreviews())['c1']?['body'], 'refetched history');
      await cache.saveConversationState('c1', preview: 'new preview', timestampMs: 1);
      expect((await cache.conversationState('c1'))?['preview'], 'new preview');
    } finally {
      await cache.close();
    }
  });

  test('每个会话只保留最近 80 条消息', () async {
    for (var i = 0; i < 85; i++) {
      await store.appendMessage('c1', message(i, 'm$i'));
    }

    final rows = await store.cachedMessages('c1');
    expect(rows.length, 80);
    expect(rows.first['body'], 'm5');
    expect(rows.last['body'], 'm84');
  });

  test('删除指定时间戳的消息', () async {
    await store.appendMessage('c1', message(1, 'a'));
    await store.appendMessage('c1', message(2, 'b'));

    await store.removeMessageByTimestamp('c1', 1);

    final rows = await store.cachedMessages('c1');
    expect(rows.map((row) => row['body']), ['b']);
  });

  test('会话列表状态按会话覆盖写入', () async {
    await store.saveConversationState('c1', preview: '旧预览', timestampMs: 1);
    await store.saveConversationState('c1', preview: '新预览', timestampMs: 2);

    final state = await store.conversationState('c1');

    expect(state?['preview'], '新预览');
    expect(state?['timestamp_ms'], 2);
  });

  test('进行中任务可写入与清除', () async {
    await store.setInflightTaskId('c1', 'task-1');
    expect(await store.inflightTaskId('c1'), 'task-1');

    await store.setInflightTaskId('c1', '');
    expect(await store.inflightTaskId('c1'), isEmpty);
  });

  test('待发送队列去重、计数与成功后删除', () async {
    final first = await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '小 C',
      body: '离线消息',
      authGeneration: 3,
    );
    final duplicate = await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '小 C',
      body: '离线消息',
      authGeneration: 3,
    );

    expect(first, greaterThan(0));
    expect(duplicate, first);
    expect(await store.pendingMessageCount(), 1);

    final pending = await store.pendingMessages();
    expect(pending.single.body, '离线消息');
    expect(pending.single.authGeneration, 3);
    expect(pending.single.conversationType, ConversationType.pinnedAssistant);

    await store.markSent(first);
    expect(await store.pendingMessageCount(), 0);
  });

  test('ambiguous transport outcome remains reconciliation-only across restarts', () async {
    final id = await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '小C',
      body: '执行库存写入',
      authGeneration: 1,
      idempotencyKey: 'stable-turn',
      requiresReconciliation: true,
    );
    final queued = await store.pendingMessages();
    expect(queued.single.id, id);
    expect(queued.single.idempotencyKey, 'stable-turn');
    expect(queued.single.requiresReconciliation, isTrue);

    // A later enqueue attempt must not downgrade 'unknown' to sendable.
    final duplicate = await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '小C',
      body: '执行库存写入',
      authGeneration: 1,
      idempotencyKey: 'stable-turn',
    );
    expect(duplicate, id);
    expect((await store.pendingMessages()).single.requiresReconciliation, isTrue);

    await store.markSending(id);
    // Sending interrupted by process exit must also require GET-only resume.
    expect((await store.pendingMessages()).single.requiresReconciliation, isTrue);
  });

  test('already queued unsent draft becomes reconciliation-only on ambiguity',
      () async {
    final id = await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '小C',
      body: '执行任务',
      authGeneration: 1,
      idempotencyKey: 'turn-2',
    );
    expect((await store.pendingMessages()).single.requiresReconciliation, isFalse);
    final duplicate = await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '小C',
      body: '执行任务',
      authGeneration: 1,
      idempotencyKey: 'turn-2',
      requiresReconciliation: true,
    );
    expect(duplicate, id);
    expect((await store.pendingMessages()).single.requiresReconciliation, isTrue);
  });

  test('重试达到上限后标记为 failed，不再进入待发送列表', () async {
    final id = await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '聊天',
      body: '重试消息',
      authGeneration: 1,
    );

    for (var i = 0; i < 5; i++) {
      await store.markFailed(id, 'network down');
    }

    expect(await store.pendingMessageCount(), 0);
    expect(await store.pendingMessages(), isEmpty);
  });

  test('outbox preserves the original turn across a crash and read-back attempts', () async {
    final id = await store.enqueueMessage(conversationId: 'c1',
        conversationType: ConversationType.pinnedAssistant, title: '小C',
        body: '写入订单', authGeneration: 1, idempotencyKey: 'original-turn');
    await store.markSending(id);
    var entry = (await store.pendingMessages()).single;
    expect(entry.idempotencyKey, 'original-turn');
    expect(entry.requiresReconciliation, isTrue);
    await store.markFailed(id, '原回执暂不可读', requiresReconciliation: true);
    entry = (await store.pendingMessages()).single;
    expect(entry.idempotencyKey, 'original-turn');
    expect(entry.attempts, 1);
    expect(entry.requiresReconciliation, isTrue);
    for (var i = 0; i < 6; i++) {
      await store.markFailed(id, '回读暂不可达', requiresReconciliation: true);
    }
    expect((await store.pendingMessages()).single.requiresReconciliation, isTrue);
  });

  test('an attempted dispatch remains read-only even after socket or timeout errors', () async {
    final id = await store.enqueueMessage(conversationId: 'c1',
        conversationType: ConversationType.pinnedAssistant, title: '小C',
        body: '写入订单', authGeneration: 1, idempotencyKey: 'original-turn');
    await store.markSending(id);
    for (final error in ['connection refused', 'socket reset', 'timeout']) {
      await store.markFailed(id, error);
      final entry = (await store.pendingMessages()).single;
      expect(entry.requiresReconciliation, isTrue);
      expect(entry.idempotencyKey, 'original-turn');
    }
    await store.markFailed(id, '原任务已确认终止', terminal: true);
    expect(await store.pendingMessages(), isEmpty);
  });

  test('cached pending receipt retains its turn across restart and update', () async {
    await store.appendMessage('c1', {...message(1, '回执待核对', role: 'assistant'),
      'turn_id': 'original-turn', 'status': 'pending'});
    final cached = (await store.cachedMessages('c1')).single;
    expect(cached['turn_id'], 'original-turn');
    expect(cached['status'], 'pending');
  });

  test('dispatch identity is stored separately for every original turn', () async {
    await store.saveTurnDispatch('pinned:codex', 'first', {
      'client_request_id': 'first', 'relay_id': 'original-relay',
      'base_url': 'https://original.example/', 'connection_base': 'https://original.example/',
      'scope': 'original-account', 'channel': 'relay',
    });
    await store.saveTurnDispatch('pinned:codex', 'second', {'client_request_id': 'second'});
    expect(await store.saveTurnDispatch('pinned:codex', 'first', {
      'channel': 'super', 'base_url': 'https://different.example/',
    }), isFalse);
    final original = await store.turnDispatch('pinned:codex', 'first');
    expect(original['relay_id'], 'original-relay');
    expect(original['base_url'], 'https://original.example/');
    expect(original['client_request_id'], 'first');
    expect(await store.turnDispatch('other-conversation', 'first'), isEmpty);
  });

  test('手动重发后可按内容清除排队记录', () async {
    await store.enqueueMessage(
      conversationId: 'c1',
      conversationType: ConversationType.pinnedAssistant,
      title: '小 C',
      body: '重复内容',
      authGeneration: 1,
    );

    await store.removePendingByBody('c1', '重复内容');

    expect(await store.pendingMessageCount(), 0);
  });

  test('离线错误判定覆盖常见网络异常', () {
    expect(isOfflineError(const SocketException('failed')), isTrue);
    expect(isOfflineError(Exception('Failed host lookup: xiu-ci.com')), isTrue);
    expect(isOfflineError(Exception('connection refused')), isTrue);
    expect(isOfflineError(Exception('服务器返回 500')), isFalse);
  });
}
