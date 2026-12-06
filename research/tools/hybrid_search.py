"""Local search over registered facts, source text, and explicit evidence links."""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from freshness import local_path, read_catalog


_MAX_SOURCE_BYTES = 512 * 1024
_MARKDOWN_LINK = re.compile(r'\]\(([^\s)#]+\.md)(?:#[^)]*)?\)', re.I)
_EVIDENCE_LINK = re.compile(r'\]\(\s*<?([^\s>#)]+)', re.I)
_IDENTIFIER = re.compile(r'\b(?:EXP|CLAIM|ISSUE|COMP|BASE|Q)-[A-Z0-9.]+(?:-[A-Z0-9.]+)*\b', re.I)
_WORDS = re.compile(r'[a-z0-9]+|[\u3400-\u9fff]+')
_HAN_RUN = re.compile(r'[\u3400-\u9fff]+')
_HAN_WHITESPACE = re.compile(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])')
_QUESTION_PREFIX = re.compile(
    r'^(?:(?:请问|想问一下|我想知道|能不能(?:试试)?|可不可以(?:试试)?|为什么|什么是|'
    r'(?:该)?(?:怎么|如何|怎样)(?:处理|应对)?)[\s,，:：]*)+'
)
_QUESTION_SUFFIX = re.compile(
    r'(?:到底)?(?:(?:该)?(?:怎么|如何|怎样)'
    r'(?:处理|应对|计算|使用|选择|查看|查询|修改|设置|控制|判断|验证|避免|办|做|算|用|选|看|查|改|设|控)'
    r'(?:才好)?|怎么样|'
    r'是什么|是什么意思|有没有用|有用吗|有多大帮助)[\s?？。!！]*$'
)
_LINKS_PER_ANCHOR = 3
_EXCLUDED_PATHS = {'tests', 'fixtures', 'output', 'models', 'data', 'backups', 'third_party', 'archive'}
_EVAL_PATH = re.compile(
    r'benchmark|holdout|cold[_ -]?start|答卷|题集|评分|答案|留出题|阶段题|验收题|金标|'
    r'(?:^|[_-])stage[_-](?:cases|questions|answers|gold)(?:[-_.]|$)|'
    r'^(?:independent_|context_budget_|review_handoff|local_kb_rag_(?:plan|taskbook)|'
    r'p9_|research_effectiveness_(?:plan|taskbook))|'
    r'(?:^|[_-])(?:scorecard|gold|rubric|answer|evaluation)(?:[._-]|$)', re.I,
)
_ALIASES = (
    (re.compile(r'样本(?:期(?:已)?)?复用|样本暴露|样本重用|\bsample[ _-]reuse\b'), '样本复用'),
    (re.compile(r'(?<![a-z0-9])index[ _-]collision[ _-]count(?![a-z0-9])'), '指数撞码计数'),
    (re.compile(r'指数(?:撞码|碰撞|污染)'), '指数撞码'),
    (re.compile(r'行数|条数|计数'), '计数'),
    (re.compile(r'更正|纠正|勘误|(?<![a-z0-9])corrections?(?![a-z0-9])'), '勘误'),
    (re.compile(r'旧实验|旧\s*jsonl'), '历史实验'),
    (re.compile(r'高波动率'), '高波动'),
    (re.compile(r'等唯一预算|唯一预算匹配|(?<![a-z0-9])matched[ _-]unique(?:[ _-]auc)?(?![a-z0-9])'), '匹配唯一预算'),
)
_COMPOUND_TERMS = ('样本复用', '指数撞码', '自动因子挖掘', '重启', '历史实验', '勘误', '高波动', '过滤')
_COMPOUNDS = re.compile('|'.join(_COMPOUND_TERMS))
_SYNONYMS = (
    ('持有期', '持仓周期', '持有周期', '持仓天数', '持有天数', 'holding period', 'holding days'),
    ('调仓频率', '调仓周期', '调仓间隔', '固定调仓', '定期调仓', 'rebalance frequency', 'rebalancing frequency'),
    ('扩池', '扩大股票池', '扩充股票池'),
    ('回撤', '最大回撤', 'drawdown', 'max drawdown'),
    ('止损', '止损线', 'stop loss'),
    ('滑点', 'slippage'),
)
_QUERY_HAN_TERMS = {
    *_COMPOUND_TERMS, '停牌', '复牌', '分钟线', '特征', '日内', '退出信号', '表达式', '独立测试',
    *(term for group in _SYNONYMS for term in group if _HAN_RUN.fullmatch(term)),
}
_QUERY_HAN_BOUNDARY = re.compile('|'.join(
    re.escape(term) for term in sorted(_QUERY_HAN_TERMS, key=lambda term: (-len(term), term))
))
_DURATION = re.compile(r'(\d+) (?:个 )?(?:交易日|日|天)(?!\S)')
_CHINESE_DAYS = ('', '一', '二', '三', '四', '五', '六', '七', '八', '九', '十')
_FILE_NAME = re.compile(r'(?<![\w.-])[A-Za-z][A-Za-z0-9_.-]+\.md\b', re.I)
_TEXT_FIELDS = (
    'name', 'statement', 'question', 'description', 'hypothesis', 'design', 'result',
    'conditions', 'limitations', 'tags', 'evidence_gaps', 'candidate_experiments', 'known_parts',
    'decision_steps', 'competing_explanations', 'why_now', 'notes', 'review', 'scope', 'resolution',
    'verification', 'protocols', 'files', 'result_type', 'failure_type',
)
_LINK_FIELDS = {
    'evidence', 'counter_evidence', 'source_docs', 'docs', 'files', 'claims', 'related_issues',
    'depends_on_claims', 'supersedes', 'superseded_by', 'related_experiments', 'questions',
    'premise_claims', 'blocked_by_claims', 'blocked_by_issues', 'answered_by_claims',
    'affected_experiments', 'affected_claims', 'affected_components', 'protocols',
}


