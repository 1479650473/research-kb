"""Registered dependency impact, with conservative runtime-version boundaries.

This is a candidate graph, not a proof of changed scientific results. Paths use
the current registered topology; missing historical topology stays unknown.
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Iterable


def reference_problem(value):
    """Optional references are lists; diagnostics may still read a scalar ID."""
    if value is None:
        return None
    if not isinstance(value, list):
        return '必须是字符串列表，单个引用也须放入列表'
    if any(not isinstance(v, str) or not v.strip() for v in value):
        return '列表成员必须是非空字符串'
    return None


def reference_items(value):
    """Tolerant read only: never split an invalid scalar ID into characters."""
    values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return [v for v in values if isinstance(v, str) and v.strip()]


def claim_evidence(claim):
    value = claim.get('evidence')
    return value if isinstance(value, dict) else {}


def reference_shape_errors(reg):
    errors = []
    fields = [(reg.components, ('depends_on', 'snapshot_ids')),
              (reg.experiments, ('components', 'protocols', 'datasets', 'claims')),
              (reg.claims, ('depends_on_claims',)),
              (reg.baselines, ('components', 'protocols', 'datasets')),
              (reg.issues, ('affected_components', 'affected_experiments', 'affected_claims'))]
    for pool, names in fields:
        for ident, item in sorted(pool.items()):
            for field in names:
                problem = reference_problem(item.get(field))
                if problem:
                    errors.append({'entity': ident, 'field': field, 'message': problem})
    for ident, claim in sorted(reg.claims.items()):
        if not isinstance(claim.get('evidence'), dict):
            errors.append({'entity': ident, 'field': 'evidence', 'message': '必须是对象'})
        for field in ('experiments', 'components'):
            problem = reference_problem(claim_evidence(claim).get(field))
            if problem:
                errors.append({'entity': ident, 'field': f'evidence.{field}', 'message': problem})
    return errors


def dependency_cycles(components: dict) -> list[list[str]]:
    """Deterministic iterative DFS: report back edges without recursion limits."""
    color, cycles = {}, []
    for start in sorted(components):
        if color.get(start):
            continue
        path, positions = [start], {start: 0}
        color[start] = 1
        stack = [(start, iter(sorted(reference_items(components[start].get('depends_on')))))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                stack.pop()
                positions.pop(node)
                path.pop()
                color[node] = 2
            elif child in components:
                if color.get(child) == 1:
                    cycles.append(path[positions[child]:] + [child])
                elif not color.get(child):
                    color[child] = 1
                    positions[child] = len(path)
                    path.append(child)
                    stack.append((child, iter(sorted(reference_items(components[child].get('depends_on'))))))
    return cycles


def validate_version_map(exp: dict, components: dict) -> list[str]:
    if 'component_versions' not in exp:
        return []  # Missing historical run versions are explicitly allowed.
    versions = exp['component_versions']
    if not isinstance(versions, dict):
        return ['component_versions 必须是 COMP-ID 到非空精确版本字符串的映射']
    errors = []
    for component, version in versions.items():
        if component not in components:
            errors.append(f'component_versions 引用未知组件 {component}')
        if not isinstance(version, str) or not version.strip():
            errors.append(f'{component} 运行版本必须是非空字符串（YAML 版本需加引号）')
    return errors


def _graph(reg):
    edges, gaps = defaultdict(set), []
    pools = {'component': reg.components, 'experiment': reg.experiments, 'claim': reg.claims}

    def ref(source, dest, relation, pool, reverse=False):
        if dest not in pools[pool]:
            gaps.append({'entity': source, 'relation': relation, 'missing': dest})
        elif reverse:
            edges[dest].add((source, relation))
        else:
            edges[source].add((dest, relation))

    snapshots = set()
    for cid, comp in sorted(reg.components.items()):
        for upstream in reference_items(comp.get('depends_on')):
            ref(cid, upstream, 'depends_on', 'component', reverse=True)
        if comp.get('kind') == 'dataset':
            for snap in reference_items(comp.get('snapshot_ids')):
                snapshots.add(snap)
                edges[cid].add((f'DATASET:{snap}', 'snapshot_ids'))
    for eid, exp in sorted(reg.experiments.items()):
        for field in ('components', 'protocols'):
            for comp in reference_items(exp.get(field)):
                ref(eid, comp, field, 'component', reverse=True)
        # A recorded runtime version is also explicit evidence of a dependency.
        versions = exp.get('component_versions')
        if isinstance(versions, dict):
            for comp in versions:
                ref(eid, comp, 'component_versions', 'component', reverse=True)
        for snap in reference_items(exp.get('datasets')):
            edges[f'DATASET:{snap}'].add((eid, 'datasets'))
            if snap not in snapshots:
                gaps.append({'entity': eid, 'relation': 'datasets', 'missing': snap})
        for claim in reference_items(exp.get('claims')):
            ref(eid, claim, 'claims', 'claim')
    for cid, claim in sorted(reg.claims.items()):
        evidence = claim_evidence(claim)
        for field, pool in (('experiments', 'experiment'), ('components', 'component')):
            for upstream in reference_items(evidence.get(field)):
                ref(cid, upstream, f'evidence.{field}', pool, reverse=True)
        for upstream in reference_items(claim.get('depends_on_claims')):
            ref(cid, upstream, 'depends_on_claims', 'claim', reverse=True)
    return {node: sorted(items) for node, items in edges.items()}, gaps


def _seeds(reg, targets, issue_id):
    """(origin, root component or None, path nodes, path relations)."""
    seeds = []

    def add(origin, node, relation=None):
        seeds.append((origin, node if node in reg.components else None,
                      [origin] if origin == node else [origin, node],
                      [] if origin == node else [relation]))

    for target in targets:
        if target in reg.components:
            add(target, target)
            continue
        if target in reg.experiments:
            item = reg.experiments[target]
            add(target, target)
        elif target in reg.claims:
            item = claim_evidence(reg.claims[target])
            add(target, target)
        elif target in reg.baselines:
            item = reg.baselines[target]
        else:
            raise KeyError(target)
        for field in ('components', 'protocols'):
            for comp in sorted(reference_items(item.get(field))):
                if comp in reg.components:
                    add(target, comp, f'target.{field}')
        versions = item.get('component_versions')
        if target in reg.experiments and isinstance(versions, dict):
            for comp in sorted(k for k in versions if isinstance(k, str)):
                if comp in reg.components:
                    add(target, comp, 'target.component_versions')
        for snap in sorted(reference_items(item.get('datasets'))):
            add(target, f'DATASET:{snap}', 'target.datasets')
    if issue_id:
        if issue_id not in reg.issues:
            raise ValueError(f'未知 issue：{issue_id}')
        issue = reg.issues[issue_id]
        for field, pool in (('affected_components', reg.components),
                            ('affected_experiments', reg.experiments), ('affected_claims', reg.claims)):
            for node in sorted(reference_items(issue.get(field))):
                if node not in pool:
                    raise ValueError(f'{issue_id}.{field} 引用未知对象 {node}')
                add(issue_id, node, field)
    return seeds


def parse_versions(values: Iterable[str]) -> dict[str, str]:
    versions = {}
    for value in values:
        component, sep, version = value.partition('=')
        if not sep or not component.strip() or not version.strip():
            raise ValueError('--at-version 格式必须是 COMP-ID=精确运行版本')
        component, version = component.strip(), version.strip()
        if component in versions and versions[component] != version:
            raise ValueError(f'{component} 的版本约束冲突；每个组件一次只查询一个精确版本')
        versions[component] = version
    return versions


def _linkage(reg, root, nodes, relations):
    if root is None:
        return 'explicit_subject'
    if reg.components[root].get('kind') == 'protocol':
        return 'protocol_target'
    start = nodes.index(root)
    if ('protocols' in relations[start:]
            or any(reg.components.get(node, {}).get('kind') == 'protocol' for node in nodes[start + 1:])):
        return 'protocol_reference'
    return 'registered_dependency'


def _direct_reason(reason):
    return not reason['relations'] or reason['relations'][-1] != 'depends_on_claims'


def compute_impact(reg, targets: Iterable[str], issue_id=None, versions=None) -> dict:
    targets = sorted(set(targets))
    versions = dict(versions or {})
    seeds = _seeds(reg, targets, issue_id)
    roots = {root for _, root, _, _ in seeds if root}
    if any(root not in roots for root in versions):
        raise ValueError('--at-version 只能约束本次目标解析得到的根组件')
    if any(not isinstance(v, str) or not v.strip() for v in versions.values()):
        raise ValueError('版本约束必须是非空精确版本字符串')
    graph, gaps = _graph(reg)
    cycles = dependency_cycles(reg.components)
    details, excluded = defaultdict(list), []
    direct_claims, traversed = set(), set()
    invalid_versions = []
    for eid, exp in sorted(reg.experiments.items()):
        for message in validate_version_map(exp, reg.components):
            invalid_versions.append({'experiment': eid, 'message': message})

    for origin, root, initial_nodes, initial_relations in seeds:
        initial_version = {'component': root, 'requested': versions.get(root),
                           'recorded': None, 'status': 'unknown'}
        queue = deque([(initial_nodes, initial_relations, None, initial_version)])
        seen = set()
        while queue:
            nodes, relations, exposure, version = queue.popleft()
            node = nodes[-1]
            if node in reg.experiments:
                exposure = node
                recorded = (reg.experiments[node].get('component_versions') or {})
                recorded = recorded.get(root) if isinstance(recorded, dict) and root else None
                recorded = recorded if isinstance(recorded, str) and recorded.strip() else None
                requested = versions.get(root)
                status = ('unknown' if recorded is None else
                          'recorded' if requested is None else
                          'match' if requested == recorded else 'mismatch')
                version = {'component': root, 'requested': requested, 'recorded': recorded, 'status': status}
            elif node in reg.claims and exposure is None:
                exposure = node  # component-only claim evidence has no run identity
            linkage = _linkage(reg, root, nodes, relations)
            # Keep a longer declared dependency route even when a shorter
            # protocol reference reaches the same experiment first.
            key = (node, exposure, linkage)
            if key in seen:
                continue
            seen.add(key)
            reason = {'origin': origin, 'root_component': root, 'nodes': nodes,
                      'relations': relations, 'exposure': exposure, 'version': version, 'linkage': linkage}
            if version['status'] == 'mismatch':
                excluded.append(reason)
                continue
            details[node].append(reason)
            if node in reg.claims and (not relations or relations[-1] != 'depends_on_claims'):
                direct_claims.add(node)
            for downstream, relation in graph.get(node, []):
                traversed.add((node, downstream, relation))
                queue.append((nodes + [downstream], relations + [relation], exposure, version))

    experiments = sorted(set(details) & reg.experiments.keys())
    claims = sorted(set(details) & reg.claims.keys())
    components = sorted(set(details) & reg.components.keys())
    issue_ids = {issue_id} if issue_id else set()
    for iid, issue in reg.issues.items():
        if (set(reference_items(issue.get('affected_components'))) & set(components)
                or set(reference_items(issue.get('affected_experiments'))) & set(experiments)
                or set(reference_items(issue.get('affected_claims'))) & set(claims)):
            issue_ids.add(iid)
    incoming = {dest for items in graph.values() for dest, _ in items}
    mapped_snapshots = {f'DATASET:{snap}' for comp in reg.components.values()
                        if comp.get('kind') == 'dataset' for snap in reference_items(comp.get('snapshot_ids'))}
    resolvable_runs = {dest for source, items in graph.items()
                       if source in reg.components or source in mapped_snapshots for dest, _ in items}
    coverage = {
        'scope': 'registered_graph_only', 'complete': False,
        'note': '仅当前登记依赖可达的候选集合；未登记和历史依赖变化未知，路径不证明结果失效或必须重跑。',
        'experiments_without_resolvable_dependencies': sorted(set(reg.experiments) - resolvable_runs),
        'claims_without_registered_dependencies': sorted(set(reg.claims) - incoming),
        'components_without_dependency_declaration': sorted(
            cid for cid, comp in reg.components.items() if 'depends_on' not in comp),
        'unresolved_references': gaps, 'component_cycles': cycles,
        'invalid_version_records': invalid_versions,
        'invalid_reference_fields': reference_shape_errors(reg),
    }
    # Reasons are shortest per origin/root/exposure/linkage. The edge list retains the
    # diamond branches that a single shortest path intentionally collapses.
    return {
        'schema_version': 2, 'requested_targets': targets, 'targets': sorted(roots),
        'components': components, 'version_constraints': versions,
        'component_registry_versions': {cid: reg.components[cid].get('version') for cid in components},
        'dataset_snapshots': sorted(node[8:] for node in details if node.startswith('DATASET:')),
        'experiments': experiments, 'direct_claims': sorted(direct_claims),
        'affected_claims': claims, 'issues': sorted(issue_ids),
        'reasons': {node: details[node] for node in sorted(details)},
        'edges': [{'from': a, 'to': b, 'relation': rel} for a, b, rel in sorted(traversed)],
        'excluded_version_paths': excluded,
        'version_unknown_experiments': [eid for eid in experiments
                                        if any(p['version']['status'] == 'unknown' for p in details[eid])],
        'protocol_reference_only_experiments': [eid for eid in experiments
                                               if all(p['linkage'] == 'protocol_reference' for p in details[eid])],
        'coverage': coverage,
        'proposals': [{'claim': cid, 'current_status': reg.claims[cid].get('status'),
                       'proposed_status': 'needs_review', 'direct': cid in direct_claims,
                       'apply_eligible': any(_direct_reason(p) and p['linkage'] != 'protocol_reference' for p in details[cid]),
                       'reason': '已登记依赖存在候选影响；需核实变更内容、运行版本与成立条件'}
                      for cid in claims if reg.claims[cid].get('status') in ('supported', 'conditional', 'unverified')],
    }


def impact_text(reg, result) -> str:
    coverage = result['coverage']
    lines = ['== 候选影响分析 ==', coverage['note'],
             '目标组件：' + (', '.join(result['targets']) or '（无）'),
             f"反向闭包：{len(result['components'])} 个组件；组件当前版本不替代历史运行版本。"]
    if result['version_constraints']:
        lines.append('精确运行版本：' + ', '.join(f'{k}={v}' for k, v in result['version_constraints'].items()))
    lines.append('数据集快照：' + (', '.join(result['dataset_snapshots']) or '（无）'))

    def show_paths(ident):
        reasons = result['reasons'][ident]
        # Full per-exposure paths remain available in JSON; keep terminal bounded.
        for reason in reasons[:2]:
            v = reason['version']
            lines.append('    路径：' + ' → '.join(reason['nodes']))
            lines.append(f"    关联类型：{reason['linkage']}" + ('（协议引用不证明调用引擎；仅此路径不批量改状态）'
                                                              if reason['linkage'] == 'protocol_reference' else ''))
            lines.append(f"    运行版本：{v['status']}（根组件={v['component'] or '未限定'}，"
                         f"登记值={v['recorded'] or '未知'}，查询值={v['requested'] or '未限定'}）")
        if len(reasons) > 2:
            lines.append(f'    共 {len(reasons)} 条来源/证据路径，完整列表见 --json。')

    lines += ['', f"候选实验（{len(result['experiments'])}，版本未知 {len(result['version_unknown_experiments'])}）："]
    for eid in result['experiments']:
        exp = reg.experiments[eid]
        lines.append(f"  - {eid} [{exp.get('verification_tier')}] {exp.get('title', '')}")
        show_paths(eid)
    lines += ['', f"候选结论（{len(result['affected_claims'])}）："]
    for cid in result['affected_claims']:
        mark = '直接证据' if cid in result['direct_claims'] else '下游结论'
        lines.append(f"  - {cid} [{reg.claims[cid].get('status')}/{mark}]（成立条件请 rs claim show）")
        show_paths(cid)
    if result['excluded_version_paths']:
        lines += ['', '精确版本不匹配的路径（仅排除此路径；其他未知证据路径仍保留）：']
        for p in result['excluded_version_paths']:
            v = p['version']
            lines.append(f"  - {' → '.join(p['nodes'])}：登记 {v['recorded']} ≠ 查询 {v['requested']}")
    lines += ['', '登记边界：']
    for field, label in [('experiments_without_resolvable_dependencies', '无可解析组件/快照依赖的实验'),
                         ('claims_without_registered_dependencies', '无已登记结构依赖的结论'),
                         ('components_without_dependency_declaration', '未声明 depends_on 的组件')]:
        items = coverage[field]
        lines.append(f"  - {label}：{len(items)}" + (f"（{', '.join(items)}）" if items else ''))
    for field, label in [('unresolved_references', '无法解析的引用'), ('component_cycles', '组件依赖环'),
                         ('invalid_version_records', '非法版本记录'),
                         ('invalid_reference_fields', '非法引用容器')]:
        lines.append(f"  - {label}：{len(coverage[field])}（明细见 --json）")
    lines += ['', '关联 issue：' + (', '.join(result['issues']) or '（无）'),
              f"状态候选：{len(result['proposals'])} 条；--apply 仅标记有合格直接证据路径的结论；协议引用单独命中不写入。",
              '下一步：先核实变更是否触及实验条件，再选择补证据或桥接验证；此结果不是重跑清单。']
    return '\n'.join(lines)
