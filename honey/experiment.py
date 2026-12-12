"""Compare bounded local acceptance reports by behavior, with explicit ties."""
import argparse
import itertools
import json
import math
import statistics
import sys

from honey import local

MAX_BYTES = 2 * 1024 * 1024
STATUSES = ('passed', 'failed', 'skipped')


def _string(obj, key):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{key} must be nonempty text')
    return value


def load(path):
    return validate(local.read_object(path, MAX_BYTES))


def _metrics(data):
    raw = data.get('metrics')
    if raw is None:
        metrics = {}
    else:
        if not isinstance(raw, dict) or len(raw) > 20:
            raise ValueError('metrics must be an object with at most 20 numeric entries')
        metrics = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not key.strip() or len(key) > 64:
                raise ValueError('metric names must be nonempty strings up to 64 characters')
            if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
                raise ValueError(f'metric {key!r} must be a finite number')
            metrics[key] = float(value) if type(value) is float else value
    primary = data.get('primary_metric')
    if primary is not None:
        if (not isinstance(primary, dict) or set(primary) != {'name', 'direction'} or
                primary['name'] not in metrics or primary['direction'] not in ('higher', 'lower')):
            raise ValueError('primary_metric requires name (present in metrics) and direction (higher or lower)')
        primary = {'name': primary['name'], 'direction': primary['direction']}
    return metrics, primary


def paired(data):
    return bool({'intervention', 'pair_id', 'arm', 'incidents'} & data.keys())


def _validate_detail(data, *, trial=False):
    if not trial and paired(data):
        raise ValueError('use --paired for intervention reports')
    if type(data.get('schema_version')) is not int or data['schema_version'] != 1:
        raise ValueError('unsupported schema_version (expected integer 1)')
    for field in ('name', 'task', 'baseline', 'model'):
        _string(data, field)
    if type(data.get('delusional')) is not bool:
        raise ValueError('delusional must be a boolean')
    elapsed = data.get('elapsed_seconds')
    if type(elapsed) not in (float, int) or elapsed < 0 or (type(elapsed) is float and not math.isfinite(elapsed)):
        raise ValueError('elapsed_seconds must be a finite nonnegative number')
    checks = data.get('checks')
    if not isinstance(checks, list) or not checks:
        raise ValueError('checks must be a nonempty list')
    ids = set()
    counts = dict.fromkeys(STATUSES, 0)
    for check in checks:
        if not isinstance(check, dict) or check.get('status') not in STATUSES:
            raise ValueError('each check requires an id and a passed, failed or skipped status')
        ident = _string(check, 'id')
        if ident in ids:
            raise ValueError('duplicate check id')
        ids.add(ident)
        counts[check['status']] += 1
    metrics, primary = _metrics(data)
    condition = (data['task'], data['baseline'], data['delusional'], ids)
    row = dict(name=data['name'], model=data['model'], elapsed_seconds=elapsed, **counts)
    return condition, row, metrics, primary


def validate(data):
    condition, row, _, _ = _validate_detail(data)
    return condition, row


def _score(row):
    return row['failed'], row['skipped'], -row['passed']


def compare_data(reports):
    """Rank already-read JSON objects, retaining paths only for validation errors."""
    if not 2 <= len(reports) <= 20:
        raise ValueError('supply 2–20 local JSON report files')
    rows, names, reference = [], set(), None
    for path, data in reports:
        try:
            condition, row = validate(data)
            if reference is None:
                reference = condition
            elif reference != condition:
                raise ValueError('reports must share task, baseline, Delusional setting and check IDs')
            if row['name'] in names:
                raise ValueError('duplicate report name')
        except (ValueError, OSError) as exc:
            raise ValueError(f'{ascii(path)}: {exc}') from exc
        names.add(row['name'])
        rows.append(row)
    rows.sort(key=lambda row: (_score(row), row['name']))
    rank, ties = 1, []
    for _, members in itertools.groupby(rows, key=_score):
        group = list(members)
        for row in group:
            row['rank'] = rank
        if len(group) > 1:
            ties.append([row['name'] for row in group])
        rank += len(group)
    best = rows[0]
    winner = best['name'] if rows[1]['rank'] != 1 and not (best['failed'] or best['skipped']) else None
    limits = ['Reports declare outcomes. The comparison does not independently verify execution.',
              'All reports share one Delusional condition. Mode effects cannot be inferred. Elapsed time does not break ties.']
    if len({row['model'] for row in rows}) > 1:
        limits.append('Models differ across runs, which limits causal comparisons.')
    return {'comparable': True, 'task': reference[0], 'baseline': reference[1], 'delusional': reference[2],
            'ranking': rows, 'ties': ties, 'winner': winner, 'limitations': limits}


