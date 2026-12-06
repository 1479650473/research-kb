"""Freeze the local pilot corpus in SQLite and verify source validity."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from freshness import check as check_freshness, file_hash, input_digest, local_path
from kb_ingest import build_inventory, passage_records, write_json
from research_query import query
from rs import Registry

MAX_PASSAGES = 10_000
MERGE_CHARS = 1_200
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot (
    id TEXT PRIMARY KEY,
    manifest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS passage (
    snapshot TEXT REFERENCES snapshot(id) ON DELETE CASCADE,
    chunk TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (snapshot, chunk)
);
CREATE TABLE IF NOT EXISTS active (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    current_snapshot TEXT NOT NULL REFERENCES snapshot(id),
    previous_snapshot TEXT REFERENCES snapshot(id)
);
CREATE TABLE IF NOT EXISTS latest_transition (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    payload TEXT NOT NULL
);
"""


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(data):
    return hashlib.sha256(canonical(data).encode('utf-8')).hexdigest()


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute('PRAGMA foreign_keys = ON')
    connection.executescript(SCHEMA)
    return connection


def compile_corpus(root):
    before = input_digest(root)
    if not check_freshness(root)['usable']:
        raise ValueError('source or registered facts require review before freezing')
    inventory = build_inventory(root, exclude_views=True)
    if any(row['disposition'] == 'failed' for row in inventory['entries']):
        raise ValueError('inventory contains files that could not be read')
    sources = {row['path']: row['sha256'] for row in inventory['entries']
               if row['disposition'] == 'included'}
    records = list(passage_records(root, inventory, MERGE_CHARS))
    if not records or len(records) > MAX_PASSAGES:
        raise ValueError(f'corpus size outside pilot budget: {len(records)}')
    if before != input_digest(root):
        raise ValueError('registered facts changed while building')
    manifest = {
        'schema_version': 1,
        'sources': sources,
        'passage_count': len(records),
        'passage_digest': digest(records),
        'fact_digest_at_freeze': before,
        'builder_hashes': {f'research/tools/{name}': file_hash(root / 'research/tools' / name)
                           for name in ('kb_ingest.py', 'kb_store.py', 'hybrid_search.py')},
        'passage_order': 'canonical path then original line',
        'vector_contract': {'dtype': 'float32', 'format': 'npy', 'unit_length': True,
                            'required_metadata': ['snapshot_id', 'passage_digest', 'model_revision',
                                                  'model_sha256', 'tokenizer_sha256', 'dimension']},
    }
    return manifest, records


def header(connection):
    return connection.execute('SELECT current_snapshot, previous_snapshot FROM active WHERE singleton=1').fetchone()


def stored_manifest(connection, snapshot):
    row = connection.execute('SELECT manifest FROM snapshot WHERE id=?', (snapshot,)).fetchone()
    if not row:
        raise ValueError('snapshot missing')
    manifest = json.loads(row[0])
    if digest(manifest) != snapshot:
        raise ValueError('snapshot manifest hash mismatch')
    return manifest


def stored_passages(connection, snapshot, manifest):
    rows = [json.loads(row[0]) for row in connection.execute(
        'SELECT payload FROM passage WHERE snapshot=? ORDER BY rowid', (snapshot,))]
    if len(rows) != manifest['passage_count'] or digest(rows) != manifest['passage_digest']:
        raise ValueError('snapshot passage integrity check failed')
    return rows


def source_drift(root, manifest):
    changes = {}
    for name, expected in manifest['sources'].items():
        try:
            path = local_path(root, name)
            if path.relative_to(root).as_posix() != name:
                changes[name] = 'alias'
            elif file_hash(path) != expected:
                changes[name] = 'changed'
        except FileNotFoundError:
            changes[name] = 'missing'
        except (OSError, ValueError):
            changes[name] = 'unavailable'
    return changes


