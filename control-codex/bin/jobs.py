"""Headless Codex turns for job runners: run, watch, interrupt. JSONL on stdout, diagnostics on stderr.

Method and field names follow `codex app-server generate-json-schema` (codex-cli 0.180.0).
"""
import argparse
from collections import deque
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import sys
import time

from websockets.exceptions import WebSocketException

from deliver import connect

POLL = .2
ALIVE_EVERY = float(os.getenv('CODEXCTL_ALIVE_SECONDS') or 10)  # override is for tests
INTERRUPT_WAIT = 10

# turn/start takes a full policy; thread/start and its response use the mode and policy type.
POLICIES = {
    'read-only': dict(type='readOnly', networkAccess=False),
    'workspace-write': dict(type='workspaceWrite', writableRoots=[], networkAccess=False,
                            excludeTmpdirEnvVar=False, excludeSlashTmp=False),
}
DECLINES = {
    'item/commandExecution/requestApproval': dict(decision='decline'),
    'item/fileChange/requestApproval': dict(decision='decline'),
    'item/permissions/requestApproval': dict(permissions={}),
    'item/tool/requestUserInput': dict(answers={}),
    'item/tool/call': dict(contentItems=[], success=False),
    'mcpServer/elicitation/request': dict(action='decline'),
    'applyPatchApproval': dict(decision='denied'),
    'execCommandApproval': dict(decision='denied'),
}
RETRYABLE = {'serverOverloaded', 'rateLimitExceeded', 'flexUnavailable', 'internalServerError',
             'policyCapacityUnavailable', 'httpConnectionFailed', 'responseStreamConnectionFailed',
             'responseStreamDisconnected', 'responseTooManyFailedAttempts'}


class Rejected(Exception):
    """A refusal that retrying will not fix."""


class Unavailable(Exception):
    """A failure worth retrying."""


class Stop(Exception):
    """Signalled while no turn can exist yet."""


def log(text):
    try:
        print(f'codexctl: {text}', file=sys.stderr, flush=True)
    except OSError:
        pass


def final_message(messages):
    finals = [m for m in messages if m.get('phase') == 'final_answer']
    return (finals or messages or [None])[-1]


def describe(method, params):
    item = params.get('item')
    if item:
        detail = item.get('command') or item.get('tool') or ''
        note = f"{item['type']} {method.rsplit('/', 1)[-1]}" + (f': {detail}' if detail else '')
    elif method == 'error':
        note = f"error: {params['error']['message']}" + (' (retrying)' if params['willRetry'] else '')
    else:
        note = method
    return ' '.join(note.split())[:160]