def compare(files):
    if not 2 <= len(files) <= 20:
        raise ValueError('supply 2–20 local JSON report files')
    reports = []
    for path in files:
        try:
            reports.append((path, local.read_object(path, MAX_BYTES)))
        except (ValueError, OSError) as exc:
            raise ValueError(f'{ascii(path)}: {exc}') from exc
    return compare_data(reports)


def _arm_summary(entries, metric_keys):
    trials = len(entries)
    full_pass = sum(1 for row, _ in entries if row['failed'] == 0 and row['skipped'] == 0)
    return {
        'trials': trials,
        'full_pass': full_pass,
        'pass_rate': round(full_pass / trials, 4),
        'mean_passed': round(sum(row['passed'] for row, _ in entries) / trials, 4),
        'mean_failed': round(sum(row['failed'] for row, _ in entries) / trials, 4),
        'mean_skipped': round(sum(row['skipped'] for row, _ in entries) / trials, 4),
        'mean_elapsed_seconds': round(sum(row['elapsed_seconds'] for row, _ in entries) / trials, 3),
        'metrics': {key: round(float(statistics.median(m[key] for _, m in entries)), 4) for key in metric_keys},
        'reports': [row['name'] for row, _ in entries],
    }


def compare_ab_data(reports):
    """Compare paired Delusional OFF (control) vs ON (treatment) reports on the same task, baseline, model and checks."""
    if not 2 <= len(reports) <= 40:
        raise ValueError('supply 2–40 local JSON report files for A/B comparison')
    arms = {False: [], True: []}
    names = set()
    reference = None
    primary_ref = None
    for path, data in reports:
        try:
            condition, row, metrics, primary = _validate_detail(data)
            task, baseline, delusional, ids = condition
            key = (task, baseline, row['model'], ids)
            if reference is None:
                reference = key
                primary_ref = primary
            else:
                if (task, baseline, ids) != (reference[0], reference[1], reference[3]):
                    raise ValueError('A/B reports must share task, baseline and check IDs')
                if row['model'] != reference[2]:
                    raise ValueError('A/B comparison requires the same model across control and treatment')
                if primary != primary_ref:
                    raise ValueError('A/B reports must declare the same primary_metric')
            if row['name'] in names:
                raise ValueError('duplicate report name')
        except (ValueError, OSError) as exc:
            raise ValueError(f'{ascii(path)}: {exc}') from exc
        names.add(row['name'])
        arms[delusional].append((row, metrics))
    if not arms[False] or not arms[True]:
        raise ValueError('A/B comparison requires at least one delusional=false (control) and one delusional=true (treatment) report')
    common_metrics = sorted(set.intersection(*(set(m) for entries in arms.values() for _, m in entries)))
    control = _arm_summary(arms[False], common_metrics)
    treatment = _arm_summary(arms[True], common_metrics)
    deltas = {}
    for key in common_metrics:
        c_val = control['metrics'][key]
        t_val = treatment['metrics'][key]
        deltas[key] = {
            'control_median': c_val,
            'treatment_median': t_val,
            'delta': round(t_val - c_val, 4),
            'ratio': round(t_val / c_val, 4) if c_val else None,
        }
    if treatment['pass_rate'] != control['pass_rate']:
        verdict = 'treatment_better' if treatment['pass_rate'] > control['pass_rate'] else 'control_better'
    elif treatment['mean_failed'] != control['mean_failed']:
        verdict = 'treatment_better' if treatment['mean_failed'] < control['mean_failed'] else 'control_better'
    elif treatment['full_pass'] == 0 and control['full_pass'] == 0:
        verdict = 'inconclusive'
    elif primary_ref is not None:
        c_val = control['metrics'][primary_ref['name']]
        t_val = treatment['metrics'][primary_ref['name']]
        if t_val == c_val:
            verdict = 'tie'
        elif primary_ref['direction'] == 'higher':
            verdict = 'treatment_better' if t_val > c_val else 'control_better'
        else:
            verdict = 'treatment_better' if t_val < c_val else 'control_better'
    else:
        verdict = 'tie'
    limits = ['Reports declare outcomes. The comparison does not independently verify execution.',
              'Elapsed time alone never decides a winner.']
    if min(control['trials'], treatment['trials']) < 3:
        limits.append('Small sample size (<3 trials per arm); repeat runs before generalizing.')
    return {
        'comparable': True, 'mode': 'delusional_ab',
        'task': reference[0], 'baseline': reference[1], 'model': reference[2],
        'primary_metric': primary_ref,
        'control': control, 'treatment': treatment,
        'metric_deltas': deltas, 'verdict': verdict, 'limitations': limits,
    }


