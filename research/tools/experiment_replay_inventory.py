"""Generate the experiment report, code, and replay inventory from the registry."""

from collections import Counter
import json
from pathlib import Path
from posixpath import relpath
from urllib.parse import quote

from historical_exp_inventory import discover
from impact_graph import reference_items
from rs import Registry, md_table


INDEX = Path('research/replay/INDEX.md')


def links(root, paths):
    items = []
    for path in paths:
        if (root / path).is_file():
            url = quote(relpath(path.replace('\\', '/'), INDEX.parent.as_posix()))
            items.append(f'[{Path(path).name}]({url})')
        else:
            items.append(f'`{path}`（路径待核）')
    return '、'.join(items) or '待登记'


def generate(root):
    reg = Registry(root).load()
    inventory = discover(root)
    historical = {row['registered_id']: row for row in inventory['candidates'] if row['registered_id']}
    counts = Counter()
    registered = []
    for ident, exp in sorted(reg.experiments.items(), key=lambda pair: (pair[1]['line'], pair[0])):
        documents = reference_items(exp.get('source_docs'))
        code = exp.get('code') or {}
        scripts = reference_items(code.get('scripts')) if isinstance(code, dict) else []
        discovered = historical.get(ident, {}).get('scripts', [])
        candidates = [path for path in discovered if path not in scripts]
        entry = exp.get('replay')
        has_replay_note = isinstance(entry, str) and bool(entry.strip())
        counts['有现存来源文件'] += any((root / path).is_file() for path in documents)
        counts['有复现记录'] += has_replay_note
        counts['有登记代码文件'] += any((root / path).is_file() for path in scripts)
        counts['有清单引用或运行身份'] += bool(exp.get('manifest') or exp.get('lifecycle'))
        code_links = links(root, scripts)
        if candidates:
            code_links += ' · 候选 ' + links(root, candidates)
        evidence = ' · '.join([exp['status'], exp['verification_tier']])
        registered.append([ident, exp['line'], exp['title'], evidence, links(root, documents),
                           code_links, '已填写' if has_replay_note else '待补'])

    unregistered = [[row['id'], '报告待核' if row['documents'] else '脚本线索',
                     links(root, [doc['path'] for doc in row['documents']]), links(root, row['scripts'])]
                    for row in inventory['candidates'] if not row['registered_id']]
    result = [
        '# 实验报告与复现目录', '',
        '> 由 `python research/tools/experiment_replay_inventory.py` 生成。', '',
        f'共 {len(registered)} 项已登记实验，{len(unregistered)} 项尚未登记的编号线索。', '',
        *(f'- {label} {count} 项' for label, count in counts.items()), '',
        '通过 `rs exp show <EXP-ID> --json` 查看复现命令或说明、证据和产物。'
        '候选脚本按编号发现，复现前须核实其运行身份。完整复现还须核对输入指纹、实际参数、环境和重跑结果。'
        '记录格式及清理验收见[实验结项与留存](../docs/EXPERIMENT_RETENTION.md)。', '',
        '## 已登记实验', '',
        md_table(['实验', '研究线', '名称', '状态与证据等级', '报告', '代码', '复现记录'], registered), '',
        '## 待核线索', '',
        md_table(['编号', '依据', '报告线索', '脚本线索'], unregistered), '',
    ]
    (root / INDEX).parent.mkdir(parents=True, exist_ok=True)
    (root / INDEX).write_text('\n'.join(result), encoding='utf-8')
    return {'registered': len(registered), 'unregistered_candidates': len(unregistered), **counts}


if __name__ == '__main__':
    print(json.dumps(generate(Path(__file__).resolve().parents[2]), ensure_ascii=False))
