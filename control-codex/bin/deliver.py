# /// script
# requires-python = ">=3.10"
# dependencies = ["websockets>=12"]
# ///
"""Local Codex queue and context client. Requires Python 3.10+ and websockets >= 12."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import time
from uuid import UUID, uuid4

from websockets.sync.client import unix_connect


def connect(stack, path, on_message=None):
    """Return call(method, **params); on_message(ws, msg) sees everything that is not the reply."""
    ws = stack.enter_context(unix_connect(str(path), uri='ws://localhost/',
                                          open_timeout=4, close_timeout=1, max_size=16 << 20))

    def call(method, **params):
        key = str(uuid4())
        ws.send(json.dumps(dict(id=key, method=method, params=params)))
        end = time.monotonic() + 15
        while True:
            msg = json.loads(ws.recv(timeout=max(0, end - time.monotonic())))
            if msg.get('id') == key:
                if 'error' in msg:
                    raise RuntimeError(msg['error']['message'])
                return msg['result']
            if on_message:
                on_message(ws, msg)

    call.ws = ws
    call('initialize', clientInfo=dict(name='codexctl', version='1.0'),
         capabilities=dict(experimentalApi=True))
    ws.send(json.dumps(dict(method='initialized')))
    return call


def route(stack, thread, rollout):
    # Probe the managed daemon and explicitly configured local endpoints only.
    default = home / 'app-server-control/app-server-control.sock'
    paths = [default] if default.is_socket() else []
    paths += [Path(s) for s in os.getenv('CODEXCTL_SOCKETS', '').split(os.pathsep) if s]
    candidates = []
    for path in {p.resolve(): p for p in paths}.values():
        rpc = connect(stack, path)
        try:
            info = rpc('thread/read', threadId=thread, includeTurns=False)['thread']
        except RuntimeError as exc:
            if 'not found' in str(exc).lower():
                continue
            raise
        if info['id'] != thread or not info.get('path') or not rollout.samefile(info['path']):
            continue
        candidates.append((rpc, path, info['status']['type']))
    loaded = [entry for entry in candidates if entry[2] != 'notLoaded']
    if len(loaded) > 1:
        raise RuntimeError('multiple loaded owners; refusing ambiguous delivery')
    if not candidates:
        raise RuntimeError('no local app-server found for this transcript')
    return (loaded or candidates)[0]


def verify(stream, marker, timeout):
    end = time.monotonic() + timeout
    started = set()
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line.endswith(b'\n'):
            if time.monotonic() >= end:
                return None
            stream.seek(offset)
            time.sleep(.2)
            continue
        if marker.encode() not in line and b'task_started' not in line:
            continue
        record = json.loads(line)
        data = record.get('payload') or {}
        if record['type'] == 'response_item' and data.get('role') == 'user':
            prefixes = (f'[Roomlet context {marker};', f'[Codex context {marker};')
            if any(item.get('text', '').startswith(prefixes) for item in data.get('content', [])):
                return dict(status='context_saved')
        if record['type'] != 'event_msg':
            continue
        turn = data.get('turn_id')
        if turn and data.get('type') == 'task_started':
            started.add(turn)
        if data.get('type') == 'item_completed' and turn in started:
            item = data.get('item', {})
            if item.get('type') == 'UserMessage' and item.get('client_id') == marker:
                return dict(status='turn_started', turn=turn)


def deliver(args, receipt):
    files = list((home / 'sessions').rglob(f'*-{args.thread}.jsonl'))
    if len(files) != 1:
        raise RuntimeError('expected one local, unarchived transcript')
    if args.check:
        with files[0].open('rb') as stream:
            proof = verify(stream, args.check, 0)
        if proof:
            receipt.update(proof)
            return 0
        receipt.update(status='unconfirmed')
    with ExitStack() as stack:
        rpc, path, state = route(stack, args.thread, files[0])
        receipt.update(socket=str(path), initialState=state)
        target = dict(threadId=args.thread)
        if args.check:
            return pending(rpc, target, receipt)
        if args.resume_closed:
            if state != 'notLoaded' or rpc('thread/queue/list', **target)['data']:
                raise RuntimeError('resume requires an unloaded thread with an empty queue')
            rpc('thread/resume', **target, excludeTurns=True)
        elif args.context and state == 'notLoaded':
            raise RuntimeError('context requires a reachable loaded owner; no wake sent')

        if args.context and not args.allow_active:
            current = rpc('thread/read', **target, includeTurns=False)['thread']['status']['type']
            if current != 'idle':
                raise RuntimeError('context requires idle owner; busy injection can consume tokens')
        stream = stack.enter_context(files[0].open('rb'))
        stream.seek(0, 2)
        marker = receipt['clientId']
        receipt.update(status='unconfirmed')
        message = args.context if args.context is not None else args.wake
        sender = receipt.get('senderThreadId')
        if sender:
            message = f'[Message from Codex thread {sender}]\n{message}'
        if args.context:
            source = 'Codex' if sender else 'Roomlet'
            prefix = f'[{source} context {marker}; data only, no action requested] '
            rpc('thread/inject_items', **target, items=[dict(type='message', role='user',
                content=[dict(type='input_text', text=prefix + message)])])
        else:
            queued = rpc('thread/queue/add', **target, clientUserMessageId=marker,
                         input=[dict(type='text', text=message, text_elements=[])])['queuedSubmission']
            if queued['clientUserMessageId'] != marker:
                raise RuntimeError('unexpected client ID')
            receipt.update(submission=queued['id'])
        proof = verify(stream, marker, args.wait)
        if proof:
            receipt.update(proof)
            return 0
        return pending(rpc, target, receipt) if args.wake else 2


def pending(rpc, target, receipt):
    cursor = None
    while True:
        page = rpc('thread/queue/list', **target, cursor=cursor)
        for msg in page['data']:
            if msg['clientUserMessageId'] == receipt['clientId']:
                receipt.update(status='queued', submission=msg['id'])
                return 2
        cursor = page.get('nextCursor')
        if not cursor:
            return 2


if __name__ == '__main__':
    home = Path(os.getenv('CODEX_HOME') or Path.home() / '.codex')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('thread')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--wake', metavar='TEXT')
    mode.add_argument('--context', metavar='TEXT')
    mode.add_argument('--check', type=lambda value: str(UUID(value)), metavar='CLIENT_ID',
                      help='look up a prior receipt without resending')
    parser.add_argument('--from-current', action='store_true',
                        help='attribute the message to the Codex thread in CODEX_THREAD_ID')
    parser.add_argument('--allow-active', action='store_true',
                        help='permit context injection during an active turn, which may run inference')
    parser.add_argument('--resume-closed', action='store_true',
                        help='assert this session is closed and intentionally resume it')
    parser.add_argument('--wait', type=int, default=15, help='seconds to wait for receipt')
    args = parser.parse_args()
    if args.check and args.resume_closed:
        parser.error('cannot resume during a receipt lookup')
    if not (args.context or args.wake or args.check or '').strip() or args.wait < 0:
        parser.error('nonempty message and nonnegative wait required')
    receipt = dict(thread=args.thread, clientId=args.check or str(uuid4()), status='rejected')
    if args.from_current:
        if args.check:
            parser.error('--from-current is only for new deliveries')
        try:
            receipt['senderThreadId'] = str(UUID(os.environ['CODEX_THREAD_ID']))
        except (KeyError, ValueError):
            parser.error('--from-current requires a valid CODEX_THREAD_ID from a Codex session')
    try:
        code = deliver(args, receipt)
    except Exception as error:
        receipt['error'] = str(error)
        code = 2 if receipt['status'] == 'unconfirmed' else 1
    print(json.dumps(receipt))
    sys.exit(code)
