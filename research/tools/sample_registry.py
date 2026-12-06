"""Read and validate sample exposure records without inferring use from date overlap."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import re

import yaml

from impact_graph import claim_evidence, reference_items


SAMPLE_ID = re.compile(r'SAMPLE-[A-Z0-9]+(?:-[A-Z0-9]+)*')
EXPOSURE_ID = re.compile(r'USE-[A-Z0-9]+(?:-[A-Z0-9]+)*')
SAMPLE_FIELDS = {'id', 'window', 'scope', 'independence', 'use_count', 'evidence', 'exposures', 'note'}
EXPOSURE_FIELDS = {'id', 'kind', 'purposes', 'claim_ids', 'experiment_ids', 'evidence', 'note'}
LINKS = {'claim_ids': 'claim', 'experiment_ids': 'experiment', 'question_ids': 'question'}


def load_samples(root: Path) -> tuple[dict[str, dict], list[str]]:
    """Load optional YAML shards. Duplicate or malformed records are reported."""
    samples, errors = {}, []
    folder = root / 'research/registry/samples'
    if folder.exists() and not folder.is_dir():
        return {}, ['research/registry/samples 不是目录']
    for path in sorted(p for p in folder.glob('*') if p.suffix in {'.yaml', '.yml'}):
        rel = path.relative_to(root).as_posix()
        try:
            data = yaml.safe_load(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            errors.append(f'{rel}: 读取样本分片失败（{exc}）')
            continue
        if not isinstance(data, dict) or set(data) != {'samples'} or not isinstance(data['samples'], list):
            errors.append(f'{rel}: 需要顶层 samples 列表')
            continue
        for item in data['samples']:
            ident = item.get('id') if isinstance(item, dict) else None
            if not _text(ident) or not SAMPLE_ID.fullmatch(ident):
                errors.append(f'{rel}: 样本记录缺少合法 SAMPLE-ID')
            elif ident in samples:
                errors.append(f'{rel}: {ident} 重复登记')
            else:
                samples[ident] = item
    return samples, errors


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _strings(value) -> bool:
    return isinstance(value, list) and all(_text(item) for item in value) and len(set(value)) == len(value)


def _valid_window(window) -> bool:
    if not isinstance(window, dict) or set(window) != {'start', 'end', 'precision'}:
        return False
    start, end, precision = window['start'], window['end'], window['precision']
    if not all(isinstance(value, str) for value in (start, end, precision)) or start > end:
        return False
    if precision == 'year':
        return all(re.fullmatch(r'[0-9]{4}', value) and int(value) > 0 for value in (start, end))
    if precision != 'day':
        return False
    try:
        return all(date.fromisoformat(value).isoformat() == value for value in (start, end))
    except ValueError:
        return False


def _source_file(root: Path, ref: str) -> bool:
    path = Path(ref)
    if path.anchor:
        return False
    try:
        resolved = (root / path).resolve()
        return resolved.is_relative_to(root) and resolved.is_file()
    except (OSError, ValueError, RuntimeError):
        return False


def _check_evidence(root, value, ids, label, errors):
    if not isinstance(value, list) or not value:
        errors.append(f'{label}: 需要非空证据列表')
        return
    for item in value:
        if not isinstance(item, dict) or set(item) != {'ref', 'locator'} or not all(map(_text, item.values())):
            errors.append(f'{label}: 每项需要 ref 与 locator')
            continue
        ref = item['ref']
        if ref not in ids and not _source_file(root, ref):
            errors.append(f'{label}: 证据引用不存在或不在本仓：{ref}')


def _check_exposure(root, event, entities, ids, seen, sample_id, errors):
    if not isinstance(event, dict) or not EXPOSURE_FIELDS <= event.keys() <= EXPOSURE_FIELDS | {'question_ids'}:
        errors.append(f'{sample_id}.exposures: 暴露条目字段不完整或有未知字段')
        return
    event_id = event['id']
    label = f'{sample_id}/{event_id}'
    if not _text(event_id) or not EXPOSURE_ID.fullmatch(event_id):
        errors.append(f'{sample_id}.exposures: 缺少合法 USE-ID')
    elif event_id in seen:
        errors.append(f'{label}: 暴露 ID 重复登记')
    else:
        seen.add(event_id)
    if event['kind'] not in ('recorded_use', 'historical_group', 'report_observation'):
        errors.append(f'{label}.kind: 不支持的暴露类型')
    if not _strings(event['purposes']) or not event['purposes']:
        errors.append(f'{label}.purposes: 需要非空且无重复的用途列表')
    for field, entity in LINKS.items():
        values = event.get(field, [])
        if not _strings(values):
            errors.append(f'{label}.{field}: 需要无重复的 ID 列表')
            continue
        for ref in values:
            if ref not in entities.get(entity, {}):
                errors.append(f'{label}.{field}: 未登记的 {entity} {ref}')
    if not _text(event['note']):
        errors.append(f'{label}.note: 需要说明登记边界')
    _check_evidence(root, event['evidence'], ids, f'{label}.evidence', errors)


def validate_samples(root: Path, samples: dict[str, dict], entities: dict) -> list[str]:
    root = root.resolve()
    ids = {ident for group in entities.values() for ident in group}
    errors, seen = [], set()
    for ident, item in samples.items():
        if not isinstance(item, dict) or not SAMPLE_FIELDS <= item.keys() <= SAMPLE_FIELDS | {'use_count_evidence'}:
            errors.append(f'{ident}: 样本字段不完整或有未知字段')
            continue
        if item['id'] != ident or not _text(ident) or not SAMPLE_ID.fullmatch(ident):
            errors.append(f'{ident}: 样本 ID 不一致')
        if not _valid_window(item['window']):
            errors.append(f'{ident}.window: 需要有序且合法的引号包裹年份或 ISO 日期')
        if not _text(item['scope']) or not _text(item['note']):
            errors.append(f'{ident}: 需要 scope 与登记边界 note')
        if item['independence'] not in ('reused', 'unknown'):
            errors.append(f'{ident}.independence: 仅支持 reused 或 unknown')
        _check_evidence(root, item['evidence'], ids, f'{ident}.evidence', errors)
        exposures = item['exposures']
        if not isinstance(exposures, list):
            errors.append(f'{ident}.exposures: 需要列表')
            exposures = []
        if item['independence'] == 'reused' and not exposures:
            errors.append(f'{ident}: reused 至少需要一项暴露证据')
        for event in exposures:
            _check_exposure(root, event, entities, ids, seen, ident, errors)
        count = item['use_count']
        if count is not None:
            if type(count) is not int or count < 0:
                errors.append(f'{ident}.use_count: 需要非负整数或 null')
            elif count == 0 and (exposures or item['independence'] == 'reused'):
                errors.append(f'{ident}.use_count: 0 与已登记暴露矛盾')
            _check_evidence(root, item.get('use_count_evidence'), ids, f'{ident}.use_count_evidence', errors)
        elif 'use_count_evidence' in item:
            errors.append(f'{ident}.use_count_evidence: 仅在确知使用次数时填写')
    return errors


def samples_for_claim(samples: dict[str, dict], claim: dict, experiments: dict) -> dict:
    """Project explicitly linked evidence from validated sample shards."""
    claim_id = claim['id']
    exp_ids = set(reference_items(claim_evidence(claim).get('experiments'))) & experiments.keys()
    exp_ids.update(ident for ident, exp in experiments.items() if claim_id in reference_items(exp.get('claims')))
    matched = []
    for sample in sorted(samples.values(), key=lambda item: item['id']):
        boundary = any(source['ref'] == claim_id for source in sample['evidence'])
        experiment_refs = []
        for ident in sorted(exp_ids):
            sample_ids = experiments[ident].get('sample_ids')
            if _strings(sample_ids) and sample['id'] in sample_ids:
                experiment_refs.append(ident)
        events = []
        for event in sample['exposures']:
            direct = claim_id in event['claim_ids']
            linked_experiments = sorted(exp_ids.intersection(event['experiment_ids']))
            if direct or linked_experiments:
                events.append({**event, 'matched_claim_ids': [claim_id] if direct else [],
                               'matched_experiment_ids': linked_experiments})
        if boundary or events or experiment_refs:
            matched.append({**{key: value for key, value in sample.items() if key != 'exposures'},
                            'boundary_match': boundary, 'matched_exposures': events,
                            'experiment_refs': experiment_refs,
                            'registered_exposure_count': len(sample['exposures'])})
    return {'claim_id': claim_id, 'coverage': 'linked_partial' if matched else 'unknown', 'samples': matched}


def check_sample_window(samples: dict[str, dict], window: dict) -> dict:
    """Flag candidate overlaps before an experiment, without creating exposure links."""
    if not _valid_window(window):
        raise ValueError('样本区间须为有序的年份或 ISO 日期，并与 precision 一致')

    def bounds(value):
        if value['precision'] == 'year':
            return value['start'] + '-01-01', value['end'] + '-12-31'
        return value['start'], value['end']

    start, end = bounds(window)
    candidates = []
    for sample in sorted(samples.values(), key=lambda item: item['id']):
        other_start, other_end = bounds(sample['window'])
        if start <= other_end and other_start <= end:
            candidates.append({key: sample[key] for key in ('id', 'window', 'scope', 'independence', 'evidence')})
    return {'window': window, 'candidate_overlaps': candidates,
            'risk': 'overlap_with_reused' if any(s['independence'] == 'reused' for s in candidates) else 'unknown',
            'independence': 'unknown', 'boundary': '日期重叠只提示核对数据与用途范围。独立性需要单独证据。'}
