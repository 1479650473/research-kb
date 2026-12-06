"""Validate reviewed historical report batches and use the standard append path."""

from argparse import ArgumentParser
from datetime import date
import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

from freshness import local_path
from rs import Registry, persist_experiment

WITHDRAWALS = 'project/linglai/docs/RETRACTED_RESULTS.md'

def read_batch(root, queue_path, proposal_path):
    queue = {row['id']: row for row in json.loads(queue_path.read_bytes())}
    proposal = json.loads(proposal_path.read_bytes())
    records, deferred = proposal['records'], proposal['deferred']
    accounted = [row['id'] for row in records + deferred]
    if len(accounted) != len(set(accounted)) or set(accounted) != set(queue):
        raise ValueError('proposal must account for every queued experiment exactly once')
    if any(not row.get('reason', '').strip() for row in deferred):
        raise ValueError('unresolved entries need a reason')
    reg = Registry(root).load()
    canonical = {ident.upper(): row for ident, row in reg.experiments.items()}
    pending = []
    for row in records:
        ident = row['id']
        if row['verification_tier'] != 'T0' or row.get('claims') or row.get('lifecycle'):
            raise ValueError(f'{ident}: expected a T0 historical report record')
        for field in ('title', 'hypothesis', 'design', 'result', 'date_basis'):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError(f'{ident}: missing {field}')
        date.fromisoformat(row['date'])
        sources = {item['path']: item for item in queue[ident]['documents']}
        anchors = row['verification']['source_anchors']
        if not row.get('source_docs') or set(row['source_docs']) != {anchor['path'] for anchor in anchors}:
            raise ValueError(f'{ident}: source list and anchors disagree')
        for anchor in anchors:
            path = anchor['path']
            withdrawal = path == WITHDRAWALS and anchor.get('role') == 'withdrawal'
            if path not in sources and not withdrawal:
                raise ValueError(f'{ident}: source is outside the reviewed queue')
            raw = local_path(root, path).read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if (not withdrawal and digest != sources[path]['sha256']) or digest != anchor['sha256'].lower():
                raise ValueError(f'{ident}: source bytes changed')
            markers = [int(n) for n in re.findall(r'\d+', str(anchor['lines']))]
            if not markers or min(markers) < 1 or max(markers) > len(raw.splitlines()):
                raise ValueError(f'{ident}: source locator is out of bounds')
        if ident in canonical:
            previous = {k: v for k, v in canonical[ident].items() if k not in {'_file', '_entity'}}
            if previous != row:
                raise ValueError(f'{ident}: existing identity has different data')
        else:
            reg.experiments[ident] = dict(row, _file='<historical-batch>', _entity='experiment')
            pending.append(row)
    pending_ids = {row['id'] for row in pending}
    failures = [item for item in reg.validate() if item['level'] == 'error' or
                item['ref'] in pending_ids and item['level'] == 'warning']
    if failures:
        raise ValueError('; '.join(item['message'] for item in failures))
    return reg, pending, len(records), deferred


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('queue', type=Path)
    parser.add_argument('proposal', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    reg, pending, total, deferred = read_batch(root, args.queue, args.proposal)
    if args.apply:
        for row in pending:
            if persist_experiment(reg, row, SimpleNamespace(json=False)):
                return 1
    print(json.dumps({'new': len(pending), 'ready': total, 'deferred': deferred}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
