"""Read-only research question packets assembled from the live registry."""
from __future__ import annotations

import json
import re

from freshness import local_path, read_catalog
from impact_graph import claim_evidence, reference_items, reference_problem
from reasoning import question_experiment_links
from sample_registry import validate_samples


PACKET_LIMIT = 8192
SECTIONS = {
    'decisions': '最小判别动作与结果分支',
    'unknowns': '证据缺口与阻断',
    'claims': '关联结论及引用边界',
    'experiments': '已关联实验',
    'explanations': '待检验的竞争解释',
    'samples': '样本暴露',
    'known': '问题登记的有限已知',
    'sources': '来源定位与指纹状态',
}
OVERVIEW_COUNTS = dict(decisions=1, unknowns=2, claims=5, experiments=7,
                       explanations=3, samples=2, known=1, sources=2)


def _objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _joined(values):
    return '、'.join(reference_items(values)) or '未登记'


def _claim_cards(claim):
    ident, status = claim['id'], claim.get('status') or 'unknown'
    label = f'{ident} [{status}/{claim.get("level") or "unknown"}]'
    conditions = reference_items(claim.get('conditions'))
    limits = reference_items(claim.get('limitations'))
    counter = claim.get('counter_evidence')
    counter = counter if isinstance(counter, dict) else {}
    counter_refs = reference_items(counter.get('experiments')) + reference_items(counter.get('documents'))
    counter_notes = counter.get('notes') if isinstance(counter.get('notes'), str) else ''
    counter_present = bool(counter_notes.strip())
    see = f'rs claim show {ident}'
    summary = f'{label} · 完整条件、限制及反证见 {see}'
    if status == 'contested':
        summary += '；引用须同时核对冲突双方。'
    elif status not in ('conditional', 'supported'):
        summary += '；当前不可作事实引用。'
    statement = claim.get('statement')
    eligible = status in ('conditional', 'supported') or (status == 'contested' and counter_present)
    if not eligible or not conditions or not isinstance(statement, str) or not statement.strip():
        return summary, summary
    lines = [label]
    if status == 'contested':
        lines.append('争议记录，须同时保留条件与反证。')
    lines.extend([statement, *(f'条件：{condition}' for condition in conditions)])
    lines.extend(f'限制：{limit}' for limit in limits)
    if counter_notes:
        lines.append(f'反证说明：{counter_notes}')
    if counter_refs:
        lines.append(f'反证来源：{_joined(counter_refs)}')
    lines.append(f'查证：{see}')
    return summary, '\n'.join(lines)


def _sample_rows(reg, question_id, claim_ids, experiment_ids):
    samples = reg.samples
    if reg.sample_parse_errors or validate_samples(reg.root, samples, reg.all_entities()):
        message = '样本分片校验失败，暴露范围 unknown。先运行 rs validate --strict。'
        return [(message, message)]
    rows = []
    for sample in sorted(samples.values(), key=lambda row: row['id']):
        events = [event for event in sample['exposures'] if (
            question_id in event.get('question_ids', []) or claim_ids.intersection(event['claim_ids'])
            or experiment_ids.intersection(event['experiment_ids'])
        )]
        explicit = []
        for ident in sorted(experiment_ids & reg.experiments.keys()):
            sample_ids = reg.experiments[ident].get('sample_ids')
            if not reference_problem(sample_ids) and sample['id'] in reference_items(sample_ids):
                explicit.append(ident)
        boundaries = sorted(ref['ref'] for ref in sample['evidence'] if ref['ref'] in claim_ids)
        if not (events or explicit or boundaries):
            continue
        window = sample['window']
        count = sample['use_count'] if sample['use_count'] is not None else 'unknown'
        overview = (f"{sample['id']} · {window['start']} 至 {window['end']}（{window['precision']}）"
                    f" · 独立性 {sample['independence']} · 实际使用次数 {count} · 覆盖 linked_partial")
        details = [overview, f"范围：{sample['scope']}", f"边界：{sample['note']}"]
        if explicit:
            details.append(f'实验显式引用：{_joined(explicit)}')
        if boundaries:
            details.append(f'边界证据关联：{_joined(boundaries)}')
        for event in events:
            details.append(f"{event['id']} [{event['kind']}] · 用途 {_joined(event['purposes'])} · {event['note']}")
            details.extend(f"  来源：{src['ref']} · {src['locator']}" for src in event['evidence'])
        details.extend(f"来源：{src['ref']} · {src['locator']}" for src in sample['evidence'])
        rows.append((overview, '\n'.join(details)))
    if not rows:
        message = '样本暴露覆盖 unknown。缺少可追溯的明确关联。'
        rows.append((message, message))
    return rows


