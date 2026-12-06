"""plan_tool.py — 科研计划（plan.yaml）加载/校验/恢复卡生成。

被 rs.py 调用；不反向 import rs.py（避免循环依赖）。
计划状态唯一真源：research/registry/plan.yaml
恢复入口：research/NOW.md（由 `rs resume --write` 生成）

设计目标：
- 让新 session 用 ≤2KB 的恢复卡接续任务，不重读 290 份文档；
- 让任务状态只在 plan.yaml 维护，PLAN.md 不写进度（防双源漂移）；
- 用 `rs plan check` 机器校验依赖/阶段/引用/文档路径，防止计划腐化。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from freshness import check as check_freshness

PLAN_REL = "research/registry/plan.yaml"
NOW_REL = "research/NOW.md"
DOCS_REL = "project/linglai/docs"

TASK_STATUS = {"todo", "doing", "blocked", "done", "dropped"}
PHASE_STATUS = {"planned", "active", "done", "dropped"}
ESTIMATES = {"S", "M", "L"}
COSTS = {"low", "medium", "high"}
TASK_ID_RE = re.compile(r"^T-P\d+-\d{2}$")
PHASE_ID_RE = re.compile(r"^P\d+$")

BANNER = "<!-- 本文件由 `rs resume --write` 自动生成；改 plan.yaml，不要手改这里。 -->"
STATUS_ICON = {"todo": "☐", "doing": "▶", "blocked": "⛔", "done": "✅", "dropped": "—"}


def load_plan(root: Path) -> dict:
    path = Path(root) / PLAN_REL
    if not path.exists():
        return {
            "schema_version": 1,
            "updated_at": None,
            "current_phase": None,
            "phases": [],
            "tasks": [],
            "decisions": [],
            "log": [],
            "principles": [],
            "north_star": "",
            "_missing": True,
        }
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for key, default in (
        ("phases", []),
        ("tasks", []),
        ("decisions", []),
        ("log", []),
        ("principles", []),
    ):
        if not isinstance(data.get(key), list):
            data[key] = default
    data["_missing"] = False
    return data


def save_plan(root: Path, plan: dict) -> None:
    clean = {k: v for k, v in plan.items() if not str(k).startswith("_")}
    path = Path(root) / PLAN_REL
    path.write_text(
        yaml.safe_dump(clean, allow_unicode=True, sort_keys=False, width=120),
        encoding="utf-8",
    )


def phase_index(plan: dict) -> dict[str, dict]:
    return {p.get("id"): p for p in plan.get("phases") or [] if p.get("id")}


def task_index(plan: dict) -> dict[str, dict]:
    return {t.get("id"): t for t in plan.get("tasks") or [] if t.get("id")}


def task_deps_met(plan: dict, task: dict) -> bool:
    idx = task_index(plan)
    for dep in task.get("deps") or []:
        dep_task = idx.get(dep)
        if not dep_task or dep_task.get("status") != "done":
            return False
    return True


def actionable_tasks(plan: dict) -> list[dict]:
    phase_order = {p.get("id"): i for i, p in enumerate(plan.get("phases") or [])}
    tasks = [
        t
        for t in plan.get("tasks") or []
        if t.get("status") == "todo" and task_deps_met(plan, t)
    ]
    tasks.sort(
        key=lambda t: (
            phase_order.get(t.get("phase"), 99),
            t.get("priority", 99),
            t.get("id", ""),
        )
    )
    return tasks


def status_summary(plan: dict) -> dict:
    counts = Counter(t.get("status") for t in plan.get("tasks") or [])
    per_phase: dict[str, Counter] = {}
    for task in plan.get("tasks") or []:
        per_phase.setdefault(task.get("phase"), Counter())[task.get("status")] += 1
    return {"total": len(plan.get("tasks") or []), "status": counts, "per_phase": per_phase}


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _latest_registry_date(reg: Any) -> date | None:
    dates = []
    for exp in getattr(reg, "experiments", {}).values():
        parsed = _parse_date(exp.get("date"))
        if parsed:
            dates.append(parsed)
    return max(dates) if dates else None


def _newest_doc_date(root: Path) -> date | None:
    docs_dir = Path(root) / DOCS_REL
    if not docs_dir.exists():
        return None
    newest: date | None = None
    for path in docs_dir.glob("*.md"):
        try:
            stamp = date.fromtimestamp(path.stat().st_mtime)
        except OSError:
            continue
        if newest is None or stamp > newest:
            newest = stamp
    return newest


def _first_sync_task(plan: dict) -> str:
    for task in plan.get("tasks") or []:
        if task.get("phase") == "P1" and task.get("status") in ("todo", "doing"):
            return task.get("id", "")
    return "T-P1-01"


def resume_warnings(plan: dict, reg: Any, root: Path) -> list[str]:
    warnings: list[str] = []
    today = date.today()
    updated = _parse_date(plan.get("updated_at"))
    # A dated review is independent of whether the plan needed a scope change.
    for receipt in (root / 'research/ops/weekly').glob('*.json'):
        try:
            record = json.loads(receipt.read_text(encoding='utf-8'))
            reviewed = _parse_date(record.get('date')) if isinstance(record, dict) else None
            if reviewed and reviewed <= today and record.get('clean_week') is True:
                updated = max(updated or reviewed, reviewed)
        except (OSError, ValueError):
            continue
    if updated and (today - updated).days > 7:
        warnings.append(f"计划已 { (today - updated).days } 天未更新（updated_at={updated}）")
    reg_date = _latest_registry_date(reg)
    doc_date = _newest_doc_date(root)
    if reg_date and doc_date and doc_date > reg_date:
        delta = (doc_date - reg_date).days
        if delta >= 1:
            warnings.append(
                f"注册表可能落后：最新研究文档 {doc_date}，注册表最新实验 {reg_date}（差 {delta} 天）→ 先做 {_first_sync_task(plan)}"
            )
    if plan.get("_missing"):
        warnings.append("plan.yaml 不存在：先建计划或运行 rs plan check")
    state = check_freshness(root)
    source = state['sources']
    if source['status'] in ('stale', 'unknown'):
        warnings.append(f"来源指纹 {source['status']}（变化{len(source['changed'])}/缺失{len(source['missing'])}/错误{len(source['errors'])}）→ rs freshness --json；不得直接重建掩盖变化")
    elif source['untracked']:
        warnings.append(f"来源覆盖未完成：已跟踪{source['tracked']}个文件，{len(source['untracked'])}份文档未跟踪；日期告警消失不代表全量同步")
    if state['views']['status'] != 'current':
        warnings.append('派生事实视图过期或无指纹 → rs freshness --json；来源核对后 rs index')
    return warnings


def validate_plan(plan: dict, reg: Any = None, root: Path | None = None) -> list[dict]:
    findings: list[dict] = []

    def add(level: str, code: str, message: str, ref: str = "") -> None:
        findings.append({"level": level, "code": code, "message": message, "ref": ref})

    if plan.get("_missing"):
        add("error", "NO_PLAN", "缺少 research/registry/plan.yaml")
        return findings

    for field in ("schema_version", "updated_at", "current_phase", "phases", "tasks"):
        if plan.get(field) in (None, "", [], {}):
            add("error", "MISSING_FIELD", f"plan.yaml 缺少顶层字段 `{field}`")

    updated = _parse_date(plan.get("updated_at"))
    if plan.get("updated_at") and not updated:
        add("error", "BAD_DATE", f"updated_at 不是 ISO 日期：{plan.get('updated_at')}")
    elif updated and updated > date.today():
        add("warning", "FUTURE_DATE", f"updated_at 在未来：{updated}")

    phases = phase_index(plan)
    if not phases:
        add("error", "NO_PHASES", "没有任何阶段定义")
    for phase in plan.get("phases") or []:
        pid = phase.get("id")
        if not pid or not PHASE_ID_RE.match(str(pid)):
            add("error", "BAD_PHASE_ID", f"阶段 ID 不合法：{pid}", str(pid))
        if phase.get("status") not in PHASE_STATUS:
            add("error", "BAD_PHASE_STATUS", f"{pid} status 非法：{phase.get('status')}", str(pid))
        if not (phase.get("exit") or []):
            add("warning", "PHASE_NO_EXIT", f"{pid} 没有退出标准（exit）", str(pid))

    current = plan.get("current_phase")
    if current and current not in phases:
        add("error", "UNKNOWN_CURRENT_PHASE", f"current_phase `{current}` 不在 phases 中", str(current))
    elif current:
        phase = phases[current]
        if phase.get("status") == "done":
            add("warning", "CURRENT_PHASE_DONE", f"current_phase `{current}` 状态为 done", str(current))

    tasks = task_index(plan)
    if not tasks:
        add("error", "NO_TASKS", "没有任何任务")
    for task in plan.get("tasks") or []:
        tid = task.get("id")
        if not tid or not TASK_ID_RE.match(str(tid)):
            add("error", "BAD_TASK_ID", f"任务 ID 不合法：{tid}", str(tid))
        if tid and tid in tasks and sum(1 for t in plan.get("tasks") or [] if t.get("id") == tid) > 1:
            pass  # 重复在下面统一检查
        if task.get("phase") not in phases:
            add("error", "UNKNOWN_TASK_PHASE", f"{tid} 的 phase `{task.get('phase')}` 不存在", str(tid))
        if task.get("status") not in TASK_STATUS:
            add("error", "BAD_TASK_STATUS", f"{tid} status 非法：{task.get('status')}", str(tid))
        if not isinstance(task.get("priority"), int):
            add("error", "BAD_PRIORITY", f"{tid} priority 必须是整数", str(tid))
        if task.get("estimate") not in ESTIMATES:
            add("warning", "BAD_ESTIMATE", f"{tid} estimate 建议为 S/M/L：{task.get('estimate')}", str(tid))
        if task.get("cost") not in COSTS:
            add("warning", "BAD_COST", f"{tid} cost 建议为 low/medium/high：{task.get('cost')}", str(tid))
        if task.get("status") == "done" and not (task.get("acceptance") or []):
            add("warning", "DONE_NO_ACCEPTANCE", f"{tid} 已完成但没有验收标准", str(tid))
        if not task.get("acceptance"):
            add("warning", "NO_ACCEPTANCE", f"{tid} 没有验收标准", str(tid))
        for dep in task.get("deps") or []:
            if dep == tid:
                add("error", "SELF_DEP", f"{tid} 依赖自己", str(tid))
            elif dep not in tasks:
                add("error", "UNKNOWN_DEP", f"{tid} 依赖不存在的任务 `{dep}`", str(tid))
        if task.get("status") == "doing" and not task_deps_met(plan, task):
            add("warning", "DOING_DEPS_OPEN", f"{tid} 状态 doing 但依赖未完成", str(tid))
        for ref in task.get("refs") or []:
            if not isinstance(ref, str):
                add("warning", "BAD_REF", f"{tid} refs 含非字符串", str(tid))
                continue
            pool = None
            if reg is not None:
                if ref.startswith("EXP-"):
                    pool = getattr(reg, "experiments", {})
                elif ref.startswith("CLAIM-"):
                    pool = getattr(reg, "claims", {})
                elif ref.startswith("ISSUE-"):
                    pool = getattr(reg, "issues", {})
                elif ref.startswith("COMP-"):
                    pool = getattr(reg, "components", {})
                elif ref.startswith("BASE-"):
                    pool = getattr(reg, "baselines", {})
                elif ref.startswith("Q-"):
                    pool = getattr(reg, "questions", {})
            if pool is not None and ref not in pool:
                add("warning", "DANGLING_REF", f"{tid} 引用不存在的注册表对象 `{ref}`", str(tid))
        if root is not None:
            for doc in task.get("docs") or []:
                if not (Path(root) / str(doc)).resolve().exists():
                    add("warning", "DOC_MISSING", f"{tid} 引用不存在的文档：{doc}", str(tid))

    # 重复 ID
    ids = [t.get("id") for t in plan.get("tasks") or []]
    for tid, count in Counter(ids).items():
        if tid and count > 1:
            add("error", "DUPLICATE_TASK", f"任务 ID 重复：{tid} ×{count}", str(tid))

    # 依赖环
    WHITE, GREY, BLACK = 0, 1, 2
    color = {tid: WHITE for tid in tasks}
    stack: list[str] = []

    def dfs(tid: str) -> None:
        color[tid] = GREY
        stack.append(tid)
        for dep in tasks[tid].get("deps") or []:
            if dep not in tasks:
                continue
            if color[dep] == GREY:
                cycle = " -> ".join(stack[stack.index(dep):] + [dep])
                add("error", "DEP_CYCLE", f"任务依赖存在环：{cycle}", tid)
            elif color[dep] == WHITE:
                dfs(dep)
        stack.pop()
        color[tid] = BLACK

    for tid in tasks:
        if color[tid] == WHITE:
            dfs(tid)

    # 阶段状态一致性
    for pid, phase in phases.items():
        phase_tasks = [t for t in tasks.values() if t.get("phase") == pid]
        unfinished = [t["id"] for t in phase_tasks if t.get("status") not in ("done", "dropped")]
        if phase.get("status") == "done" and unfinished:
            add(
                "warning",
                "PHASE_DONE_WITH_OPEN_TASKS",
                f"阶段 {pid} 标 done 但仍有未完成任务：{', '.join(unfinished[:5])}",
                pid,
            )
        if phase.get("status") == "planned" and any(t.get("status") == "doing" for t in phase_tasks):
            add("warning", "PLANNED_PHASE_HAS_DOING", f"阶段 {pid} 标 planned 但有 doing 任务", pid)

    # 日志日期
    for entry in plan.get("log") or []:
        if not _parse_date(entry.get("date")):
            add("warning", "BAD_LOG_DATE", f"log 条目日期不合法：{entry.get('date')}")
    for decision in plan.get("decisions") or []:
        if not decision.get("id") or not _parse_date(decision.get("date")):
            add("warning", "BAD_DECISION", f"决策条目缺 id 或日期不合法：{decision.get('id')}")

    return findings


def render_resume(plan: dict, reg: Any, root: Path) -> str:
    summary = status_summary(plan)
    phases = phase_index(plan)
    current = plan.get("current_phase") or "?"
    current_phase = phases.get(current) or {}
    lines = [
        "== 科研计划恢复卡（rs resume） ==",
        f"计划更新：{plan.get('updated_at') or '—'} · 当前阶段：{current} {current_phase.get('name', '')}",
        "",
        "进度：",
    ]
    for phase in plan.get("phases") or []:
        counts = summary["per_phase"].get(phase.get("id"), Counter())
        total = sum(counts.values())
        done = counts.get("done", 0)
        lines.append(
            f"  {phase.get('id')} {phase.get('status')}: {done}/{total} done"
            f"（doing {counts.get('doing', 0)} · todo {counts.get('todo', 0)} · blocked {counts.get('blocked', 0)}）"
        )
    doing = [t for t in plan.get("tasks") or [] if t.get("status") == "doing"]
    lines.append("")
    lines.append("进行中：" if doing else "进行中：（无，按下一步启动）")
    for task in doing[:3]:
        lines.append(f"  ▶ {task['id']} [{task.get('estimate')}/{task.get('cost')}] {task.get('title', '')[:52]}")
    lines.append("")
    lines.append("下一步（可立即开始）：")
    for task in actionable_tasks(plan)[:3]:
        lines.append(f"  ☐ {task['id']} [{task.get('estimate')}/{task.get('cost')}] {task.get('title', '')[:52]}")
    blocked = [t for t in plan.get("tasks") or [] if t.get("status") == "blocked"]
    if blocked:
        lines.append("")
        lines.append("阻塞：")
        for task in blocked[:3]:
            note = (task.get("note") or task.get("notes") or "—").strip().replace("\n", " ")
            suffix = f"… · rs plan show {task['id']}" if len(note) > 92 else ""
            lines.append(f"  ⛔ {task['id']} {task.get('title', '')[:40]}（{note[:92]}{suffix}）")
    lines.append("")
    counts = {
        "实验": len(getattr(reg, "experiments", {})),
        "结论": len(getattr(reg, "claims", {})),
        "问题": len(getattr(reg, "issues", {})),
        "组件": len(getattr(reg, "components", {})),
        "基线": len(getattr(reg, "baselines", {})),
        "研究问题": len(getattr(reg, "questions", {})),
    }
    lines.append("注册表：" + " · ".join(f"{k} {v}" for k, v in counts.items()))
    reg_date = _latest_registry_date(reg)
    if reg_date:
        lines.append(f"注册表最新实验日期：{reg_date}")
    warnings = resume_warnings(plan, reg, root)
    if warnings:
        lines.append("")
        lines.append("⚠ 提醒：")
        for warning in warnings:
            lines.append(f"  - {warning}")
    findings = validate_plan(plan, reg, root)
    errors = [f for f in findings if f["level"] == "error"]
    if errors:
        lines.append("")
        lines.append(f"⚠ 计划校验有 {len(errors)} 个错误：先跑 `rs plan check`")
    lines.append("")
    lines.append("读取顺序：本卡 → research/PLAN.md 对应阶段 → `rs plan show <任务>` → 按需 claim/exp 查询")
    lines.append("本卡之外不要通读全仓文档；证据用 `rs search` / `rs claim show` 定点取。")
    lines.append("结束前：`rs plan set-status <ID> <status> --note \"...\"` → `rs resume --write` → `rs index` → `rs validate --strict` → commit")
    return "\n".join(lines)


def render_now(plan: dict, reg: Any, root: Path) -> str:
    return BANNER + "\n\n# NOW — 研究恢复卡（新 session 先读这个）\n\n" + render_resume(plan, reg, root) + "\n"


def write_now(root: Path, plan: dict, reg: Any, path: str = NOW_REL) -> Path:
    target = Path(root) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_now(plan, reg, root), encoding="utf-8")
    return target


def set_task_status(plan: dict, task_id: str, status: str, note: str, today: str) -> dict:
    tasks = task_index(plan)
    task = tasks.get(task_id)
    if not task:
        raise KeyError(task_id)
    before = task.get("status")
    task["status"] = status
    task["updated_at"] = today
    if note:
        task["note"] = note
    plan.setdefault("log", []).append(
        {"date": today, "task": task_id, "change": f"{before} -> {status}", "note": note, "by": "lead"}
    )
    plan["updated_at"] = today
    return task
