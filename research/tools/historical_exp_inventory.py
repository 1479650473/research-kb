"""Reconcile historical experiment identifiers without promoting mentions to facts."""

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re

from kb_ingest import write_json
from rs import Registry

NAME_ID = re.compile(r'^exp(?:eriment)?[-_ ]*(\d{1,4})([a-z]?)(?=$|[_. -])', re.I)
HEAD_ID = re.compile(r'^\s*#{1,5}\s*(?:[一二三四五六七八九十\d]+[、.．]\s*)?'
                     r'(?:EXP(?:ERIMENT)?|实验)\s*[-_ ]?\s*(\d{1,4})([a-z]?)(?![a-z\d])', re.I)
RANGE = re.compile(r'^[-_ ]*(?:—|–|~|～|至|_)\s*(\d{1,4})|^\s*-\s*(\d{1,4})')


def identifier(match):
    return f'EXP-{int(match[1])}{match[2].upper()}'


def discover(root):
    records = defaultdict(lambda: {'documents': [], 'scripts': []})
    reg = Registry(root).load()
    if reg.parse_errors or reg.duplicates:
        raise ValueError('existing registry contains invalid or duplicate experiment identities')
    combined = []
    for path in sorted((root / 'project/linglai/docs').rglob('*.md')):
        if any(part.casefold() == 'archive' for part in path.relative_to(root).parts):
            continue
        rel = path.relative_to(root).as_posix()
        raw = path.read_bytes()
        lines = raw.decode('utf-8-sig').splitlines()
        source_hash = hashlib.sha256(raw).hexdigest()
        filename = NAME_ID.match(path.stem)
        range_name = filename and RANGE.match(path.stem[filename.end():])
        if range_name:
            last = int(range_name[1] or range_name[2])
        if range_name:
            combined.append(rel)
        anchors = {}
        for lineno, line in enumerate(lines, 1):
            head = HEAD_ID.match(line)
            if not head or RANGE.match(line[head.end():]):
                continue
            if filename and (int(head[1]) == int(filename[1])
                             or (range_name and int(filename[1]) <= int(head[1]) <= last)):
                anchors.setdefault(identifier(head), lineno)
            elif not filename and re.search(r'\bEXP(?:ERIMENT)?\s*[-_ ]?\s*\d', head[0], re.I):
                anchors.setdefault(identifier(head), lineno)
        if filename and not range_name:
            anchors.setdefault(identifier(filename), None)
        for ident, lineno in anchors.items():
            records[ident]['documents'].append({
                'path': rel, 'sha256': source_hash, 'heading_line': lineno,
                'identity_basis': 'numbered_heading' if lineno else 'filename',
            })
    for path in sorted((root / 'project/linglai/scripts').glob('*.py')):
        match = NAME_ID.match(path.stem)
        if match:
            records[identifier(match)]['scripts'].append(path.relative_to(root).as_posix())
    registered = {}
    for name in reg.experiments:
        key = name.upper()
        if re.fullmatch(r'EXP-\d+[A-Z]?', key):
            if key in registered:
                raise ValueError(f'case-folded experiment identity collision: {key}')
            registered[key] = name
            records[key]
    rows = []
    for ident, row in sorted(records.items(), key=lambda item: (int(re.search(r'\d+', item[0])[0]), item[0])):
        if ident in registered:
            status = 'registered'
        elif row['documents']:
            status = 'report_to_review'
        else:
            status = 'script_without_report'
        rows.append({'id': ident, 'registered_id': registered.get(ident), 'status': status, **row})
    return {
        'schema_version': 1,
        'registry_count': len(reg.experiments),
        'candidates': rows,
        'combined_report_files': combined,
        'counts': dict(Counter(row['status'] for row in rows)),
    }


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[2]
    destination = root / 'output/research_kb/historical_experiments_inventory.json'
    result = discover(root)
    write_json(destination, result)
    print(json.dumps({**result['counts'], 'registry_count': result['registry_count'],
                      'combined_reports': len(result['combined_report_files'])}, ensure_ascii=False))