def _source_rows(reg, sources, state):
    tracked = set()
    try:
        catalog = read_catalog(reg.root)
        for manifest in catalog['manifests']:
            data = json.loads(local_path(reg.root, manifest).read_text(encoding='utf-8'))
            tracked.update(local_path(reg.root, row['path']).relative_to(reg.root.resolve()).as_posix()
                           for row in data['sources'])
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        tracked.clear()
    verified = len(tracked) == state.get('tracked') == state.get('current')
    rows = []
    for source, locators in sorted(sources.items(), key=lambda row: (row[0] not in tracked, row[0])):
        try:
            path = local_path(reg.root, source)
            canonical = path.relative_to(reg.root.resolve()).as_posix()
            if not path.is_file():
                label = 'missing'
            elif canonical in state.get('changed', []):
                label = 'changed'
            elif canonical in tracked:
                label = 'fingerprint_current' if verified else 'unknown'
            else:
                label = 'untracked'
        except (OSError, ValueError, RuntimeError):
            label = 'unknown'
        item = f'{source} [{label}] · {"、".join(sorted(locators))}'
        rows.append((item, item))
    return rows


def _contents(reg, question, source_state):
    contents = {key: [] for key in SECTIONS}
    sources = {}

    def add_sources(paths, locator):
        for path in reference_items(paths):
            sources.setdefault(path, set()).add(locator)

    def plain(key, message):
        if isinstance(message, str) and message.strip():
            contents[key].append((message, message))

    qid = question['id']
    from rs import question_gap_text, question_link_gaps

    for gap in question_link_gaps(reg, question_id=qid):
        plain('unknowns', question_gap_text(gap))
    for step in _objects(question.get('decision_steps')):
        if not isinstance(step.get('action'), str):
            continue
        branches = [f"若{branch['when']} → {branch['next_action']}"
                    for branch in _objects(step.get('branches'))
                    if isinstance(branch.get('when'), str) and isinstance(branch.get('next_action'), str)]
        plain('decisions', '\n'.join([step['action'], *branches]))
    if not contents['decisions']:
        for proposal in reference_items(question.get('candidate_experiments')):
            plain('decisions', f'候选动作（分支待登记）：{proposal}')
    for history in _objects(question.get('decision_history')):
        if isinstance(history.get('decision'), str):
            plain('decisions', f"登记决定 {history.get('date', 'unknown')} · {history['decision']}")
            add_sources(history.get('evidence'), f'{qid}.decision_history')
    issue_ids = reference_items(question.get('blocked_by_issues'))
    if issue_ids:
        labels = (f'{ident} [{reg.issues.get(ident, {}).get("status", "unknown")}]' for ident in issue_ids)
        plain('unknowns', f'登记阻断：{"、".join(labels)}')
    for gap in reference_items(question.get('evidence_gaps')):
        plain('unknowns', gap)
    for issue_id in issue_ids:
        issue = reg.issues.get(issue_id, {})
        plain('unknowns', f'{issue_id} [{issue.get("status", "unknown")}] · {issue.get("title", "待核")}; rs issue show {issue_id}')
        add_sources(issue.get('evidence'), f'{issue_id}.evidence')
    known_claims = {}
    for item in reference_items(question.get('known_parts')):
        refs = list(dict.fromkeys(re.findall(r'\bCLAIM-[A-Z0-9]+-\d{3}\b', item, re.I)))
        if refs:
            refs = [ident.upper() for ident in refs]
            known_claims.update(dict.fromkeys(refs))
            labels = [f"{ident} [{reg.claims.get(ident, {}).get('status', 'unknown')}]" for ident in refs]
            plain('known', f'关联结论：{_joined(labels)}。请展开 claims 核对完整条件与反证。')
        else:
            plain('known', f'题卡登记，引用前复核条件：{item}')

    claim_refs = dict.fromkeys(ref for field in ('premise_claims', 'answered_by_claims', 'blocked_by_claims')
                               for ref in reference_items(question.get(field)))
    claim_refs.update(known_claims)
    experiment_refs = {row['id']: row for row in question_experiment_links(question, reg.experiments)}
    for explanation in _objects(question.get('competing_explanations')):
        refs = []
        for edge in _objects(explanation.get('evidence')):
            ref = edge.get('ref')
            if not isinstance(ref, str):
                continue
            relation = edge.get('relation', 'unknown')
            if ref in reg.claims:
                claim_refs.setdefault(ref)
                status = reg.claims[ref].get('status', 'unknown')
                refs.append(f'{ref} [{status} · 登记关系 {relation}]，引用边界见 claims。')
            elif ref in reg.experiments:
                experiment_refs.setdefault(ref, {'id': ref, 'declared_by': ['explanation_evidence']})
                tier = reg.experiments[ref].get('verification_tier', 'unknown')
                refs.append(f'{ref} [{tier} · 登记关系 {relation}]')
            else:
                status = reg.issues.get(ref, {}).get('status', 'unknown')
                refs.append(f'{ref} [{status} · 登记关系 {relation}]')
        explanation_text = explanation.get('explanation')
        if not isinstance(explanation_text, str):
            continue
        label = f"{explanation.get('id', 'unknown')} · 待检验解释，展开 explanations 核查关联状态。"
        falsifier = str(explanation.get('falsifier', 'unknown'))
        embedded = re.findall(r'\bCLAIM-[A-Z0-9]+-\d{3}\b', explanation_text + '\n' + falsifier, re.I)
        if embedded:
            claim_refs.update(dict.fromkeys(ident.upper() for ident in embedded))
            detail = f'{label}\n解释正文涉及结论引用，请先核对 claims，再读 rs question show {qid}。\n证据：{_joined(refs)}'
        else:
            detail = f"{label}\n假设：{explanation_text}\n可证伪条件：{falsifier}\n证据：{_joined(refs)}"
        contents['explanations'].append((label, detail))

    for ident in claim_refs:
        claim = reg.claims.get(ident)
        if not claim:
            plain('claims', f'{ident} [unknown] · 关联记录缺失，先运行 rs validate --strict。')
            continue
        contents['claims'].append(_claim_cards(claim))
        evidence = claim_evidence(claim)
        for field in ('documents', 'artifacts'):
            add_sources(evidence.get(field), f'{ident}.evidence.{field}')
        counter = claim.get('counter_evidence')
        if isinstance(counter, dict):
            add_sources(counter.get('documents'), f'{ident}.counter_evidence.documents')
        for ref in reference_items(evidence.get('experiments')):
            experiment_refs.setdefault(ref, {'id': ref, 'declared_by': ['claim_evidence']})
    for ident, link in experiment_refs.items():
        experiment = reg.experiments.get(ident, {})
        message = (f"{ident} [{experiment.get('status', 'unknown')}/{experiment.get('verification_tier', 'unknown')}]"
                   f" · 结果 {experiment.get('result_type') or 'unknown'} · 关联 {_joined(link['declared_by'])}")
        contents['experiments'].append((message, f"{message}\n{experiment.get('title', '待核')} · rs exp show {ident}"))
        for field in ('source_docs', 'artifacts'):
            add_sources(experiment.get(field), f'{ident}.{field}')
    contents['samples'] = _sample_rows(reg, qid, set(claim_refs), set(experiment_refs))
    contents['sources'] = _source_rows(reg, sources, source_state)
    return contents


