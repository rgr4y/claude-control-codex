"""`codexctl run|watch|interrupt` against a fake app server on a temporary Unix socket (no model calls).

    python3 -m unittest discover -s control-codex/tests -v
"""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import tempfile
import threading
import unittest

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import unix_serve

CODEXCTL = Path(__file__).resolve().parents[1] / 'bin/codexctl'
THREAD, TURN = 'thread-1', 'turn-1'


class FakeServer:
    def __init__(self, path, cwd):
        self.cwd = cwd
        self.status = 'inProgress'
        self.error = None
        self.items = []
        self.sandbox = None  # override what thread/start reports
        self.approval = None
        self.loaded = True
        self.on_turn = lambda: None
        self.requests = []  # (method, params)
        self.replies = queue.Queue()  # client answers to server requests
        self.clients = []
        self.server = unix_serve(self.handle, path)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def handle(self, ws):
        self.clients.append(ws)
        try:
            for raw in ws:
                msg = json.loads(raw)
                if 'method' not in msg:
                    self.replies.put(msg)
                    continue
                if 'id' not in msg:
                    continue
                method, params = msg['method'], msg['params']
                self.requests.append((method, params))
                reply = getattr(self, method.replace('/', '_'))(params)
                ws.send(json.dumps(dict(id=msg['id'], **reply)))
                if method == 'turn/start':
                    threading.Thread(target=self.on_turn, daemon=True).start()
        except ConnectionClosed:
            pass

    def initialize(self, params):
        return dict(result={})

    def thread_start(self, params):
        mode = {'read-only': 'readOnly', 'workspace-write': 'workspaceWrite'}[params['sandbox']]
        return dict(result=dict(thread=dict(id=THREAD), cwd=self.cwd,
                                sandbox=dict(type=self.sandbox or mode),
                                approvalPolicy=self.approval or params['approvalPolicy']))

    def turn_start(self, params):
        return dict(result=dict(turn=dict(id=TURN, items=[], status='inProgress')))

    def thread_read(self, params):
        return dict(result=dict(thread=dict(id=THREAD, status=dict(type='idle' if self.loaded else 'notLoaded'))))

    def thread_resume(self, params):
        threading.Thread(target=self.on_turn, daemon=True).start()
        return dict(result={})

    def thread_turns_list(self, params):
        items = self.items if params.get('itemsView') == 'summary' else []
        turn = dict(id=TURN, status=self.status, error=self.error, items=items)
        return dict(result=dict(data=[turn], nextCursor=None))

    def turn_interrupt(self, params):
        if self.status != 'inProgress':
            return dict(error=dict(code=-32600, message='no active turn to interrupt'))
        threading.Timer(.05, self.complete, ['interrupted']).start()
        return dict(result={})

    def push(self, method, thread=THREAD, turn=TURN, key=None, body=None, **params):
        msg = dict(method=method, params=dict(threadId=thread, **params))
        if body:  # turn/started and turn/completed carry the turn itself
            msg['params']['turn'] = body
        if turn:
            msg['params']['turnId'] = turn
        if key is not None:
            msg['id'] = key
        for ws in list(self.clients):
            try:
                ws.send(json.dumps(msg))
            except ConnectionClosed:
                self.clients.remove(ws)

    def say(self, text, phase='final_answer', thread=THREAD, turn=TURN):
        item = dict(type='agentMessage', id=text, text=text, phase=phase)
        if (thread, turn) == (THREAD, TURN):
            self.items.append(item)
        self.push('item/completed', thread, turn, item=item)

    def complete(self, status='completed', error=None):
        self.status, self.error = status, error
        self.push('turn/completed', turn=None, body=dict(id=TURN, items=[], status=status, error=error))

    def methods(self):
        return [method for method, _ in self.requests]


class JobsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.cwd = os.path.realpath(tmp.name)
        self.socket = os.path.join(self.cwd, 's.sock')
        self.fake = FakeServer(self.socket, self.cwd)
        self.addCleanup(self.fake.server.shutdown)

    def spawn(self, *args, prompt=None, socket=None, alive='10'):
        proc = subprocess.Popen(
            [str(CODEXCTL), *args, '--socket', socket or self.socket], text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(os.environ, CODEXCTL_ALIVE_SECONDS=alive, PYTHONDONTWRITEBYTECODE='1'))
        self.addCleanup(self.reap, proc)
        if prompt is not None:
            proc.stdin.write(prompt)
        proc.stdin.close()
        return proc

    def reap(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()

    def run_job(self, sandbox='read-only', **kwargs):
        return self.spawn('run', '--cwd', self.cwd, '--sandbox', sandbox, '--approval', 'never',
                          prompt='diagnose', **kwargs)

    def finish(self, proc):
        out = proc.stdout.read()
        code = proc.wait(timeout=20)
        return code, [json.loads(line) for line in out.splitlines()]

    def read_until(self, proc, kind):
        lines = []
        while not lines or lines[-1]['type'] != kind:
            line = proc.stdout.readline()
            self.assertTrue(line, f'ended before {kind}: {lines}')
            lines.append(json.loads(line))
        return lines

    def test_accept_progress_completion(self):
        def turn():
            self.fake.say('other thread', thread='thread-9')
            self.fake.say('other turn', turn='turn-9')
            self.fake.push('item/started', item=dict(type='commandExecution', command='ls'))
            self.fake.say('looking', phase='commentary')
            self.fake.say('the bug is here')
            self.fake.complete()
        self.fake.on_turn = turn
        schema = Path(self.cwd, 'schema.json')
        schema.write_text('{"type":"object"}')
        proc = self.spawn('run', '--cwd', self.cwd, '--sandbox', 'read-only', '--approval', 'never',
                          '--output-schema', str(schema), prompt='diagnose')
        code, lines = self.finish(proc)
        self.assertEqual(code, 0)
        self.assertEqual(lines[0], dict(type='accepted', threadId=THREAD, turnId=TURN))
        self.assertEqual([line['note'] for line in lines[1:-1]],
                         ['commandExecution started: ls', 'agentMessage completed', 'agentMessage completed'])
        self.assertEqual(lines[-1], dict(type='completed', status='completed', output='the bug is here',
                                         error=None, retryable=False))
        sent = dict(self.fake.requests)
        self.assertEqual((sent['thread/start']['sandbox'], sent['thread/start']['approvalPolicy']),
                         ('read-only', 'never'))
        self.assertEqual(sent['turn/start']['sandboxPolicy'], dict(type='readOnly', networkAccess=False))
        self.assertEqual(sent['turn/start']['approvalPolicy'], 'never')
        self.assertEqual(sent['turn/start']['outputSchema'], dict(type='object'))

    def test_workspace_write_policy_is_explicit(self):
        self.fake.on_turn = self.fake.complete
        code, _ = self.finish(self.run_job('workspace-write'))
        self.assertEqual(code, 0)
        policy = dict(self.fake.requests)['turn/start']['sandboxPolicy']
        self.assertEqual((policy['type'], policy['networkAccess'], policy['writableRoots']),
                         ('workspaceWrite', False, []))

    def test_failure(self):
        for info, retryable in (('serverOverloaded', True), ('usageLimitExceeded', False),
                                (dict(httpConnectionFailed={}), True)):
            with self.subTest(info=info):
                self.fake.status, self.fake.error = 'inProgress', None
                error = dict(message='boom', codexErrorInfo=info)
                self.fake.on_turn = lambda: self.fake.complete('failed', error)
                code, lines = self.finish(self.run_job())
                self.assertEqual(code, 1)
                self.assertEqual(lines[-1], dict(type='completed', status='failed', output='',
                                                 error='boom', retryable=retryable))

    def test_alive_then_signal_interrupts(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self.fake.status = 'inProgress'
                self.fake.requests.clear()
                proc = self.run_job(alive='0.3')
                self.read_until(proc, 'alive')
                proc.send_signal(signum)
                code, lines = self.finish(proc)
                self.assertEqual(code, 1)
                self.assertEqual((lines[-1]['type'], lines[-1]['status'], lines[-1]['error']),
                                 ('completed', 'interrupted', None))
                self.assertIn(('turn/interrupt', dict(threadId=THREAD, turnId=TURN)), self.fake.requests)

    def test_missed_completion_is_found_by_polling(self):
        self.fake.on_turn = lambda: (self.fake.items.append(
            dict(type='agentMessage', id='a', text='stored')), setattr(self.fake, 'status', 'completed'))
        code, lines = self.finish(self.run_job(alive='0.3'))
        self.assertEqual((code, lines[-1]['output']), (0, 'stored'))

    def test_closed_stdout_leaves_turn_running(self):
        proc = self.run_job(alive='0.2')
        self.read_until(proc, 'accepted')
        proc.stdout.close()
        self.assertEqual(proc.wait(timeout=10), 1)
        self.assertNotIn('turn/interrupt', self.fake.methods())

    def test_watch_running_turn(self):
        self.fake.on_turn = lambda: (self.fake.say('found it'), self.fake.complete())
        code, lines = self.finish(self.spawn('watch', THREAD, TURN))
        self.assertEqual(code, 0)
        self.assertEqual(lines[0], dict(type='accepted', threadId=THREAD, turnId=TURN))
        self.assertEqual(lines[-1]['output'], 'found it')
        self.assertEqual(dict(self.fake.requests)['thread/resume'], dict(threadId=THREAD, excludeTurns=True))
        self.assertNotIn('turn/start', self.fake.methods())

    def test_watch_finished_turn(self):
        self.fake.status, self.fake.loaded = 'completed', False
        self.fake.items = [dict(type='agentMessage', id='a', text='done earlier', phase='final_answer')]
        code, lines = self.finish(self.spawn('watch', THREAD, TURN))
        self.assertEqual(code, 0)
        self.assertEqual([line['type'] for line in lines], ['accepted', 'completed'])
        self.assertEqual(lines[-1]['output'], 'done earlier')
        self.assertNotIn('thread/resume', self.fake.methods())

    def test_watch_never_loads_an_unloaded_thread(self):
        self.fake.loaded = False
        code, lines = self.finish(self.spawn('watch', THREAD, TURN))
        self.assertEqual((code, lines[-1]['status'], lines[-1]['retryable']), (1, 'failed', True))
        self.assertNotIn('thread/resume', self.fake.methods())

    def test_watch_unknown_turn(self):
        code, lines = self.finish(self.spawn('watch', THREAD, 'nope'))
        self.assertEqual((code, len(lines), lines[0]['status'], lines[0]['retryable']), (1, 1, 'failed', False))

    def test_settings_mismatch_never_starts_a_turn(self):
        for field, value in (('sandbox', 'dangerFullAccess'), ('approval', 'on-request'), ('cwd', '/')):
            with self.subTest(field=field):
                self.fake.sandbox = self.fake.approval = None
                real, self.fake.requests = self.fake.cwd, []
                setattr(self.fake, field, value)
                code, lines = self.finish(self.run_job())
                self.fake.cwd = self.cwd
                self.assertEqual((code, lines[-1]['status'], lines[-1]['retryable']), (1, 'failed', False))
                self.assertIn('turn not started', lines[-1]['error'])
                self.assertNotIn('turn/start', self.fake.methods())

    def test_server_requests(self):
        def turn():
            self.fake.push('item/commandExecution/requestApproval', thread='thread-9', key=90)
            self.fake.push('item/commandExecution/requestApproval', turn='turn-9', key=91)
            self.fake.push('item/commandExecution/requestApproval', key=1)
            self.fake.push('item/fileChange/requestApproval', key=2)
            self.fake.push('item/permissions/requestApproval', key=3)
            self.fake.push('item/tool/requestUserInput', key=4)
            self.fake.push('item/tool/call', key=5)
            self.fake.push('mcpServer/elicitation/request', turn=None, key=6)
            self.fake.push('some/future/request', key=7)
            self.fake.push('item/completed', item=dict(type='subAgentActivity', agentThreadId='child'))
            self.fake.push('item/commandExecution/requestApproval', thread='child', turn='t', key=8)
            self.replies = {}
            while len(self.replies) < 8:
                reply = self.fake.replies.get(timeout=5)
                self.replies[reply['id']] = reply
            self.fake.complete()
        self.fake.on_turn = turn
        code, _ = self.finish(self.run_job())
        self.assertEqual(code, 0)
        self.assertEqual(sorted(self.replies), list(range(1, 9)))  # 90, 91 belong to others
        results = {key: reply.get('result') for key, reply in self.replies.items()}
        self.assertEqual(results[1], dict(decision='decline'))
        self.assertEqual(results[2], dict(decision='decline'))
        self.assertEqual(results[3], dict(permissions={}))
        self.assertEqual(results[4], dict(answers={}))
        self.assertEqual(results[5], dict(contentItems=[], success=False))
        self.assertEqual(results[6], dict(action='decline'))
        self.assertIn('error', self.replies[7])
        self.assertEqual(results[8], dict(decision='decline'))

    def test_interrupt(self):
        code, lines = self.finish(self.spawn('interrupt', THREAD, TURN))
        self.assertEqual((code, lines), (0, [dict(type='interrupted', threadId=THREAD, turnId=TURN,
                                                  status='interrupted')]))
        self.fake.requests.clear()
        self.fake.status = 'completed'
        code, lines = self.finish(self.spawn('interrupt', THREAD, TURN))
        self.assertEqual((code, lines[0]['type'], lines[0]['status']), (0, 'interrupted', 'completed'))
        self.assertNotIn('turn/interrupt', self.fake.methods())

    def test_connection_errors(self):
        code, lines = self.finish(self.run_job(socket=self.socket + '.missing'))
        self.assertEqual((code, lines[-1]['status'], lines[-1]['retryable']), (1, 'failed', True))
        self.fake.on_turn = lambda: [ws.close() for ws in self.fake.clients]
        code, lines = self.finish(self.run_job())
        self.assertEqual((code, lines[-1]['status'], lines[-1]['retryable']), (1, 'failed', True))
        self.assertIn('use watch', lines[-1]['error'])

    def test_usage_error_is_reported_as_json(self):
        proc = self.spawn('run', '--cwd', self.cwd, '--sandbox', 'danger-full-access', '--approval', 'never',
                          prompt='x')
        code, lines = self.finish(proc)
        self.assertEqual((code, lines[-1]['status'], lines[-1]['retryable']), (1, 'failed', False))
        self.assertEqual(self.fake.requests, [])


if __name__ == '__main__':
    unittest.main()
