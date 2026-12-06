"""Generate a bridge experiment and claim-review worksheet from the registry."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from impact_graph import compute_impact, parse_versions
from rs import DEFAULT_ROOT, Registry


def cell(value):
    return ' '.join(str(value).split()).replace('|', r'\|')


def render(impact, claims):
    targets = '、'.join(impact['requested_targets'])
    versions = '、'.join(f'{key}={value}' for key, value in impact['version_constraints'].items())
    lines = [
        '# 组件变更与桥接实验记录',
        '',
        f'- 查询目标：{cell(targets)}。旧运行版本约束：{cell(versions) if versions else "未限定"}。',
        f'- 关联问题：{cell("、".join(impact["issues"])) or "待登记"}。',
        '- 负责人、复核人、日期及影响分析 JSON 与 SHA256：待填写。',
        '- 修改路径和函数、旧/新版本、配置差异、回滚指针：待填写。',
        '- 影响图仅覆盖已登记依赖。结合代码调用点、运行 manifest 与 `coverage` 补查未知项。',
        '',
        '## 桥接实验',
        '',
        '- 问题、判别标准、停止条件、运行预算、失败处置：运行前填写。',
        '- 各臂冻结数据快照/校验值、股票池、日期网格、切分、复权与事件时点、标签、基准、成本、执行约束、初始资金、持仓规则与种子。仅变更被检验因素。',
        '- 策略身份含提交/文件哈希、模型/分数哈希、配置及种子。引擎身份含提交/文件哈希、实际调用路径、配置与协议。缺历史身份时记录未知或不可复现。',
        '',
        '| 臂 | 策略 | 引擎 | 实际身份、运行命令与 EXP-ID | 状态、manifest 与指标来源 |',
        '| --- | --- | --- | --- | --- |',
        '| A | 旧策略 | 旧引擎 | 待填写 | 待运行 |',
        '| B | 旧策略 | 新引擎 | 待填写 | 待运行 |',
        '| C | 新策略 | 新引擎 | 待填写 | 待运行 |',
        '',
        '| 配对 | 固定因素 | 判别范围 | 可比性、差值与证据 |',
        '| --- | --- | --- | --- |',
        '| B−A | 旧策略 | 引擎与其被检验规则变更 | 待核 |',
        '| C−B | 新引擎 | 新引擎条件下的策略变更 | 待核 |',
        '| C−A | 两因素均变化 | 联合变化，仅描述总差 | 待核 |',
        '',
        '每对检查同池、同窗、同种子、同指标及分母。若其他口径同时变化、配对身份不全、历史不可复现或任一臂失败，登记为不可比/未运行，并保留证据。三臂缺少新策略×旧引擎，不能识别交互作用。',
        '',
        '## 受影响结论复核',
        '',
        '| CLAIM-ID | 当前状态 | 影响等级 | 登记路径 | 首轮处置 | 实际调用、影响裁定与证据 |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    proposals = {item['claim']: item for item in impact['proposals']}
    for claim_id in impact['affected_claims']:
        claim = claims[claim_id]
        status = claim['status']
        criticality = claim['criticality']
        kinds = '、'.join(sorted({path['linkage'] for path in impact['reasons'][claim_id]}))
        proposal = proposals.get(claim_id)
        if proposal and proposal['apply_eligible']:
            action = '可定点标 needs_review，先确认'
        elif proposal:
            action = '定点复核，批量命令跳过'
        else:
            action = '保留现有状态，定点复核'
        if criticality == 'high' and status in {'supported', 'conditional', 'needs_review', 'unverified'}:
            action += '；确认受影响后暂停当前事实引用'
        lines.append(f'| {cell(claim_id)} | {cell(status)} | {cell(criticality)} | {cell(kinds)} | {action} | 待核 |')
    if not impact['affected_claims']:
        lines.append('| 无已登记候选 | — | — | — | 复核覆盖缺口 | 待核 |')
    lines.extend([
        '',
        '- 核对直接证据路径、下游依赖、仅协议引用和版本未知。登记命中只说明候选，逐条记录实际调用了哪些修改函数，以及是否触发变更条件。',
        '- 对确认受影响的 high 结论，在状态和引用回查中落实暂停。补上运行或独立复算证据，记录复核人、日期、适用条件、反证和裁定后，才可按科研注册规则恢复引用。',
        '- 裁定与变更历史、回归输出、桥接证据、遗留限制：待填写。',
        '',
    ])
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('targets', nargs='+', help='传给影响分析的 COMP/EXP/CLAIM/BASE ID')
    parser.add_argument('--issue', help='显式问题登记 ID')
    parser.add_argument('--at-version', action='append', default=[], metavar='COMP=VERSION')
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args(argv)
    reg = Registry(args.root.resolve()).load()
    if reg.parse_errors or reg.duplicates:
        parser.error('注册表存在解析错误或重复 ID，请先运行 rs validate --strict')
    try:
        impact = compute_impact(reg, args.targets, args.issue, parse_versions(args.at_version))
    except (KeyError, ValueError) as error:
        parser.error(str(error))
    print(render(impact, reg.claims), end='')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    main()
