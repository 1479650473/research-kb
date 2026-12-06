"""Read-only evidence drift checks and rebuildable view fingerprints.

Source baselines are explicit, reviewed manifests. Regenerating views never
changes those baselines. A matching hash means unchanged, not scientifically valid.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

CATALOG = 'research/sources/catalog.json'
VIEW_STATE = 'research/context/view_state.json'
VIEWS = (
    'research/RESEARCH_INDEX.md', 'research/context/RESEARCH_CONTEXT.md',
    'research/knowledge/active_findings.md',
    'research/knowledge/rejected_hypotheses.md',
    'research/knowledge/research_questions.md',
)
GENERATORS = ('research/tools/rs.py', 'research/tools/freshness.py', 'research/tools/impact_graph.py',
              'research/tools/reasoning.py', 'research/tools/sample_registry.py',
              'research/tools/evidence_packet.py', 'research/tools/hybrid_search.py', 'research/tools/run_lifecycle.py')


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def local_path(root: Path, rel: str) -> Path:
    if not isinstance(rel, str) or not rel or Path(rel).is_absolute():
        raise ValueError('expected repository-relative path')
    path = (root / rel).resolve()
    path.relative_to(root.resolve())
    return path


def read_catalog(root: Path) -> dict:
    data = json.loads((root / CATALOG).read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('schema_version') != 1:
        raise ValueError('unsupported source catalog')
    for key in ('manifests', 'document_roots'):
        if not isinstance(data.get(key), list) or not data[key]:
            raise ValueError(f'{key} must be a non-empty list')
        for rel in data[key]:
            local_path(root, rel)
    return data


def source_status(root: Path) -> dict:
    result = dict(tracked=0, current=0, changed=[], missing=[], errors=[], untracked=[])
    try:
        catalog = read_catalog(root)
    except (OSError, ValueError, TypeError) as exc:
        result['errors'].append(f'{CATALOG}: {exc}')
        result.update(status='unknown', coverage_complete=False)
        return result
    expected: dict[str, str] = {}
    for rel in catalog['manifests']:
        try:
            data = json.loads(local_path(root, rel).read_text(encoding='utf-8'))
            entries = data.get('sources') if isinstance(data, dict) else None
            if not isinstance(entries, list) or not entries:
                raise ValueError('manifest sources must be non-empty')
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError('invalid source entry')
                src, digest = entry.get('path'), entry.get('sha256')
                path = local_path(root, src)
                src = path.relative_to(root.resolve()).as_posix()
                if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
                    raise ValueError(f'invalid sha256: {src}')
                if src in expected and expected[src] != digest:
                    if entry.get('supersedes_sha256') != expected[src]:
                        raise ValueError(f'conflicting baselines: {src}')
                    review = local_path(root, entry.get('review'))
                    if not review.is_file():
                        raise ValueError(f'missing source-change review: {src}')
                expected[src] = digest
        except (OSError, ValueError, TypeError) as exc:
            result['errors'].append(f'{rel}: {exc}')
    result['tracked'] = len(expected)
    for rel, digest in sorted(expected.items()):
        try:
            actual = file_hash(local_path(root, rel))
            if actual != digest:
                result['changed'].append(rel)
            else:
                result['current'] += 1
        except FileNotFoundError:
            result['missing'].append(rel)
        except (OSError, ValueError) as exc:
            result['errors'].append(f'{rel}: {exc}')
    docs = set()
    for rel in catalog['document_roots']:
        try:
            folder = local_path(root, rel)
            if not folder.is_dir():
                raise ValueError('document root is missing or not a directory')
            for path in folder.rglob('*.md'):
                docs.add(local_path(root, path.relative_to(root).as_posix()).relative_to(root.resolve()).as_posix())
        except (OSError, ValueError) as exc:
            result['errors'].append(f'{rel}: {exc}')
    result['untracked'] = sorted(docs - expected.keys())
    result['coverage_complete'] = not result['untracked'] and not result['errors']
    result['status'] = ('stale' if result['changed'] or result['missing'] or result['errors']
                        else 'current' if result['coverage_complete'] else 'partial')
    return result


def input_digest(root: Path) -> str:
    # plan.yaml drives NOW.md, not these five factual views. Ordinary task updates
    # must not invalidate factual views; all registry facts/schema are included.
    files = {p.relative_to(root).as_posix() for p in (root / 'research/registry').rglob('*')
             if p.is_file() and p.suffix in ('.yaml', '.jsonl', '.json', '.md')
             and p != root / 'research/registry/plan.yaml'}
    files.add(CATALOG)
    files.update(read_catalog(root)['manifests'])
    values = [(rel, file_hash(local_path(root, rel))) for rel in sorted(files)]
    values += [('generator:' + rel, file_hash(Path(__file__).parent / Path(rel).name))
               for rel in GENERATORS]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode('utf-8')).hexdigest()


def write_view_state(root: Path, digest: str) -> None:
    data = {'schema_version': 1, 'input_digest': digest,
            'views': {rel: file_hash(root / rel) for rel in VIEWS}}
    path = root / VIEW_STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


def view_status(root: Path) -> dict:
    try:
        data = json.loads((root / VIEW_STATE).read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('schema_version') != 1 or not isinstance(data.get('views'), dict):
            raise ValueError('invalid view state')
        reasons = []
        if data.get('input_digest') != input_digest(root):
            reasons.append('registry/generator/source catalog changed')
        for rel in VIEWS:
            if not (root / rel).is_file() or data['views'].get(rel) != file_hash(root / rel):
                reasons.append(f'view missing or modified: {rel}')
        return {'status': 'stale' if reasons else 'current', 'reasons': reasons}
    except (OSError, ValueError, TypeError) as exc:
        return {'status': 'unknown', 'reasons': [str(exc)]}


def check(root: Path) -> dict:
    sources, views = source_status(root), view_status(root)
    usable = sources['status'] in ('current', 'partial') and views['status'] == 'current'
    return {'usable': usable, 'sources': sources, 'views': views,
            'meaning': 'Unchanged tracked sources and current derived views; not scientific validation. Untracked documents remain unknown.'}