def freeze(connection, root, manifest, records):
    new_id = digest(manifest)
    if source_drift(root, manifest) or input_digest(root) != manifest['fact_digest_at_freeze']:
        raise ValueError('source or registration drift before publication')
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        active = header(connection)
        if active and active[0] == new_id:
            stored_passages(connection, new_id, stored_manifest(connection, new_id))
            return new_id
        prior = stored_manifest(connection, active[0]) if active else None
        if prior:
            old = prior['sources']
            new = manifest['sources']
            delta = {
                'added': sorted(new.keys() - old.keys()),
                'removed': {key: old[key] for key in sorted(old.keys() - new.keys())},
                'replaced': sorted(key for key in old.keys() & new.keys() if old[key] != new[key]),
            }
        else:
            delta = {'added': sorted(manifest['sources']), 'removed': {}, 'replaced': []}
        connection.execute('INSERT OR IGNORE INTO snapshot VALUES (?, ?)', (new_id, canonical(manifest)))
        count = connection.execute('SELECT count(*) FROM passage WHERE snapshot=?', (new_id,)).fetchone()[0]
        if not count:
            connection.executemany('INSERT INTO passage VALUES (?, ?, ?)', (
                (new_id, row['chunk_id'], canonical(row)) for row in records))
        stored_passages(connection, new_id, stored_manifest(connection, new_id))
        if source_drift(root, manifest) or input_digest(root) != manifest['fact_digest_at_freeze']:
            raise ValueError('source or registration drift during publication')
        previous = active[0] if active else None
        connection.execute('INSERT OR REPLACE INTO active VALUES (1, ?, ?)', (new_id, previous))
        connection.execute('INSERT OR REPLACE INTO latest_transition VALUES (1, ?)',
                           (canonical({'from': previous, 'to': new_id, **delta}),))
        connection.execute('DELETE FROM snapshot WHERE id<>? AND id<>coalesce(?, ?)', (
            new_id, previous, new_id))
    return new_id


def current_corpus(connection, root, *, allow_stale_views=False):
    before = input_digest(root)
    with connection:
        connection.execute('BEGIN')
        active = header(connection)
        if not active:
            raise ValueError('no active corpus')
        current = active[0]
        manifest = stored_manifest(connection, current)
        for name, expected in manifest['builder_hashes'].items():
            if file_hash(local_path(root, name)) != expected:
                raise ValueError('builder revision changed; rebuild corpus')
        freshness = check_freshness(root)
        usable = freshness['sources']['status'] in ('current', 'partial') if allow_stale_views else freshness['usable']
        if not usable or source_drift(root, manifest):
            raise ValueError('source or fact validation failed; use the existing freshness checks')
        rows = stored_passages(connection, current, manifest)
        if source_drift(root, manifest) or input_digest(root) != before:
            raise ValueError('source or registration changed during corpus read')
    return current, manifest, rows


def rollback(connection, root):
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        active = header(connection)
        if not active or not active[1]:
            raise ValueError('no previous corpus')
        manifest = stored_manifest(connection, active[1])
        stored_passages(connection, active[1], manifest)
        if source_drift(root, manifest) or not check_freshness(root)['usable']:
            raise ValueError('previous corpus is stale')
        if any(file_hash(local_path(root, name)) != expected
               for name, expected in manifest['builder_hashes'].items()):
            raise ValueError('previous corpus builder version changed')
        connection.execute('UPDATE active SET current_snapshot=?, previous_snapshot=? WHERE singleton=1',
                           (active[1], active[0]))
        connection.execute('INSERT OR REPLACE INTO latest_transition VALUES (1, ?)',
                           (canonical({'from': active[0], 'to': active[1], 'rollback': True}),))
        return active[1]


def live_claim(root, ident):
    """Use the registry bridge; passage data carries no permission to cite."""
    before = input_digest(root)
    result = query(Registry(root).load(), {'action': 'claim', 'id': ident})
    if input_digest(root) != before:
        raise ValueError('registration changed during citation lookup')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['freeze', 'check', 'rollback'])
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    cache = root / 'output/research_kb'
    with closing(connect(cache / 'corpus.sqlite3')) as connection:
        if args.command == 'freeze':
            manifest, records = compile_corpus(root)
            current = freeze(connection, root, manifest, records)
            write_json(cache / 'corpus_manifest.json', {'snapshot_id': current, **manifest})
        elif args.command == 'rollback':
            current = rollback(connection, root)
            manifest = stored_manifest(connection, current)
            write_json(cache / 'corpus_manifest.json', {'snapshot_id': current, **manifest})
        else:
            current, manifest, _ = current_corpus(connection, root)
        print(canonical({'snapshot_id': current, 'sources': len(manifest['sources']),
                         'passages': manifest['passage_count']}))


if __name__ == '__main__':
    main()
