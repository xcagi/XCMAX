import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';

void main() {
  late HttpServer server;
  late HttpClient http;
  late MobileApiClient api;
  final requests = <String>[];
  final cursors = <String?>[];
  var scenario = '';
  var state = 'waiting_user';
  var streams = 0;
  var runReads = 0;
  var nativeTool = 'codex';
  HttpResponse? withheldRun;

  void event(HttpResponse response, String id, String type, String text,
      {String runId = 'run-original'}) {
    response.write('id: $id\nevent: $type\ndata: ${jsonEncode({
      'event_id': id, 'run_id': runId, 'event_type': type,
      'data': {'tool': scenario == 'foreign_event_tool' ? 'cursor_agent' : nativeTool,
        'step_id': scenario == 'foreign_step' ? 'step-foreign' : 'step-original',
        'call_id': scenario == 'foreign_call' ? 'call-foreign' : 'call-original',
        'request_id': scenario == 'foreign_request' ? 'request-foreign' : 'request-original', 'text': text},
    })}\n\n');
  }

  setUp(() async {
    requests.clear();
    cursors.clear();
    scenario = '';
    state = 'waiting_user';
    streams = 0;
    runReads = 0;
    nativeTool = 'codex';
    withheldRun = null;
    server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    http = HttpClient();
    api = MobileApiClient(
        config: MobileApiConfig(baseUrl: 'http://127.0.0.1:${server.port}/',
            timeout: const Duration(seconds: 2)),
        sessionStore: MemoryMobileSessionStore(), httpClient: http);
    server.listen((request) async {
      requests.add('${request.method} ${request.uri.path}');
      final response = request.response;
      if (request.method == 'POST') {
        final body = jsonDecode(await utf8.decodeStream(request)) as Map;
        expect((body['context'] as Map)['turn_id'], 'original-turn');
        response.headers.contentType = ContentType('text', 'event-stream', charset: 'utf-8');
        response.write('data: ${jsonEncode({'type': 'status',
          'run_id': 'run-original', 'text': 'waiting_approval'})}\n\n');
        response.write('data: ${jsonEncode({'type': 'done', 'result': {
          'run_id': 'run-original', 'execution_state': 'waiting_approval',
          'success': false, 'approval': {'grant': 'original-approval'},
        }})}\n\n');
      } else if (request.uri.path == '/api/agent/runs/run-original') {
        runReads++;
        if (scenario == 'call_lookup_timeout' && runReads == 2) {
          // No headers until the client times out and reads the same run again.
          withheldRun = response;
          return;
        }
        final withheld = withheldRun;
        if (withheld != null) {
          withheldRun = null;
          withheld.headers.contentType = ContentType.json;
          withheld.write('{}');
          await withheld.close();
        }
        response.headers.contentType = ContentType.json;
        response.write(jsonEncode({'success': true, 'data': {
          'run_id': scenario == 'foreign_snapshot' ? 'run-foreign' : 'run-original',
          'status': state,
          'metadata': {'runtime_context': {'turn_id': 'original-turn',
            'conversation_id': scenario == 'foreign_conversation' ? 'conversation-foreign' : 'conversation-original'}},
          'steps': [{'step_id': 'step-original', 'tool_id': 'super_employee',
            'action': 'execute', 'status': state,
            'params': {'tool': scenario == 'foreign_snapshot_tool' ? 'cursor_agent' : nativeTool,
              'request_id': 'request-original'},
            if (state == 'completed') 'output': {'external_receipt': {
              'assistant_message': {'body': 'original output'},
              'dispatch': {'status': 'completed',
                'request_id': scenario == 'foreign_receipt' ? 'request-foreign' : 'request-original'},
            }}}],
          'tool_calls': [if (state != 'waiting_user') {'call_id': 'call-original',
            'step_id': 'step-original', 'tool_id': 'super_employee', 'action': 'execute',
            'params': {'tool': nativeTool, 'request_id': 'request-original'}}],
        }}));
      } else if (request.uri.path.endsWith('/events/stream')) {
        streams++;
        cursors.add(request.uri.queryParameters['after_event_id']);
        if (scenario == 'revoked' || scenario == 'missing_observer') {
          response.statusCode = scenario == 'revoked' ? 403 : 404;
          response.headers.contentType = ContentType.json;
          response.write('{}');
        } else {
          response.headers.contentType = ContentType('text', 'event-stream', charset: 'utf-8');
          if (scenario == 'foreign_event') {
            event(response, 'e1', 'tool.external.token', 'foreign', runId: 'run-foreign');
          } else if (scenario == 'false_terminal') {
            state = 'unknown';
            event(response, 'e1', 'run.completed', 'unproved');
          } else if (scenario == 'call_lookup_timeout') {
            state = streams == 1 ? 'running' : 'completed';
            final after = request.uri.queryParameters['after_event_id'];
            if (after == null) {
              event(response, 'e1', 'tool.external.token', 'original ');
            }
            event(response, 'e2', 'tool.external.status', '正在执行');
            if (streams > 1) {
              // An overlap from the server must still call each observer once.
              if (after == null) {
                event(response, 'e1', 'tool.external.token', 'original ');
              }
              event(response, 'e2', 'tool.external.status', '正在执行');
              event(response, 'e3', 'tool.external.token', 'output');
              event(response, 'e4', 'run.completed', '');
            }
          } else if (streams == 1) {
            state = 'running';
            event(response, 'e1', 'tool.external.status', '正在执行');
            event(response, 'e2', 'tool.external.token', 'original ');
            // Closing this read connection does not resubmit the original task.
          } else {
            state = 'completed';
            event(response, 'e2', 'tool.external.token', 'original ');
            event(response, 'e3', 'tool.external.token', 'output');
            event(response, 'e4', 'run.completed', '');
          }
        }
      } else {
        fail('Unexpected read outside the admitted original run: ${request.uri}');
      }
      await response.close();
    });
  });

  tearDown(() async {
    api.dispose();
    http.close(force: true);
    await server.close(force: true);
  });

  Future<String> invoke({String tool = 'Codex', void Function(String)? onToken,
      void Function(String)? onStatus, bool Function()? isCancelled}) =>
      api.streamSuperEmployeeMessage(tool, 'task',
          conversationId: 'conversation-original', idempotencyKey: 'original-turn',
          onToken: onToken, onStatus: onStatus, isCancelled: isCancelled);

  test('approval admission follows existing run events and resumes its cursor without another POST', () async {
    final tokens = <String>[];
    final statuses = <String>[];
    expect(await invoke(onToken: tokens.add, onStatus: statuses.add), 'original output');
    expect(tokens, ['original ', 'output']);
    expect(statuses, contains('正在执行'));
    expect(cursors, [null, 'e2']);
    expect(requests.where((request) => request.startsWith('POST ')), hasLength(1));
  });

  test('a timed-out call lookup replays the unacknowledged token exactly once', () async {
    scenario = 'call_lookup_timeout';
    final tokens = <String>[];
    final statuses = <String>[];
    expect(await invoke(onToken: tokens.add, onStatus: statuses.add), 'original output');
    expect(tokens, ['original ', 'output']);
    expect(statuses.where((status) => status == '正在执行'), hasLength(1));
    expect(cursors, [null, null]);
    expect(requests.where((request) => request.startsWith('POST ')), hasLength(1));
  });

  const toolCases = {
    'Claude': ['claude_code', 'claude'],
    'claude_code': ['claude_code', 'claude'],
    'Cursor': ['cursor_agent', 'cursor'],
    'cursor_agent': ['cursor_agent', 'cursor'],
    'Trae': ['trae', 'trae'],
  };
  for (final entry in toolCases.entries) {
    test('${entry.key} routes and observes its original canonical tool receipt', () async {
      nativeTool = entry.value[0];
      final tokens = <String>[];
      expect(await invoke(tool: entry.key, onToken: tokens.add), 'original output');
      expect(tokens, ['original ', 'output']);
      expect(cursors, [null, 'e2']);
      expect(requests.where((request) => request.startsWith('POST ')), [
        'POST /api/mobile/v1/admin/${entry.value[1]}-super-employee/messages/stream',
      ]);
    });
  }

  for (final failure in ['foreign_snapshot', 'foreign_event', 'foreign_receipt',
    'foreign_step', 'foreign_call', 'foreign_request', 'foreign_conversation',
    'foreign_snapshot_tool', 'foreign_event_tool',
    'false_terminal', 'missing_observer']) {
    test('$failure cannot promote completion or authorize another execution', () async {
      scenario = failure;
      await expectLater(invoke(), throwsA(isA<MobileApiException>()
          .having((error) => error.statusCode, 'status', 409)
          .having((error) => error.errorCode, 'code', 'CHAT_RECEIPT_PENDING')));
      expect(requests.where((request) => request.startsWith('POST ')), hasLength(1));
    });
  }

  test('revocation closes observation without replaying or switching channels', () async {
    scenario = 'revoked';
    await expectLater(invoke(), throwsA(isA<MobileApiException>()
        .having((error) => error.statusCode, 'status', 403)));
    expect(streams, 1);
    expect(requests.where((request) => request.startsWith('POST ')), hasLength(1));
  });

  test('cancel stops observation without cancelling or restarting the execution', () async {
    var cancelled = false;
    final tokens = <String>[];
    await expectLater(invoke(onToken: (token) { tokens.add(token); cancelled = true; },
        isCancelled: () => cancelled), throwsA(isA<MobileApiException>()));
    expect(tokens, ['original ']);
    expect(streams, 1);
    expect(requests.where((request) => request.startsWith('POST ')), hasLength(1));
  });

  test('account change fences the next observation before any reconnect', () async {
    final tokens = <String>[];
    await expectLater(invoke(onToken: (token) { tokens.add(token); api.beginLoginAttempt(); }),
        throwsA(isA<MobileApiException>()));
    expect(tokens, ['original ']);
    expect(streams, 1);
    expect(requests.where((request) => request.startsWith('POST ')), hasLength(1));
  });
}