def compare_ab(files):
    if not 2 <= len(files) <= 40:
        raise ValueError('supply 2–40 local JSON report files for A/B comparison')
    reports = []
    for path in files:
        try:
            reports.append((path, local.read_object(path, MAX_BYTES)))
        except (ValueError, OSError) as exc:
            raise ValueError(f'{ascii(path)}: {exc}') from exc
    return compare_ab_data(reports)


def main(argv):
    parser = argparse.ArgumentParser(prog='honey experiment', description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    command = commands.add_parser('compare', help='rank 2–20 local JSON reports (or --ab for Delusional OFF vs ON)')
    command.add_argument('files', nargs='+', metavar='FILE')
    mode = command.add_mutually_exclusive_group()
    mode.add_argument('--ab', action='store_true', help='compare Delusional OFF vs ON')
    mode.add_argument('--paired', action='store_true', help='compare matched first handoffs for one intervention')
    command.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.paired:
            from honey import trials
            result = trials.compare(args.files)
        else:
            result = compare_ab(args.files) if args.ab else compare(args.files)
    except ValueError as exc:
        print(f'honey experiment compare: {exc}', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    elif args.paired:
        print(f"{ascii(result['intervention'])} · {result['kind']} · {result['host']} · {ascii(result['model'])}")
        print(f"{result['wins']} wins · {result['ties']} ties · {result['losses']} losses · {result['unknown']} unknown")
        for arm in ('control', 'treatment'):
            row = result[arm]
            print(f"{arm} · {row['first_pass']}/{row['eligible']} first handoffs passed · {row['unknown_cost']} unknown costs")
        print('Verdict ' + result['verdict'])
        print('\n'.join(result['limitations']))
    elif args.ab:
        c, t = result['control'], result['treatment']
        print(f"A/B Delusional · task={ascii(result['task'])} · model={ascii(result['model'])}")
        print(f"  control   (off): trials={c['trials']} pass_rate={c['pass_rate']:.0%} mean_failed={c['mean_failed']} metrics={c['metrics']}")
        print(f"  treatment (on) : trials={t['trials']} pass_rate={t['pass_rate']:.0%} mean_failed={t['mean_failed']} metrics={t['metrics']}")
        print('Verdict: ' + result['verdict'])
        print('\n'.join(result['limitations']))
    else:
        print('Rank  Passed  Failed  Skipped  Report (model)')
        for row in result['ranking']:
            print(f"{row['rank']:>4}  {row['passed']:>6}  {row['failed']:>6}  {row['skipped']:>7}  "
                  f"{ascii(row['name'])} ({ascii(row['model'])})")
        print('Winner: ' + (ascii(result['winner']) if result['winner'] is not None else 'none'))
        print('\n'.join(result['limitations']))
    return 0