class Job:
    def __init__(self):
        self.rpc = self.thread = self.turn = self.done = self.last_error = None
        self.inbox = deque()
        self.children = set()  # subagent threads spawned under ours
        self.messages = []
        self.stopping = self.reading = self.sent = self.quiet = False

    def emit(self, kind, **data):
        try:
            print(json.dumps(dict(type=kind, **data)), flush=True)
        except OSError:
            # The reader is gone. Unless asked to stop, leave the turn running for `watch`.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            if not self.stopping:
                log('stdout closed; leaving the turn running')
                raise SystemExit(1)

    def on_signal(self, signum, frame):
        self.stopping = True
        if self.reading:
            raise Stop

    def open(self, stack, socket):
        self.rpc = connect(stack, socket, self.on_message)

    def on_message(self, ws, msg):
        method, params = msg.get('method'), msg.get('params') or {}
        if not method:
            return
        if 'id' in msg:
            return self.answer(ws, msg['id'], method, params)
        ours = {self.thread, *self.children} - {None}
        if method == 'thread/started' and params['thread'].get('parentThreadId') in ours:
            self.children.add(params['thread']['id'])
        item = params.get('item') or {}
        if params.get('threadId') in ours:
            if item.get('type') == 'collabAgentToolCall':
                self.children.update(item.get('receiverThreadIds') or [])
            elif item.get('type') == 'subAgentActivity':
                self.children.add(item['agentThreadId'])
        self.inbox.append(msg)

    def answer(self, ws, key, method, params):
        """Decline requests for our turn. Never call rpc here: it may be running inside one."""
        thread = params.get('threadId') or params.get('conversationId')
        if thread:
            if thread == self.thread:
                if self.turn and params.get('turnId') not in (None, self.turn):
                    return
            elif thread not in self.children:
                return  # someone else's thread: any reply here would decide it for them
        reply = dict(id=key)
        if method in DECLINES:
            reply['result'] = DECLINES[method]
        else:
            reply['error'] = dict(code=-32601, message='codexctl is headless; request refused')
        ws.send(json.dumps(reply))
        log(f'declined {method}')

    def pump(self):
        try:
            raw = self.rpc.ws.recv(timeout=POLL)
        except TimeoutError:
            return
        self.on_message(self.rpc.ws, json.loads(raw))

    def drain(self):
        while self.inbox:
            msg = self.inbox.popleft()
            method, params = msg['method'], msg.get('params') or {}
            turn = params.get('turn') or {}
            if params.get('threadId') != self.thread or params.get('turnId', turn.get('id')) != self.turn:
                continue
            if method == 'turn/completed':
                self.done = turn
                continue
            item = params.get('item') or {}
            if method == 'item/completed' and item.get('type') == 'agentMessage':
                self.messages.append(item)
            if method == 'error':
                self.last_error = params['error']
            if not self.quiet:
                self.emit('progress', note=describe(method, params))

    def find_turn(self, view='notLoaded'):
        cursor = None
        while True:
            try:
                page = self.rpc('thread/turns/list', threadId=self.thread, cursor=cursor, limit=20,
                                sortDirection='desc', itemsView=view)
            except RuntimeError as exc:
                if 'not materialized' in str(exc):
                    return None
                raise
            for turn in page['data']:
                if turn['id'] == self.turn:
                    return turn
            cursor = page.get('nextCursor')
            if not cursor:
                return None

    def ended(self):
        """The turn as stored by the server, if it is over."""
        turn = self.find_turn()
        self.drain()
        if self.done:
            return self.done
        return turn if turn and turn['status'] != 'inProgress' else None

    def follow(self):
        beat = time.monotonic() + ALIVE_EVERY
        while True:
            self.drain()
            if self.done:
                return self.done
            if self.stopping:
                return self.stop_turn()
            if time.monotonic() >= beat:
                # Asking the server keeps `alive` honest and covers a missed turn/completed.
                turn = self.ended()
                if turn:
                    return turn
                self.emit('alive')
                beat = time.monotonic() + ALIVE_EVERY
            self.pump()

    def stop_turn(self):
        deadline = time.monotonic() + INTERRUPT_WAIT
        retry, error = 0, ''
        while time.monotonic() < deadline:
            self.drain()
            if self.done:
                return self.done
            if time.monotonic() >= retry:
                retry = time.monotonic() + 1
                try:
                    self.rpc('turn/interrupt', threadId=self.thread, turnId=self.turn)
                except RuntimeError as exc:  # already over, or not yet interruptible
                    error = str(exc)
                turn = self.ended()
                if turn:
                    return turn
            self.pump()
        return dict(status='interrupted', unconfirmed=True,
                    error=dict(message=f'interrupt not confirmed {error}'.strip()))

    def finish(self, turn):
        status = turn['status']
        final = final_message(self.messages)
        if self.turn and not (final and final.get('phase') == 'final_answer'):
            try:
                stored = self.find_turn('summary') or {}
                items = [i for i in stored.get('items', []) if i.get('type') == 'agentMessage']
                final = final_message(items) or final
            except Exception as exc:
                log(f'could not read the stored turn: {exc!r}')
        error = turn.get('error') or (self.last_error if status == 'failed' else None) or {}
        info = error.get('codexErrorInfo') or (self.last_error or {}).get('codexErrorInfo')
        code = next(iter(info), None) if isinstance(info, dict) else info
        message = ': '.join(filter(None, (error.get('message'), error.get('additionalDetails'))))
        if status == 'failed' and not message:
            message = 'turn failed without an error message'
        return self.completed(status, (final or {}).get('text', ''), message or None,
                              status == 'failed' and code in RETRYABLE)

    def completed(self, status, output='', error=None, retryable=False):
        self.emit('completed', status=status, output=output, error=error, retryable=retryable)
        return 0 if status == 'completed' else 1

    def start(self, stack, args, prompt, cwd, schema):
        self.open(stack, args.socket)
        if self.stopping:
            raise Stop
        started = self.rpc('thread/start', cwd=cwd, sandbox=args.sandbox,
                           approvalPolicy=args.approval, approvalsReviewer='user')
        self.thread = started['thread']['id']
        log(f'thread {self.thread}')
        expected = POLICIES[args.sandbox]['type']
        got = started['sandbox']['type'], started['approvalPolicy'], os.path.realpath(started['cwd'])
        if got != (expected, args.approval, cwd):
            raise Rejected(f'server did not apply the requested settings: wanted sandbox={expected} '
                           f'approval={args.approval} cwd={cwd}, got sandbox={got[0]} '
                           f'approval={got[1]} cwd={got[2]}; turn not started')
        if self.stopping:
            raise Stop
        params = dict(threadId=self.thread, cwd=cwd, approvalPolicy=args.approval,
                      approvalsReviewer='user', sandboxPolicy=POLICIES[args.sandbox],
                      input=[dict(type='text', text=prompt, text_elements=[])])
        if schema is not None:
            params['outputSchema'] = schema
        self.sent = True
        self.turn = self.rpc('turn/start', **params)['turn']['id']
        self.emit('accepted', threadId=self.thread, turnId=self.turn)
        return self.follow()

    def watch(self, stack, args):
        self.thread, self.turn = args.thread, args.turn
        self.open(stack, args.socket)
        info = self.rpc('thread/read', threadId=self.thread, includeTurns=False)['thread']
        turn = self.find_turn()
        if not turn:
            raise Rejected('turn not found on this thread')
        self.emit('accepted', threadId=self.thread, turnId=self.turn)
        if turn['status'] != 'inProgress':
            return turn
        if info['status']['type'] == 'notLoaded':  # resuming would load it with config defaults
            raise Unavailable('turn is not running on this app server')
        self.rpc('thread/resume', threadId=self.thread, excludeTurns=True)  # subscribes to events
        return self.ended() or self.follow()

    def interrupt(self, stack, args):
        self.thread, self.turn, self.quiet = args.thread, args.turn, True
        self.open(stack, args.socket)
        info = self.rpc('thread/read', threadId=self.thread, includeTurns=False)['thread']
        turn = self.find_turn()
        if not turn:
            raise Rejected('turn not found on this thread')
        if turn['status'] == 'inProgress' and info['status']['type'] != 'notLoaded':
            turn = self.stop_turn()
            if turn.get('unconfirmed'):
                raise Unavailable(turn['error']['message'])
        self.emit('interrupted', threadId=self.thread, turnId=self.turn, status=turn['status'])
        return 0

    def stop_orphan(self, socket):
        """turn/start went unanswered: interrupt whatever it began on our new thread."""
        try:
            with ExitStack() as stack:
                rpc = connect(stack, socket)
                for turn in rpc('thread/turns/list', threadId=self.thread)['data']:
                    if turn['status'] == 'inProgress':
                        rpc('turn/interrupt', threadId=self.thread, turnId=turn['id'])
        except Exception as exc:
            log(f'could not check thread {self.thread} for a running turn: {exc!r}')


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        raise Rejected(message)


