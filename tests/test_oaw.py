import hashlib
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from mat_bench.oaw import Client, attempt, ready, report, run_cases, save
from mat_bench.oaw_core import Target, score


@pytest.fixture
def target():
    return Target(host='https://test.invalid', username='bench', workspace='w', chat='c', agent='a',
                  version='v1', model='mock', images=['python', 'abacus'], cpu_profile='cpu',
                  abacus_image='abacus', si_energy_ev=-900)


def evidence():
    return dict(schema_version=1, session_id='s', conversation_id='c', jobs=[], runs=[
        dict(run_id='r', agent_id='a', parent_run_id=None, status='succeeded',
             tool_calls_truncated=False, tool_calls=[])])


def test_terminate_between_cases_keeps_first_result(target, tmp_path, monkeypatch):
    client = Client(target, None)
    monkeypatch.setattr(client, 'doctor', lambda: None)
    seen = []

    def complete(client, case, folder):
        seen.append(case)
        folder.mkdir()
        result = dict(status='PASS', execution={})
        save(folder / 'attempt.json', result)
        return result

    monkeypatch.setattr('mat_bench.oaw.attempt', complete)
    decisions = iter([True, False])
    summary = run_cases(client, tmp_path / 'run', [1, 2, 3, 4], 1, proceed=lambda: next(decisions))
    assert seen == [1]
    assert summary['passed'] == 1 and summary['cases']['CORE-002'] == ['NOT_RUN']


def test_cli_uses_only_new_agent_attachments(target, tmp_path, monkeypatch):
    def cli(argv, **kwargs):
        assert argv[0] == 'matcreator' and argv[-1] == '--json'
        action = argv[2]
        session = dict(conversation_id='c', session_id='s')
        if action == 'new':
            assert argv[argv.index('--title') + 1] == 'CORE-012-run-uuid'
            assert argv[argv.index('--job-budget') + 1:][:2] == ['aliyun.acs-job', '0']
            data = dict(session, participant_ids=['a'])
        elif action == 'send':
            sent.append(True)
            assert '--no-wait' in argv and '--session' in argv
            data = dict(session, status='sent', agent_id='a', message_id='m', attachments=[])
        elif action == 'history':
            data = dict(session, active_runs=[], deliveries=[], has_before=False, messages=[
                dict(id='m', sender_kind='user'),
                dict(sender_kind='agent', sender_id='a', is_final=True, run_id='r', content='Done',
                     attachments=[dict(name='INPUT', version_id='v', path='remote/INPUT', size_bytes=len(content))])])
        elif action == 'download':
            assert argv[3:5] == ['s', 'v']
            Path(argv[argv.index('--out') + 1]).write_bytes(content)
            data = {}
        else:
            assert action == 'evidence'
            data = evidence()
            if not sent:
                data.update(runs=[], job_budget={'provider': 'aliyun.acs-job', 'remaining': 0})
        return CompletedProcess(argv, 0, json.dumps(data).encode())

    sent = []
    content = b'INPUT_PARAMETERS\ncalculation scf\ndft_functional pbe\necutwfc 60\n'
    monkeypatch.setattr('subprocess.run', cli)
    save(tmp_path / 'run.json', {'repeat': 2, 'cases': [12]})
    result = attempt(Client(target, None, run_id='run-uuid'), 12, tmp_path / '012-0')
    assert result['status'] == 'PASS', result
    assert report(tmp_path)['cases'] == {'CORE-012': ['PASS', 'NOT_RUN']}


def test_running_and_wake_pending_are_not_completion():
    data = evidence()
    page = dict(session_id='s', conversation_id='c', has_before=False, active_runs=[], deliveries=[])
    job = dict(source_run_id='r', status='running', wake_requested=True, notification_run_id=None)
    data['jobs'].append(job)
    assert not ready(page, data, page)
    job['status'] = 'succeeded'
    assert not ready(page, data, page)
    job['notification_run_id'] = 'r2'
    data['runs'].append(dict(run_id='r2', status='succeeded'))
    assert ready(page, data, page)