def normalize(text: str) -> str:
    text = unicodedata.normalize('NFKC', text).casefold()
    # Preserve a common code symbol through prose variants such as reg[3] and reg 3.
    text = re.sub(r'(?<![a-z0-9])reg\s*(?:\[\s*(\d+)\s*\]|\s+(\d+)\b)',
                  lambda m: f'reg{m[1] or m[2]}', text)
    # A schedule such as 5/10 日 lists two distinct durations.
    text = re.sub(r'(?<![\d/])(\d{1,3}(?:\s*/\s*\d{1,3})+)\s*(日|天)',
                  lambda m: ' '.join(part.strip() + m[2] for part in m[1].split('/')), text)
    for pattern, replacement in _ALIASES:
        text = pattern.sub(replacement, text)
    text = _COMPOUNDS.sub(r' \g<0> ', text)
    return ' '.join(_WORDS.findall(text))


def normalize_query(text: str) -> str:
    """Extract the topic before applying the research-term boundaries."""
    text = _HAN_WHITESPACE.sub('', unicodedata.normalize('NFKC', text).strip())
    topic = _QUESTION_SUFFIX.sub('', _QUESTION_PREFIX.sub('', text))
    text = _QUERY_HAN_BOUNDARY.sub(r' \g<0> ', normalize(topic if _WORDS.search(topic) else text))
    return ' '.join(text.split())


def is_evaluation_path(path: Path) -> bool:
    return any(_EVAL_PATH.search(part) for part in path.parts)


def searchable_source_lines(text: str) -> list[str]:
    return [line if not any(is_evaluation_path(Path(unquote(ref).replace('\\', '/')))
                            for ref in _EVIDENCE_LINK.findall(line)) else ''
            for line in text.splitlines()]


