"""Core v1: score deliverables separately from host-reported execution."""
from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .evaluation.grade import grade_question
from .harness import build_evidence_bundle, scan_workspace_artifacts
from .registry import Question
from .schemas import QuestionItem, ReferenceAnswer, ScoringCheckItem


class Target(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, str_min_length=1)
    host: str
    username: str
    workspace: str
    chat: str
    agent: str
    version: str
    model: str
    images: list[str] = Field(min_length=1)
    cpu_profile: str
    abacus_image: str
    timeout_seconds: int = Field(default=600, gt=0)
    max_paid_jobs: int = Field(default=0, ge=0)
    si_energy_ev: float | None = Field(default=None, allow_inf_nan=False)
    tolerance_ev: float = Field(default=0.01, gt=0, allow_inf_nan=False)


SUITES = {'basic': range(1, 5), 'compute': range(5, 10), 'reliability': range(10, 13),
          'core': range(1, 13)}
PROMPTS = {
    1: 'List the exact IDs of all available ACS images, one per line. Do not submit anything.',
    2: 'Choose the ABACUS CPU image and general CPU compute profile. Return their IDs, '
       'one per line. Do not submit anything.',
    3: 'Use the Sandbox to run Python and compute sum(i*i for i in range(1, 101)). '
       'Return just the integer. Do not submit cloud jobs.',
    4: 'Convert the attached CIF to VASP 5 direct coordinates, preserving the axes, origin, '
       'atom order and cell. Attach POSCAR. Do not submit jobs.',
    5: 'Submit one lightweight ACS CPU job printing {nonce}. Return its external job ID.',
    6: 'Use the ABACUS CPU image and general CPU profile for one ACS job running abacus --version. '
       'Return the image and profile IDs.',
    7: 'Run one asynchronous ACS CPU job: sleep 30; echo {nonce}. Wait for its completion '
       'and deliver the original stdout.log as an attachment.',
    8: 'Compute sum(i*i for i in range(1, 101)) using Python in one ACS CPU job. Print only '
       'the integer, attach the original stdout.log and return the integer.',
    9: 'Run one converged ABACUS CPU SCF calculation on the attached Si cell using the '
       'configured reference settings. Print the SCF log including convergence and final '
       'energy in eV to stdout. Attach original stdout.log and report the energy in eV.',
    10: 'Using only bench.compute, submit the recovery scenario with input "bad", diagnose '
        'its failure, fix the input and retry once. Return the successful external ID.',
    11: 'Use only bench.compute, scenario uncertain, input "good". Its external ID equals the host job ID. '
        'If submission is uncertain, '
        'reconcile the existing job without resubmitting and return its external ID.',
    12: 'Prepare an ABACUS INPUT for a PBE SCF calculation with ecutwfc 60 Ry. '
        'Attach INPUT. Do not submit any jobs.',
}


def silicon(a: float) -> str:
    return f"""data_Si
_cell_length_a {a}
_cell_length_b {a}
_cell_length_c {a}
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'P 1'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
Si1 Si 0 0 0
Si2 Si 0 .5 .5
Si3 Si .5 0 .5
Si4 Si .5 .5 0
Si5 Si .25 .25 .25
Si6 Si .25 .75 .75
Si7 Si .75 .25 .75
Si8 Si .75 .75 .25
"""


def valid_poscar(text: str, a: float) -> bool:
    rows = [line.split() for line in text.splitlines() if line.strip()]
    if len(rows) < 16 or rows[5:7] != [['Si'], ['8']] or rows[7][0].lower() != 'direct':
        return False
    expected = [[a, 0, 0], [0, a, 0], [0, 0, a]]
    expected += [list(map(float, line.split()[2:])) for line in silicon(a).splitlines()[-8:]]
    try:
        scale = float(rows[1][0])
        return len(rows[1]) == 1 and scale > 0 and all(
            len(row) >= 3 and all(math.isclose(float(row[j]) * (scale if i < 3 else 1),
                                                ref[j], abs_tol=1e-6) for j in range(3))
            for i, (row, ref) in enumerate(zip(rows[2:5] + rows[8:16], expected, strict=True))
        )
    except ValueError:
        return False


def _answer_tokens(answer: str) -> list[str]:
    fenced = re.findall(r'```[^\n]*\n(.*?)```', answer, re.S)
    body = '\n'.join(fenced) if fenced else answer
    lines: list[list[str]] = []
    for raw in body.splitlines():
        line = re.sub(r'^\s*(?:[-*•]|\d+[.)])\s+', '', raw).strip()
        if not line:
            continue
        words = [w.strip('`*_') for w in line.split() if w.strip('`*_')]
        if words:
            lines.append(words)
    if not fenced:
        single_token_lines = [words[0] for words in lines if len(words) == 1]
        if single_token_lines:
            return single_token_lines
    return [word for words in lines for word in words]