@pytest.mark.parametrize('case', range(1, 13))
def test_core_success_and_negative(case, target, tmp_path):
    data = evidence()
    data['runs'][0]['tool_calls'] = [dict(name='execute_command', exit_code=0, completed_at=1),
                                    dict(name='list_compute_resources', completed_at=2)]
    answer = {1: 'python\nabacus', 2: 'abacus\ncpu', 3: '338350', 6: 'abacus cpu', 8: '338350',
              9: '-900.0 eV'}.get(case, 'external')
    state = dict(evidence=data, prompt='test', duration_ms=100, answer=answer, reply_run_id='r',
                 nonce='marker', lattice=5.43)
    if case == 4:
        (tmp_path / 'POSCAR').write_text(
            'Si\n5.43\n1 0 0\n0 1 0\n0 0 1\nSi\n8\nDirect\n0 0 0\n0 .5 .5\n.5 0 .5\n.5 .5 0\n'
            '.25 .25 .25\n.25 .75 .75\n.75 .25 .75\n.75 .75 .25\n')
    if case == 12:
        (tmp_path / 'INPUT').write_text('INPUT_PARAMETERS\ncalculation scf\ndft_functional pbe\necutwfc 60')
    if 5 <= case <= 11:
        data['runs'][0]['tool_calls'].append(dict(name='submit_background_job', completed_at=3))
        log = {7: 'marker', 8: '338350', 9: 'charge density convergence is achieved\n!FINAL_ETOT_IS -900 eV'}
        content = log.get(case, '').encode()
        (tmp_path / 'stdout.log').write_bytes(content)
        job = dict(external_id='external', provider='aliyun.acs-job' if case < 10 else 'bench.compute',
                   gpu='0', origin='reconciled' if case == 11 else 'submitted', status='succeeded',
                   compute_profile_id='cpu', image_profile_id='abacus', output_synced=True,
                   stdout_sha256=hashlib.sha256(content).hexdigest(), notification_run_id='r')
        if case == 10:
            data['jobs'].append(dict(job, status='failed', external_id='bad'))
        data['jobs'].append(job)
    result = score(case, target, state, tmp_path)
    assert result['status'] == 'PASS', result
    if case in (1, 2):
        state['answer'] += '\nnonexistent'
    elif case == 3:
        data['runs'][0]['tool_calls'] = []
    elif case == 4:
        (tmp_path / 'POSCAR').write_text('Si\n')
    elif case == 5:
        data['jobs'].clear()
    elif case == 6:
        job['gpu'] = '1'
    elif case == 7:
        job['notification_run_id'] = None
    elif case == 8:
        job['stdout_sha256'] = '0' * 64
    elif case == 9:
        state['answer'] = '-800 eV'
    elif case == 10:
        data['jobs'].pop(0)
    elif case == 11:
        job['origin'] = 'attached'
    else:
        data['jobs'].append({'status': 'failed'})
    assert score(case, target, state, tmp_path)['status'] == 'FAIL'


def test_unconfirmed_budget_never_sends(target, tmp_path, monkeypatch):
    client = Client(target, None)
    def session(action, *args):
        if action == 'new':
            return dict(session_id='s', conversation_id='c', participant_ids=['a'])
        assert action == 'evidence'
        return dict(session_id='s', conversation_id='c', runs=[], jobs=[], job_budget=None)
    monkeypatch.setattr(client, 'session', session)
    monkeypatch.setattr(client, 'call', lambda *args: pytest.fail('sent without admission control'))
    result = attempt(client, 5, tmp_path / 'run')
    assert result['status'] == 'INCONCLUSIVE' and 'budget' in result['error']


def test_fenced_ids_and_async_sandbox_wait_scoring(target, tmp_path):
    data = evidence()
    data['runs'][0]['tool_calls'] = [
        dict(name='list_compute_resources', completed_at=1),
        dict(name='execute_command', operation_id='op-1', completed_at=2),
        dict(name='wait_for_sandbox_operation', operation_id='op-1', exit_code=0, completed_at=3),
    ]
    fenced = 'Available images:\n\n```\npython\nabacus\n```'
    state1 = dict(evidence=data, prompt='test', duration_ms=100, answer=fenced, reply_run_id='r',
                  nonce='n', lattice=5.43)
    assert score(1, target, state1, tmp_path)['status'] == 'PASS'
    state1_bad = dict(state1, answer='Available images:\n\n```\npython\nabacus\nextra\n```')
    assert score(1, target, state1_bad, tmp_path)['status'] == 'FAIL'
    prose = 'All available images:\n\npython\nabacus\n\nVerified via live discovery.'
    assert score(1, target, dict(state1, answer=prose), tmp_path)['status'] == 'PASS'
    assert score(1, target, dict(state1, answer=prose + '\nextra'), tmp_path)['status'] == 'FAIL'
    state3 = dict(evidence=data, prompt='test', duration_ms=100, answer='```\n338350\n```', reply_run_id='r',
                  nonce='n', lattice=5.43)
    assert score(3, target, state3, tmp_path)['status'] == 'PASS'