def _terminal_size(value):
    # Windows terminal writes CRLF; account for it even on an LF host.
    return len((value + '\n').replace('\n', '\r\n').encode('utf-8'))


def _fits(packet):
    return max(_terminal_size(render_packet(packet)),
               _terminal_size(json.dumps(packet, ensure_ascii=False, indent=2))) <= PACKET_LIMIT


def build_packet(reg, question_id, freshness, section=None, *, allow_stale_views=False):
    """Project the registry into a budgeted overview or one explicit detail section."""
    if section is not None and section not in SECTIONS:
        raise ValueError(f'未知证据包章节：{section}')
    question = reg.questions[question_id]
    sources, views = freshness.get('sources', {}), freshness.get('views', {})
    usable = ((bool(freshness.get('usable')) or allow_stale_views)
              and sources.get('status') in ('current', 'partial')
              and (views.get('status') == 'current' or allow_stale_views)
              and not any(sources.get(key) for key in ('changed', 'missing', 'errors')))
    packet = {'schema_version': 1, 'question_id': question_id, 'view': section or 'overview',
              'freshness': {'usable': usable, 'sources': sources.get('status', 'unknown'),
                            'views': views.get('status', 'unknown'), 'tracked': sources.get('tracked', 0),
                            'changed': len(sources.get('changed', [])), 'missing': len(sources.get('missing', [])),
                            'untracked': len(sources.get('untracked', []))}, 'sections': {}}
    if not usable:
        packet['guidance'] = '来源或派生视图待核。先运行 rs freshness --json，核对来源后再重建索引。'
        return packet
    packet['status'] = question.get('status') or 'unknown'
    packet['guidance'] = ('证据范围为显式登记。指纹一致仅表示文件未变。T0与unknown保留其证据边界。'
                          '需完整条件及反证时展开claims或运行rs claim show。')
    if section is None:
        packet['expand'] = f'rs question packet {question_id} --section <key>'
    packet['question'] = question.get('question') or '待登记'
    if section is None and not _fits(packet):
        packet['question'] = f'问题正文见 rs question show {question_id}'
    contents = _contents(reg, question, sources)
    if section:
        cards = contents[section]
        packet['sections'][section] = {'total': len(cards), 'items': [detail for _, detail in cards]}
        return packet

    packet['sections'] = {key: {'total': len(cards), 'items': []} for key, cards in contents.items() if cards}
    # Reserve each category a compact presence before upgrading to full claim cards.
    for key, block in packet['sections'].items():
        for summary, _ in contents[key][:OVERVIEW_COUNTS[key]]:
            block['items'].append(summary)
            if not _fits(packet):
                block['items'].pop()
                break
    for key in ('claims', 'explanations', 'samples'):
        block = packet['sections'].get(key)
        if block is None:
            continue
        indexes = list(range(len(block['items'])))
        if key == 'claims':
            indexes.sort(key=lambda i: ('[conditional/' not in block['items'][i],
                                        '[contested/' in block['items'][i], i))
        for index in indexes:
            overview, detail = contents[key][index]
            block['items'][index] = detail
            if not _fits(packet):
                block['items'][index] = overview
    if not _fits(packet):
        raise ValueError('证据包基本字段超出默认字节预算，请定点读取章节。')
    return packet


def render_packet(packet):
    fresh = packet['freshness']
    ident = packet['question_id']
    lines = [f"{ident} · 证据包 {packet['view']}",
             f"来源 {fresh['sources']} · 视图 {fresh['views']} · 已跟踪 {fresh['tracked']}"
             f" · 变化 {fresh['changed']} · 缺失 {fresh['missing']} · 未跟踪 {fresh['untracked']}",
             packet['guidance']]
    if packet.get('question'):
        lines.append(f"[{packet['status']}] {packet['question']}")
    for key, block in packet['sections'].items():
        lines.extend(['', f"{SECTIONS[key]}（{len(block['items'])}/{block['total']}）"])
        for item in block['items']:
            lines.append('- ' + item.replace('\n', '\n  '))
        if packet['view'] == 'overview':
            lines.append(f'  展开：rs question packet {ident} --section {key}')
    return '\n'.join(lines)
