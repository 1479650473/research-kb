"""Search the verified local corpus and register."""

from contextlib import closing
import sqlite3
import subprocess
import unicodedata

from freshness import input_digest
from hybrid_search import hybrid_search
from kb_store import connect, current_corpus

PILOT_TOP = 5


def scope_lines(passages):
    documents = {}
    for row in passages:
        lines = documents.setdefault(row['path'], [])
        if len(lines) < row['line_end']:
            lines.extend('' for _ in range(len(lines), row['line_end']))
        lines[row['line_start'] - 1:row['line_end']] = row['text'].split('\n')
    return documents


def locate_lexical_documents(result, passages):
    by_path = {}
    for row in passages:
        by_path.setdefault(row['path'], []).append(row)
    for item in result['documents']:
        windows = by_path[item['path']]
        line = item['line']
        row = next((window for window in windows if line is not None
                    and window['line_start'] <= line <= window['line_end']), windows[0])
        item.update(line_start=row['line_start'], line_end=row['line_end'],
                    source_hash=row['source_hash'], chunk_id=row['chunk_id'])
    return result


def pilot_search(reg, question, arm, *, limit=5, no_docs=False, kind=None, status=None, protocol=None,
                 allow_stale_views=False):
    limit = min(PILOT_TOP, limit)
    registered_id = unicodedata.normalize('NFKC', question).strip().casefold()
    exact = any(name.casefold() == registered_id for bucket in reg.all_entities().values() for name in bucket)
    if no_docs or exact or any(value is not None for value in (kind, status, protocol)):
        return {'mode': 'registry', **hybrid_search(reg, question, limit=limit, no_docs=True,
                                                     kind=kind, status=status, protocol=protocol)}

    cache = reg.root / 'output/research_kb'
    try:
        before = input_digest(reg.root)
        with closing(connect(cache / 'corpus.sqlite3')) as database:
            read_options = {'allow_stale_views': True} if arm == 'h0' and allow_stale_views else {}
            snapshot, _, rows = current_corpus(database, reg.root, **read_options)
            result = hybrid_search(reg, question, limit=limit, source_lines=scope_lines(rows), local_evidence=True)
            result = locate_lexical_documents(result, rows)
            active, _, _ = current_corpus(database, reg.root, **read_options)
        if snapshot != active or before != input_digest(reg.root):
            raise ValueError('search sources changed')
        return {'mode': arm, **result}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        mode = 'registry-fallback' if allow_stale_views else 'legacy-fallback'
        return {'mode': mode, 'reason': type(exc).__name__,
                **hybrid_search(reg, question, limit=limit, no_docs=allow_stale_views)}
