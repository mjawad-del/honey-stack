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


def _metrics(data, *, require_primary_value=True):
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
                not isinstance(primary['name'], str) or not primary['name'].strip() or
                (require_primary_value and primary['name'] not in metrics) or
                primary['direction'] not in ('higher', 'lower')):
            raise ValueError('primary_metric requires name (present in metrics) and direction (higher or lower)')
        primary = {'name': primary['name'], 'direction': primary['direction']}
    return metrics, primary


def paired(data):
    return bool({'intervention', 'pair_id', 'arm', 'incidents'} & data.keys())


def _validate_detail(data, *, trial=False):
    if not trial and paired(data):
        raise ValueError('use --ab or --paired for intervention reports')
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
    row = dict(name=data['name'], model=data['model'], elapsed_seconds=elapsed, **counts)
    if trial:
        budget = data.get('budget_seconds')
        if 'budget_seconds' in data and (type(budget) is not int or budget <= 0):
            raise ValueError('budget_seconds must be a positive integer')
        code = data.get('agent_exit_code', 0)
        if type(code) is not int:
            raise ValueError('agent_exit_code must be an integer')
        row['accepted'] = not (counts['failed'] or counts['skipped'] or code or
                               (budget is not None and elapsed > budget))
    metrics, primary = _metrics(data, require_primary_value=not trial or row['accepted'])
    condition = (data['task'], data['baseline'], data['delusional'], ids)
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


def _settings(data, ids):
    """Compare all declared settings, including extra constraints supplied by a runner."""
    variable = {'name', 'pair_id', 'arm', 'intervention', 'delusional', 'elapsed_seconds',
                'agent_exit_code', 'checks', 'metrics', 'incidents', 'runtime'}
    settings = {k: v for k, v in data.items() if k not in variable}
    settings['checks'] = ids
    if 'tools' in data:
        tools = data['tools']
        if (not isinstance(tools, list) or not 1 <= len(tools) <= 100
                or any(not isinstance(t, str) or not t.strip() for t in tools) or len(set(tools)) != len(tools)):
            raise ValueError('tools must list unique tool names')
        settings['tools'] = sorted(tools)
    return settings


def _ab_entry(data):
    (_, _, on, ids), row, metrics, _ = _validate_detail(data, trial=True)
    ident = _string(data, 'pair_id')
    if 'incidents' in data or 'first_handoff' in data:
        raise ValueError('use --paired for first-handoff reports')
    if row['elapsed_seconds'] > sys.float_info.max:
        raise ValueError('elapsed_seconds out of comparison range')
    if 'intervention' in data and _string(data, 'intervention').strip().lower() not in ('delusional', 'mode'):
        raise ValueError('A/B intervention must be Delusional')
    if 'arm' in data and data['arm'] != ('treatment' if on else 'control'):
        raise ValueError('arm does not match the declared Delusional setting')
    for key in ('host', 'effort', 'runtime'):
        if key in data:
            _string(data, key)
    # Leave headroom for pair differences and even-sized medians.
    if any(abs(value) > sys.float_info.max / 4 for value in metrics.values()):
        raise ValueError('metric out of comparison range')
    row['metrics'] = metrics
    settings = _settings(data, ids)
    settings['runtime'] = data.get('runtime')
    return ident, on, row, settings


def _arm_summary(rows, eligible, valid, metric_keys):
    full_pass = sum(row['accepted'] for row in eligible)
    return {
        'trials': len(rows), 'eligible': len(eligible), 'full_pass': full_pass,
        'pass_rate': round(full_pass / len(eligible), 4) if eligible else None,
        'mean_passed': round(statistics.mean(row['passed'] for row in rows), 4),
        'mean_failed': round(statistics.mean(row['failed'] for row in rows), 4),
        'mean_skipped': round(statistics.mean(row['skipped'] for row in rows), 4),
        'mean_elapsed_seconds': round(statistics.mean(row['elapsed_seconds'] for row in valid), 3) if valid else None,
        'metrics': {key: statistics.median(row['metrics'][key] for row in valid) for key in metric_keys},
        'reports': [row['name'] for row in rows],
    }