def parse(argv):
    home = Path(os.getenv('CODEX_HOME') or Path.home() / '.codex')
    common = Parser(add_help=False)
    common.add_argument('--socket', default=str(home / 'app-server-control/app-server-control.sock'))
    parser = Parser(prog='codexctl', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run', parents=[common], help='start a turn; prompt on stdin')
    run.add_argument('--cwd', required=True)
    run.add_argument('--sandbox', required=True, choices=list(POLICIES))
    run.add_argument('--approval', required=True, choices=['never'])
    run.add_argument('--output-schema', metavar='FILE')
    for name in ('watch', 'interrupt'):
        sub = commands.add_parser(name, parents=[common])
        sub.add_argument('thread', metavar='THREAD_ID')
        sub.add_argument('turn', metavar='TURN_ID')
    return parser.parse_args(argv)


def read_inputs(job, args):
    try:
        cwd = os.path.realpath(args.cwd, strict=True)
        if not os.path.isdir(cwd):
            raise Rejected(f'not a directory: {args.cwd}')
        schema = json.loads(Path(args.output_schema).read_text()) if args.output_schema else None
        job.reading = True
        if job.stopping:
            raise Stop
        prompt = sys.stdin.read()
    except (OSError, ValueError) as exc:
        raise Rejected(str(exc)) from exc
    finally:
        job.reading = False
    if not prompt.strip():
        raise Rejected('empty prompt on stdin')
    return prompt, cwd, schema


def main(argv):
    job = Job()
    if argv[:1] != ['interrupt']:
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, job.on_signal)
    args = None
    try:
        args = parse(argv)
        inputs = read_inputs(job, args) if args.command == 'run' else None
        with ExitStack() as stack:
            if args.command == 'interrupt':
                return job.interrupt(stack, args)
            turn = job.start(stack, args, *inputs) if inputs else job.watch(stack, args)
            return job.finish(turn)
    except Stop:
        return job.completed('interrupted')
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        retryable = isinstance(exc, (Unavailable, OSError, WebSocketException))
        if job.sent and not job.turn:
            job.stop_orphan(args.socket)
            error = f'turn/start not confirmed on thread {job.thread}: {error}'
            retryable = False
        elif job.turn and args.command != 'interrupt' and isinstance(exc, (OSError, WebSocketException)):
            error = f'connection lost, the turn may still be running (use watch): {error}'
        log(error)
        if job.stopping:
            return job.completed('interrupted', error=f'interrupt not confirmed: {error}')
        return job.completed('failed', error=error, retryable=retryable)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