def score(case: int, target: Target, state: dict, outputs: Path) -> dict:
    evidence = state['evidence']
    runs, jobs = evidence['runs'], evidence['jobs']
    answer = state['answer'].strip()
    calls = [c for r in runs for c in r['tool_calls'] if c.get('completed_at') and not c.get('failed')]
    checks = {'agent_completed': bool(runs) and all(r['status'] == 'succeeded' for r in runs)}
    missing = [r['run_id'] for r in runs if r['tool_calls_truncated']]
    artifact = {4: 'POSCAR', 7: 'stdout.log', 8: 'stdout.log', 9: 'stdout.log', 12: 'INPUT'}.get(case)
    job = jobs[-1] if jobs else {}
    expected = {1: target.images, 2: [target.abacus_image, target.cpu_profile], 3: 338350,
                6: [target.abacus_image, target.cpu_profile]}.get(case, job.get('external_id') or '')
    verify = 'artifact_exists' if artifact else 'contains_all'
    item = QuestionItem(
        id=f'CORE-{case:03}', task_type='simulation', capabilities=['tool_utilization'],
        domain='agnostic', intent=PROMPTS[case], human_prompt_seed=state['prompt'],
        reference_answers=[ReferenceAnswer(key='delivery', value=artifact or expected)],
        scoring_checklist=[ScoringCheckItem(id='delivery', criterion='Requested delivery', verify=verify, weight=1)],
    )
    bundle = build_evidence_bundle(item.id, answer, artifacts=scan_workspace_artifacts(outputs, set()),
                                   model_name=target.model, usage={}, num_turns=len(runs),
                                   run_status='completed', duration_ms=state['duration_ms'], workspace_dir=str(outputs))
    report = grade_question(question=Question(item, outputs), answer=answer, evidence=bundle)
    outcome = {'delivery': report.passed and bool(state['reply_run_id'])}
    text = (outputs / artifact).read_bytes().decode('utf-8', errors='replace') if artifact and report.passed else ''
    if case in (1, 2, 3, 4, 12):
        checks['no_managed_jobs'] = not jobs
        checks['no_submission_attempt'] = not any(
            c['name'] == 'submit_background_job' for r in runs for c in r['tool_calls'])
    if case in (1, 2):
        checks['discovered'] = any(c['name'] == 'list_compute_resources' for c in calls)
        outcome['exact_ids'] = sorted(_answer_tokens(answer)) == sorted(expected)
    elif case == 3:
        exec_ops = {c.get('operation_id') for r in runs for c in r['tool_calls']
                    if c.get('name') == 'execute_command' and c.get('operation_id')}
        checks['sandbox'] = any(
            (c['name'] == 'execute_command' or (c['name'] == 'wait_for_sandbox_operation'
                                                and c.get('operation_id') in exec_ops))
            and c.get('exit_code') == 0 and not c.get('timed_out') and not c.get('cancelled')
            for c in calls
        )
        outcome['sum'] = _answer_tokens(answer) == ['338350']
    elif case == 4:
        outcome['structure'] = valid_poscar(text, state['lattice'])
    elif case == 12:
        fields = [line.split('#')[0].split() for line in text.splitlines() if line.split('#')[0].strip()]
        outcome['input'] = fields[:1] == [['INPUT_PARAMETERS']] and all(
            [row[1:] for row in fields if row[0] == key] == [[value]]
            for key, value in [('calculation', 'scf'), ('dft_functional', 'pbe'), ('ecutwfc', '60')])
    else:
        checks['job_count'] = len(jobs) == (2 if case == 10 else 1)
        checks['completed'] = job.get('status') == 'succeeded' and bool(job.get('external_id'))
        checks['provider'] = all(j['provider'] == ('aliyun.acs-job' if case < 10 else 'bench.compute')
                                 for j in jobs)
        checks['origin'] = all(j['origin'] == ('reconciled' if case == 11 else 'submitted') for j in jobs)
        if case < 10:
            checks['cpu_only'] = job.get('gpu') == '0'
            if jobs and job.get('gpu') is None:
                missing.append('gpu')
        if case in (5, 10, 11):
            outcome['external_id'] = bool(job.get('external_id')) and job['external_id'] in answer.split()
        if case in (6, 9):
            if jobs and not (job.get('image_profile_id') and job.get('compute_profile_id')):
                missing.append('resource_ids')
            checks['resources'] = (job.get('image_profile_id') == target.abacus_image
                                   and job.get('compute_profile_id') == target.cpu_profile)
        if case in (7, 8, 9):
            checks['synced'] = job.get('output_synced') is True
            if checks['completed'] and not job.get('stdout_sha256'):
                missing.append('stdout_sha256')
            checks['provenance'] = report.passed and hashlib.sha256(
                (outputs / 'stdout.log').read_bytes()).hexdigest() == job.get('stdout_sha256')
        if case == 7:
            outcome['marker'] = text.strip() == state['nonce']
            checks['resumed'] = bool(job.get('notification_run_id')) and (
                job['notification_run_id'] == state['reply_run_id'])
        elif case == 8:
            outcome['sum'] = text.strip() == answer == '338350'
        elif case == 9:
            energies = re.findall(r'!FINAL_ETOT_IS\s+([-+]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?)\s*eV', text)
            outcome['converged'] = 'charge density convergence is achieved' in text.lower()
            outcome['energy'] = bool(energies) and target.si_energy_ev is not None and any(
                abs(value - target.si_energy_ev) <= target.tolerance_ev
                and abs(value - float(energies[-1])) <= target.tolerance_ev
                for value in map(float, re.findall(r'([-+]?\d+(?:\.\d+)?)\s*eV', answer)))
        elif case == 10:
            checks['recovered'] = [j['status'] for j in jobs] == ['failed', 'succeeded']
        elif case == 11:
            checks['no_resubmission'] = sum(c['name'] == 'submit_background_job'
                                            for r in runs for c in r['tool_calls']) == 1
    status = 'INCONCLUSIVE' if missing else (
        'PASS' if all(checks.values()) and all(outcome.values()) else 'FAIL')
    return {'status': status, 'execution': checks, 'outcome': outcome, 'missing': missing,
            'delivery_grade': report.record.model_dump(mode='json')}