def _allowed(root: Path, path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(root)
        if _EXCLUDED_PATHS.intersection(part.casefold() for part in relative.parts):
            return False
        if is_evaluation_path(relative):
            return False
        return path.is_file() and path.stat().st_size <= _MAX_SOURCE_BYTES
    except (OSError, ValueError):
        return False


def _read(path: Path) -> str:
    try:
        with path.open('rb') as source:
            return source.read(_MAX_SOURCE_BYTES).decode('utf-8-sig', errors='replace')
    except OSError:
        return ''


def _manifest_markdown(root: Path):
    try:
        manifests = read_catalog(root)['manifests']
    except (OSError, ValueError, TypeError):
        return
    for name in manifests:
        try:
            entries = json.loads(_read(local_path(root, name))).get('sources', [])
            for entry in entries:
                path = local_path(root, entry['path'])
                if path.suffix.lower() == '.md' and _allowed(root, path):
                    yield path
        except (AttributeError, KeyError, OSError, ValueError, TypeError):
            continue


def doc_paths(root: Path) -> list[Path]:
    """Deterministic candidate source inventory, excluding answer/evaluation material."""
    root = Path(root).resolve()
    research_docs = set((root / 'research/docs').glob('*.md'))
    paths = set((root / 'project/linglai/docs').rglob('*.md')) | research_docs
    paths.add(root / 'research/registry/SCHEMA.md')
    paths.update(_manifest_markdown(root))
    # Follow one local source link from maintained research docs, not arbitrary archives.
    for document in sorted(research_docs):
        if _allowed(root, document):
            for rel in _MARKDOWN_LINK.findall(_read(document)):
                target = (document.parent / rel).resolve()
                if target.is_relative_to(root / 'research/validation'):
                    paths.add(target)
    for directory in ('research/tools', 'project/linglai/scripts', 'project/linglai/train_harness',
                      'project/linglai/eval_tools', 'project/linglai/r08_pipeline'):
        paths.update((root / directory).glob('*.py'))
    return sorted({path.resolve() for path in paths if _allowed(root, path)},
                  key=lambda path: path.relative_to(root).as_posix())


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def _short(text: str, limit: int = 110) -> str:
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


@dataclass
class Candidate:
    key: str
    title: str
    body: str
    kind: str
    item: dict = field(default_factory=dict)
    refs: set[str] = field(default_factory=set)
    lines: list[str] = field(default_factory=list)
    headings: str = ''
    score: float = 0.0
    via: str | None = None
    coverage: int = 0
    cjk_fragment: str = ''
    cjk_recalled: bool = False


def _registry_candidates(reg):
    for kind, bucket in reg.all_entities().items():
        for key, item in bucket.items():
            headline = next((item[name] for name in ('title', 'statement', 'question', 'name')
                             if isinstance(item.get(name), str) and item[name]), key)
            parts = [key, headline]
            for name in _TEXT_FIELDS:
                parts.extend(_strings(item.get(name)))
            refs = {ref.replace('\\', '/') for name in _LINK_FIELDS for ref in _strings(item.get(name))}
            yield Candidate(key, headline, '\n'.join(parts), kind, item, refs)


def _document_candidates(root: Path, query: str, source_lines=None):
    root = root.resolve()
    code_query = any(word.isascii() and len(word) >= 3 for word in query.split())
    paths = doc_paths(root) if source_lines is None else [root / name for name in sorted(source_lines)]
    for path in paths:
        key = path.relative_to(root).as_posix()
        is_code = path.suffix == '.py'
        if is_code and not code_query:
            continue
        lines = _read(path).splitlines() if source_lines is None else source_lines[key]
        if is_code:
            searchable = [line if re.match(r'\s*(?:async )?(?:def|class)\s+', line) else '' for line in lines]
            yield Candidate(key, path.stem, '\n'.join(searchable), 'code', lines=searchable)
            continue
        # Keep original line numbers while withholding links to evaluation artifacts.
        lines = searchable_source_lines('\n'.join(lines))
        headings = [line.lstrip('# ').strip() for line in lines if line.startswith('#')]
        title = headings[0] if headings else path.stem
        refs = set(_IDENTIFIER.findall('\n'.join(lines)))
        for rel in _MARKDOWN_LINK.findall('\n'.join(lines)):
            target = (path.parent / rel).resolve()
            if target.is_relative_to(root):
                refs.add(target.relative_to(root).as_posix())
        yield Candidate(key, title, '\n'.join(lines), 'document', refs=refs, lines=lines,
                        headings='\n'.join(headings[1:]))


def _terms(query: str) -> dict[str, float]:
    terms = {}
    for word in query.split():
        if word.isascii() or len(word) <= 2:
            terms[word] = 3.0 if word.isascii() else 2.0
            continue
        for size in (2, 3):
            for index in range(len(word) - size + 1):
                terms[word[index:index + size]] = 1.0 if size == 2 else 1.5
    return terms


def _query_concepts(query):
    aliases = {phrase: group for group in _SYNONYMS for phrase in group}
    phrases = '|'.join(map(re.escape, sorted(aliases, key=len, reverse=True)))
    chunks = re.finditer(rf'(?<!\S)(?:{phrases}|{_DURATION.pattern})(?!\S)|\S+', query)
    originals = {}
    for match in chunks:
        chunk = match[0]
        duration = _DURATION.fullmatch(chunk)
        key = f"{duration[1].lstrip('0') or '0'} 日" if duration else chunk
        if chunk in aliases:
            key = aliases[chunk][0]
        originals.setdefault(key, set()).add(chunk)
    concepts = []
    for key, spellings in originals.items():
        duration = _DURATION.fullmatch(key)
        if duration:
            digits = duration[1]
            value = (rf'(?<!\d){re.escape(digits)} (?:个 )?(?:交易日|日|天)')
            if digits in ('1', '2', '3', '4', '5', '6', '7', '8', '9', '10'):
                numeral = _CHINESE_DAYS[int(digits)]
                value += rf'|(?<![零〇一二两三四五六七八九十百千]){numeral}(?:个)?(?:交易日|日|天)'
            concepts.append((re.compile(value), None))
            continue
        variants = set(aliases.get(key, ())) - spellings
        alternate = _phrase_pattern(variants)
        if key == '调仓频率':
            schedule = r'(?:\d+ |[一二两三四五六七八九十]+)(?:交易日|日|天)调仓'
            alternate = re.compile(f'{alternate.pattern}|{schedule}' if alternate else schedule)
        concepts.append((_phrase_pattern(spellings), alternate))
    return concepts


def _phrase_pattern(phrases):
    if not phrases:
        return None
    return re.compile('|'.join(rf'(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])'
                               if phrase.isascii() else re.escape(phrase)
                               for phrase in sorted(phrases)))


def _concept_match(concepts, headline, body):
    coverage, score = 0, 0
    for original, alternate in concepts:
        if original.search(headline):
            weight = 80
        elif original.search(body):
            weight = 58
        elif alternate and alternate.search(headline):
            weight = 50
        elif alternate and alternate.search(body):
            weight = 35
        else:
            continue
        coverage += 1
        score += weight
    return coverage, score * coverage / len(concepts) ** 2 if concepts else 0.0


def _lexical_score(query, terms, headline, body):
    compact = query.replace(' ', '')
    if not compact:
        return 0.0
    total = sum(terms.values())
    headline_match, headline_phrase = _match_units(compact, terms, headline)
    body_match, body_phrase = _match_units(compact, terms, body)
    headline_match, body_match = headline_match / total, body_match / total
    if max(headline_match, body_match) < 0.23:
        return 0.0
    return 29 * body_match ** 2 + 34 * headline_match ** 2 + 17 * body_phrase + 25 * headline_phrase


def _match_units(compact_query, terms, text):
    compact = text.replace(' ', '')
    ascii_units = {token for token in terms if token.isascii()}
    tokens = set(text.split()) if ascii_units else set()
    count = sum(weight for token, weight in terms.items()
                if (token in tokens if token in ascii_units else token in compact))
    return count, compact_query in compact and ascii_units <= tokens


def _cjk_fragments(query):
    # Join overlapping query bigrams. One isolated bigram is too broad for recall.
    runs = _HAN_RUN.findall(query)
    return tuple(dict.fromkeys(run[start:start + size]
                               for size in (5, 4, 3)
                               for run in runs
                               for start in range(len(run) - size + 1)))


def _cjk_recall(fragments, headline, body):
    headline_hit = next((part for part in fragments if part in headline), '')
    body_hit = next((part for part in fragments if part in body), '')
    return max((12 + 5 * len(headline_hit), headline_hit) if headline_hit else (0, ''),
               (3 + 5 * len(body_hit), body_hit) if body_hit else (0, ''))


def _rank(candidates, query, concepts, fragments, *, local_evidence=False, coverage_first=False):
    terms = _terms(query)
    if not terms:
        return
    requested = _requested_experiments(query) if local_evidence else set()
    document_keys = {candidate.key for candidate in candidates if candidate.kind == 'document'}
    texts = {candidate.key: (normalize(f'{candidate.title} {candidate.key}'), normalize(candidate.body))
             for candidate in candidates}
    for candidate in candidates:
        headline, body = texts[candidate.key]
        candidate.score = _lexical_score(query, terms, headline, body)
        tags = normalize(' '.join(_strings(candidate.item.get('tags'))))
        if tags:
            candidate.score += 0.30 * _lexical_score(query, terms, tags, tags)
        if candidate.headings:
            headings = normalize(candidate.headings)
            candidate.score = max(candidate.score, 0.70 * _lexical_score(query, terms, headings, body))
        if coverage_first:
            candidate.coverage, concept_score = _concept_match(concepts, headline, body)
            candidate.score = max(candidate.score, concept_score)
        if fragments and not requested:
            cjk_score, candidate.cjk_fragment = _cjk_recall(fragments, headline, body)
            if not candidate.coverage and cjk_score > candidate.score:
                candidate.score = cjk_score
                candidate.cjk_recalled = True
        if requested and candidate.lines:
            line, _, _ = _location(candidate, query, local_evidence=True)
            if line:
                span = normalize(candidate.lines[line - 1])
                candidate.score = _lexical_score(query, terms, headline, span)
                if _line_identifiers(candidate.lines[line - 1]) & requested:
                    candidate.score += 75
                    if _experiment_table_row(candidate.lines[line - 1]) in requested:
                        candidate.score += 50
        elif candidate.key.casefold() in requested:
            candidate.score += 100
        elif requested and candidate.kind == 'experiment' and not (_line_identifiers(candidate.body) & requested):
            candidate.score = 0
    direct = {candidate.key: candidate.score for candidate in candidates}
    graph = {candidate.key: set() for candidate in candidates}
    source_names = {}
    for candidate in candidates:
        if candidate.kind == 'document':
            source_names.setdefault(Path(candidate.key).name.casefold(), []).append(candidate.key)
    for candidate in candidates:
        if candidate.kind not in ('code', 'document'):
            for name in _FILE_NAME.findall(candidate.body):
                targets = source_names.get(name.casefold(), [])
                if len(targets) == 1:
                    candidate.refs.add(targets[0])
        for ref in candidate.refs & graph.keys():
            if ref != candidate.key:
                graph[candidate.key].add(ref)
                graph[ref].add(candidate.key)
    # A partial source hit may identify its uniquely registered experiment.
    source_owners = {}
    for candidate in candidates:
        if candidate.kind == 'experiment':
            for ref in _strings(candidate.item.get('source_docs')):
                source_owners.setdefault(ref.replace('\\', '/'), set()).add(candidate.key)
    # Recover one-hop evidence from strong textual anchors with a per-anchor cap.
    anchors = sorted(direct, key=lambda key: (-direct[key], key))[:12]
    by_key = {candidate.key: candidate for candidate in candidates}
    for key in anchors:
        if by_key[key].cjk_recalled:
            owners = source_owners.get(key, ())
            if key in document_keys and len(owners) == 1:
                owner = by_key[next(iter(owners))]
                if not owner.cjk_fragment and owner.score < direct[key] * 0.85:
                    owner.score, owner.via = direct[key] * 0.85, key
            continue
        if direct[key] < 24:
            continue
        linked = sorted((by_key[ref] for ref in graph[key]), key=lambda row: (-direct[row.key], row.key))
        accepted = 0
        for candidate in linked:
            if candidate.coverage or candidate.cjk_fragment:
                continue
            if local_evidence and candidate.kind == 'experiment' and key in document_keys:
                continue
            score = direct[candidate.key] * 0.85 + direct[key] * 0.44
            if candidate.score < score:
                candidate.score, candidate.via = score, key
                accepted += 1
                if accepted == _LINKS_PER_ANCHOR:
                    break


def _requested_experiments(query):
    return {'exp-' + ident for ident in re.findall(r'\bexp ?(\d+[a-z]*)\b', query)}


def _line_identifiers(raw):
    text = unicodedata.normalize('NFKC', raw).casefold()
    ids = set(re.findall(r'\bexp[- ]?(\d+[a-z]*)(?![a-z0-9])', text))
    return {'exp-' + ident for ident in ids}


def _experiment_table_row(raw):
    text = unicodedata.normalize('NFKC', raw).casefold()
    table = re.match(r'^\s*\|\s*(?:\|\s*)?(\d+[a-z]*)\s*\|', text)
    if table and 'exp-' + table[1] in _line_identifiers(raw):
        return 'exp-' + table[1]


def _location(candidate, query, *, local_evidence=False, concepts=(), fragments=()):
    terms = _terms(query)
    best = (0.0, 0, '')
    matches = 0
    requested = _requested_experiments(query) if local_evidence else set()
    for number, raw in enumerate(candidate.lines, 1):
        normalized = normalize(raw)
        score, _ = _match_units(query.replace(' ', ''), terms, normalized)
        if concepts:
            _, concept_score = _concept_match(concepts, '', normalized)
            score += concept_score
        if candidate.cjk_recalled:
            cjk_score, _ = _cjk_recall(fragments, '', normalized)
            score += cjk_score
        matches += bool(score)
        if requested and requested & _line_identifiers(raw):
            score += sum(terms.values()) + 1
            if _experiment_table_row(raw) in requested:
                score += sum(terms.values()) + 1
        if score > best[0]:
            best = (score, number, _short(raw))
    return best[1], best[2] or _short(candidate.title), matches


def _pick(candidates, limit, diversify):
    ranked = sorted(candidates, key=lambda candidate: (-candidate.coverage, -candidate.score, candidate.key))
    if not diversify or not ranked or limit <= 0:
        return ranked[:max(0, limit)]
    boundary = ranked[min(limit, len(ranked)) - 1].coverage
    higher_coverage = [candidate for candidate in ranked if candidate.coverage > boundary]
    if any(candidate.coverage != boundary for candidate in ranked):
        tied = [candidate for candidate in ranked if candidate.coverage == boundary]
        return higher_coverage + _pick(tied, limit - len(higher_coverage), diversify)
    chosen, groups = [], set()
    by_key = {candidate.key: candidate for candidate in ranked}

    def choose(candidate):
        if len(chosen) < limit and candidate not in chosen:
            chosen.append(candidate)
            groups.add('source' if candidate.kind in ('document', 'code') else candidate.kind)

    anchor = ranked[0]
    choose(anchor)
    # A precise issue hit can carry its small declared set of affected runs.
    affected = [by_key[ref] for ref in _strings(anchor.item.get('affected_experiments')) if ref in by_key]
    if anchor.kind == 'issue' and len(affected) <= 2:
        for candidate in affected:
            if candidate.score >= 0.40 * anchor.score:
                choose(candidate)

    question = next((candidate for candidate in ranked if candidate.kind == 'question'
                     and candidate.score >= 0.28 * anchor.score), None)
    if question is not None:
        choose(question)
    # Prefer a directly declared source when the returned question identifies it.
    if question is not None:
        source = next((candidate for candidate in ranked if candidate.kind == 'document'
                       and candidate.key in question.refs and candidate.score >= 0.25 * anchor.score), None)
        if source is not None:
            choose(source)
        if 'issue' not in groups:
            blockers = set(_strings(question.item.get('blocked_by_issues')))
            issue = next((candidate for candidate in ranked if candidate.key in blockers
                          and candidate.score >= 0.17 * anchor.score), None)
            if issue is not None:
                choose(issue)
    if anchor.kind == 'document':
        companion = next((candidate for candidate in ranked[1:] if candidate.kind == 'document'
                          and candidate.score >= 0.72 * anchor.score), None)
        if companion is not None and len(chosen) < limit - 1:
            choose(companion)
    elif anchor.kind == 'claim':
        dependent = next((candidate for candidate in ranked[1:] if candidate.kind == 'claim'
                          and anchor.key in _strings(candidate.item.get('depends_on_claims'))
                          and candidate.score >= 0.70 * anchor.score), None)
        if dependent is not None and len(chosen) < limit - 1:
            choose(dependent)
    for candidate in ranked:
        if candidate.score < 0.28 * anchor.score or len(chosen) >= limit:
            break
        group = 'source' if candidate.kind in ('document', 'code') else candidate.kind
        if group not in groups:
            choose(candidate)
    chosen_keys = {candidate.key for candidate in chosen}
    chosen.extend(candidate for candidate in ranked if candidate.key not in chosen_keys)
    return sorted(chosen[:limit], key=lambda candidate: (-candidate.score, candidate.key))


def hybrid_search(reg, query, limit=5, no_docs=False, kind=None, status=None, protocol=None, *,
                  source_lines=None, local_evidence=False):
    """Return two output lanes within a common candidate budget."""
    term = normalize_query(query)
    concepts = _query_concepts(term)
    fragments = _cjk_fragments(term)
    coverage_first = (len(concepts) > 1 or any(alternate for _, alternate in concepts) or _DURATION.fullmatch(term)) and not (
        local_evidence and _requested_experiments(term))
    structured = any(value is not None for value in (kind, status, protocol))
    registry = [candidate for candidate in _registry_candidates(reg)
                if (kind is None or candidate.kind == kind)
                and (status is None or candidate.item.get('status') == status)
                and (protocol is None or (candidate.kind == 'experiment' and
                     isinstance(candidate.item.get('protocols'), list) and
                     any(protocol.casefold() == value.casefold() for value in candidate.item['protocols']
                         if isinstance(value, str))))]
    identifier = unicodedata.normalize('NFKC', query).strip().casefold()
    exact = [candidate for candidate in registry if candidate.key.casefold() == identifier]
    if exact:
        exact[0].score = 100.0
        candidates = exact
    elif term:
        candidates = registry + ([] if no_docs or structured else
                                 list(_document_candidates(reg.root, term, source_lines)))
        _rank(candidates, term, concepts, fragments, local_evidence=local_evidence, coverage_first=coverage_first)
        candidates = [candidate for candidate in candidates if candidate.score > 0]
    elif structured:
        candidates = registry
    else:
        candidates = []
    ordered = _pick(candidates, limit, diversify=bool(term) and not structured and not exact)
    if coverage_first and len(ordered) > 1 and all(row.kind in ('document', 'code') for row in ordered):
        # Keep a direct registry candidate visible when documents take every slot.
        direct_registry = [row for row in registry if row.coverage and row.score > 0]
        if direct_registry:
            ordered[-1] = _pick(direct_registry, 1, diversify=False)[0]
    matches, documents = [], []
    for candidate in ordered:
        match = 'identifier' if exact else 'linked' if candidate.via else 'keyword' if term else 'filter'
        common = {'score': round(candidate.score, 3), 'matched_by': match}
        if candidate.cjk_recalled:
            common.update(matched_by='cjk_partial', matched_fragment=candidate.cjk_fragment)
        if coverage_first and not exact:
            common['coverage'] = {'matched': candidate.coverage, 'total': len(concepts)}
        if candidate.via:
            common['via'] = candidate.via
        if candidate.kind in ('document', 'code'):
            line, snippet, count = _location(candidate, term, local_evidence=local_evidence,
                                             concepts=concepts if coverage_first else (),
                                             fragments=fragments)
            documents.append({**common, 'path': candidate.key, 'type': candidate.kind,
                              'status': 'source_candidate', 'line': line or None, 'count': count,
                              'snippet': snippet})
        else:
            matches.append({**common, 'type': candidate.kind, 'id': candidate.key, 'title': _short(candidate.title),
                            'status': candidate.item.get('status'), 'source': candidate.item.get('_file')})
    return {'matches': matches, 'documents': documents}
