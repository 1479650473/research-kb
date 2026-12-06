"""Read-only JSON bridge for the company research department."""
import hashlib
import json
import re
import sys

from pathlib import Path

from rs import (DEFAULT_ROOT, Registry, _clean, check_freshness, is_strong_search_hit, next_actions,
                preflight_with_registry_matches, render_context)
from freshness import input_digest, local_path
from impact_graph import compute_impact
from plan_tool import actionable_tasks, load_plan, render_resume


CLAIM_BLOCK = re.compile(r"- \[(CLAIM-[A-Z0-9]+-[0-9]{3})\] \[([a-z_]+)\] (.+)")
RESPONSE_LIMIT = 8192
AUDIT_HINT = '请先用 rs cite <ID> --audit 获取已自检的引用块，再把标准输出原样传入 audit。'


def citation_lines(claim):
    return [f"- [{claim['id']}] [{claim['status']}] {claim['statement']}",
            *[f"  条件：{value}" for value in claim.get('conditions') or []],
            *[f"  限制：{value}" for value in claim.get('limitations') or []]]


def audit_citations(reg, text):
    lines = text.strip().splitlines()
    if lines == ['无登记结论']:
        return {'passed': True, 'claims': []}
    found = []
    cursor = 0
    while cursor < len(lines):
        match = CLAIM_BLOCK.fullmatch(lines[cursor])
        if not match:
            raise ValueError(f'第 {cursor + 1} 行缺少完整 CLAIM-ID 引用块。{AUDIT_HINT}')
        ident = match[1]
        claim = reg.claims.get(ident)
        if not claim or claim.get('status') not in {'supported', 'conditional'}:
            raise ValueError(f'{ident} 当前不可引用')
        expected = citation_lines(claim)
        if lines[cursor:cursor + len(expected)] != expected:
            raise ValueError(f'{ident} 的结论、状态、条件或限制与注册表不一致。{AUDIT_HINT}')
        found.append(ident)
        cursor += len(expected)
    if not found:
        raise ValueError(f'缺少 CLAIM-ID 引用块。{AUDIT_HINT}')
    return {'passed': True, 'claims': found}


def response_size(payload):
    cli = (json.dumps({'ok': True, 'result': payload}, ensure_ascii=False) + '\n').encode('utf-8')
    mcp = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
    return max(len(cli), len(mcp))


def _append_within_budget(payload, key, items):
    for item in items:
        payload[key].append(item)
        if response_size(payload) > RESPONSE_LIMIT:
            payload[key].pop()
            break


def impact_summary(ident, graph):
    fields = ('components', 'dataset_snapshots', 'experiments', 'direct_claims',
              'affected_claims', 'issues', 'version_unknown_experiments',
              'protocol_reference_only_experiments', 'excluded_version_paths')
    coverage = graph['coverage']
    summary = {
        'target': ident, 'view': 'summary',
        'counts': {key: len(graph[key]) for key in fields},
        'coverage': {key: len(value) if isinstance(value, list) else value for key, value in coverage.items()},
        'proposal_count': len(graph['proposals']), 'proposals': [],
        'expand': f'rs impact {ident} --json',
    }
    _append_within_budget(summary, 'proposals', graph['proposals'])
    return summary


def next_summary(reg, plan):
    tasks = actionable_tasks(plan)
    questions = next_actions(reg, len(reg.questions))['questions']
    summary = {'tasks': [], 'questions': [], 'task_count': len(tasks),
               'question_count': len(questions), 'expand': 'rs plan next --json / rs next --json'}
    _append_within_budget(summary, 'tasks',
                          ({key: row.get(key) for key in ('id', 'title', 'priority', 'estimate', 'cost')}
                           for row in tasks[:5]))
    _append_within_budget(summary, 'questions',
                          ({key: row.get(key) for key in ('id', 'question', 'status', 'priority',
                                                         'decision_impact', 'cost', 'evidence_gaps')}
                           for row in questions[:5]))
    return summary


def hit_relevance(hit):
    relevance = {'score': hit.get('score'), 'matched_by': hit.get('matched_by'),
                 'relevance': 'strong' if is_strong_search_hit(hit) else 'weak'}
    relevance.update({key: hit[key] for key in ('coverage', 'matched_fragment', 'via') if key in hit})
    return relevance


