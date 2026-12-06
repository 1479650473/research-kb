"""Inventory and passage preparation for the local knowledge pilot."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import tempfile

from freshness import VIEWS, check, file_hash, input_digest, local_path, read_catalog
from hybrid_search import (
    _EXCLUDED_PATHS, _MAX_SOURCE_BYTES, doc_paths, is_evaluation_path, searchable_source_lines,
)
from rs import Registry

ROOTS = ('project/linglai/docs', 'lines', 'shared', 'research')
TEXT_TYPES = {'.md', '.txt'}
PARSER_VERSION = 'p7-blocks-v1'
HEADING = re.compile(r'^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
CODE_SYMBOL = re.compile(r'^\s*(?:async\s+)?(?:def|class)\s+')
NON_CORPUS = {'research/NOW.md', 'research/PLAN.md'}
EVIDENCE = set()
CANDIDATES = {}

def tracked_sources(root):
    return {
        local_path(root, entry['path']).relative_to(root).as_posix()
        for manifest in read_catalog(root)['manifests']
        for entry in json.loads(local_path(root, manifest).read_text(encoding='utf-8'))['sources']
    }


def evidence_paths(root, reg):
    references = defaultdict(set)
    for ident, exp in reg.experiments.items():
        for name in exp.get('source_docs') or []:
            try:
                rel = local_path(root, name).relative_to(root).as_posix()
            except ValueError:
                continue
            references[rel].add(ident)
    code = set()
    for component in reg.components.values():
        for name in component.get('files') or []:
            if isinstance(name, str) and Path(name).suffix.casefold() == '.py':
                code.add(name)
    return references, code


def exclusion(relative, explicit):
    if relative.is_absolute() or '..' in relative.parts:
        return 'outside_repository'
    if _EXCLUDED_PATHS.intersection(part.casefold() for part in relative.parts):
        return 'excluded_directory'
    if is_evaluation_path(relative):
        return 'evaluation_material'
    if relative.as_posix() in NON_CORPUS:
        return 'non_corpus'
    if relative.as_posix() not in explicit and not any(
        relative.is_relative_to(Path(directory)) for directory in ROOTS
    ):
        return 'outside_allowlist'
    if relative.suffix.casefold() not in TEXT_TYPES and relative.as_posix() not in explicit:
        return 'unapproved_type'
    return None


def inventory_entry(root, name, explicit):
    rel = Path(name)
    reason = exclusion(rel, explicit)
    row = {'path': name, 'disposition': 'excluded', 'reason': reason}
    if reason:
        return row
    try:
        path = local_path(root, name)
        if path.relative_to(root).as_posix() != name:
            row['reason'] = 'path_alias'
            return row
        stat = path.stat()
        if not path.is_file():
            row['reason'] = 'not_regular_file'
            return row
        row['bytes'] = stat.st_size
        row['modified_at'] = datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat()
        if stat.st_size > _MAX_SOURCE_BYTES:
            row['reason'] = 'source_too_large'
            return row
        data = path.read_bytes()
        if len(data) != stat.st_size or path.stat().st_mtime_ns != stat.st_mtime_ns:
            return dict(row, disposition='failed', reason='changed_during_read')
        decoded = data.decode('utf-8-sig')
        row['sha256'] = hashlib.sha256(data).hexdigest()
        if not decoded.strip():
            row['reason'] = 'empty_source'
            return row
        if rel.suffix.casefold() == '.json':
            json.loads(decoded)
    except FileNotFoundError:
        return dict(row, disposition='failed', reason='missing')
    except (OSError, ValueError) as exc:
        return dict(row, disposition='failed', reason=type(exc).__name__)
    return dict(row, disposition='included', reason='explicit_evidence' if name in explicit else 'allowed_text')


def source_candidates(entries, tracked, freshness):
    result = []
    changed = set(freshness['changed']) | set(freshness['missing'])
    # A catalog error leaves the validity of individual tracked hashes undetermined.
    current = tracked - changed if not freshness['errors'] else set()
    seen = {entries[name].get('sha256') for name in current if name in entries}
    for chain, candidates in CANDIDATES.items():
        for name, purpose in candidates:
            entry = entries[name]
            digest = entry.get('sha256')
            if entry['disposition'] != 'included':
                status = entry['reason']
            elif name in current:
                status = 'tracked_reviewed'
            elif name in tracked:
                status = 'needs_recheck'
            elif digest in seen:
                status = 'duplicate_content'
            else:
                status = 'pending_review'
                seen.add(digest)
            result.append(dict(chain=chain, path=name, purpose=purpose, status=status, sha256=digest))
    return result


def package_versions():
    result = {}
    for name in ('numpy', 'torch', 'transformers', 'sentence-transformers', 'onnxruntime'):
        try:
            result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            result[name] = None
    return result


def build_inventory(root, exclude_views=False):
    reg = Registry(root).load()
    freshness = check(root)
    tracked = tracked_sources(root)
    references, code = evidence_paths(root, reg)
    explicit = EVIDENCE | code
    names = explicit | {name for chain in CANDIDATES.values() for name, _ in chain}
    for rel in ROOTS:
        if not (root / rel).exists():
            continue
        for directory, dirs, files in os.walk(root / rel, onerror=raise_scan_error, followlinks=False):
            # Junctions and symlink directories are outside the bounded walk.
            dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()
                       and not (Path(directory) / d).is_junction()]
            names.update((Path(directory) / f).relative_to(root).as_posix() for f in files)
    entries = {name: inventory_entry(root, name, explicit) for name in sorted(names)}
    if exclude_views:
        for name in set(VIEWS) & entries.keys():
            entries[name] = {'path': name, 'disposition': 'excluded', 'reason': 'derived_fact_view'}
    legacy = {p.relative_to(root).as_posix() for p in doc_paths(root)}
    accepted = {name for name, e in entries.items() if e['disposition'] == 'included'}
    catalog_docs = set(freshness['sources']['untracked']) | tracked
    for name, entry in entries.items():
        entry.update(tracked=name in tracked, legacy_searchable=name in legacy,
                     exp_ids=sorted(references.get(name, ())))
    disk = shutil.disk_usage(root)
    return {
        'schema_version': 1,
        'registry_fingerprint': input_digest(root),
        'roots': list(ROOTS),
        'entries': list(entries.values()),
        'dispositions': dict(Counter(e['disposition'] for e in entries.values())),
        'reasons': dict(Counter(e['reason'] for e in entries.values())),
        'coverage': {
            'tracked_paths': sorted(tracked),
            'tracking_universe': sorted(catalog_docs),
            'tracking_status': freshness['sources']['status'],
            'views_status': freshness['views']['status'],
            'registered_experiments': len(reg.experiments),
            'experiment_source_paths': {k: sorted(v) for k, v in sorted(references.items())},
            'legacy_searchable_paths': sorted(legacy),
            'pilot_text_paths': sorted(accepted),
        },
        'chain_candidates': source_candidates(entries, tracked, freshness['sources']),
        'resources': {'machine': platform.machine(), 'logical_cpus': os.cpu_count(),
                      'disk_free_bytes': disk.free, 'packages': package_versions()},
    }


def raise_scan_error(error):
    raise error


def pilot_sources(root, inventory):
    """Shared input for index construction and the future opt-in H0 adapter."""
    explicit = EVIDENCE | evidence_paths(root, Registry(root).load())[1]
    for entry in inventory['entries']:
        if entry['disposition'] != 'included':
            continue
        rel = entry['path']
        if exclusion(Path(rel), explicit):
            raise ValueError(f'now excluded by corpus policy: {rel}')
        path = local_path(root, rel)
        if path.relative_to(root).as_posix() != rel or not path.is_file():
            raise ValueError(f'no canonical file at {rel}')
        with path.open('rb') as source:
            raw = source.read(_MAX_SOURCE_BYTES + 1)
        if len(raw) > _MAX_SOURCE_BYTES or hashlib.sha256(raw).hexdigest() != entry['sha256']:
            raise ValueError(f'source drift or size limit: {rel}')
        lines = searchable_source_lines(raw.decode('utf-8-sig'))
        if path.suffix.casefold() == '.py':
            lines = [line if CODE_SYMBOL.match(line) else '' for line in lines]
        yield entry, lines


def document_blocks(lines):
    """Keep source line coordinates and retain whole tables and fenced blocks."""
    headings = []
    beginning = None
    fence = None
    for index, line in enumerate(lines):
        if fence:
            closing = FENCE.match(line)
            if closing and closing[1][0] == fence[0] and len(closing[1]) >= len(fence):
                yield list(headings), beginning, index + 1, 'fence'
                fence = beginning = None
            continue
        heading = HEADING.match(line)
        marker = FENCE.match(line)
        if heading or marker or not line.strip():
            if beginning is not None:
                yield list(headings), beginning, index, 'text'
                beginning = None
            if heading:
                level = len(heading[1])
                headings = [(depth, name) for depth, name in headings if depth < level]
                headings.append((level, heading[2]))
                yield list(headings), index, index + 1, 'heading'
            elif marker:
                beginning = index
                fence = marker[1]
        elif beginning is None:
            beginning = index
    if beginning is not None:
        yield headings, beginning, len(lines), 'unclosed_fence' if fence else 'text'


def grouped_blocks(lines, merge_chars):
    pending = None
    for block in document_blocks(lines):
        headings, first, end, kind = block
        if pending:
            old_heading, start, _, old_kind = pending
            combined = kind in {'heading', 'text'} and old_kind in {'heading', 'text', 'merged'}
            if combined and headings == old_heading and len('\n'.join(lines[start:end])) <= merge_chars:
                pending = headings, start, end, 'merged'
                continue
            yield pending
        pending = headings, first, end, kind
    if pending:
        yield pending


def passage_records(root, inventory, merge_chars=0):
    version = f'{PARSER_VERSION}-merge{merge_chars}' if merge_chars else PARSER_VERSION
    for entry, lines in pilot_sources(root, inventory):
        path = entry['path']
        kind = Path(path).suffix.casefold().lstrip('.')
        source_id = hashlib.sha256(path.encode('utf-8')).hexdigest()
        for headings, first, end, block_kind in grouped_blocks(lines, merge_chars):
            content = '\n'.join(lines[first:end])
            identity = f"{version}:{path}:{entry['sha256']}:{first + 1}:{end}"
            yield {
                'source_id': source_id, 'path': path, 'source_hash': entry['sha256'],
                'source_kind': kind, 'heading': [name for _, name in headings],
                'line_start': first + 1, 'line_end': end,
                'chunk_id': hashlib.sha256(identity.encode('utf-8')).hexdigest(),
                'chunk_hash': hashlib.sha256(content.encode('utf-8')).hexdigest(),
                'parser_version': version, 'block_kind': block_kind,
                'entity_ids': entry['exp_ids'], 'classification': 'source_candidate',
                'text': content,
            }


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temporary = Path(staged.name)
        try:
            staged.write((json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        except BaseException:
            staged.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inventory', 'build'])
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    if args.command == 'inventory':
        path = root / 'output/research_kb/inventory.json'
        data = build_inventory(root)
        write_json(path, data)
        print(json.dumps({'dispositions': data['dispositions'], 'reasons': data['reasons'],
                          'sha256': file_hash(path)}, ensure_ascii=False))
    else:
        # Build from a fresh list without replacing the retained inventory receipt.
        inventory = build_inventory(root)
        records = list(passage_records(root, inventory))
        path = root / 'output/research_kb/passages.json'
        write_json(path, {'parser_version': PARSER_VERSION, 'passages': records})
        print(json.dumps({'sources': len({r['path'] for r in records}),
                          'passages': len(records), 'sha256': file_hash(path)}))


if __name__ == '__main__':
    main()
