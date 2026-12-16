"""Serial, session-isolated MatCreator runner. Never replay a chat submission."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from .oaw_core import PROMPTS, SUITES, Target, score, silicon


def save(path: Path, data: dict) -> None:
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


class RemoteError(RuntimeError):
    pass


class Client:
    def __init__(self, target: Target, reader: Path | None, *, run_id: str | None = None):
        self.target = target
        self.reader = reader
        self.run_id = run_id
        self.deadline = None

    def call(self, *args: str, read=False) -> dict:
        env = os.environ.copy()
        if read and self.reader:
            env['MATCREATOR_CONFIG'] = str(self.reader)
        timeout = 60 if self.deadline is None else min(60, self.deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError('Attempt deadline reached')
        result = subprocess.run(['matcreator', *args, '--json'], capture_output=True, env=env,
                                stdin=subprocess.DEVNULL, timeout=timeout)
        try:
            payload = json.loads(result.stdout)
        except (ValueError, UnicodeError) as exc:
            raise RemoteError(f'{args[:2]}: invalid CLI response (exit {result.returncode})') from exc
        if not isinstance(payload, dict):
            raise RemoteError(f'{args[:2]}: expected an object')
        if result.returncode:
            raise RemoteError(f"{args[:2]}: {payload.get('error', {}).get('code', result.returncode)}")
        return payload

    def session(self, action, *args):
        t = self.target
        return self.call('session', action, *args, '--endpoint', t.host, '--workspace', t.workspace,
                         '--chat', t.chat, read=action == 'evidence')

    def doctor(self):
        t = self.target
        for read in (False, True):
            auth = self.call('auth', 'status', read=read)
            if not auth.get('authenticated') or auth['host'] != t.host or auth['username'] != t.username:
                raise RemoteError('Unexpected account or host; check matcreator auth status')
            if auth['all_workspaces'] or auth['default_workspace_id'] != t.workspace:
                raise RemoteError('Require a PAT bound to the dedicated benchmark workspace')
            required = {'workspace:read', 'runs:read' if read else 'agents:run'}
            if not required.issubset(auth['scopes']):
                raise RemoteError(f"Missing scopes: {required.difference(auth['scopes'])}")
        listing = self.session('list')
        if listing['conversation_id'] != t.chat or not any(
                a['id'] == t.agent and a['connected'] and a['model'] == t.model for a in listing['agents']):
            raise RemoteError('Unexpected conversation or agent')
        if not listing['sessions']:
            raise RemoteError('Need an existing empty session to verify read access')
        self.session('evidence', listing['sessions'][0]['id'])


def ready(history: dict, evidence: dict, state: dict) -> bool:
    for data in (history, evidence):
        if any(data[key] != state[key] for key in ('session_id', 'conversation_id')):
            raise RemoteError('Session mismatch')
    if evidence['schema_version'] != 1 or history['has_before']:
        raise RemoteError('Unsupported evidence version or truncated conversation')
    runs = evidence['runs']
    if not runs or history['active_runs'] or history['deliveries']:
        return False
    if any(r['status'] not in ('succeeded', 'failed', 'cancelled', 'interrupted') for r in runs):
        return False
    ids = {r['run_id'] for r in runs}
    if any(r.get('final_message_id') and not any(m['id'] == r['final_message_id']
                                                for m in history['messages']) for r in runs):
        return False
    for job in evidence['jobs']:
        if job['source_run_id'] not in ids or job.get('tracking_released'):
            raise RemoteError('Unattributed or detached work; inspect before continuing')
        if job['status'] not in ('succeeded', 'failed', 'cancelled'):
            return False
        if job['notification_run_id'] and job['notification_run_id'] not in ids:
            return False
        if job['wake_requested'] and not job['notification_run_id']:
            return False
    return True


def attempt(client: Client, case: int, folder: Path) -> dict:
    folder.mkdir(mode=0o700)
    outputs = folder / 'outputs'
    outputs.mkdir()
    start = time.monotonic()
    t = client.target
    client.deadline = start + t.timeout_seconds
    nonce = uuid4().hex
    prompt = PROMPTS[case].format(nonce=nonce)
    state = {'case': case, 'status': 'STARTING', 'nonce': nonce, 'prompt': prompt,
             'lattice': 5.43 if case == 9 else 5.4 + int(nonce[:4], 16) / 1_000_000}
    path = folder / 'attempt.json'
    save(path, state)
    try:
        args = []
        if case in (4, 9):
            cif = folder / 'Si.cif'
            cif.write_text(silicon(state['lattice']), encoding='utf-8')
            args = ['--attach', str(cif)]
        provider = 'bench.compute' if case in (10, 11) else 'aliyun.acs-job'
        limit = 2 if case == 10 else int(5 <= case <= 11)
        title = f'CORE-{case:03}-{client.run_id or nonce}'
        session = client.session('new', '--title', title, '--agent', t.agent,
                                 '--job-budget', provider, str(limit))
        sid = session['session_id']
        if session['conversation_id'] != t.chat or session['participant_ids'] != [t.agent]:
            raise RemoteError('Unexpected new session participants')
        state.update(status='PREFLIGHT', session_id=sid, conversation_id=t.chat)
        save(path, state)
        initial = client.session('evidence', sid)
        if (initial['session_id'] != sid or initial['conversation_id'] != t.chat or initial['runs']
                or initial['jobs'] or initial.get('job_budget') != {'provider': provider, 'remaining': limit}):
            raise RemoteError('Session not empty or managed job budget not confirmed')
        state.update(status='SENDING')
        save(path, state)
        sent = client.call('chat', 'send', prompt, '--no-wait', '--session', sid, '--agent', t.agent,
                           '--endpoint', t.host, '--workspace', t.workspace, '--chat', t.chat, *args)
        if sent['session_id'] != sid or sent['agent_id'] != t.agent or sent['status'] != 'sent':
            raise RemoteError('Unconfirmed submission')
        state.update(status='WAITING', message_id=sent['message_id'])
        save(path, state)
        while True:
            history = client.session('history', sid)
            evidence = client.session('evidence', sid)
            state['evidence'] = evidence
            save(path, state)
            if ready(history, evidence, state):
                # Re-read the timeline after observing terminal Runs, not before their final replies.
                history = client.session('history', sid)
                if ready(history, evidence, state):
                    break
            time.sleep(min(2, max(0, client.deadline - time.monotonic())))
        messages = history['messages']
        if [m['id'] for m in messages if m['sender_kind'] == 'user'] != [sent['message_id']]:
            raise RemoteError('Unexpected user messages in benchmark session')
        turns = [r for r in evidence['runs'] if r['agent_id'] == t.agent
                 and (not r['parent_run_id'] or r.get('continuation'))]
        if not turns or turns[0]['parent_run_id']:
            raise RemoteError('No root Run for the requested agent')
        replies = [m for m in messages if m['sender_kind'] == 'agent' and m['sender_id'] == t.agent
                   and m['is_final'] and m['run_id'] == turns[-1]['run_id']]
        state.update(answer=replies[-1]['content'] if replies else '',
                     reply_run_id=turns[-1]['run_id'] if replies else None)
        inputs = {a['version_id'] for a in sent['attachments']}
        state['attachments'] = []
        for msg in replies:
            for file in msg['attachments']:
                if file['version_id'] in inputs or file['name'] not in ('INPUT', 'POSCAR', 'stdout.log'):
                    continue
                dest = outputs / file['name']
                if dest.exists() or not 0 < file['size_bytes'] <= 16 * 1024 * 1024:
                    raise RemoteError('Duplicate, empty or oversized attachment')
                client.session('download', sid, file['version_id'], '--path', file['path'], '--out', str(dest))
                if dest.stat().st_size != file['size_bytes']:
                    raise RemoteError('Incomplete attachment')
                state['attachments'].append(file)
        state['duration_ms'] = round((time.monotonic() - start) * 1000)
        state.update(score(case, t, state, outputs))
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        state.update(status='TIMEOUT', error=type(exc).__name__)
    except (RemoteError, OSError, KeyError, ValueError, TypeError) as exc:
        state.update(status='INCONCLUSIVE', error=str(exc))
    finally:
        client.deadline = None
        save(path, state)
    return state


def report(folder: Path) -> dict:
    manifest = json.loads((folder / 'run.json').read_text())
    cases = {}
    for case in manifest['cases']:
        statuses = []
        for i in range(manifest['repeat']):
            path = folder / f'{case:03}-{i}' / 'attempt.json'
            statuses.append(json.loads(path.read_text())['status'] if path.exists() else 'NOT_RUN')
        cases[f'CORE-{case:03}'] = statuses
    breakdown = {}
    for name, numbers in SUITES.items():
        rows = [s for n in numbers for s in cases.get(f'CORE-{n:03}', [])]
        if rows and name != 'core':
            breakdown[name] = {'passed': rows.count('PASS'), 'planned': len(rows)}
    return {'cases': cases, 'breakdown': breakdown, 'passed': sum(s.count('PASS') for s in cases.values()),
            'planned': len(cases) * manifest['repeat'],
            'all_pass': sum(set(s) == {'PASS'} for s in cases.values())}


def serve_basic(client: Client, root: Path):
    import httpx
    from uuid import UUID
    from open_agent_world.cli.config import get_host_context

    t = client.target
    if t.max_paid_jobs != 0:
        raise ValueError('Operations runner requires a zero paid job budget')
    client.doctor()
    host, entry = get_host_context(t.host)
    with httpx.Client(base_url=host, trust_env=False, timeout=150,
                      headers={'Authorization': 'Bearer ' + entry['token']}) as http:
        def send(**update):
            response = http.post('/hosting/benchmark/runner', json=update)
            response.raise_for_status()
            return response.json()

        while True:
            claimed = send(action='claim', agent=t.agent, chat=t.chat)
            if not claimed['id']:
                time.sleep(5)
                continue
            rid = str(UUID(claimed['id']))
            results = []

            def proceed():
                while True:
                    status = send(action='next', id=rid)['status']
                    if status == 'paused':
                        time.sleep(3)
                    elif status in ('running', 'terminated'):
                        return status == 'running'
                    else:
                        raise RemoteError('Unexpected run control state')

            def progress(state, stopped):
                failed = [key for group in ('execution', 'outcome') for key, ok in state.get(group, {}).items()
                          if not ok]
                results.append(dict(status=state['status'], session_id=state.get('session_id'), duration_ms=state.get('duration_ms'),
                                    failed=failed + state.get('missing', [])))
                send(action='error' if stopped else 'progress', id=rid, results=results)

            try:
                target = t.model_copy(update={'timeout_seconds': claimed['timeout'],
                                              'agent': str(UUID(claimed.get('agent', t.agent))),
                                              'chat': str(UUID(claimed.get('chat', t.chat)))})
                active = Client(target, client.reader, run_id=rid)
                run_cases(active, root / rid, list(SUITES['basic']), 1, progress, proceed)
            except (RemoteError, ValueError, OSError, subprocess.TimeoutExpired):
                send(action='error', id=rid, results=results)
                raise


def main(args):
    if args.action == 'report':
        print(json.dumps(report(args.folder), indent=2))
        return
    if args.action == 'compare':
        a, b = report(args.baseline), report(args.candidate)
        if a['cases'].keys() != b['cases'].keys() or a['planned'] != b['planned']:
            raise SystemExit('Select runs with identical cases and repeat counts')
        print(json.dumps({key: {'baseline': rows, 'candidate': b['cases'][key],
                                'delta_passes': b['cases'][key].count('PASS') - rows.count('PASS')}
                          for key, rows in a['cases'].items()}, indent=2))
        return
    t = Target.model_validate_json(args.target.read_text())
    client = Client(t, args.reader_config)
    if args.action == 'serve-basic':
        return serve_basic(client, args.out)
    if args.action == 'doctor':
        client.doctor()
        print('Account, workspace, conversation and agent verified.')
        return
    cases = [args.case] if args.case else list(SUITES[args.suite])
    paid = sum(5 <= c <= 9 for c in cases) * args.repeat
    if args.repeat < 1 or paid > t.max_paid_jobs or (paid and not args.allow_paid_compute):
        raise SystemExit('Invalid repeat count or paid suite not explicitly allowed within job budget')
    if 9 in cases and t.si_energy_ev is None:
        raise SystemExit('Configure si_energy_ev for the calibrated 8-atom cell')
    summary = run_cases(client, args.out, cases, args.repeat)
    print(json.dumps(summary, indent=2))
    if summary['passed'] != summary['planned']:
        raise SystemExit(1)


def run_cases(client, folder, cases, repeat, progress=None, proceed=None):
    client.doctor()
    folder.mkdir(parents=True, exist_ok=False, mode=0o700)
    save(folder / 'run.json', {'suite_version': 1, 'cases': cases, 'repeat': repeat,
                               'target': client.target.model_dump()})
    for i in range(repeat):
        for case in cases:
            if proceed and not proceed():
                return report(folder)
            state = attempt(client, case, folder / f'{case:03}-{i}')
            print(f"CORE-{case:03} #{i + 1} {state['status']}", flush=True)
            stopped = (state['status'] not in ('PASS', 'FAIL') or not state['execution'].get('job_count', True)
                       or not state['execution'].get('no_managed_jobs', True))
            if progress:
                progress(state, stopped)
            if stopped:
                raise SystemExit(f'Stopped. Inspect {folder} and reconcile external work before retrying.')
    return report(folder)


def add_parser(subparsers):
    parser = subparsers.add_parser('oaw', help='Run MatCreator Core against a dedicated workspace')
    parser.set_defaults(func=main)
    actions = parser.add_subparsers(dest='action', required=True)
    command = actions.add_parser('run')
    service = actions.add_parser('serve-basic')
    service.add_argument('--out', type=Path, required=True)
    for action in (actions.add_parser('doctor'), command, service):
        action.add_argument('--target', type=Path, required=True)
        action.add_argument('--reader-config', type=Path)
    selection = command.add_mutually_exclusive_group()
    selection.add_argument('--suite', choices=SUITES, default='basic')
    selection.add_argument('--case', type=int, choices=PROMPTS)
    command.add_argument('--out', type=Path, required=True)
    command.add_argument('--repeat', type=int, default=1)
    command.add_argument('--allow-paid-compute', action='store_true')
    actions.add_parser('report').add_argument('folder', type=Path)
    compare = actions.add_parser('compare')
    compare.add_argument('baseline', type=Path)
    compare.add_argument('candidate', type=Path)