def registry_match_notice(hits):
    if not hits:
        return '未发现相关登记候选。文档命中为关键词线索，需核对原文。'
    if all(hit_relevance(hit)['relevance'] == 'weak' for hit in hits):
        return '登记候选均为弱匹配，可按命中片段或原文核对。'
    return None


def preflight_summary(reg, query_text, hits, *, stale_view=False):
    from hybrid_search import is_evaluation_path

    result = preflight_with_registry_matches(reg, query_text, hits, limit=8)
    documents = [hit for hit in hits['documents'] if not is_evaluation_path(Path(hit['path']))]
    matches = result['search']['matches']
    counts = {'matches': len(matches), 'documents': len(documents),
              'baselines': len(result['baselines']), 'claims': len(result['claims']),
              'stop_signals': len(result['stop_signals'])}
    expand = '扩大候选范围并查看完整字段：rs preflight "<原主题>" --limit 20 --json'
    note_prefix = '8 KiB 预算内返回条数（已显示/候选）'
    # Reserve room for a note even when every section and its conditions are clipped.
    reserved = '、'.join(f'{key} {total}/{total}' for key, total in counts.items()) + '；部分引用条件省略。'
    summary = {
        'mode': hits['mode'], 'counts': counts, 'matches': [], 'documents': [], 'baselines': [], 'claims': [],
        'stop_signals': [],
        'guidance': ('候选实验用于查重。基线按研究线列出，需核对实验口径。'
                     '用 claim 展开完整条件、限制和反证。'),
        'truncated': False,
        'truncated_note': f'{note_prefix}：{reserved} {expand}',
    }
    if 'reason' in hits:
        summary['reason'] = hits['reason']
    if stale_view:
        summary['stale_view'] = True
    notice = registry_match_notice(matches)
    if notice:
        summary['match_notice'] = notice
    _append_within_budget(summary, 'stop_signals', result['stop_signals'])
    _append_within_budget(summary, 'matches',
                          ({**{key: hit[key] for key in ('id', 'type', 'title', 'status', 'result_type',
                                                       'result_type_notice') if key in hit},
                            **hit_relevance(hit)}
                           for hit in matches))
    _append_within_budget(summary, 'claims',
                          ({key: row[key] for key in ('id', 'status', 'line', 'citable', 'statement', 'statement_label',
                                                     'related_issue_ids') if key in row}
                           for row in result['claims']))
    _append_within_budget(summary, 'baselines', result['baselines'])
    _append_within_budget(summary, 'documents',
                          ({**{key: hit[key] for key in ('path', 'line', 'line_start', 'line_end', 'source_hash')
                               if key in hit}, **hit_relevance(hit)} for hit in documents))
    omitted = [f'{key} {len(summary[key])}/{count}' for key, count in counts.items() if len(summary[key]) < count]
    for card, row in zip(summary['claims'], result['claims']):
        if not card['citable']:
            continue
        card['conditions'] = row['conditions']
        if response_size(summary) > RESPONSE_LIMIT:
            card.pop('conditions')
            omitted.append('部分引用条件省略')
            break
    if omitted:
        summary['truncated'] = True
        summary['truncated_note'] = f'{note_prefix}：{"、".join(omitted)}。{expand}'
    else:
        summary.pop('truncated_note')
    return summary


def experiment_boundary(exp):
    fields = ('date', 'date_basis', 'verification_tier', 'result_type', 'failure_type')
    boundary = {key: exp[key] for key in fields if key in exp}
    verification = exp.get('verification') or {}
    boundary.update({key: verification[key] for key in ('execution_date', 'audit_verdict')
                     if key in verification})
    return boundary