def compare_ab_data(reports):
    """Compare one task with a declared OFF and ON observation per repetition."""
    if not 2 <= len(reports) <= 40:
        raise ValueError('supply 2–40 local JSON report files for A/B comparison')
    # Historical reports cannot establish which observations belong together.
    # Offline consumers can display them, but must never infer a winner.
    if all('pair_id' not in data for _, data in reports):
        for _, data in reports:
            _validate_detail(data, trial=True)
        return dict(comparable=False, mode='delusional_ab', verdict='inconclusive', pairs=[],
                    limitations=['Each OFF and ON repetition requires a matching pair_id.'])
    pairs, names, reference = {}, set(), None
    for path, data in reports:
        try:
            ident, on, row, settings = _ab_entry(data)
            if reference is None:
                reference = settings
            elif reference != settings:
                raise ValueError('A/B reports must share task, baseline, model, checks, primary_metric and settings')
            pair = pairs.setdefault(ident, {})
            if row['name'] in names or on in pair:
                raise ValueError('duplicate report name or pair arm')
            names.add(row['name'])
            pair[on] = row
        except ValueError as exc:
            raise ValueError(f'{ascii(path)}: {exc}') from exc

    outcomes, eligible, valid = [], [], []
    for ident, pair in sorted(pairs.items()):
        if len(pair) != 2:
            raise ValueError(f'missing OFF or ON report for pair {ascii(ident)}')
        c, t = pair[False], pair[True]
        outcome = 'unknown'
        if not (c['skipped'] or t['skipped']):
            eligible.append(pair)
            outcome = 'tie' if c['accepted'] == t['accepted'] else 'win' if t['accepted'] else 'loss'
            if c['accepted'] and t['accepted']:
                valid.append(pair)
        outcomes.append(dict(pair_id=ident, control=c['name'], treatment=t['name'], outcome=outcome))

    results = [o['outcome'] for o in outcomes]
    wins, losses, unknown = (results.count(k) for k in ('win', 'loss', 'unknown'))
    common = sorted(set.intersection(*(set(r['metrics']) for p in valid for r in p.values()))) if valid else []
    control, treatment = [
        _arm_summary([p[on] for p in pairs.values()], [p[on] for p in eligible], [p[on] for p in valid], common)
        for on in (False, True)]
    deltas = {}
    for key in common:
        c, t = control['metrics'][key], treatment['metrics'][key]
        ratio = round(t / c, 4) if c else None
        if ratio is not None and not math.isfinite(ratio):
            raise ValueError('metric ratio out of comparison range')
        deltas[key] = dict(control_median=c, treatment_median=t, delta=round(t - c, 4), ratio=ratio,
                           paired_delta=statistics.median(p[True]['metrics'][key] - p[False]['metrics'][key]
                                                          for p in valid))

    primary = reference.get('primary_metric')
    verdict = 'inconclusive'
    if not unknown:
        if wins != losses:
            verdict = 'treatment_better' if wins > losses else 'control_better'
        elif valid:
            verdict = 'tie'
            if primary and primary['name'].strip().lower() != 'elapsed_seconds':
                delta = deltas[primary['name']]['paired_delta']
                if delta:
                    better = (delta > 0) == (primary['direction'] == 'higher')
                    verdict = 'treatment_better' if better else 'control_better'
    limits = ['Reports declare settings and outcomes. Execution and mode delivery are not independently verified.',
              'Skipped pairs are unknown. Only pairs passing every requirement contribute optimization metrics.',
              'A primary metric uses the median paired difference. Elapsed time alone never decides a winner.']
    if len(eligible) < 3:
        limits.append('Small sample size (<3 complete pairs). Repeat before generalizing.')
    return {
        'comparable': True, 'mode': 'delusional_ab',
        'task': reference['task'], 'baseline': reference['baseline'], 'model': reference['model'],
        'primary_metric': primary, 'pairs': outcomes, 'wins': wins, 'ties': results.count('tie'),
        'losses': losses, 'unknown': unknown, 'metric_pairs': len(valid),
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
    result = compare_ab_data(reports)
    if not result['comparable']:
        raise ValueError(result['limitations'][0])
    return result


def main(argv):
    parser = argparse.ArgumentParser(prog='honey experiment', description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    command = commands.add_parser('compare', help='rank 2–20 local JSON reports (or --ab for Delusional OFF vs ON)')
    command.add_argument('files', nargs='+', metavar='FILE')
    mode = command.add_mutually_exclusive_group()
    mode.add_argument('--ab', action='store_true', help='compare 2–40 Delusional reports, one OFF and one ON per pair_id')
    mode.add_argument('--paired', action='store_true',
                      help='compare matched first handoffs for rsi, orchestration or delusional (OFF to ON)')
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
        print(f"{result['wins']} wins · {result['ties']} ties · {result['losses']} losses · "
              f"{result['unknown']} unknown · {result['metric_pairs']} metric pairs")
        for arm, row in (('control (off)', c), ('treatment (on)', t)):
            rate = f"{row['pass_rate']:.0%}" if row['eligible'] else 'unknown'
            print(f"  {arm}: trials={row['trials']} pass_rate={rate} metrics={ascii(row['metrics'])}")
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
