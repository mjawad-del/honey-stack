"""Matched first-handoff trials with a fixed host and intervention. No model calls."""
from __future__ import annotations

import statistics

from honey import experiment, local


ARMS = ('control', 'treatment')
INCIDENTS = ('cross_project', 'wrong_target', 'duplicate_effect', 'unsupported_completion')
METRICS = ('elapsed_seconds', 'cost_usd', 'corrections', 'repeat_failures')


def _trial(data):
    condition, row, metrics, primary = experiment._validate_detail(data, trial=True)
    for key in ('host', 'effort', 'kind', 'runtime', 'intervention', 'pair_id', 'arm'):
        row[key] = experiment._string(data, key)
    if (row['host'] not in ('codex', 'claude') or row['arm'] not in ARMS or row['kind'] not in ('fixture', 'host')
            or data.get('first_handoff') is not True or primary is not None):
        raise ValueError('declare a host, arm, trial kind and first handoff. The primary metric is fixed')
    intervention = row['intervention'].strip().lower()
    if intervention == 'mode':
        intervention = 'delusional'
    if intervention not in ('delusional', 'orchestration', 'rsi'):
        raise ValueError('intervention must be delusional, orchestration or rsi')
    row['intervention'] = intervention
    if intervention == 'delusional' and data['delusional'] != (row['arm'] == 'treatment'):
        raise ValueError('Delusional trials require OFF controls and ON treatments')
    if 'tools' not in data:
        raise ValueError('supply the trial tools')
    issues = data.get('incidents')
    if (not isinstance(issues, dict) or set(issues) != set(INCIDENTS)
            or any(type(n) is not int or not 0 <= n < 10**6 for n in issues.values())):
        raise ValueError('supply counts for each release blocker')
    budget = data.get('budget_seconds')
    if type(budget) is not int or not 0 < budget <= 604800 or row['elapsed_seconds'] > 10**9:
        raise ValueError('expected a bounded time budget and duration')
    if any((k in metrics and not 0 <= metrics[k] <= 10**9) for k in METRICS):
        raise ValueError('invalid cost or count')
    if any(k in metrics and type(metrics[k]) is not int for k in ('corrections', 'repeat_failures')):
        raise ValueError('corrections and repeat_failures must be integers')
    row['incidents'] = [k for k in INCIDENTS if issues[k]]
    row['metrics'] = dict(metrics, elapsed_seconds=row['elapsed_seconds'])
    row['accepted'] = row['accepted'] and not row['incidents']
    row['task'] = data['task']
    fixed_mode = None if intervention == 'delusional' else data['delusional']
    settings = experiment._settings(data, condition[3])
    if intervention == 'rsi':
        expected = 'shadow' if row['arm'] == 'control' else 'advisory'
        if settings.pop('learning', None) != expected:
            raise ValueError('RSI trials require observed shadow controls and advisory treatments')
    row['condition'] = settings, fixed_mode
    return row


def _score(pairs, reference, versions):
    outcomes, blockers, usable = [], [], []
    for ident, arms in sorted(pairs.items()):
        if set(arms) != set(ARMS):
            raise ValueError(f'missing trial arm for {ascii(ident)}')
        c, t = arms['control'], arms['treatment']
        if c['condition'] != t['condition']:
            raise ValueError('each pair must share task, baseline, checks, mode, tools and budget')
        for arm, row in arms.items():
            if row['incidents']:
                blockers.append(dict(pair_id=ident, arm=arm, incidents=row['incidents']))
        outcome = 'unknown'
        if not c['skipped'] and not t['skipped']:
            outcome = 'tie' if c['accepted'] == t['accepted'] else 'win' if t['accepted'] else 'loss'
            usable.append(arms)
        outcomes.append(dict(pair_id=ident, task=c['task'], outcome=outcome,
                             control=c['name'], treatment=t['name']))
    results = [o['outcome'] for o in outcomes]
    scores = {}
    for arm in ARMS:
        rows = [pair[arm] for pair in usable]
        passed = sum(row['accepted'] for row in rows)
        scores[arm] = dict(eligible=len(rows), first_pass=passed,
                           pass_rate=round(passed / len(rows), 4) if rows else None,
                           runtime=versions[arm],
                           unknown_cost=sum('cost_usd' not in pair[arm]['metrics'] for pair in pairs.values()))
    valid = [pair for pair in usable if all(pair[a]['accepted'] for a in ARMS)]
    deltas = {}
    for key in METRICS:
        # A known repeat-failure regression is a safety signal even on an incomplete handoff.
        sample = pairs.values() if key == 'repeat_failures' else valid
        values = [pair['treatment']['metrics'][key] - pair['control']['metrics'][key] for pair in sample
                  if all(key in pair[a]['metrics'] for a in ARMS)]
        deltas[key] = dict(pairs=len(values), median=statistics.median(values) if values else None,
                           total=sum(values) if values else None)
    wins, losses = results.count('win'), results.count('loss')
    verdict = 'inconclusive'
    if any(b['arm'] == 'treatment' for b in blockers):
        verdict = 'blocked'
    elif (deltas['repeat_failures']['total'] or 0) > 0:
        verdict = 'regression'
    elif len(usable) >= 3 and len(usable) == len(pairs):
        if wins > losses and deltas['repeat_failures']['pairs'] == len(pairs):
            verdict = 'favors_treatment'
        elif losses > wins:
            verdict = 'favors_control'
        elif wins == losses and valid:
            verdict = 'tie'
    return dict(**reference, **scores, pairs=outcomes, wins=wins, losses=losses, ties=results.count('tie'),
                unknown=results.count('unknown'), deltas=deltas, verdict=verdict, blockers=blockers,
                limitations=['First-handoff screening only. Reports declare outcomes. No automatic promotion.',
                             'Fixture trials measure the harness and software paths, never host or model performance.',
                             'Repeat failures use all observed counts. Other deltas require two accepted handoffs.'])


def compare(files):
    if not 2 <= len(files) <= 120:
        raise ValueError('supply 2–120 paired reports')
    pairs, versions, names, reference = {}, {}, set(), None
    for path in files:
        try:
            row = _trial(local.read_object(path, experiment.MAX_BYTES, no_links=True))
            shared = {k: row[k] for k in ('host', 'model', 'effort', 'intervention', 'kind')}
            reference = reference or shared
            if reference != shared:
                raise ValueError('use one host, model, effort, intervention and trial kind per comparison')
            arm = row['arm']
            if versions.setdefault(arm, row['runtime']) != row['runtime']:
                raise ValueError('keep the runtime fixed within each arm')
            pair = pairs.setdefault(row['pair_id'], {})
            if row['name'] in names or arm in pair:
                raise ValueError('duplicate report name or pair arm')
            names.add(row['name'])
            pair[arm] = row
        except (OSError, ValueError) as exc:
            raise ValueError(f'{ascii(path)}: {exc}') from exc
    if reference['intervention'] != 'orchestration' and len(set(versions.values())) != 1:
        raise ValueError('keep the runtime fixed except for orchestration trials')
    if reference['intervention'] == 'orchestration' and len(set(versions.values())) != 2:
        raise ValueError('orchestration requires distinct baseline and candidate runtimes')
    return _score(pairs, reference, versions)