def search_packet(reg, result):
    """Assemble candidates without granting citation authority to source text."""
    from evidence_packet import _claim_cards
    from hybrid_search import is_evaluation_path, searchable_source_lines

    packet = {'mode': result['mode'], 'evidence_scope': 'candidates_require_verification',
              'guidance': '文档文字仅为待核证据。证据不足时保留缺口，引用结论须核对实时状态和完整条件。',
              'matches': [], 'documents': []}
    if 'reason' in result:
        packet['reason'] = result['reason']
    notice = registry_match_notice(result['matches'])
    if notice:
        packet['match_notice'] = notice
    for hit in result['matches']:
        card = {key: hit[key] for key in ('type', 'id', 'status', 'source') if key in hit}
        card.update(hit_relevance(hit))
        card['citation_status'] = 'open_registered_claim' if hit['type'] == 'claim' else 'candidate'
        if hit['type'] == 'experiment':
            exp = reg.experiments[hit['id']]
            card.update(experiment_boundary(exp))
            if hit.get('title'):
                card['title'] = hit['title']
        packet['matches'].append(card)
        if hit['type'] == 'claim' and hit['status'] in ('supported', 'conditional'):
            claim = reg.claims[hit['id']]
            summary, detail = _claim_cards(claim)
            if detail != summary:
                card['registered_evidence'] = detail
                if response_size(packet) > RESPONSE_LIMIT:
                    card.pop('registered_evidence')
                    card['detail'] = '完整条件与证据可通过 claim 查询展开。'
    for hit in result['documents']:
        if not hit.get('chunk_id') or is_evaluation_path(Path(hit['path'])):
            continue
        card = {key: hit[key] for key in ('path', 'source_hash', 'line_start', 'line_end', 'chunk_id')}
        card.update(hit_relevance(hit))
        if hit.get('line') is not None:
            card['matched_line'] = hit['line']
        card['status'] = 'source_candidate'
        if notice:
            packet['documents'].append(card)
            continue
        path = local_path(reg.root, hit['path'])
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != hit['source_hash']:
            raise ValueError('候选来源在查询后变化')
        lines = searchable_source_lines(raw.decode('utf-8-sig'))
        card['source_text'] = '\n'.join(lines[hit['line_start'] - 1:hit['line_end']])
        packet['documents'].append(card)
        if response_size(packet) > RESPONSE_LIMIT:
            card.pop('source_text')
            card['detail'] = '正文超出预算，按原文行号定点核对。'
    if response_size(packet) > RESPONSE_LIMIT:
        raise ValueError('检索证据包超出 8 KiB')
    return packet


def query(reg, request):
    if not isinstance(request, dict) or set(request) - {'action', 'id', 'text', 'section'}:
        raise ValueError('无效研究查询参数')
    action = request.get('action')
    if not isinstance(action, str) or action not in {'claim', 'exp', 'impact', 'next', 'startup', 'audit',
                                                     'search', 'packet', 'preflight'}:
        raise ValueError('不支持的只读操作')
    required = {'claim': 'id', 'exp': 'id', 'impact': 'id', 'audit': 'text',
                'packet': 'id', 'search': 'text', 'preflight': 'text'}.get(action)
    fields = {'action', required} if required else {'action'}
    if action == 'packet' and 'section' in request:
        fields.add('section')
        if not isinstance(request['section'], str):
            raise ValueError('证据包章节须为字符串')
    if set(request) != fields:
        raise ValueError('操作参数不匹配')
    if required and (not isinstance(request[required], str) or not request[required].strip()
                     or len(request[required]) > (12000 if required == 'text' else 120)):
        raise ValueError('操作参数为空或过长')
    if reg.parse_errors or reg.duplicates or reg.sample_parse_errors:
        raise ValueError('注册表解析失败，请运行 rs validate --strict')
    freshness = check_freshness(reg.root)
    if freshness['sources']['status'] not in ('current', 'partial'):
        raise ValueError('科研来源未通过新鲜度检查，请运行 rs freshness 核对变化、缺失和清单错误。')
    result = _query_action(reg, request, freshness)
    if freshness['views']['status'] != 'current':
        result['stale_view'] = True
    if response_size(result) > RESPONSE_LIMIT:
        raise ValueError('响应超过 8 KiB。请使用 rs CLI 定点查看完整记录。')
    return result


