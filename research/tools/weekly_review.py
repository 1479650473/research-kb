"""Run the weekly research plan checks and record measured local costs."""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter


ROOT = Path(__file__).resolve().parents[2]
RECEIPTS = ROOT / 'research/ops/weekly'
STEPS = {
    'registry': ('validate', '--strict', '--json'),
    'plan': ('plan', 'check', '--strict', '--json'),
    'freshness': ('freshness', '--json'),
    'resume': ('resume', '--json'),
    'review_queue': ('review-queue', '--json'),
}


def run_step(arguments, *, structured=True):
    started = perf_counter()
    try:
        completed = subprocess.run([sys.executable, str(ROOT / 'research/tools/rs.py'), *arguments],
                                   cwd=ROOT, env={**os.environ, 'PYTHONUTF8': '1'}, capture_output=True,
                                   timeout=60, text=True, encoding='utf-8')
        stdout, stderr, exit_code = completed.stdout, completed.stderr, completed.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        stdout, stderr, exit_code = '', str(exc), 2
    try:
        payload = json.loads(stdout) if structured and stdout else stdout
    except ValueError:
        payload, exit_code = stdout, exit_code or 2
    if structured and not stdout:
        exit_code = exit_code or 2
    return {'command': list(arguments), 'exit_code': exit_code,
            'elapsed_seconds': round(perf_counter() - started, 3),
            'stdout_bytes': len(stdout.encode('utf-8')), 'model_tokens': 0,
            'payload': payload, 'stderr': stderr}


def weekly_receipt(note):
    observed = date.today()
    year, week, _ = observed.isocalendar()
    steps = {name: run_step(arguments) for name, arguments in STEPS.items()}
    resume = steps['resume']['payload']
    warnings = [line.strip() for line in resume.get('text', '').splitlines()
                if '注册表可能落后' in line or ('计划已 ' in line and '未更新' in line)] if isinstance(resume, dict) else []
    if not any(step['exit_code'] for step in steps.values()):
        steps['refresh_now'] = run_step(('resume', '--write'), structured=False)
    freshness = steps['freshness']['payload']
    if isinstance(freshness, dict) and 'sources' in freshness:
        sources = freshness['sources']
        steps['freshness']['payload'] = {
            'status': sources['status'], 'tracked': sources['tracked'], 'current': sources['current'],
            'changed': sources['changed'], 'missing': sources['missing'], 'errors': sources['errors'],
            'untracked_count': len(sources['untracked']), 'views': freshness['views']['status'],
        }
    passed = not any(step['exit_code'] for step in steps.values()) and not warnings
    return {'schema_version': 1, 'date': observed.isoformat(), 'week': f'{year}-W{week:02}',
            'clean_week': passed, 'drift_warnings': warnings, 'review_note': note, 'steps': steps}


def streak(receipts, today):
    weeks = {}
    for receipt in receipts:
        stamp = date.fromisoformat(receipt['date'])
        if stamp <= today:
            monday = stamp.toordinal() - stamp.weekday()
            weeks[monday] = weeks.get(monday, True) and receipt['clean_week'] is True
    monday = today.toordinal() - today.weekday()
    if monday not in weeks:
        monday -= 7
    consecutive = 0
    while weeks.get(monday) is True:
        consecutive += 1
        monday -= 7
    return consecutive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument('--record', metavar='NOTE', help='Record the checks and a specific next action')
    actions.add_argument('--status', action='store_true', help='Show observed consecutive clean calendar weeks')
    args = parser.parse_args()
    if args.record is not None:
        if not args.record.strip():
            parser.error('Supply a review note')
        RECEIPTS.mkdir(parents=True, exist_ok=True)
        target = RECEIPTS / f'{date.today().isoformat()}.json'
        if target.exists():
            parser.error('Today already has a frozen weekly receipt')
        receipt = weekly_receipt(args.record.strip())
        with target.open('x', encoding='utf-8', newline='\n') as file:
            json.dump(receipt, file, ensure_ascii=False, indent=2)
            file.write('\n')
        print(json.dumps({'path': target.relative_to(ROOT).as_posix(), 'clean_week': receipt['clean_week']}))
        return 0 if receipt['clean_week'] else 2
    records = [json.loads(path.read_text(encoding='utf-8')) for path in sorted(RECEIPTS.glob('*.json'))]
    observed = streak(records, date.today())
    print(json.dumps({'clean_weeks_observed': observed, 'required': 4, 'window_met': observed >= 4,
                      'receipts': len(records)}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
