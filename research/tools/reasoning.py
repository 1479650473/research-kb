"""Optional question/experiment reasoning fields and explicit link traversal."""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from impact_graph import reference_items

RELATIONS = {'supports', 'counters', 'limits', 'incomparable'}
OUTCOMES = {'positive', 'negative', 'inconclusive', 'failed', 'aborted', 'unknown'}
FAILURES = {'execution', 'data_quality', 'protocol', 'reproducibility', 'unknown'}


def link_declarations(question, experiment):
    declared = []
    if experiment['id'] in reference_items(question.get('related_experiments')):
        declared.append('question')
    if question['id'] in reference_items(experiment.get('questions')):
        declared.append('experiment')
    return declared


def question_experiment_links(question, experiments):
    links = []
    for ident, experiment in sorted(experiments.items()):
        declared = link_declarations(question, experiment)
        if declared:
            links.append({'id': ident, 'declared_by': declared, 'status': experiment.get('status'),
                          'verification_tier': experiment.get('verification_tier'),
                          'result_type': experiment.get('result_type') or 'unknown',
                          'failure_type': experiment.get('failure_type') or 'unknown'})
    return links


def validate_reasoning(reg, add):
    """Use registry reference validation for the new fields and keep legacy rows optional."""
    evidence_pool = {**reg.claims, **reg.experiments, **reg.issues}
    explanation_owners = {}

    def error(item, field, detail):
        ident = item['id']
        entity = 'question' if ident in reg.questions else 'experiment'
        add('error', 'BAD_REASONING', f'{ident}.{field}: {detail}', entity, ident)

    def records(item, field, required, parent=None, minimum=0):
        value = (item if parent is None else parent).get(field)
        if value is None and minimum == 0:
            return []
        if not isinstance(value, list) or len(value) < minimum:
            error(item, field, f'须为对象列表，至少 {minimum} 项')
            return []
        valid = []
        for row in value:
            if not isinstance(row, dict) or set(row) != required:
                error(item, field, f'每项须包含且仅包含 {", ".join(sorted(required))}')
            else:
                valid.append(row)
        return valid

    def require_text(item, field, value):
        if not isinstance(value, str) or not value.strip():
            error(item, field, '须为非空文本')
            return False
        return True

    def check_documents(item, field, values):
        if not isinstance(values, list) or not values:
            error(item, field, '须提供文档路径列表')
            return
        for value in values:
            if not require_text(item, field, value):
                continue
            try:
                path = Path(value)
                resolved = (reg.root / path).resolve()
                valid = not path.anchor and resolved.is_relative_to(reg.root.resolve()) and resolved.is_file()
            except (OSError, ValueError, RuntimeError):
                valid = False
            if not valid:
                error(item, field, f'须指向存在的仓库内相对文件路径：{value}')

    for question in reg.questions.values():
        ident = question['id']
        reg._check_refs(question, 'premise_claims', reg.claims, 'question', add)
        reg._check_refs(question, 'related_experiments', reg.experiments, 'question', add)
        reg._check_ref_list(question, 'known_parts', 'question', add)
        for explanation in records(question, 'competing_explanations', {'id', 'explanation', 'falsifier', 'evidence'}):
            hid = explanation['id']
            if not isinstance(hid, str) or not re.fullmatch(re.escape(str(ident)) + r'-H[1-9][0-9]*', hid):
                error(question, 'competing_explanations', '解释ID须为本问题ID加 -H序号')
            elif hid in explanation_owners:
                error(question, 'competing_explanations', f'重复解释ID {hid}')
            else:
                explanation_owners[hid] = ident
            require_text(question, 'explanation', explanation['explanation'])
            require_text(question, 'falsifier', explanation['falsifier'])
            for edge in records(question, 'evidence', {'ref', 'relation'}, explanation, minimum=1):
                ref, relation = edge['ref'], edge['relation']
                if not isinstance(ref, str) or ref not in evidence_pool:
                    error(question, 'evidence.ref', f'未知实验、结论或问题登记 {ref}')
                if not isinstance(relation, str) or relation not in RELATIONS:
                    error(question, 'evidence.relation', '证据关系须为 supports/counters/limits/incomparable')
        for step in records(question, 'decision_steps', {'action', 'branches'}):
            require_text(question, 'decision_steps.action', step['action'])
            branches = records(question, 'branches', {'when', 'next_action'}, step, minimum=2)
            for branch in branches:
                require_text(question, 'branches.when', branch['when'])
                require_text(question, 'branches.next_action', branch['next_action'])
        for entry in records(question, 'decision_history', {'date', 'decision', 'evidence'}):
            value = entry['date']
            if require_text(question, 'decision_history.date', value):
                try:
                    canonical = date.fromisoformat(value).isoformat()
                except ValueError:
                    canonical = None
                if canonical != value:
                    error(question, 'decision_history.date', '须为 YYYY-MM-DD')
            require_text(question, 'decision_history.decision', entry['decision'])
            check_documents(question, 'decision_history.evidence', entry['evidence'])

    for experiment in reg.experiments.values():
        reg._check_refs(experiment, 'questions', reg.questions, 'experiment', add)
        for hid in reg._check_ref_list(experiment, 'tests_explanations', 'experiment', add):
            question = reg.questions.get(explanation_owners.get(hid))
            if not question or not link_declarations(question, experiment):
                error(experiment, 'tests_explanations', f'{hid} 不存在或未关联其研究问题')
        design = experiment.get('design_factors')
        if design is not None:
            if not isinstance(design, dict) or set(design) != {'changed', 'fixed'}:
                error(experiment, 'design_factors', '须含 changed 和 fixed 两个列表')
            else:
                for field in ('changed', 'fixed'):
                    if not isinstance(design[field], list):
                        error(experiment, f'design_factors.{field}', '须为字符串列表')
                    else:
                        reg._check_ref_list({'id': experiment['id'], field: design[field]}, field, 'experiment', add)
        for field in ('preregistration', 'budget_ref'):
            value = experiment.get(field)
            if value is not None and require_text(experiment, field, value):
                check_documents(experiment, field, [value])
        outcome, failure = experiment.get('result_type'), experiment.get('failure_type')
        if outcome is not None and (not isinstance(outcome, str) or outcome not in OUTCOMES):
            error(experiment, 'result_type', '未知结果类型')
        failed = outcome in ('failed', 'aborted')
        if failed and experiment.get('status') not in ('failed', 'archived'):
            error(experiment, 'result_type', '失败或中止的记录须为 failed 或 archived 状态')
        if outcome in ('positive', 'negative', 'inconclusive') and experiment.get('status') not in ('completed', 'archived'):
            error(experiment, 'result_type', '已判定结果须为 completed 或 archived 状态')
        if failed or failure is not None:
            if not failed or not isinstance(failure, str) or failure not in FAILURES:
                error(experiment, 'failure_type', '仅 failed/aborted 结果须填写已知失败类型或 unknown')