def _query_action(reg, request, freshness):
    action = request['action']
    ident = request.get('id')
    if action in ('search', 'preflight'):
        from kb_search import pilot_search

        hits = pilot_search(reg, request['text'], 'h0', allow_stale_views=True)
        if action == 'preflight':
            return preflight_summary(reg, request['text'], hits, stale_view=freshness['views']['status'] != 'current')
        return search_packet(reg, hits)
    if action == 'packet':
        from evidence_packet import build_packet

        if ident not in reg.questions:
            raise ValueError(f'找不到研究问题：{ident}')
        result = build_packet(reg, ident, freshness, section=request.get('section'), allow_stale_views=True)
        if response_size(result) > RESPONSE_LIMIT:
            raise ValueError('问题证据包超出 8 KiB')
        if 'section' not in request:
            result['expand_request'] = {'action': 'packet', 'id': ident, 'section': '<key>'}
            if response_size(result) > RESPONSE_LIMIT:
                result.pop('expand_request')
        return result
    if action == 'claim':
        claim = reg.claims.get(ident)
        if claim is None:
            raise ValueError(f'找不到结论：{ident}')
        result = _clean(claim)
        citable = claim['status'] in {'supported', 'conditional'}
        result['citable'] = citable
        result['citation_block'] = '\n'.join(citation_lines(claim)) if citable else None
        result['citation_audit'] = audit_citations(reg, result['citation_block']) if citable else None
        if not citable:
            result.pop('statement', None)
        return result
    if action == 'exp':
        exp = reg.experiments.get(ident)
        if exp is None:
            raise ValueError(f'找不到实验：{ident}')
        fields = ('id', 'line', 'title', 'status', 'mode', 'result_type',
                  'source_docs', 'artifacts', 'datasets', 'components', 'protocols', 'sample_ids', 'issues',
                  'hypothesis', 'design', 'result')
        replacements = sorted(item['id'] for item in reg.experiments.values()
                              if ident in (item.get('supersedes') or []))
        if replacements:
            return {'id': ident, 'status': exp['status'], 'citable': False, 'superseded_by': replacements,
                    'location': exp['_file']}
        result = {**{key: exp[key] for key in fields if key in exp}, **experiment_boundary(exp),
                  'citable': False, 'location': exp['_file'],
                  'related_claims': reg.experiment_claim_links(ident)}
        verification = exp.get('verification') or {}
        for key in ('source_anchors', 'notes'):
            if key in verification:
                result[key] = verification[key]
        if response_size(result) > RESPONSE_LIMIT:
            for key in ('hypothesis', 'design', 'result', 'notes', 'source_anchors'):
                result.pop(key, None)
            result['detail'] = f'详细证据超出预算，请用 rs exp show {ident} --json 查看。'
        if response_size(result) > RESPONSE_LIMIT:
            raise ValueError('实验详情超出 8 KiB')
        return result
    if action == 'impact':
        if ident not in reg.components:
            raise ValueError(f'找不到组件：{ident}')
        return impact_summary(ident, compute_impact(reg, [ident]))
    if action == 'audit':
        return audit_citations(reg, request['text'])
    plan = load_plan(reg.root)
    if action == 'next':
        return next_summary(reg, plan)
    now = render_resume(plan, reg, reg.root)
    if freshness['views']['status'] == 'current':
        context = (reg.root / 'research/context/RESEARCH_CONTEXT.md').read_text(encoding='utf-8')
    else:
        context = render_context(reg)
    if len((now + context).encode('utf-8')) > 8192:
        raise ValueError('启动上下文超过 8 KiB，请检查恢复卡与索引')
    return {'now': now, 'context': context, 'source_coverage': freshness['sources']['status']}


def main():
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise ValueError('请求超过 64 KiB')
        request = json.loads(raw.decode('utf-8'))
        before = input_digest(DEFAULT_ROOT)
        payload = query(Registry(DEFAULT_ROOT).load(), request)
        if response_size(payload) > RESPONSE_LIMIT:
            raise ValueError('响应超过 8 KiB。请使用 rs CLI 定点查看完整记录。')
        if before != input_digest(DEFAULT_ROOT):
            raise ValueError('查询期间注册表或来源清单已变化，请重试')
        result = {'ok': True, 'result': payload}
    except (OSError, ValueError) as exc:
        result = {'ok': False, 'error': str(exc)}
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + '\n').encode('utf-8'))
    return 0 if result['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
