#!/usr/bin/env python
"""rs.py — AI Research OS 注册表 CLI（第一阶段）。

科研事实层：实验注册 → 结论注册 → 证据关联 → 影响追踪 → 分级验证 → AI 检索。
本工具管理注册表、派生视图和来源新鲜度，不执行模型或交易实验。

用法：
    python research/tools/rs.py resume            # 新 session 先读的恢复卡（≤2KB）
    python research/tools/rs.py plan next         # 计划里下一步可做的任务
    python research/tools/rs.py status
    python research/tools/rs.py validate --strict
    python research/tools/rs.py claim show CLAIM-L1-001
    python research/tools/rs.py search "扩池"
    python research/tools/rs.py impact COMP-BACKTEST-CORE
    python research/tools/rs.py review-queue
    python research/tools/rs.py next
    python research/tools/rs.py index
    python research/tools/rs.py register --manifest path/to/run_manifest.json --line L1

约定：见 research/registry/SCHEMA.md 与 research/PLAN.md（唯一真源）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import textwrap
from collections import Counter, defaultdict, deque
from copy import deepcopy
from datetime import date
from pathlib import Path
from typing import Any, Iterable

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

# 计划工具与 rs.py 同目录；脚本运行时 sys.path[0] 即为该目录。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan_tool import (  # noqa: E402
    TASK_STATUS,
    actionable_tasks,
    load_plan,
    render_resume,
    save_plan,
    set_task_status,
    status_summary,
    task_index,
    validate_plan,
    write_now,
)

from freshness import check as check_freshness, input_digest, source_status, write_view_state
from impact_graph import (claim_evidence, compute_impact, dependency_cycles, impact_text,
                          parse_versions, reference_items, reference_problem, validate_version_map)
from reasoning import FAILURES, OUTCOMES, link_declarations, question_experiment_links, validate_reasoning
from sample_registry import check_sample_window, load_samples, samples_for_claim, validate_samples

VERSION = "1.4.0"
DEFAULT_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_DIR = "research/registry"

# --------------------------------------------------------------------------- #
# 枚举与 ID
# --------------------------------------------------------------------------- #

LINES = {"L1", "L2", "L3", "DATA", "INFRA", "METHOD"}
LINE_ORDER = ["L1", "L2", "L3", "DATA", "INFRA", "METHOD"]

REF_LABEL = {
    "experiments": "实验",
    "components": "组件",
    "claims": "结论",
    "issues": "问题",
    "depends_on_claims": "结论",
    "related_issues": "问题",
    "supersedes": "结论",
    "superseded_by": "结论",
    "blocked_by_claims": "结论",
    "blocked_by_issues": "问题",
    "answered_by_claims": "结论",
    "premise_claims": "结论",
    "related_experiments": "实验",
    "questions": "研究问题",
    "sample_ids": "样本段",
    "affected_experiments": "实验",
    "affected_claims": "结论",
    "affected_components": "组件",
    "known_issues": "问题",
    "protocols": "协议组件",
}

EXP_STATUS = {"planned", "running", "completed", "failed", "archived"}
EXP_MODES = {"diagnostic", "backtest", "live", "audit", "infra"}
TIERS = {"T0", "T1", "T2", "T3", "T4"}
TIER_RANK = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "T4": 4}

CLAIM_STATUS = {
    "supported",
    "conditional",
    "needs_review",
    "contested",
    "superseded",
    "invalid",
    "unverified",
}
CLAIM_LEVELS = {"observation", "statistical", "scientific"}
CRITICALITY = {"high", "medium", "low"}
CRIT_WEIGHT = {"high": 2, "medium": 1, "low": 0}

ISSUE_TYPES = {
    "evaluation_bug",
    "data_bug",
    "leakage",
    "reproducibility",
    "protocol_change",
    "doc_error",
    "process",
}
SEVERITIES = {"critical", "high", "medium", "low"}
ISSUE_STATUS = {"open", "investigating", "resolved", "wontfix"}
REQUIRED_ACTIONS = {
    "none",
    "documentation_only",
    "targeted_revalidation",
    "full_revalidation",
}

COMPONENT_KINDS = {
    "engine",
    "protocol",
    "dataset",
    "model",
    "pipeline",
    "policy",
    "tooling",
}
COMPONENT_STATUS = {"active", "frozen", "deprecated", "retired"}

BASELINE_STATUS = {"current", "frozen", "historical", "invalidated"}

QUESTION_STATUS = {"open", "in_progress", "answered", "abandoned", "blocked"}
IMPACTS = {"high", "medium", "low"}
COSTS = {"low", "medium", "high"}

ID_PATTERNS = {
    "experiment": re.compile(r"^EXP-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$"),
    "claim": re.compile(r"^CLAIM-[A-Z0-9]+-[0-9]{3}$"),
    "issue": re.compile(r"^ISSUE-[0-9]{3}$"),
    "component": re.compile(r"^COMP-[A-Z0-9][A-Z0-9._-]*$"),
    "baseline": re.compile(r"^BASE-[A-Z0-9][A-Z0-9._-]*$"),
    "question": re.compile(r"^Q-[A-Z0-9]+-[0-9]{3}$"),
}

STATUS_LABEL = {
    "supported": "✅ 可引用（带条件与证据）",
    "conditional": "🟡 仅在所列条件下可引用，不得外推",
    "needs_review": "⛔ 不能当作当前已验证事实（需复核）",
    "contested": "⚠️ 存在冲突证据，引用必须同时呈现冲突",
    "superseded": "⛔ 已被新结论取代，只能作为历史记录",
    "invalid": "❌ 禁止作为有效证据引用",
    "unverified": "⚠️ 仅作线索，未达到可引用标准",
}

ENTITY_LABEL = {
    "experiment": "实验",
    "claim": "结论",
    "issue": "问题",
    "component": "组件",
    "baseline": "基线",
    "question": "研究问题",
}

REQUIRED_FIELDS = {
    "experiment": [
        "id",
        "line",
        "title",
        "date",
        "status",
        "mode",
        "hypothesis",
        "design",
        "artifacts",
        "source_docs",
        "verification_tier",
    ],
    "claim": [
        "id",
        "line",
        "statement",
        "level",
        "status",
        "conditions",
        "evidence",
        "limitations",
        "criticality",
        "review",
    ],
    "issue": [
        "id",
        "type",
        "severity",
        "title",
        "description",
        "status",
        "discovered_at",
        "evidence",
        "required_action",
    ],
    "component": ["id", "name", "kind", "status", "description"],
    "baseline": ["id", "name", "line", "status", "frozen_at"],
    "question": [
        "id",
        "line",
        "question",
        "status",
        "decision_impact",
        "priority",
    ],
}


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def today() -> str:
    return date.today().isoformat()


def parse_date(value: Any):
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def truncate(text: Any, width: int = 60) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= width:
        return text
    return text[: max(1, width - 1)] + "…"


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    out = ["| " + " | ".join(headers) + " |"]
    out.append("|" + "|".join(["---"] * len(headers)) + "|")
    for row in rows:
        cells = [str(c).replace("|", "\\|").replace("\n", " ") for c in row]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def text_table(headers: list[str], rows: list[list[Any]]) -> str:
    rows = [[str(c) for c in row] for row in rows]
    widths = []
    for i, header in enumerate(headers):
        widths.append(
            max(
                len(header),
                max((len(r[i]) for r in rows if i < len(r)), default=0),
            )
        )
    sep = "  "
    lines = [sep.join(h.ljust(widths[i]) for i, h in enumerate(headers))]
    lines.append(sep.join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append(
            sep.join(
                (row[i] if i < len(row) else "").ljust(widths[i])
                for i in range(len(headers))
            ).rstrip()
        )
    return "\n".join(lines)


def path_exists(root: Path, rel: str) -> bool:
    rel = str(rel or "").strip()
    if not rel or rel.startswith(("http://", "https://")):
        return True
    try:
        return (root / rel).resolve().exists()
    except OSError:
        return False


def is_artifact_path(rel: str) -> bool:
    rel = str(rel or "")
    return rel.startswith(("output/", "models/", "data/", "../trading-agent/output/"))


# --------------------------------------------------------------------------- #
# 注册表加载
# --------------------------------------------------------------------------- #


EXPERIMENT_OUTCOME_FIELDS = {"result_type": OUTCOMES, "failure_type": FAILURES}
EXPERIMENT_METADATA_FIELDS = frozenset({"source_docs", "artifacts", "claims", "questions", *EXPERIMENT_OUTCOME_FIELDS})
EXPERIMENT_METADATA_LOG = "experiment_metadata.jsonl"


class Registry:
    """加载 research/registry 下的全部分片。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else DEFAULT_ROOT
        self.base = self.root / REGISTRY_DIR
        self.experiments: dict[str, dict] = {}
        self.claims: dict[str, dict] = {}
        self.issues: dict[str, dict] = {}
        self.components: dict[str, dict] = {}
        self.baselines: dict[str, dict] = {}
        self.questions: dict[str, dict] = {}
        self.samples: dict[str, dict] = {}
        self.sample_parse_errors: list[str] = []
        self.duplicates: list[str] = []
        self.parse_errors: list[str] = []
        self.loaded = False

    # -- 加载 ------------------------------------------------------------- #
    def load(self) -> "Registry":
        self._load_entity("claims", "claims", "claim")
        self._load_entity("issues", "issues", "issue")
        self._load_entity("components", "components", "component")
        self._load_entity("baselines", "baselines", "baseline")
        self._load_entity("questions", "questions", "question")
        self._load_experiments()
        self._load_experiment_metadata()
        self.samples, self.sample_parse_errors = load_samples(self.root)
        self.loaded = True
        return self

    def _put(self, bucket: dict[str, dict], entity: str, item: dict, file: str) -> None:
        if not isinstance(item, dict):
            self.parse_errors.append(f"{file}: {entity} 条目不是对象，已跳过")
            return
        item = dict(item)
        item["_file"] = file
        item["_entity"] = entity
        ident = item.get("id")
        if not ident:
            self.parse_errors.append(f"{file}: {entity} 条目缺少 id")
            return
        if ident in bucket:
            self.duplicates.append(f"{ident} 重复出现（{bucket[ident].get('_file')} 与 {file}）")
            return
        bucket[ident] = item

    def _load_entity(self, sub: str, kind: str, entity: str) -> None:
        folder = self.base / sub
        if not folder.exists():
            return
        for path in sorted(folder.glob("*.y*ml")):
            rel = path.relative_to(self.root).as_posix()
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except Exception as exc:  # noqa: BLE001
                self.parse_errors.append(f"{rel}: YAML 解析失败：{exc}")
                continue
            items = data.get(kind) if isinstance(data, dict) else None
            if not isinstance(items, list):
                self.parse_errors.append(f"{rel}: 缺少顶层 `{kind}:` 列表")
                continue
            for item in items:
                self._put(getattr(self, sub), entity, item, rel)

    def _load_experiments(self) -> None:
        folder = self.base / "experiments"
        if not folder.exists():
            return
        for path in sorted(folder.glob("*.jsonl")):
            rel = path.relative_to(self.root).as_posix()
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    self.parse_errors.append(f"{rel}:{lineno}: JSON 解析失败：{exc}")
                    continue
                item["_file"] = f"{rel}#L{lineno}"
                item["_entity"] = "experiment"
                ident = item.get("id")
                if not ident:
                    self.parse_errors.append(f"{rel}:{lineno}: 缺少 id")
                    continue
                if ident in self.experiments:
                    self.duplicates.append(
                        f"{ident} 重复出现（{self.experiments[ident].get('_file')} 与 {rel}:{lineno}）"
                    )
                    continue
                self.experiments[ident] = item

    # -- 便捷访问 --------------------------------------------------------- #
    def _load_experiment_metadata(self) -> None:
        path = self.base / EXPERIMENT_METADATA_LOG
        if not path.is_file():
            return
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                exp = self.experiments[event["id"]]
                merge_experiment_metadata(exp, event)
            except (ValueError, KeyError, TypeError) as exc:
                self.parse_errors.append(f"{EXPERIMENT_METADATA_LOG}:{number}: {exc}")

    def all_entities(self) -> dict[str, dict[str, dict]]:
        return {
            "experiment": self.experiments,
            "claim": self.claims,
            "issue": self.issues,
            "component": self.components,
            "baseline": self.baselines,
            "question": self.questions,
        }

    def exp_tier(self, exp_id: str) -> str:
        exp = self.experiments.get(exp_id) or {}
        return exp.get("verification_tier", "T0")

    def max_evidence_tier(self, claim: dict) -> str:
        best = "T0"
        for exp_id in reference_items(claim_evidence(claim).get("experiments")):
            tier = self.exp_tier(exp_id)
            if TIER_RANK.get(tier, 0) > TIER_RANK.get(best, 0):
                best = tier
        return best

    def downstream_claims(self, claim_id: str) -> list[str]:
        """传递闭包：依赖 claim_id 的所有下游结论。"""
        children: dict[str, list[str]] = defaultdict(list)
        for cid, claim in self.claims.items():
            for parent in reference_items(claim.get("depends_on_claims")):
                children[parent].append(cid)
        seen: set[str] = set()
        queue = deque(children.get(claim_id, []))
        while queue:
            cid = queue.popleft()
            if cid in seen:
                continue
            seen.add(cid)
            queue.extend(children.get(cid, []))
        return sorted(seen)

    def claims_using_experiment(self, exp_id: str) -> list[str]:
        return [row["id"] for row in self.experiment_claim_links(exp_id)]

    def experiment_claim_links(self, exp_id: str) -> list[dict]:
        declared = reference_items(self.experiments.get(exp_id, {}).get("claims"))
        rows = []
        for cid, claim in sorted(self.claims.items()):
            relations = []
            if exp_id in reference_items(claim_evidence(claim).get("experiments")):
                relations.append("evidence")
            counter = claim.get("counter_evidence")
            if isinstance(counter, dict) and exp_id in reference_items(counter.get("experiments")):
                relations.append("counter_evidence")
            if cid in declared and not relations:
                relations.append("experiment_declared")
            if relations:
                rows.append({"id": cid, "status": claim.get("status"), "relations": relations})
        return rows

    def claims_using_component(self, comp_id: str) -> list[str]:
        return sorted(
            cid
            for cid, c in self.claims.items()
            if comp_id in ((c.get("evidence") or {}).get("components") or [])
        )

    def open_issues_for_claim(self, claim_id: str) -> list[dict]:
        return [
            issue
            for issue in self.issues.values()
            if claim_id in (issue.get("affected_claims") or [])
            and issue.get("status") not in ("resolved", "wontfix")
        ]

    # -- 校验 ------------------------------------------------------------- #
    def validate(self) -> list[dict]:
        findings: list[dict] = []

        def add(level: str, code: str, message: str, entity: str = "", ref: str = "") -> None:
            findings.append(
                {
                    "level": level,
                    "code": code,
                    "message": message,
                    "entity": entity,
                    "ref": ref,
                }
            )

        for msg in self.parse_errors:
            add("error", "PARSE", msg)
        for msg in self.duplicates:
            add("error", "DUPLICATE_ID", msg)

        if not self.base.exists():
            add("error", "NO_REGISTRY", f"注册表目录不存在：{self.base}")

        if self.loaded and not any(
            [self.experiments, self.claims, self.issues, self.components, self.baselines, self.questions]
        ):
            add("warning", "EMPTY_REGISTRY", "注册表为空（尚未迁移任何研究证据）")

        self._validate_experiments(add)
        self._validate_claims(add)
        self._validate_issues(add)
        self._validate_components(add)
        self._validate_baselines(add)
        self._validate_questions(add)
        validate_reasoning(self, add)
        self._validate_samples(add)
        self._validate_bidirectional(add)
        for gap in question_link_gaps(self):
            add("warning", "QUESTION_EVIDENCE_GAP", question_gap_text(gap), "question", gap["question"])
        self._validate_claim_cycles(add)

        return findings

    # -- 各实体校验 ------------------------------------------------------- #
    def _validate_samples(self, add) -> None:
        for message in self.sample_parse_errors + validate_samples(self.root, self.samples, self.all_entities()):
            add('error', 'BAD_SAMPLE', message, 'sample')
        for experiment in self.experiments.values():
            self._check_refs(experiment, 'sample_ids', self.samples, 'experiment', add)
            refs = reference_items(experiment.get('sample_ids'))
            if len(refs) != len(set(refs)):
                add('error', 'BAD_SAMPLE', f"{experiment['id']}.sample_ids 有重复ID", 'experiment', experiment['id'])

    def _check_id(self, entity: str, item: dict, add) -> None:
        ident = item.get("id", "")
        pattern = ID_PATTERNS[entity]
        if not pattern.match(str(ident)):
            add("error", "BAD_ID", f"{entity} ID 格式不合法：{ident}", entity, str(ident))
        for field in REQUIRED_FIELDS[entity]:
            if field not in item or item[field] in (None, ""):
                add(
                    "error",
                    "MISSING_FIELD",
                    f"{ident} 缺少必填字段 `{field}`",
                    entity,
                    str(ident),
                )

    def _check_date(self, item: dict, field: str, entity: str, add) -> None:
        value = item.get(field)
        if value in (None, ""):
            return
        if parse_date(value) is None:
            add(
                "error",
                "BAD_DATE",
                f"{item.get('id')} 字段 `{field}` 不是 ISO 日期：{value}",
                entity,
                str(item.get("id")),
            )

    def _check_ref_list(self, item: dict, field: str, entity: str, add) -> list[str]:
        value = item.get(field)
        problem = reference_problem(value)
        if problem:
            code = "BAD_REF" if isinstance(value, list) else "BAD_REF_CONTAINER"
            add("error", code, f"{item.get('id')} 字段 `{field}` {problem}", entity, str(item.get("id")))
        return reference_items(value)

    def _check_refs(self, item: dict, field: str, pool: dict, entity: str, add, level: str = "error") -> None:
        for ref in self._check_ref_list(item, field, entity, add):
            if ref in pool:
                continue
            if field in ("protocols",) and not ref.startswith("COMP-"):
                add(
                    "warning",
                    "PROTOCOL_NOT_COMPONENT",
                    f"{item.get('id')} 的 protocols 引用 `{ref}` 不是 COMP-* 组件，无法参与影响分析",
                    entity,
                    str(item.get("id")),
                )
                continue
            target_label = REF_LABEL.get(field, ENTITY_LABEL.get(entity, "对象"))
            add(level, "DANGLING_REF", f"{item.get('id')} 的 `{field}` 指向不存在的{target_label} `{ref}`", entity, str(item.get("id")))

    def _check_documents(self, item: dict, field: str, entity: str, add) -> None:
        values = item.get(field)
        if not values:
            return
        if not isinstance(values, list):
            add("error", "BAD_FIELD_TYPE", f"{item.get('id')} 字段 `{field}` 应为列表", entity, str(item.get("id")))
            return
        for rel in values:
            if not isinstance(rel, str):
                add("error", "BAD_DOC_REF", f"{item.get('id')} 文档引用不是字符串", entity, str(item.get("id")))
                continue
            if not path_exists(self.root, rel):
                level = "warning" if is_artifact_path(rel) else "warning"
                add(
                    level,
                    "DOC_MISSING",
                    f"{item.get('id')} 引用的路径不存在：{rel}",
                    entity,
                    str(item.get("id")),
                )

    def _validate_experiments(self, add) -> None:
        for exp in self.experiments.values():
            ident = exp.get("id")
            self._check_id("experiment", exp, add)
            if exp.get("line") not in LINES:
                add("error", "BAD_ENUM", f"{ident} line 非法：{exp.get('line')}", "experiment", str(ident))
            if exp.get("status") not in EXP_STATUS:
                add("error", "BAD_ENUM", f"{ident} status 非法：{exp.get('status')}", "experiment", str(ident))
            if exp.get("mode") not in EXP_MODES:
                add("error", "BAD_ENUM", f"{ident} mode 非法：{exp.get('mode')}", "experiment", str(ident))
            if exp.get("verification_tier") not in TIERS:
                add("error", "BAD_ENUM", f"{ident} verification_tier 非法：{exp.get('verification_tier')}", "experiment", str(ident))
            self._check_date(exp, "date", "experiment", add)
            self._check_date(exp, "recorded_at", "experiment", add)
            self._check_refs(exp, "claims", self.claims, "experiment", add, level="warning")
            self._check_refs(exp, "issues", self.issues, "experiment", add, level="warning")
            self._check_refs(exp, "components", self.components, "experiment", add, level="warning")
            self._check_refs(exp, "protocols", self.components, "experiment", add, level="warning")
            self._check_ref_list(exp, "datasets", "experiment", add)
            for message in validate_version_map(exp, self.components):
                add("error", "BAD_COMPONENT_VERSION", f"{ident} {message}", "experiment", str(ident))
            self._check_documents(exp, "source_docs", "experiment", add)
            self._check_documents(exp, "artifacts", "experiment", add)
            metrics = exp.get("metrics") or {}
            result = exp.get("result")
            if not result and not (isinstance(metrics, dict) and metrics.get("summary")):
                add("error", "NO_RESULT", f"{ident} 没有 result 或 metrics.summary（实验必须记录事实）", "experiment", str(ident))
            if exp.get("status") == "completed" and not (exp.get("source_docs") or []):
                add("warning", "NO_SOURCE_DOC", f"{ident} 已完成的实验没有 source_docs 文档", "experiment", str(ident))
            if exp.get("status") == "completed" and not (exp.get("artifacts") or []):
                add("warning", "NO_ARTIFACT", f"{ident} 已完成的实验没有 artifacts 产物", "experiment", str(ident))
            links = self.experiment_claim_links(ident) if exp.get("verification_tier") == "T0" and exp.get("claims") else []
            if any(link["relations"] != ["counter_evidence"] for link in links):
                add(
                    "warning",
                    "CLAIM_ON_UNVERIFIED_EXP",
                    f"{ident} 验证等级 T0 却关联了结论（检查是否应为 unverified）",
                    "experiment",
                    str(ident),
                )

    def _validate_claims(self, add) -> None:
        for claim in self.claims.values():
            ident = claim.get("id")
            self._check_id("claim", claim, add)
            if claim.get("line") not in LINES:
                add("error", "BAD_ENUM", f"{ident} line 非法：{claim.get('line')}", "claim", str(ident))
            if claim.get("status") not in CLAIM_STATUS:
                add("error", "BAD_ENUM", f"{ident} status 非法：{claim.get('status')}", "claim", str(ident))
            if claim.get("level") not in CLAIM_LEVELS:
                add("error", "BAD_ENUM", f"{ident} level 非法：{claim.get('level')}", "claim", str(ident))
            if claim.get("criticality") not in CRITICALITY:
                add("error", "BAD_ENUM", f"{ident} criticality 非法：{claim.get('criticality')}", "claim", str(ident))
            self._check_date(claim, "created_at", "claim", add)
            self._check_date(claim, "updated_at", "claim", add)
            evidence = claim.get("evidence")
            if not isinstance(evidence, dict):
                add("error", "BAD_EVIDENCE", f"{ident} evidence 必须是对象", "claim", str(ident))
                evidence = {}
            for key, pool in (
                ("experiments", self.experiments),
                ("documents", None),
                ("artifacts", None),
                ("components", self.components),
            ):
                field = f"evidence.{key}"
                values = self._check_ref_list({"id": ident, field: evidence.get(key)}, field, "claim", add)
                if pool is not None:
                    for ref in values:
                        if ref not in pool:
                            add("error", "DANGLING_REF", f"{ident} evidence.{key} 指向不存在的 {ENTITY_LABEL.get('experiment' if key == 'experiments' else 'component')} `{ref}`", "claim", str(ident))
                else:
                    self._check_documents({"id": ident, key: values}, key, "claim", add)
            if not any(evidence.get(k) for k in ("experiments", "documents", "artifacts", "components")):
                add("error", "NO_EVIDENCE", f"{ident} 没有任何证据", "claim", str(ident))
            status = claim.get("status")
            conditions = claim.get("conditions") or []
            if status in ("supported", "conditional") and not conditions:
                add("warning", "NO_CONDITIONS", f"{ident} status={status} 但没有成立条件", "claim", str(ident))
            if status == "invalid":
                counter = claim.get("counter_evidence") or {}
                has_counter = bool(
                    counter
                    and any(counter.get(k) for k in ("experiments", "documents", "notes"))
                ) or bool(claim.get("related_issues"))
                if not has_counter:
                    add("error", "INVALID_NO_COUNTER", f"{ident} 标为 invalid 但没有反证或关联 issue", "claim", str(ident))
            if status == "superseded" and not claim.get("superseded_by"):
                add("error", "SUPERSEDED_NO_LINK", f"{ident} 标为 superseded 但没有 superseded_by", "claim", str(ident))
            self._check_refs(claim, "depends_on_claims", self.claims, "claim", add)
            self._check_refs(claim, "related_issues", self.issues, "claim", add, level="warning")
            self._check_refs(claim, "supersedes", self.claims, "claim", add, level="warning")
            self._check_refs(claim, "superseded_by", self.claims, "claim", add)
            counter = claim.get("counter_evidence") or {}
            if isinstance(counter, dict):
                self._check_refs({"id": ident, "counter_evidence": counter.get("experiments") or []}, "counter_evidence", self.experiments, "claim", add, level="warning")
            review = claim.get("review") or {}
            if not isinstance(review, dict) or not review.get("last_reviewed"):
                add("error", "NO_REVIEW", f"{ident} 缺少 review.last_reviewed", "claim", str(ident))
            else:
                self._check_date({"id": ident, "last_reviewed": review.get("last_reviewed")}, "last_reviewed", "claim", add)
                reviewed = parse_date(review.get("last_reviewed"))
                if reviewed and reviewed > date.today():
                    add("warning", "FUTURE_REVIEW", f"{ident} review.last_reviewed 在未来", "claim", str(ident))
            has_experiment_evidence = bool(evidence.get("experiments"))
            if status in ("supported", "conditional") and has_experiment_evidence:
                tier = self.max_evidence_tier(claim)
                if tier in ("T0", "T1"):
                    add(
                        "warning",
                        "WEAK_EVIDENCE_TIER",
                        f"{ident} 状态 {status} 但证据实验最高只有 {tier}；按纪律应为 unverified/conditional 并说明",
                        "claim",
                        str(ident),
                    )
            if requires_high_evidence_tier(claim) and TIER_RANK.get(self.max_evidence_tier(claim), 0) < TIER_RANK["T3"]:
                add("warning", "HIGH_CRIT_NO_T3", f"{ident} high criticality 的 supported 回测或实盘结论证据未达 T3",
                    "claim", str(ident))
            if status == "needs_review" and not claim.get("related_issues") and not (review.get("next_action") or "").strip():
                add("warning", "REVIEW_NO_ACTION", f"{ident} 标为 needs_review 但没有关联 issue 或 next_action", "claim", str(ident))

    def _validate_issues(self, add) -> None:
        for issue in self.issues.values():
            ident = issue.get("id")
            self._check_id("issue", issue, add)
            if issue.get("type") not in ISSUE_TYPES:
                add("error", "BAD_ENUM", f"{ident} type 非法：{issue.get('type')}", "issue", str(ident))
            if issue.get("severity") not in SEVERITIES:
                add("error", "BAD_ENUM", f"{ident} severity 非法：{issue.get('severity')}", "issue", str(ident))
            if issue.get("status") not in ISSUE_STATUS:
                add("error", "BAD_ENUM", f"{ident} status 非法：{issue.get('status')}", "issue", str(ident))
            if issue.get("required_action") not in REQUIRED_ACTIONS:
                add("error", "BAD_ENUM", f"{ident} required_action 非法：{issue.get('required_action')}", "issue", str(ident))
            self._check_date(issue, "discovered_at", "issue", add)
            self._check_refs(issue, "affected_components", self.components, "issue", add, level="warning")
            self._check_refs(issue, "affected_experiments", self.experiments, "issue", add, level="warning")
            self._check_refs(issue, "affected_claims", self.claims, "issue", add, level="warning")
            self._check_documents(issue, "evidence", "issue", add)
            resolution = issue.get("resolution") or {}
            if isinstance(resolution, dict):
                self._check_date({"id": ident, "resolution_date": resolution.get("date")}, "resolution_date", "issue", add)
                self._check_documents({"id": ident, "resolution_evidence": resolution.get("evidence") or []}, "resolution_evidence", "issue", add)
            if issue.get("status") in ("open", "investigating") and issue.get("severity") == "critical":
                add("warning", "OPEN_CRITICAL", f"{ident} 是未解决的 critical 问题", "issue", str(ident))

    def _validate_components(self, add) -> None:
        for comp in self.components.values():
            ident = comp.get("id")
            self._check_id("component", comp, add)
            if comp.get("kind") not in COMPONENT_KINDS:
                add("error", "BAD_ENUM", f"{ident} kind 非法：{comp.get('kind')}", "component", str(ident))
            if comp.get("status") not in COMPONENT_STATUS:
                add("error", "BAD_ENUM", f"{ident} status 非法：{comp.get('status')}", "component", str(ident))
            self._check_refs(comp, "depends_on", self.components, "component", add)
            self._check_ref_list(comp, "snapshot_ids", "component", add)
            self._check_documents(comp, "files", "component", add)
            self._check_documents(comp, "docs", "component", add)
            self._check_refs(comp, "known_issues", self.issues, "component", add, level="warning")
        for cycle in dependency_cycles(self.components):
            add("error", "COMP_DEP_CYCLE", "组件依赖图存在环：" + " -> ".join(cycle), "component", cycle[0])

    def _validate_baselines(self, add) -> None:
        for base in self.baselines.values():
            ident = base.get("id")
            self._check_id("baseline", base, add)
            if base.get("line") not in LINES:
                add("error", "BAD_ENUM", f"{ident} line 非法：{base.get('line')}", "baseline", str(ident))
            if base.get("status") not in BASELINE_STATUS:
                add("error", "BAD_ENUM", f"{ident} status 非法：{base.get('status')}", "baseline", str(ident))
            self._check_date(base, "frozen_at", "baseline", add)
            self._check_refs(base, "components", self.components, "baseline", add, level="warning")
            self._check_refs(base, "protocols", self.components, "baseline", add, level="warning")
            self._check_ref_list(base, "datasets", "baseline", add)
            self._check_documents(base, "model_artifacts", "baseline", add)
            self._check_refs(base, "supersedes", self.baselines, "baseline", add, level="warning")

    def _validate_questions(self, add) -> None:
        for q in self.questions.values():
            ident = q.get("id")
            self._check_id("question", q, add)
            if q.get("line") not in LINES:
                add("error", "BAD_ENUM", f"{ident} line 非法：{q.get('line')}", "question", str(ident))
            if q.get("status") not in QUESTION_STATUS:
                add("error", "BAD_ENUM", f"{ident} status 非法：{q.get('status')}", "question", str(ident))
            if q.get("decision_impact") not in IMPACTS:
                add("error", "BAD_ENUM", f"{ident} decision_impact 非法：{q.get('decision_impact')}", "question", str(ident))
            if not isinstance(q.get("priority"), int):
                add("error", "BAD_FIELD_TYPE", f"{ident} priority 必须是整数", "question", str(ident))
            self._check_refs(q, "blocked_by_claims", self.claims, "question", add)
            self._check_refs(q, "blocked_by_issues", self.issues, "question", add)
            self._check_refs(q, "answered_by_claims", self.claims, "question", add)
            if q.get("status") == "open" and not (q.get("candidate_experiments") or q.get("evidence_gaps")):
                add("warning", "OPEN_Q_NO_PLAN", f"{ident} 开放问题没有候选实验或证据缺口", "question", str(ident))
            if q.get("status") in ("open", "in_progress") and q.get("priority") == 1 and not q.get("decision_steps"):
                add("warning", "TOP_Q_NO_STEPS", f"{ident} 为优先级 1 的开放问题，尚未登记决策分支", "question", str(ident))

    def _validate_bidirectional(self, add) -> None:
        for exp in self.experiments.values():
            for cid in reference_items(exp.get("claims")):
                claim = self.claims.get(cid)
                if claim and exp["id"] not in claim_experiment_refs(claim):
                    add(
                        "info",
                        "BIDIRECTIONAL_MISSING",
                        f"{exp['id']} 关联 {cid}，但结论的证据和反证均未列出 {exp['id']}",
                        "experiment",
                        exp["id"],
                    )
        for claim in self.claims.values():
            for exp_id in sorted(claim_experiment_refs(claim)):
                exp = self.experiments.get(exp_id)
                if exp and claim["id"] not in reference_items(exp.get("claims")):
                    removed = any(claim["id"] in (event.get("remove") or {}).get("claims", [])
                                  for event in exp.get("metadata_history", []))
                    add(
                        "warning" if removed else "info",
                        "REMOVED_CLAIM_BACKLINK" if removed else "BIDIRECTIONAL_MISSING",
                        f"{claim['id']} 引用 {exp_id}，但 {exp_id}.claims 未列出 {claim['id']}",
                        "claim",
                        claim["id"],
                    )

    def _validate_claim_cycles(self, add) -> None:
        WHITE, GREY, BLACK = 0, 1, 2
        color = {cid: WHITE for cid in self.claims}
        stack: list[str] = []

        def dfs(cid: str) -> None:
            color[cid] = GREY
            stack.append(cid)
            for parent in reference_items(self.claims[cid].get("depends_on_claims")):
                if parent not in self.claims:
                    continue
                if color[parent] == GREY:
                    cycle = " -> ".join(stack[stack.index(parent):] + [parent])
                    add("error", "DEP_CYCLE", f"结论依赖图存在环：{cycle}", "claim", cid)
                elif color[parent] == WHITE:
                    dfs(parent)
            stack.pop()
            color[cid] = BLACK

        for cid in self.claims:
            if color[cid] == WHITE:
                dfs(cid)


# --------------------------------------------------------------------------- #
# 写入操作
# --------------------------------------------------------------------------- #


def _clean(item: dict) -> dict:
    return {k: v for k, v in item.items() if not str(k).startswith("_")}


def _next_auto_exp_id(reg: Registry, prefix: str = "EXP-AUTO") -> str:
    stamp = today().replace("-", "")
    n = 1
    while f"{prefix}-{stamp}-{n:02d}" in reg.experiments:
        n += 1
    return f"{prefix}-{stamp}-{n:02d}"


def claim_experiment_refs(claim: dict) -> set[str]:
    counter = claim.get("counter_evidence")
    refs = set(reference_items(claim_evidence(claim).get("experiments")))
    if isinstance(counter, dict):
        refs.update(reference_items(counter.get("experiments")))
    return refs


def requires_high_evidence_tier(claim: dict) -> bool:
    return (claim.get("status") == "supported" and claim.get("criticality") == "high"
            and (claim.get("scope") or {}).get("mode") in ("backtest", "live"))


def question_link_gaps(reg: Registry, experiment_id=None, *, question_id=None) -> list[dict]:
    gaps = []
    experiments = ([reg.experiments[experiment_id]] if experiment_id else reg.experiments.values())
    for question in reg.questions.values():
        if question_id and question["id"] != question_id:
            continue
        if question.get("status") not in ("open", "in_progress", "blocked"):
            continue
        ids = set(reference_items(question.get("premise_claims")) + reference_items(question.get("blocked_by_claims")))
        claims = {cid: reg.claims[cid] for cid in ids if cid in reg.claims}
        cited = {cid: claim_experiment_refs(claim) for cid, claim in claims.items()}
        dates = [parse_date(entry.get("date")) for entry in question.get("decision_history") or []
                 if isinstance(entry, dict)]
        review = question.get("review")
        dates.append(parse_date(review.get("last_reviewed") if isinstance(review, dict) else None))
        dates.append(parse_date(question.get("last_reviewed")))
        reviewed = max((day for day in dates if day), default=None)
        for exp in experiments:
            if exp.get("status") != "completed" or link_declarations(question, exp):
                continue
            recorded = max((day for value in (exp.get("recorded_at"), exp.get("updated_at"), exp.get("date"))
                            if (day := parse_date(value))), default=None)
            if not experiment_id and (not reviewed or not recorded or recorded < reviewed):
                continue
            matched = ids.intersection(reference_items(exp.get("claims")))
            matched.update(cid for cid, refs in cited.items() if exp["id"] in refs)
            if matched:
                gaps.append({"question": question["id"], "experiment": exp["id"], "claims": sorted(matched)})
    return sorted(gaps, key=lambda gap: (gap["question"], gap["experiment"]))


def question_gap_text(gap: dict) -> str:
    return (f"{gap['question']} 证据包可能落后：{gap['experiment']} 与 "
            f"{'、'.join(gap['claims'])} 有关联，建议核实后补登 questions。")


def merge_experiment_metadata(exp: dict, event: dict) -> None:
    operations = [key for key in ("add", "remove") if key in event]
    if len(operations) != 1:
        raise ValueError("补录事件须指定一个 add 或 remove 操作")
    operation = operations[0]
    fields = event[operation]
    if not isinstance(fields, dict) or not fields or fields.keys() - EXPERIMENT_METADATA_FIELDS:
        raise ValueError("只允许补录 source_docs、artifacts、claims、questions、result_type、failure_type")
    if not isinstance(event.get("reason"), str) or not event["reason"].strip():
        raise ValueError("缺少补登记原因")
    for key, values in fields.items():
        if key in EXPERIMENT_OUTCOME_FIELDS:
            if operation != "add" or not isinstance(values, str) or values not in EXPERIMENT_OUTCOME_FIELDS[key]:
                raise ValueError(f"{key} 须用 add 补录合法枚举值")
            continue
        if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"{key} 须为非空字符串列表")
    for key, values in fields.items():
        if key in EXPERIMENT_OUTCOME_FIELDS:
            exp[key] = values
            continue
        previous = exp.get(key) or []
        if operation == "add":
            exp[key] = list(dict.fromkeys([*previous, *values]))
        elif set(values).intersection(previous):
            exp[key] = [value for value in previous if value not in values]
    exp.setdefault("metadata_history", []).append(event)


def append_experiment_metadata(reg, ident, fields, args) -> int:
    from run_lifecycle import registration_lock

    operation = "remove" if args.remove else "add"
    event = {"id": ident, operation: fields, "reason": args.reason, "recorded_at": today()}
    try:
        with registration_lock(reg.root):
            current = Registry(reg.root).load()
            if current.parse_errors or current.duplicates:
                raise ValueError("注册表存在解析错误或重复 ID")
            exp = current.experiments.get(ident)
            if exp is None:
                raise ValueError(f"找不到实验 {ident}")
            before = {key: exp.get(key) for key in EXPERIMENT_METADATA_FIELDS}
            merge_experiment_metadata(exp, event)
            if operation == "add":
                for key in ("source_docs", "artifacts"):
                    for value in fields.get(key, []):
                        root = current.root.resolve()
                        path = (root / value).resolve()
                        if not path.is_relative_to(root) or not path.is_file():
                            raise ValueError(f"{key} 须引用仓库内文件 {value}")
                if set(fields.get("claims", [])) - current.claims.keys():
                    raise ValueError("claims 含未登记的结论")
                if set(fields.get("questions", [])) - current.questions.keys():
                    raise ValueError("questions 含未登记的研究问题")
            else:
                blockers = sorted(cid for cid in set(fields.get("claims", []))
                                  if cid in current.claims and ident in claim_experiment_refs(current.claims[cid]))
                if blockers:
                    raise ValueError(f"{ident} 仍被 {'、'.join(blockers)} 引用。"
                                     "若要解除关联，需先在结论侧移除对应证据或反证并留下 history。")
                questions = sorted(qid for qid in set(fields.get("questions", []))
                                   if qid in current.questions and ident in
                                   reference_items(current.questions[qid].get("related_experiments")))
                if questions:
                    raise ValueError(f"{ident} 仍被 {'、'.join(questions)} 的 related_experiments 引用。"
                                     "请先在问题侧记录解除关联的理由。")
                if exp.get("status") == "completed" and before["source_docs"] and not exp.get("source_docs"):
                    raise ValueError("已完成实验至少保留一个来源文档")
                if before["questions"] != exp.get("questions"):
                    errors = [row["message"] for row in current.validate()
                              if row["ref"] == ident and row["code"] == "BAD_REASONING"]
                    if errors:
                        raise ValueError("\n".join(errors))
            if fields.keys() & EXPERIMENT_OUTCOME_FIELDS.keys():
                errors = [row["message"] for row in current.validate()
                          if row["ref"] == ident and row["code"] == "BAD_REASONING"]
                if errors:
                    raise ValueError("\n".join(errors))
            changed = any(exp.get(key) != before[key] for key in fields)
            if changed:
                with (current.base / EXPERIMENT_METADATA_LOG).open("a", encoding="utf-8") as log:
                    log.write(json.dumps(event, ensure_ascii=False) + "\n")
    except (ValueError, OSError, RuntimeError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        _emit(args, {"id": ident, "appended": changed})
    else:
        print(f"{ident} 补登记{'已追加' if changed else '已存在'}")
    return 0


def append_experiment(reg: Registry, record: dict) -> Path:
    line = str(record.get("line", "L1")).lower()
    path = reg.base / "experiments" / f"{line}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=False) + "\n")
    return path


def persist_experiment(reg, record, args, adapted=None) -> int:
    from run_lifecycle import LifecycleError, registration_action, registration_lock

    ident = record['id']
    try:
        with registration_lock(reg.root):
            current = Registry(reg.root).load()
            if adapted is not None and registration_action(current.experiments, adapted, args.id) == 'duplicate':
                previous = next(item for item in current.experiments.values() if item.get('lifecycle') == record['lifecycle'])
                for field in ('line', 'questions', 'sample_ids', 'components', 'protocols', 'claims'):
                    if record.get(field) and previous.get(field) != record[field]:
                        raise LifecycleError(f'{ident} 已登记，{field} 与已有记录冲突')
                for field in EXPERIMENT_OUTCOME_FIELDS:
                    if getattr(args, field, None) and previous.get(field) != record[field]:
                        raise LifecycleError(f"{previous['id']} 已登记。请用 rs exp add --patch 补录 {field}。")
                result = {'id': previous['id'], 'registration': 'duplicate', 'status': previous.get('status')}
            else:
                if ident in current.experiments:
                    raise LifecycleError(f'实验已存在：{ident}（实验注册只追加，不覆盖）')
                root = current.root.resolve()
                for field in ('source_docs', 'artifacts'):
                    values = record.get(field)
                    if values is None:
                        continue
                    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                        raise LifecycleError(f'{ident}.{field} 须为非空路径组成的列表')
                    for value in values:
                        path = (root / value).resolve()
                        if not path.is_relative_to(root) or not path.is_file():
                            raise LifecycleError(f'{ident}.{field} 须指向仓库内的现存文件：{value}')
                current.experiments[ident] = dict(record, _file='<append>', _entity='experiment')
                errors = [finding['message'] for finding in current.validate()
                          if finding['level'] == 'error' or (
                              finding['entity'] == 'experiment' and finding['ref'] == ident
                              and finding['code'] in ('DANGLING_REF', 'PROTOCOL_NOT_COMPONENT', 'DOC_MISSING'))]
                if errors:
                    raise LifecycleError('实验记录校验失败：\n  - ' + '\n  - '.join(errors))
                path = append_experiment(current, record)
                result = {'id': ident, 'registration': 'appended', 'status': record['status'],
                          'path': path.relative_to(reg.root).as_posix()}
                if record['status'] in ('completed', 'failed', 'archived') and record.get('result_type') is None:
                    result['result_type_notice'] = '结果类型未登记。请按原假设与判据补录 result_type。'
                gaps = question_link_gaps(current, ident)
                if gaps:
                    result['question_link_suggestions'] = gaps
    except (ValueError, OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        _emit(args, result)
    elif result['registration'] == 'duplicate':
        print(f'{ident} 已登记（同一运行与尝试）')
    else:
        print(f"✅ 已登记 {ident} -> {result['path']}")
        for gap in result.get('question_link_suggestions', []):
            print(f"⚠ {question_gap_text(gap)}", file=sys.stderr)
        if result.get('result_type_notice'):
            print(result['result_type_notice'], file=sys.stderr)
    return 0


def save_claims(reg: Registry, relpath: str) -> None:
    path = reg.root / relpath
    items = [
        _clean(c)
        for cid, c in sorted(reg.claims.items())
        if c.get("_file") == relpath
    ]
    data = {"schema_version": 1, "claims": items}
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        temp_path = Path(tmp.name)
        try:
            tmp.write(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120))
            tmp.close()
            temp_path.replace(path)
        finally:
            tmp.close()
            temp_path.unlink(missing_ok=True)
    for cid, c in reg.claims.items():
        if c.get("_file") == relpath:
            c["_dirty"] = False


def set_claim_status(
    reg: Registry,
    claim_id: str,
    status: str,
    reason: str,
    issue: str | None = None,
    by: str = "lead",
    approval: dict | None = None,
    command: str | None = None,
) -> list[dict]:
    """在内存中更新结论状态并写回分片；返回该结论相关校验错误。"""
    claim = reg.claims.get(claim_id)
    if not claim:
        raise KeyError(claim_id)
    before = claim.get("status")
    if needs_claim_approval(before, status) and not approval:
        return [{"message": "恢复或升级引用资格须经 Lead 审核，请使用本机交互式 rs claim approve。"}]
    if issue and issue not in reg.issues:
        return [{"message": f"找不到关联问题 {issue}"}]
    if status == "invalid" and not issue:
        counter = claim.get("counter_evidence") or {}
        experiments = reference_items(counter.get("experiments")) if isinstance(counter, dict) else []
        documents = reference_items(counter.get("documents")) if isinstance(counter, dict) else []
        if not (any(ref in reg.experiments for ref in experiments)
                or any((reg.root / ref).is_file() for ref in documents)):
            return [{"message": "作废须提供已登记的反证实验、可读反证文档或有效 --issue ISSUE-ID。"}]
    previous = deepcopy(claim)
    claim["status"] = status
    review = claim.setdefault("review", {})
    review["last_reviewed"] = today()
    review["reviewed_by"] = by
    if reason:
        review["next_action"] = reason
    claim["updated_at"] = today()
    history = claim.setdefault("history", [])
    entry = {
        "date": today(),
        "by": by,
        "change": f"status: {before} -> {status}",
        "reason": reason,
    }
    if approval:
        entry["approval"] = approval
    if command:
        entry["command"] = command
    if issue:
        entry["issue"] = issue
        related = claim.setdefault("related_issues", [])
        if issue not in related:
            related.append(issue)
    history.append(entry)
    findings = reg.validate()
    blockers = [
        f
        for f in findings
        if f["level"] == "error" and (f.get("ref") == claim_id)
    ]
    if blockers:
        # 回滚
        claim.clear()
        claim.update(previous)
        return blockers
    save_claims(reg, claim["_file"])
    return []


def needs_claim_approval(before, after):
    return after in {"supported", "conditional"} and after != before and (before, after) != ("supported", "conditional")


def approve_claim(reg, args):
    from freshness import file_hash, local_path

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('请由 Lead 在本机交互终端审批，拒绝管道与后台调用')
    claim = reg.claims.get(args.id)
    if not claim or not needs_claim_approval(claim['status'], args.status):
        raise ValueError('审批只接受有效的引用恢复或升级请求')
    required_tier = 'T4' if claim.get('level') == 'scientific' else 'T3'
    if not claim.get('conditions') or TIER_RANK[reg.max_evidence_tier(claim)] < TIER_RANK[required_tier]:
        raise ValueError(f'审批前须登记成立条件及至少 {required_tier} 证据')
    reviewer, reason = args.reviewer.strip(), args.reason.strip()
    if not reviewer or not reason:
        raise ValueError('须提供审阅人和理由')
    path = local_path(reg.root, args.evidence)
    if not path.is_file():
        raise ValueError('审阅证据须是现存仓内文件')
    digest = file_hash(path)
    challenge = f"{args.id} {claim['status']} -> {args.status}"
    print(f'{challenge}\n审阅人 {reviewer}\n证据 {args.evidence} SHA256 {digest}\n理由 {reason}')
    if input(f'请输入完整变更「{challenge}」确认：').strip() != challenge:
        raise ValueError('审批未确认')
    live = Registry(reg.root).load()
    if (live.parse_errors or live.duplicates or _clean(live.claims.get(args.id, {})) != _clean(claim)
            or file_hash(path) != digest):
        raise ValueError('审批期间结论或证据已变化，请重新审核')
    if TIER_RANK[live.max_evidence_tier(claim)] < TIER_RANK[required_tier]:
        raise ValueError('审批期间证据等级已变化')
    return set_claim_status(live, args.id, args.status, reason, by=reviewer,
                            approval={'evidence': args.evidence, 'sha256': digest})


# --------------------------------------------------------------------------- #
# 影响分析
# --------------------------------------------------------------------------- #



# --------------------------------------------------------------------------- #
# 复核队列 / 下一步
# --------------------------------------------------------------------------- #


def claim_risk(reg: Registry, claim: dict) -> tuple[float, list[str]]:
    status_weight = {
        "needs_review": 60,
        "contested": 55,
        "unverified": 35,
        "conditional": 25,
        "supported": 6,
        "invalid": 0,
        "superseded": 0,
    }
    score = status_weight.get(claim.get("status"), 0)
    reasons: list[str] = [f"status={claim.get('status')}"]
    crit = CRIT_WEIGHT.get(claim.get("criticality"), 0)
    score += crit * 8
    if crit:
        reasons.append(f"criticality={claim.get('criticality')}")
    downstream = reg.downstream_claims(claim["id"])
    score += min(len(downstream), 8) * 2
    if downstream:
        reasons.append(f"下游结论 {len(downstream)} 条")
    open_issues = reg.open_issues_for_claim(claim["id"])
    score += len(open_issues) * 8
    if open_issues:
        reasons.append(f"未解决 issue {len(open_issues)} 个")
    reviewed = parse_date((claim.get("review") or {}).get("last_reviewed"))
    if reviewed:
        days = (date.today() - reviewed).days
        if days > 30:
            score += min(days, 365) / 30.0
            reasons.append(f"距上次复核 {days} 天")
    tier = reg.max_evidence_tier(claim)
    if TIER_RANK.get(tier, 0) <= 1:
        score += 8
        reasons.append(f"证据等级低（{tier}）")
    return score, reasons


def review_queue(reg: Registry, limit: int = 10) -> list[tuple[dict, float, list[str]]]:
    rows = []
    for claim in reg.claims.values():
        if claim.get("status") in ("invalid", "superseded"):
            continue
        score, reasons = claim_risk(reg, claim)
        rows.append((claim, score, reasons))
    rows.sort(key=lambda r: (-r[1], r[0]["id"]))
    return rows[:limit]


def next_actions(reg: Registry, limit: int = 5) -> dict:
    questions = [
        q
        for q in reg.questions.values()
        if q.get("status") in ("open", "in_progress", "blocked")
    ]
    impact_weight = {"high": 3, "medium": 2, "low": 1}
    cost_weight = {"low": 3, "medium": 2, "high": 1}
    questions.sort(
        key=lambda q: (
            q.get("priority", 99),
            -impact_weight.get(q.get("decision_impact"), 0),
            -cost_weight.get(q.get("cost"), 1),
            q["id"],
        )
    )
    critical_issues = [
        i
        for i in reg.issues.values()
        if i.get("severity") == "critical" and i.get("status") not in ("resolved", "wontfix")
    ]
    return {
        "questions": questions[:limit],
        "review": review_queue(reg, 3),
        "critical_issues": sorted(critical_issues, key=lambda i: i["id"]),
    }


# --------------------------------------------------------------------------- #
# 渲染（索引 / 上下文 / 知识文件）
# --------------------------------------------------------------------------- #

GENERATED_BANNER = (
    "<!-- 本文件由 `python research/tools/rs.py index` 自动生成；"
    "请改注册表而不是改这里。 -->"
)


def _claims_by_line(reg: Registry, statuses: set[str] | None = None) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for claim in reg.claims.values():
        if statuses is not None and claim.get("status") not in statuses:
            continue
        out[claim.get("line", "?")].append(claim)
    for line in out:
        out[line].sort(key=lambda c: c["id"])
    return out


def _baseline_rows(reg: Registry) -> list[list[str]]:
    rows = []
    for base in sorted(reg.baselines.values(), key=lambda b: (LINE_ORDER.index(b["line"]) if b.get("line") in LINE_ORDER else 9, b["id"])):
        if base.get("status") not in ("current", "frozen"):
            continue
        rows.append(
            [
                base["id"],
                base.get("line", ""),
                base.get("status", ""),
                truncate(base.get("name"), 36),
                base.get("frozen_at", ""),
            ]
        )
    return rows


def render_context(reg: Registry) -> str:
    """Bounded navigation, not abbreviated scientific claims (UTF-8 <= 3KB)."""
    lines = [GENERATED_BANNER, '# 科研上下文：定点查询导航', '',
             '## 引用硬规则',
             '这里只列导航，不含可引用科研结论。引用前必须 claim show 查看完整状态、条件、反证和限制。',
             'needs_review/invalid/superseded 不作当前事实；contested 必须同时呈现冲突。',
             'T0、集成模型数量和文件哈希不等于独立验证。',
             'L2关闭；L3一代归档。新实验先查重、冻结判据；改组件/协议前 impact。', '']

    def section(title, rows, budget, command):
        lines.append(f'## {title}（共{len(rows)}项）')
        used, shown = 0, 0
        for row in rows:
            size = len((row + '\n').encode('utf-8'))
            if used + size > budget:
                break
            lines.append(row)
            used += size
            shown += 1
        lines.append(f'列出{shown}项；完整查询：`{command}`。')
        lines.append('')

    claims = sorted(reg.claims.values(), key=lambda c: (-CRIT_WEIGHT.get(c.get('criticality'), 0), c['id']))
    warnings = [c for c in claims if c.get('status') not in ('supported', 'conditional')]
    usable = [c for c in claims if c.get('status') in ('supported', 'conditional')]
    section('待复核与受限引用', [f"- {c['id']} [{c.get('status')}]" for c in warnings], 300, 'rs claim list')
    section('有条件的结论入口', [f"- {c['id']} [{c.get('status')}]" for c in usable], 180, 'rs claim list')
    bases = [b for b in sorted(reg.baselines.values(), key=lambda b: b['id'])
             if b.get('status') in ('current', 'frozen')]
    section('当前与冻结基线', [f"- {b['id']} [{b.get('status')}]" for b in bases], 220,
            'research/RESEARCH_INDEX.md §二')
    issues = [i for i in reg.issues.values() if i.get('status') not in ('resolved', 'wontfix')]
    issues.sort(key=lambda i: ({'critical': 0, 'high': 1, 'medium': 2, 'low': 3}.get(i.get('severity'), 9), i['id']))
    section('未解决问题', [f"- {i['id']} [{i.get('severity')}/{i.get('status')}]" for i in issues], 180, 'rs issue list')
    questions = next_actions(reg, len(reg.questions))['questions']
    section('研究问题（标题仅供导航）',
            [f"- {q['id']} [{q.get('status')}] {truncate(q.get('question'), 35)}" for q in questions],
            420, 'rs question list / rs question show Q-ID')
    lines += ['阶段/任务以 `rs resume` 为准；本导航不代替恢复卡。',
              '来源覆盖和新鲜度见 `rs freshness`；全量证据索引：research/RESEARCH_INDEX.md。',
              '未显示的条目没有被判为无关；按问题定点展开，勿一次通读全仓。', '']
    result = '\n'.join(lines)
    if len(result.encode('utf-8')) > 3072:
        raise ValueError('科研导航超过3072字节预算；需调整分层展示，不得截断条件')
    return result


def render_index(reg: Registry) -> str:
    lines = [
        GENERATED_BANNER,
        "# 科研索引（AI Research OS）",
        "",
        f"> 生成：{today()} · 实验 {len(reg.experiments)} · 结论 {len(reg.claims)} · 问题 {len(reg.issues)} · 基线 {len(reg.baselines)} · 研究问题 {len(reg.questions)}",
        "> 入口：[`README.md`](README.md) · [`AGENTS.md`](AGENTS.md) · [`registry/SCHEMA.md`](registry/SCHEMA.md) · [`context/RESEARCH_CONTEXT.md`](context/RESEARCH_CONTEXT.md)",
        "",
        "## 一、按线看板",
        "",
    ]
    for line in LINE_ORDER:
        claims = _claims_by_line(reg)[line]
        if not claims:
            continue
        counts = Counter(c.get("status") for c in claims)
        lines.append(f"### {line}（{len(claims)} 条结论）")
        lines.append("")
        lines.append(
            "状态：" + " · ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        )
        lines.append("")
        rows = []
        for claim in claims:
            statement = truncate(claim.get("statement"), 70)
            if claim.get("status") in ("invalid", "superseded"):
                statement = f"历史表述（禁止引用） · {statement}"
            rows.append(
                [
                    claim["id"],
                    statement,
                    claim.get("status"),
                    claim.get("level"),
                    claim.get("criticality"),
                    (
                        reg.max_evidence_tier(claim)
                        if ((claim.get("evidence") or {}).get("experiments"))
                        else "文档"
                    ),
                    ", ".join(claim.get("related_issues") or []) or "—",
                ]
            )
        lines.append(md_table(["ID", "结论", "状态", "层级", "影响", "证据", "issue"], rows))
        lines.append("")
    lines += ["## 二、当前/冻结基线", ""]
    rows = _baseline_rows(reg)
    lines.append(md_table(["基线", "线", "状态", "名称", "冻结日"], rows) if rows else "（尚未登记）")
    lines += ["", "## 三、开放研究问题（按优先级）", ""]
    questions = next_actions(reg, 12)["questions"]
    if questions:
        rows = [
            [
                q["id"],
                q.get("line"),
                truncate(q.get("question"), 80),
                q.get("decision_impact"),
                q.get("cost"),
                q.get("priority"),
                q.get("status"),
            ]
            for q in questions
        ]
        lines.append(md_table(["ID", "线", "问题", "影响", "成本", "优先级", "状态"], rows))
    else:
        lines.append("（无）")
    lines += ["", "## 四、未解决的关键问题登记", ""]
    open_issues = [i for i in reg.issues.values() if i.get("status") not in ("resolved", "wontfix")]
    open_issues.sort(key=lambda i: ({"critical": 0, "high": 1, "medium": 2, "low": 3}.get(i.get("severity"), 9), i["id"]))
    if open_issues:
        rows = [
            [
                i["id"],
                i.get("severity"),
                i.get("status"),
                truncate(i.get("title"), 80),
                ", ".join(i.get("affected_claims") or []) or "—",
            ]
            for i in open_issues
        ]
        lines.append(md_table(["ID", "严重度", "状态", "问题", "影响结论"], rows))
    else:
        lines.append("（无未解决问题）")
    lines += ["", "## 五、复核队列（Top 10）", ""]
    queue = review_queue(reg, 10)
    if queue:
        rows = [
            [claim["id"], claim.get("status"), claim.get("criticality"), truncate("；".join(reasons), 80)]
            for claim, _score, reasons in queue
        ]
        lines.append(md_table(["ID", "状态", "影响", "为什么值得复核"], rows))
    else:
        lines.append("（无）")
    lines += ["", "## 六、禁止引用清单", ""]
    blocked = [
        c for c in reg.claims.values() if c.get("status") in ("invalid", "superseded")
    ]
    if blocked:
        rows = []
        for claim in sorted(blocked, key=lambda row: row["id"]):
            limitations = reference_items(claim.get("limitations"))
            reason = truncate(limitations[0], 140) if limitations else f"运行 `rs claim show {claim['id']}` 核对记录"
            rows.append([claim["id"], claim.get("status"), reason])
        lines.append(md_table(["ID", "状态", "引用限制"], rows))
        lines.append("")
        lines.append("旧实验数字黑名单另见 `project/linglai/docs/RETRACTED_RESULTS.md`。")
    else:
        lines.append("（无）")
    lines += ["", "## 七、下一步行动（rs next）", ""]
    actions = next_actions(reg, 5)
    for number, q in enumerate(actions["questions"], 1):
        lines.append(
            f"{number}. **{q['id']}** {truncate(q.get('question'), 120)}"
            f"（影响 {q.get('decision_impact')} / 成本 {q.get('cost')}）"
        )
    if actions["critical_issues"]:
        lines.append("")
        lines.append("阻断项：")
        for issue in actions["critical_issues"]:
            lines.append(f"- {issue['id']} {issue.get('title')}")
    lines += ["", "## 八、使用入口", ""]
    lines += [
        "- 新 session 先读：`research/AGENTS.md` → `research/context/RESEARCH_CONTEXT.md` → 本文件。",
        "- 查历史实验：`rs search \"关键词\"`；查结论可信度：`rs claim show CLAIM-XXX`。",
        "- 组件升级前：`rs impact COMP-XXX`；决定研究什么：`rs next`。",
        "",
    ]
    lines += [
        "## 九、实验目录",
        "",
        "按研究线浏览实验标题和目的。定点核验时用 `rs exp show <ID>` 查看设计、产物和证据边界。",
        "历史缺证编号见 [P8 历史实验终审目录](validation/P8_FINAL_ACCEPTANCE_20261116.md)。",
        "",
    ]
    for line in LINE_ORDER:
        experiments = sorted((item for item in reg.experiments.values() if item.get("line") == line),
                             key=lambda item: item["id"])
        if experiments:
            lines.extend([f"### {line}（{len(experiments)} 条实验）", ""])
            lines.append(md_table(
                ["编号", "标题", "研究目的", "状态", "验证"],
                [[item["id"], truncate(item.get("title"), 100), truncate(item.get("hypothesis"), 120),
                  item.get("status"), item.get("verification_tier")] for item in experiments],
            ))
            lines.append("")
    return "\n".join(lines)


def render_active_findings(reg: Registry) -> str:
    lines = [
        GENERATED_BANNER,
        "# 当前有效发现（active findings）",
        "",
        f"> 生成：{today()}。仅列 `supported` / `conditional`；状态与边界以注册表为准。",
        "",
    ]
    for line in LINE_ORDER:
        claims = _claims_by_line(reg, {"supported", "conditional"}).get(line)
        if not claims:
            continue
        lines.append(f"## {line}")
        lines.append("")
        for claim in claims:
            lines.append(f"### {claim['id']} [{claim.get('status')}]")
            lines.append("")
            lines.append(claim.get("statement", ""))
            lines.append("")
            if claim.get("conditions"):
                lines.append("成立条件：")
                for cond in claim["conditions"]:
                    lines.append(f"- {cond}")
                lines.append("")
            if claim.get("evidence"):
                evidence = claim["evidence"]
                lines.append(
                    "证据："
                    + "；".join(
                        [
                            f"实验 {', '.join(evidence.get('experiments') or [])}",
                            f"组件 {', '.join(evidence.get('components') or [])}",
                            f"文档 {', '.join(evidence.get('documents') or [])}",
                        ]
                    )
                )
                lines.append("")
            if claim.get("limitations"):
                lines.append("限制：")
                for lim in claim["limitations"]:
                    lines.append(f"- {lim}")
                lines.append("")
    return "\n".join(lines)


def render_rejected(reg: Registry) -> str:
    lines = [
        GENERATED_BANNER,
        "# 被否证 / 撤回的结论（rejected hypotheses）",
        "",
        "> 失败实验有研究价值；但不得再作为有效证据引用。",
        "",
    ]
    invalid = [c for c in reg.claims.values() if c.get("status") in ("invalid", "superseded")]
    for claim in sorted(invalid, key=lambda c: c["id"]):
        lines.append(f"## {claim['id']} [{claim.get('status')}]")
        lines.append("")
        lines.append(claim.get("statement", ""))
        lines.append("")
        if claim.get("counter_evidence"):
            lines.append(f"反证：{claim['counter_evidence']}")
            lines.append("")
        if claim.get("related_issues"):
            lines.append(f"关联问题：{', '.join(claim['related_issues'])}")
            lines.append("")
    abandoned = [q for q in reg.questions.values() if q.get("status") == "abandoned"]
    if abandoned:
        lines += ["## 已放弃的研究问题", ""]
        for q in sorted(abandoned, key=lambda x: x["id"]):
            lines.append(f"- **{q['id']}** {q.get('question')}")
            if q.get("notes"):
                lines.append(f"  - {q['notes']}")
    lines += ["", "旧数字黑名单：`project/linglai/docs/RETRACTED_RESULTS.md`。", ""]
    return "\n".join(lines)


def render_questions_doc(reg: Registry) -> str:
    lines = [
        GENERATED_BANNER,
        "# 研究问题登记（research questions）",
        "",
        f"> 生成：{today()}。排序：优先级 → 决策影响 → 成本。",
        "",
    ]
    for status in ["open", "in_progress", "blocked", "answered", "abandoned"]:
        items = [q for q in reg.questions.values() if q.get("status") == status]
        if not items:
            continue
        items.sort(key=lambda q: (q.get("priority", 99), q["id"]))
        lines.append(f"## {status}（{len(items)}）")
        lines.append("")
        for q in items:
            lines.append(f"### {q['id']} {q.get('question')}")
            lines.append("")
            lines.append(
                f"- 线：{q.get('line')} · 影响：{q.get('decision_impact')} · 成本：{q.get('cost')} · 优先级：{q.get('priority')}"
            )
            if q.get("why_now"):
                lines.append(f"- 为什么现在问：{q['why_now']}")
            if q.get("evidence_gaps"):
                lines.append(f"- 证据缺口：{'；'.join(q['evidence_gaps'])}")
            if q.get("blocked_by_claims"):
                lines.append(f"- 被这些结论阻断：{', '.join(q['blocked_by_claims'])}")
            if q.get("candidate_experiments"):
                lines.append(f"- 候选实验/资源：{'；'.join(str(x) for x in q['candidate_experiments'])}")
            if q.get("answered_by_claims"):
                lines.append(f"- 回答它的结论：{', '.join(q['answered_by_claims'])}")
            lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 命令实现
# --------------------------------------------------------------------------- #


def _emit(args, payload: Any) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(payload)


def cmd_validate(reg: Registry, args) -> int:
    findings = reg.validate()
    errors = [f for f in findings if f["level"] == "error"]
    warnings = [f for f in findings if f["level"] == "warning"]
    infos = [f for f in findings if f["level"] == "info"]
    if args.json:
        _emit(
            args,
            {
                "errors": errors,
                "warnings": warnings,
                "info": infos,
                "counts": _counts(reg),
            },
        )
    else:
        print(f"注册表：{reg.base}")
        print(f"条目：{_counts(reg)}")
        for level, items in (("ERROR", errors), ("WARN", warnings), ("INFO", infos)):
            if not items:
                continue
            print(f"\n[{level}] {len(items)} 条")
            for finding in items:
                print(f"  [{finding['code']}] {finding['message']}")
        if not errors and not warnings:
            print(
                "\n✅ 注册表校验通过（无错误、无警告；INFO 为证据强度提示，不阻断）"
            )
        elif not errors:
            print(f"\n⚠️ 校验通过（{len(warnings)} 条警告）")
        else:
            print(f"\n❌ 校验失败（{len(errors)} 条错误）")
    if errors:
        return 1
    if args.strict and warnings:
        return 1
    return 0


def _counts(reg: Registry) -> dict[str, int]:
    return {
        "experiments": len(reg.experiments),
        "claims": len(reg.claims),
        "issues": len(reg.issues),
        "components": len(reg.components),
        "baselines": len(reg.baselines),
        "questions": len(reg.questions),
    }


def cmd_status(reg: Registry, args) -> int:
    counts = _counts(reg)
    claims = list(reg.claims.values())
    if args.line:
        claims = [c for c in claims if c.get("line") == args.line]
    status_counts = Counter(c.get("status") for c in claims)
    payload = {
        "counts": counts,
        "claim_status": dict(status_counts),
        "open_issues": len([i for i in reg.issues.values() if i.get("status") not in ("resolved", "wontfix")]),
        "open_questions": len([q for q in reg.questions.values() if q.get("status") in ("open", "in_progress", "blocked")]),
        "current_baselines": [b["id"] for b in reg.baselines.values() if b.get("status") == "current"],
    }
    if args.json:
        _emit(args, payload)
        return 0
    print("== 科研注册表看板 ==")
    print(f"实验 {counts['experiments']} · 结论 {counts['claims']} · 问题 {counts['issues']} · 组件 {counts['components']} · 基线 {counts['baselines']} · 研究问题 {counts['questions']}")
    print("结论状态：" + " · ".join(f"{k} {v}" for k, v in sorted(status_counts.items())))
    print(f"未解决问题：{payload['open_issues']} · 开放研究问题：{payload['open_questions']}")
    print("当前基线：" + (", ".join(payload["current_baselines"]) or "（未登记）"))
    if not args.json:
        queue = review_queue(reg, 5)
        if queue:
            print("\n最值得复核：")
            for claim, score, reasons in queue:
                print(f"  {claim['id']} [{claim.get('status')}] {truncate(claim.get('statement'), 60)}")
                print(f"    score={score:.1f} 理由：{'；'.join(reasons)}")
    return 0


def cmd_brief(reg: Registry, args) -> int:
    counts = _counts(reg)
    print("== 科研简报 ==")
    print(f"实验 {counts['experiments']} · 结论 {counts['claims']} · 问题 {counts['issues']} · 基线 {counts['baselines']} · 研究问题 {counts['questions']}")
    print("\n当前科学基线：")
    current = [b for b in reg.baselines.values() if b.get("status") == "current"]
    if current:
        for base in current:
            print(f"  - {base['id']} [{base.get('line')}] {base.get('name')}")
    else:
        print("  （未登记）")
    actions = next_actions(reg, 3)
    print("\n现在最值得研究：")
    for q in actions["questions"]:
        print(f"  - {q['id']}（{q.get('decision_impact')}/{q.get('cost')}，优先级 {q.get('priority')}）{truncate(q.get('question'), 100)}")
    print("\n最值得复核：")
    queue = review_queue(reg, 3)
    if queue:
        for claim, _score, reasons in queue:
            print(f"  - {claim['id']} [{claim.get('status')}] {truncate(claim.get('statement'), 80)}")
    else:
        print("  （无）")
    if actions["critical_issues"]:
        print("\n未解决 critical 问题：")
        for issue in actions["critical_issues"]:
            print(f"  - {issue['id']} {issue.get('title')}")
    print("\n完整上下文：research/context/RESEARCH_CONTEXT.md")
    return 0


def claim_actor(args) -> str:
    return (args.by or os.environ.get("RS_ACTOR") or "").strip() or "unknown"


CLAIM_PATCH_EXAMPLE = '{"add":{"counter_evidence":{"experiments":["EXP-002"]}}}'


def write_claim_record(reg: Registry, args) -> int:
    from run_lifecycle import registration_lock

    try:
        payload = json.load(sys.stdin) if args.file == "-" else json.loads(Path(args.file).read_bytes())
        if not isinstance(payload, dict) or not args.reason.strip():
            raise ValueError("须提供 JSON 对象和补录理由")
        with registration_lock(reg.root):
            current = Registry(reg.root).load()
            if current.parse_errors or current.duplicates:
                raise ValueError("注册表存在解析错误或重复 ID")
            actor = claim_actor(args)
            if args.action == "add":
                claim = payload.get("claim") if payload.get("kind") == "claim_draft" else payload
                if not isinstance(claim, dict) or any(key.startswith("_") for key in claim):
                    raise ValueError("须提供有效的结论对象")
                line = claim.get("line")
                if not isinstance(line, str) or line not in LINES:
                    raise ValueError("line 须是已登记的研究线")
                ident = claim.get("id")
                if ident is None:
                    prefix = f"CLAIM-{line}-"
                    numbers = [int(cid[len(prefix):]) for cid in current.claims
                               if cid.startswith(prefix) and re.fullmatch(r"[0-9]{3}", cid[len(prefix):])]
                    next_number = max(numbers, default=0) + 1
                    if next_number > 999:
                        raise ValueError(f"{line} 研究线的三位结论编号已用尽")
                    ident = claim["id"] = f"{prefix}{next_number:03d}"
                if not isinstance(ident, str) or not re.fullmatch(r"CLAIM-[A-Z0-9]+-[0-9]{3}", ident):
                    raise ValueError("须提供未使用的 CLAIM-ID")
                if ident in current.claims or claim.get("status", "unverified") != "unverified" or claim.get("history"):
                    raise ValueError("新结论须使用未占用 ID、unverified 状态及空白历史")
                if not isinstance(claim.get("statement"), str) or not claim["statement"].strip():
                    raise ValueError("statement 须填写非空结论正文")
                if not isinstance(claim.get("scope"), dict) or not claim["scope"].get("mode"):
                    raise ValueError("scope 须提供结论的 mode")
                for key in ("conditions", "limitations"):
                    values = claim.get(key)
                    if not isinstance(values, list) or not values or any(
                        not isinstance(value, str) or not value.strip() for value in values
                    ):
                        raise ValueError(f"{key} 须填写非空文本列表")
                review = claim.get("review") or {}
                if not isinstance(review, dict):
                    raise ValueError("review 须为对象")
                shard = {"DATA": "data_infra", "INFRA": "data_infra", "METHOD": "data_infra"}.get(line, line.lower())
                claim.update(status="unverified", created_at=today(), updated_at=today(), history=[],
                             review={**review, "last_reviewed": today(), "reviewed_by": actor},
                             _file=f"{REGISTRY_DIR}/claims/{shard}.yaml", _entity="claim")
                current.claims[ident] = claim
                change = {"change": "new unverified claim"}
            else:
                ident = args.id
                claim = current.claims.get(ident)
                if claim is None:
                    raise ValueError(f"找不到结论 {ident}")
                if claim["status"] in ("supported", "conditional"):
                    raise ValueError("当前结论可引用。请先按复核流程记录复核原因并暂停引用。")
                previous_claim = deepcopy(_clean(claim))
                if not payload or payload.keys() - {"add", "remove"}:
                    raise ValueError(f"补录使用 add/remove 证据对象。示例 {CLAIM_PATCH_EXAMPLE}")
                for operation, sections in payload.items():
                    if not isinstance(sections, dict) or not sections or sections.keys() - {"evidence", "counter_evidence"}:
                        raise ValueError(f"只允许补录 evidence 或 counter_evidence。示例 {CLAIM_PATCH_EXAMPLE}")
                    for section, fields in sections.items():
                        allowed = {"experiments", "documents"} if section == "counter_evidence" else {
                            "experiments", "documents", "artifacts", "components"}
                        if not isinstance(fields, dict) or not fields or fields.keys() - allowed:
                            raise ValueError(f"{section} 含不支持的证据字段")
                        target = claim.setdefault(section, {})
                        for key, values in fields.items():
                            if not isinstance(values, list) or not values or any(
                                not isinstance(value, str) or not value.strip() for value in values
                            ):
                                raise ValueError(f"{section}.{key} 须是非空引用列表")
                            previous = reference_items(target.get(key))
                            target[key] = (list(dict.fromkeys([*previous, *values])) if operation == "add"
                                           else [value for value in previous if value not in values])
                if _clean(claim) == previous_claim:
                    print(f"{ident} 的证据已处于请求的状态")
                    return 0
                claim["updated_at"] = today()
                change = {"change": "evidence patch", "patch": payload}
            for section in ("evidence", "counter_evidence"):
                evidence = claim.get(section) or {}
                if not isinstance(evidence, dict):
                    raise ValueError(f"{section} 须是对象")
                for field in ("documents", "artifacts"):
                    for source in reference_items(evidence.get(field)):
                        if not (current.root / source).is_file():
                            raise ValueError(f"{section}.{field} 引用的文件不存在 {source}")
            claim.setdefault("history", []).append({"date": today(), "by": actor,
                                                    "reason": args.reason, **change})
            blockers = [row["message"] for row in current.validate()
                        if row["level"] in ("error", "warning") and row["ref"] == ident]
            if blockers:
                raise ValueError("\n".join(blockers))
            save_claims(current, claim["_file"])
    except (ValueError, OSError, TypeError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        _emit(args, {"id": ident, "status": claim["status"], "path": claim["_file"]})
    else:
        print(f"{ident} 已登记 [{claim['status']}]")
    return 0


def cmd_claim(reg: Registry, args) -> int:
    if args.action in ("add", "patch"):
        return write_claim_record(reg, args)
    if args.action == 'approve':
        try:
            blockers = approve_claim(reg, args)
        except (OSError, ValueError, EOFError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if blockers:
            print('\n'.join(item['message'] for item in blockers), file=sys.stderr)
            return 1
        print(f'{args.id}: {args.status}，审阅记录已保存')
        return 0
    if args.action == "draft":
        from claim_draft import build_draft

        if reg.parse_errors or reg.duplicates or reg.sample_parse_errors:
            print("注册表存在解析错误或重复 ID，请先运行 rs validate --strict。", file=sys.stderr)
            return 1
        try:
            draft = build_draft(reg, args.experiment_id)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        if args.json:
            _emit(args, draft)
        else:
            print(yaml.safe_dump(draft, allow_unicode=True, sort_keys=False).rstrip())
        return 0
    if args.action == "list":
        claims = sorted(reg.claims.values(), key=lambda c: c["id"])
        if args.status:
            claims = [c for c in claims if c.get("status") == args.status]
        if args.line:
            claims = [c for c in claims if c.get("line") == args.line]
        if args.json:
            _emit(args, [_clean(c) for c in claims])
        else:
            rows = [
                [c["id"], c.get("line"), c.get("status"), c.get("level"), c.get("criticality"), truncate(c.get("statement"), 70)]
                for c in claims
            ]
            print(text_table(["ID", "线", "状态", "层级", "影响", "结论"], rows) if rows else "（无）")
        return 0
    if args.action == "show":
        claim = reg.claims.get(args.id)
        if not claim:
            print(f"找不到结论：{args.id}", file=sys.stderr)
            return 1
        if args.json:
            _emit(args, _clean(claim))
            return 0
        print(f"{claim['id']}  [{claim.get('status')}]  {STATUS_LABEL.get(claim.get('status'), '')}")
        print(f"线：{claim.get('line')} · 层级：{claim.get('level')} · 影响：{claim.get('criticality')}")
        print(f"\n结论：{claim.get('statement')}")
        print("\n成立条件：")
        for cond in claim.get("conditions") or ["（未注明）"]:
            print(f"  - {cond}")
        evidence = claim.get("evidence") or {}
        tier = reg.max_evidence_tier(claim)
        tier_label = f"最高 {tier}" if evidence.get("experiments") else "文档级"
        print(f"\n支持证据（{tier_label}）：")
        for exp_id in evidence.get("experiments") or []:
            exp = reg.experiments.get(exp_id) or {}
            print(f"  - {exp_id} [{exp.get('verification_tier')}] {truncate(exp.get('title'), 60)}")
            print(f"      {', '.join(exp.get('source_docs') or []) or '（无文档）'}")
        for doc in evidence.get("documents") or []:
            print(f"  - 文档：{doc}")
        for artifact in evidence.get("artifacts") or []:
            print(f"  - 产物：{artifact}")
        counter = claim.get("counter_evidence") or {}
        if any(counter.get(k) for k in ("experiments", "documents", "notes")):
            print("\n反证/冲突：")
            print(f"  {counter}")
        print("\n不能据此推出（限制）：")
        for lim in claim.get("limitations") or ["（未注明）"]:
            print(f"  - {lim}")
        if claim.get("depends_on_claims"):
            print(f"\n上游结论：{', '.join(claim['depends_on_claims'])}")
            downstream = reg.downstream_claims(claim["id"])
            if downstream:
                print(f"下游结论：{', '.join(downstream)}")
        if claim.get("related_issues"):
            print("\n关联问题：")
            for issue_id in claim["related_issues"]:
                issue = reg.issues.get(issue_id) or {}
                print(f"  - {issue_id} [{issue.get('severity')}/{issue.get('status')}] {issue.get('title')}")
        review = claim.get("review") or {}
        print(f"\n复核：{review.get('last_reviewed')} by {review.get('reviewed_by')}；下一步：{review.get('next_action') or '—'}")
        print(f"\n引用建议：{STATUS_LABEL.get(claim.get('status'), '')}")
        if claim.get("history"):
            print("\n状态历史：")
            for entry in claim["history"]:
                print(f"  - {entry.get('date')} {entry.get('change')}（{entry.get('reason')}）")
        return 0
    if args.action == "set-status":
        if args.status not in CLAIM_STATUS:
            print(f"非法状态：{args.status}；可选：{', '.join(sorted(CLAIM_STATUS))}", file=sys.stderr)
            return 1
        try:
            from run_lifecycle import registration_lock

            actor = claim_actor(args)
            with registration_lock(reg.root):
                current = Registry(reg.root).load()
                if current.parse_errors or current.duplicates:
                    raise ValueError("注册表存在解析错误或重复 ID")
                blockers = set_claim_status(current, args.id, args.status, args.reason, args.issue, by=actor,
                                            command="rs claim set-status")
        except KeyError:
            print(f"找不到结论：{args.id}", file=sys.stderr)
            return 1
        except (ValueError, OSError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if blockers:
            print(f"❌ 状态变更被拒绝（会破坏注册表不变式）：", file=sys.stderr)
            for finding in blockers:
                print(f"  - {finding['message']}", file=sys.stderr)
            return 1
        print(f"✅ {args.id}: {args.status} 已写入（reason: {args.reason}）")
        return 0
    return 2


def cmd_exp(reg: Registry, args) -> int:
    if args.action == 'questions':
        experiment = reg.experiments.get(args.id)
        if experiment is None:
            print(f'找不到实验：{args.id}', file=sys.stderr)
            return 1
        links = []
        for ident, question in sorted(reg.questions.items()):
            declared = link_declarations(question, experiment)
            if declared:
                links.append({'id': ident, 'declared_by': declared, 'status': question.get('status')})
        _emit_registered_links(args, links)
        return 0
    if args.action == "list":
        exps = sorted(reg.experiments.values(), key=lambda e: e["id"])
        if args.status:
            exps = [e for e in exps if e.get("status") == args.status]
        if args.line:
            exps = [e for e in exps if e.get("line") == args.line]
        if args.result_type:
            exps = [e for e in exps if e.get("result_type") == args.result_type]
        if args.json:
            _emit(args, [_clean(e) for e in exps])
        else:
            rows = [
                [e["id"], e.get("line"), e.get("status"), e.get("verification_tier"), e.get("date"), truncate(e.get("title"), 60)]
                for e in exps
            ]
            print(text_table(["ID", "线", "状态", "验证", "日期", "实验"], rows) if rows else "（无）")
        return 0
    if args.action == "show":
        exp = reg.experiments.get(args.id)
        if not exp:
            print(f"找不到实验：{args.id}", file=sys.stderr)
            return 1
        links = reg.experiment_claim_links(exp["id"])
        if args.json:
            _emit(args, {**_clean(exp), "related_claims": links})
            return 0
        print(f"{exp['id']}  [{exp.get('status')}]  {exp.get('title')}")
        print(f"线：{exp.get('line')} · 模式：{exp.get('mode')} · 验证：{exp.get('verification_tier')} · 日期：{exp.get('date')}")
        verification = exp.get("verification") or {}
        if exp.get("date_basis"):
            print(f"日期性质：{exp['date_basis']}")
        if "execution_date" in verification:
            print(f"执行日期：{verification['execution_date'] or '未知'}")
        if verification.get("audit_verdict"):
            print(f"审计裁决：{verification['audit_verdict']}")
        print(f"\n假设：{exp.get('hypothesis')}")
        print(f"设计：{exp.get('design')}")
        metrics = exp.get("metrics") or {}
        if metrics:
            print(f"\n指标：{metrics.get('summary')}")
            if metrics.get("values"):
                print(json.dumps(metrics["values"], ensure_ascii=False, indent=2))
        artifacts = reference_items(exp.get("artifacts"))
        if metrics.get("artifact"):
            artifacts = list(dict.fromkeys([*artifacts, metrics["artifact"]]))
        if artifacts:
            print("产物：")
            for path in artifacts:
                print(f"  - {path}")
        if exp.get("result"):
            print(f"\n结果事实：{exp['result']}")
        print(f"\n验证说明：{(exp.get('verification') or {}).get('notes') or '—'}")
        components = reference_items(exp.get("components"))
        print(f"已登记组件：{', '.join(components) if components else '未登记'}")
        print(f"结果类型：{exp.get('result_type') or '未登记'}")
        if exp.get("protocols"):
            print(f"协议：{', '.join(exp['protocols'])}")
        if exp.get("datasets"):
            print(f"数据快照：{', '.join(str(x) for x in exp['datasets'])}")
        if exp.get("replay"):
            print(f"复现：{exp['replay']}")
        if links:
            print("关联结论及状态")
            labels = {"evidence": "支持证据", "counter_evidence": "反证", "experiment_declared": "实验侧声明待核"}
            for link in links:
                caution = "⚠ " if link["status"] not in ("supported", "conditional") else ""
                print(f"  {caution}{link['id']} [{link['status']}] · {'、'.join(labels[r] for r in link['relations'])}")
        if exp.get("source_docs"):
            print("文档：")
            for doc in exp["source_docs"]:
                print(f"  - {doc}")
        return 0
    if args.action == "add":
        if args.remove and not args.patch:
            print("--remove 须与 --patch 一起使用", file=sys.stderr)
            return 1
        if args.file == "-":
            record = json.load(sys.stdin)
        else:
            record = json.loads(Path(args.file).read_text(encoding="utf-8"))
        if args.patch:
            return append_experiment_metadata(reg, args.patch, record, args)
        if not isinstance(record, dict) or 'lifecycle' in record or 'metadata_history' in record:
            print('实验须为对象。带运行身份的记录请用 rs register。', file=sys.stderr)
            return 1
        if not record.get("id"):
            record["id"] = _next_auto_exp_id(reg)
        if record["id"] in reg.experiments:
            print(f"实验已存在：{record['id']}（实验注册只追加，不覆盖）", file=sys.stderr)
            return 1
        record.setdefault("recorded_at", today())
        record.setdefault("recorded_by", "ai-extraction")
        return persist_experiment(reg, record, args)
    return 2


def cmd_issue(reg: Registry, args) -> int:
    if args.action == "list":
        issues = sorted(reg.issues.values(), key=lambda i: i["id"])
        if args.status:
            issues = [i for i in issues if i.get("status") == args.status]
        if args.json:
            _emit(args, [_clean(i) for i in issues])
        else:
            rows = [
                [i["id"], i.get("severity"), i.get("status"), i.get("type"), truncate(i.get("title"), 70)]
                for i in issues
            ]
            print(text_table(["ID", "严重度", "状态", "类型", "问题"], rows) if rows else "（无）")
        return 0
    if args.action == "show":
        issue = reg.issues.get(args.id)
        if not issue:
            print(f"找不到问题：{args.id}", file=sys.stderr)
            return 1
        if args.json:
            _emit(args, _clean(issue))
            return 0
        print(f"{issue['id']} [{issue.get('severity')}/{issue.get('status')}] {issue.get('title')}")
        print(f"类型：{issue.get('type')} · 发现日期：{issue.get('discovered_at')} · 要求动作：{issue.get('required_action')}")
        print(f"\n{issue.get('description')}")
        if issue.get("affected_experiments"):
            print(f"\n受影响实验：{', '.join(issue['affected_experiments'])}")
        if issue.get("affected_claims"):
            print(f"受影响结论：{', '.join(issue['affected_claims'])}")
        if issue.get("affected_components"):
            print(f"受影响组件：{', '.join(issue['affected_components'])}")
        if issue.get("resolution"):
            print(f"\n处置：{issue['resolution']}")
        if issue.get("evidence"):
            print("证据：")
            for doc in issue["evidence"]:
                print(f"  - {doc}")
        return 0
    return 2


def _emit_registered_links(args, links):
    payload = {'id': args.id, 'coverage': 'registered_only', 'links': links}
    if args.json:
        _emit(args, payload)
    else:
        print(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False).rstrip())


def cmd_question(reg: Registry, args) -> int:
    """Read the complete question record, including knowns and remaining gaps."""
    if args.action == 'packet':
        from evidence_packet import build_packet, render_packet

        try:
            packet = build_packet(reg, args.id, check_freshness(reg.root), section=args.section)
        except KeyError:
            print(f'找不到研究问题：{args.id}', file=sys.stderr)
            return 1
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _emit(args, packet)
        else:
            print(render_packet(packet))
        return 0 if packet['freshness']['usable'] else 2
    if args.action in ('show', 'links'):
        question = reg.questions.get(args.id)
        if question is None:
            print(f'找不到研究问题：{args.id}', file=sys.stderr)
            return 1
        if args.action == 'links':
            _emit_registered_links(args, question_experiment_links(question, reg.experiments))
        elif args.json:
            _emit(args, _clean(question))
        else:
            print(yaml.safe_dump(_clean(question), allow_unicode=True, sort_keys=False).rstrip())
        return 0
    questions = sorted(reg.questions.values(), key=lambda q: (q.get('priority', 99), q['id']))
    if args.status:
        questions = [q for q in questions if q.get('status') == args.status]
    if args.line:
        questions = [q for q in questions if q.get('line') == args.line]
    if args.json:
        _emit(args, [_clean(q) for q in questions])
    else:
        rows = [[q['id'], q.get('status'), q.get('priority'), q.get('question')] for q in questions]
        print(text_table(['ID', '状态', '优先级', '研究问题'], rows) if rows else '（无）')
    return 0


def cmd_sample(reg: Registry, args) -> int:
    errors = []
    reg._validate_samples(lambda level, code, message, *_: errors.append(message))
    if errors:
        for message in errors:
            print(message, file=sys.stderr)
        return 1
    if args.action == 'claim':
        claim = reg.claims.get(args.id)
        if claim is None:
            print(f'找不到结论：{args.id}', file=sys.stderr)
            return 1
        payload = samples_for_claim(reg.samples, claim, reg.experiments)
        payload['claim_status'] = claim.get('status')
        if payload['coverage'] == 'unknown':
            claim_count = sum(bool(reference_items(row.get('sample_ids'))) for row in reg.claims.values())
            experiment_count = sum(bool(reference_items(row.get('sample_ids'))) for row in reg.experiments.values())
            payload['guidance'] = (
                f"当前登记 sample_ids 的结论有 {claim_count}/{len(reg.claims)} 条，"
                f"实验有 {experiment_count}/{len(reg.experiments)} 条。此结论暂无可追溯的样本关联。"
                "若已知实验起止日期，可用 rs sample check --start YYYY-MM-DD --end YYYY-MM-DD --precision day 核对复用风险。"
            )
    elif args.action == 'list':
        payload = {'coverage': 'registered_only', 'samples': [reg.samples[ident] for ident in sorted(reg.samples)]}
    else:
        try:
            payload = check_sample_window(reg.samples, {'start': args.start, 'end': args.end, 'precision': args.precision})
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if args.json:
        _emit(args, payload)
    else:
        print(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False).rstrip())
    return 0


def cmd_impact(reg: Registry, args) -> int:
    try:
        result = compute_impact(reg, args.targets, args.issue, parse_versions(args.at_version))
    except KeyError as exc:
        print(f"未知目标：{exc.args[0]}（需要 COMP-*/EXP-*/CLAIM-*/BASE-*）", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    code = 0
    if args.apply:
        # Never write through an invalid registry; graph queries remain useful
        # for diagnosis. Match the documented direct-evidence-only contract.
        blockers = [f for f in reg.validate() if f['level'] == 'error']
        application = {"applied": [], "skipped_downstream": [], "skipped_protocol_only": [], "errors": blockers}
        result['application'] = application
        if blockers:
            code = 1
        else:
            for proposal in result["proposals"]:
                if not proposal['direct']:
                    application['skipped_downstream'].append(proposal['claim'])
                    continue
                if not proposal['apply_eligible']:
                    application['skipped_protocol_only'].append(proposal['claim'])
                    continue
                path = next(p for p in result['reasons'][proposal['claim']]
                            if (not p['relations'] or p['relations'][-1] != 'depends_on_claims')
                            and p['linkage'] != 'protocol_reference')
                reason = (f"影响分析：{' -> '.join(path['nodes'])}；"
                          f"版本约束={result['version_constraints'] or '未限定'}；"
                          "依赖候选需核对变更、运行版本和条件，不表示结果已作废")
                errors = set_claim_status(reg, proposal['claim'], 'needs_review', reason, args.issue, by='ai-audit')
                if errors:
                    application['errors'].extend(errors)
                    code = 1
                else:
                    application['applied'].append(proposal['claim'])
    if args.json:
        _emit(args, result)
    else:
        print(impact_text(reg, result))
        if args.apply:
            a = result['application']
            print(f"\n已标记 {len(a['applied'])} 条直接关联结论；下游未写入 {len(a['skipped_downstream'])} 条；"
                  f"仅协议引用未写入 {len(a['skipped_protocol_only'])} 条；错误 {len(a['errors'])} 个。")
            for error in a['errors']:
                print(error['message'], file=sys.stderr)
    return code


def cmd_review_queue(reg: Registry, args) -> int:
    queue = review_queue(reg, args.limit)
    if args.json:
        _emit(args, [{"claim": c["id"], "status": c.get("status"), "score": round(s, 2), "reasons": r} for c, s, r in queue])
        return 0
    if not queue:
        print("（没有需要复核的结论）")
        return 0
    print("== 复核队列（按风险排序） ==\n")
    for claim, score, reasons in queue:
        print(f"{claim['id']} [{claim.get('status')}] score={score:.1f}")
        print(f"  {truncate(claim.get('statement'), 100)}")
        print(f"  理由：{'；'.join(reasons)}")
        print(f"  下一步：{(claim.get('review') or {}).get('next_action') or '需指定复核动作'}\n")
    return 0


def cmd_next(reg: Registry, args) -> int:
    actions = next_actions(reg, args.limit)
    if args.json:
        _emit(
            args,
            {
                "questions": [_clean(q) for q in actions["questions"]],
                "review": [{"claim": c["id"], "score": round(s, 2), "reasons": r} for c, s, r in actions["review"]],
                "critical_issues": [_clean(i) for i in actions["critical_issues"]],
            },
        )
        return 0
    print("== 现在最值得研究什么 ==\n")
    print("开放研究问题（按优先级/决策影响）：")
    for q in actions["questions"]:
        print(f"  {q['id']}（优先级 {q.get('priority')}，影响 {q.get('decision_impact')}，成本 {q.get('cost')}）")
        print(f"    {truncate(q.get('question'), 110)}")
        if q.get("evidence_gaps"):
            print(f"    证据缺口：{truncate('；'.join(q['evidence_gaps'][:2]), 110)}")
    if actions["review"]:
        print("\n先做复核（高风险结论）：")
        for claim, score, reasons in actions["review"]:
            print(f"  {claim['id']} [{claim.get('status')}] {'；'.join(reasons)}")
    if actions["critical_issues"]:
        print("\n阻断项（未解决 critical issue）：")
        for issue in actions["critical_issues"]:
            print(f"  {issue['id']} {issue.get('title')}")
    print("\n建议：先处理阻断项 → 再做复核队列 → 最后开新实验。新实验前用 `rs search` 查重。")
    return 0


HISTORICAL_STOP_HINTS = (
    ("withdrawn", re.compile(r"(?:已|被)撤回|作废|判为(?:无效|假)"),
     "先查原报告与撤回或作废的范围"),
    ("downgraded", re.compile(r"数字不可严格引用|已降级|已回滚"),
     "先核对降级或回滚后的适用范围"),
    ("protocol_risk", re.compile(r"前视|测试集分位数|资金重复使用|分布不一致"),
     "先查时点、资金账本或训练与评估口径"),
    ("data_unavailable", re.compile(r"数据停更|数据(?:[^，。；,;\n]|(?<=\d),(?=\d)){0,32}不可用"),
     "先核对数据可得性和评估窗口"),
    ("negative_or_inconclusive",
     re.compile(r"证伪|不(?:稳健|采用|成立|显著)|未采用|未复现|无优势|均失败|[（(、，— ]失败[）)，。 ]"),
     "先读原实验的结果和适用条件，再决定是否重做"),
)


def experiment_stop_signal(exp: dict):
    outcome = exp.get("result_type")
    verdict = (exp.get("verification") or {}).get("audit_verdict")
    if verdict in ("invalid", "retracted"):
        kind, basis, action = verdict, "audit_verdict", "先核对撤回或作废原因，再设计对照"
    elif exp.get("status") == "failed" or outcome in ("failed", "aborted"):
        kind, basis, action = outcome if outcome in ("failed", "aborted") else "failed", "registry", "先查运行失败原因及修复条件"
    elif outcome in ("negative", "inconclusive"):
        kind, basis, action = outcome, "result_type", "先读已登记的结果及适用条件，再决定是否重做"
    elif outcome in (None, "unknown") and exp.get("status") in ("completed", "archived"):
        title = exp.get("title") or ""
        result = exp.get("result") or ""
        for text in (title, result):
            for hint_type, pattern, action in HISTORICAL_STOP_HINTS:
                if hint_type == "negative_or_inconclusive" and any(
                    phrase in title for phrase in ("失败根因", "失败修复")
                ):
                    continue
                for match in pattern.finditer(text):
                    prefix = text[max(0, match.start() - 20):match.start()]
                    if re.search(r"(?:未发现|未见|已排除|不存在|消除|避免)\s*$", prefix):
                        continue
                    if match[0] == "证伪" and re.search(r"EXP-?\d+[A-Z]*\s*$", prefix, flags=re.I):
                        continue
                    return {"id": exp["id"], "status": "historical_hint", "basis": "title_or_result",
                            "hint_type": hint_type, "matched_term": match[0].strip(), "action": action}
        return None
    else:
        return None
    return {"id": exp["id"], "status": kind, "basis": basis, "action": action}


def is_strong_search_hit(hit: dict) -> bool:
    score = hit.get("score")
    return (hit.get("matched_by") == "identifier"
            or hit.get("matched_by") != "cjk_partial" and isinstance(score, (int, float)) and score >= 10)


def preflight_candidates(reg: Registry, hits: dict, *, line: str | None = None) -> dict:
    matches = [dict(hit) for hit in hits["matches"]]
    experiments = [hit for hit in matches if hit["type"] == "experiment"]
    claim_ids = {hit["id"] for hit in matches if hit["type"] == "claim"}
    for hit in experiments:
        exp = reg.experiments[hit["id"]]
        hit["result_type"] = exp.get("result_type")
        if hit["result_type"] is None and exp.get("status") in ("completed", "failed", "archived"):
            hit["result_type_notice"] = "结果类型未登记。核对原文及判据后可补录，便于后续查重。"
        claim_ids.update(reg.claims_using_experiment(hit["id"]))
    claim_issues = defaultdict(list)
    for hit in matches:
        if hit["type"] != "issue" or not is_strong_search_hit(hit):
            continue
        issue_id = hit["id"]
        affected = set(reference_items(reg.issues[issue_id].get("affected_claims")))
        for cid, claim in sorted(reg.claims.items()):
            if cid in affected or issue_id in reference_items(claim.get("related_issues")):
                claim_issues[cid].append(issue_id)
    claims = []
    for cid in [*claim_issues, *sorted(claim_ids - claim_issues.keys())]:
        claim = reg.claims[cid]
        status = claim.get("status")
        citable = status in ("supported", "conditional")
        statement_label = "结论摘要，引用前核对条件" if citable else "待核表述，暂停引用"
        if status in ("invalid", "superseded"):
            statement_label = "作废或被取代的历史表述，禁止引用"
        claims.append({"id": cid, "status": status, "line": claim.get("line"), "citable": citable,
                       "statement": truncate(claim.get("statement"), 140), "statement_label": statement_label,
                       "conditions": claim.get("conditions") or []})
        if cid in claim_issues:
            claims[-1]["related_issue_ids"] = claim_issues[cid]
    lines = {reg.experiments[hit["id"]].get("line") for hit in experiments}
    lines.update(claim["line"] for claim in claims)
    baselines = [{"id": row["id"], "line": row.get("line"), "status": row.get("status")}
                 for row in sorted(reg.baselines.values(), key=lambda item: item["id"])
                 if row.get("line") in lines and row.get("status") in ("current", "frozen")]
    signal_experiments = [reg.experiments[hit["id"]] for hit in experiments
                          if line is None or reg.experiments[hit["id"]].get("line") == line]
    components = {hit["id"] for hit in matches
                  if hit["type"] == "component" and hit.get("matched_by") in ("keyword", "identifier")
                  and (line is None or reg.components.get(hit["id"], {}).get("line") == line)}
    for exp in signal_experiments:
        components.update(reference_items(exp.get("components")) + reference_items(exp.get("protocols")))
    signals = [signal for exp in signal_experiments if (signal := experiment_stop_signal(exp))]
    signals.extend({"id": row["id"], "status": row["status"], "action": "停止将该结论作为当前依据"}
                   for row in claims if row["status"] in ("invalid", "superseded")
                   and (line is None or row["line"] == line))
    for cid in sorted(components):
        status = reg.components.get(cid, {}).get("status")
        if status in ("retired", "deprecated"):
            signals.append({"id": cid, "status": status, "action": "暂停按此组件开新实验，先核对替代版本"})
    closure = reg.claims.get("CLAIM-L2-014") or {}
    if line in (None, "L2") and "L2" in lines and closure.get("status") == "supported":
        signals.append({"id": closure["id"], "status": closure["status"], "action": "L2 已关闭，按原关闭决定核对重启条件",
                        "conditions": closure.get("conditions") or []})
    return {"search": {**hits, "matches": matches}, "claims": claims, "baselines": baselines, "stop_signals": signals}


def preflight_with_registry_matches(reg: Registry, query: str, hits: dict, limit: int = 5, *,
                                    line: str | None = None) -> dict:
    from hybrid_search import hybrid_search

    if hits.get("mode") == "registry":
        return preflight_candidates(reg, hits, line=line)
    # Give registered experiments and claims their own search budget.
    registry_hits = hybrid_search(reg, query, limit=limit, no_docs=True)["matches"]
    matches = {hit["id"]: hit for hit in registry_hits}
    for hit in hits["matches"]:
        matches.setdefault(hit["id"], hit)
    return preflight_candidates(reg, {**hits, "matches": list(matches.values())[:limit]}, line=line)


def cmd_preflight(reg: Registry, args) -> int:
    from hybrid_search import hybrid_search

    if not args.query.strip() or args.limit < 1:
        print("须提供主题，limit 须大于 0", file=sys.stderr)
        return 1
    hits = hybrid_search(reg, args.query, limit=args.limit)
    result = preflight_with_registry_matches(reg, args.query, hits, args.limit, line=args.line)
    if args.json:
        _emit(args, result)
        return 0
    _emit_search(args, result["search"])
    for hit in result["search"]["matches"]:
        if notice := hit.get("result_type_notice"):
            print(f"  {hit['id']} · {notice}")
    print("\n同研究线当前或冻结基线（需核适用条件）")
    for row in result["baselines"]:
        print(f"  {row['id']} [{row['status']}] · {row['line']}")
    print("\n候选结论及引用状态")
    for row in result["claims"]:
        print(f"  [{row['line']}] {row['id']} [{row['status']}] · {row['statement_label']}")
        if row.get("related_issue_ids"):
            print(f"    命中的关联问题：{', '.join(row['related_issue_ids'])}")
        if row["statement"]:
            print(f"    {row['statement']}")
        for condition in row["conditions"]:
            print(f"    {condition}")
    if result["stop_signals"]:
        heading = f"停止提示（{args.line}）" if args.line else "停止提示"
        print(f"\n{heading}")
        for row in result["stop_signals"]:
            print(f"  {row['id']} [{row['status']}] · {row['action']}")
    return 0


def cmd_blocked(reg: Registry, args) -> int:
    rows = []
    for exp in sorted(reg.experiments.values(), key=lambda row: row["id"]):
        verification = exp.get("verification") or {}
        verdict = verification.get("audit_verdict")
        archived = exp.get("status") == "archived"
        flagged = exp.get("status") == "failed" or verdict in ("invalid", "retracted")
        group = ("failed_or_invalid" if flagged else
                 "archived" if args.all and archived else None)
        if group is None:
            continue
        rows.append({"id": exp["id"], "title": exp.get("title"), "status": exp.get("status"),
                     "group": group,
                     "audit_verdict": verdict, "reason": exp.get("failure_reason") or verification.get("notes")
                     or exp.get("result") or "原因待查", "related_claims": reg.experiment_claim_links(exp["id"])})
    if args.limit is not None:
        if args.limit < 1:
            print("--limit 须大于 0", file=sys.stderr)
            return 1
        rows = sorted(rows, key=lambda row: row["group"] != "failed_or_invalid")[:args.limit]
    if args.json:
        _emit(args, rows)
    else:
        for group, title in (("failed_or_invalid", "失败、撤回或作废"), ("archived", "其他历史归档")):
            selected = [r for r in rows if r["group"] == group]
            if selected:
                print(title)
                print(text_table(["ID", "实验", "状态", "裁决", "原因"],
                                 [[r["id"], r["title"], r["status"], r["audit_verdict"] or "—", truncate(r["reason"], 120)]
                                  for r in selected]))
        if not rows:
            print("（无）")
    return 0


def cmd_search(reg: Registry, args) -> int:
    query = args.query
    filters = (args.kind, args.status, args.protocol)
    if args.limit < 1 or (not query.strip() and not any(filters)):
        print('须提供关键词或结构化筛选，limit 须大于0。', file=sys.stderr)
        return 1
    if not (args.regex or args.literal):
        from hybrid_search import hybrid_search

        options = dict(limit=args.limit, no_docs=args.no_docs,
                       kind=args.kind, status=args.status, protocol=args.protocol)
        if getattr(args, 'retrieval', None):
            from kb_search import pilot_search

            result = pilot_search(reg, query, args.retrieval, **options)
        else:
            result = hybrid_search(reg, query, **options)
        return _emit_search(args, result)
    if any(filters):
        print('结构化筛选仅支持默认混合检索。', file=sys.stderr)
        return 1
    if args.regex:
        pattern = re.compile(query, re.IGNORECASE)
        def match(text: str) -> bool:
            return bool(pattern.search(text or ""))
    else:
        needle = query.lower()
        def match(text: str) -> bool:
            return needle in str(text or "").lower()

    results: list[dict] = []
    for claim in reg.claims.values():
        haystack = " ".join(
            [
                claim.get("id", ""),
                claim.get("statement", ""),
                " ".join(claim.get("conditions") or []),
                " ".join(claim.get("tags") or []),
                " ".join(claim.get("limitations") or []),
                (claim.get("review") or {}).get("next_action") or "",
            ]
        )
        if match(haystack):
            exact = query.lower() == claim["id"].lower()
            results.append({"type": "claim", "id": claim["id"], "title": truncate(claim.get("statement"), 100), "status": claim.get("status"), "score": 100 if exact else 10})
    for exp in reg.experiments.values():
        haystack = " ".join([exp.get("id", ""), exp.get("title", ""), exp.get("hypothesis", ""), exp.get("design", ""), exp.get("result", "")])
        if match(haystack):
            exact = query.lower() == exp["id"].lower()
            results.append({"type": "experiment", "id": exp["id"], "title": truncate(exp.get("title"), 100), "status": exp.get("status"), "score": 95 if exact else 8})
    for issue in reg.issues.values():
        haystack = " ".join([issue.get("id", ""), issue.get("title", ""), issue.get("description", "")])
        if match(haystack):
            results.append({"type": "issue", "id": issue["id"], "title": truncate(issue.get("title"), 100), "status": issue.get("status"), "score": 90 if query.lower() == issue["id"].lower() else 7})
    for q in reg.questions.values():
        haystack = " ".join([q.get("id", ""), q.get("question", ""), " ".join(q.get("evidence_gaps") or [])])
        if match(haystack):
            results.append({"type": "question", "id": q["id"], "title": truncate(q.get("question"), 100), "status": q.get("status"), "score": 85 if query.lower() == q["id"].lower() else 6})

    docs_matches: list[dict] = []
    if not args.no_docs:
        from hybrid_search import is_evaluation_path, searchable_source_lines

        docs_root = reg.root / "project/linglai/docs"
        if docs_root.exists():
            for path in docs_root.rglob("*.md"):
                if is_evaluation_path(path.relative_to(reg.root)):
                    continue
                try:
                    text = '\n'.join(searchable_source_lines(path.read_text(encoding="utf-8", errors="ignore")))
                except OSError:
                    continue
                count = len(re.findall(re.escape(query), text, re.IGNORECASE)) if not args.regex else len(re.findall(query, text, re.IGNORECASE))
                if count:
                    snippet = ""
                    for line in text.splitlines():
                        if (query.lower() in line.lower()) if not args.regex else re.search(query, line, re.IGNORECASE):
                            snippet = truncate(line.strip(), 110)
                            break
                    docs_matches.append(
                        {
                            "path": path.relative_to(reg.root).as_posix(),
                            "count": count,
                            "snippet": snippet,
                        }
                    )
            docs_matches.sort(key=lambda d: (-d["count"], d["path"]))
            docs_matches = docs_matches[: args.limit]

    results.sort(key=lambda r: (-r["score"], r["id"]))
    results = results[: args.limit]
    return _emit_search(args, {'matches': results, 'documents': docs_matches})


def _emit_search(args, result) -> int:
    if args.json:
        _emit(args, result)
        return 0
    results, docs_matches = result['matches'], result['documents']
    print(f"== 搜索：{args.query} ==\n")
    if result.get('mode') == 'legacy-fallback':
        print(f"试点检索暂不可用，已回退到现有检索（{result['reason']}）。\n")
    if not results:
        print("注册表中没有匹配；可查看下方文档命中或把关键词写得更短。")
    for item in results:
        print(f"[{item['type']}] {item['id']} [{item['status']}] {item['title']}")
    if docs_matches:
        print("\n文档命中（可能尚未登记，需人工核对）：")
        for doc in docs_matches:
            print(f"  - {doc['path']}（{doc['count']} 次）{doc['snippet']}")
    return 0


def cmd_cite(reg: Registry, args) -> int:
    claim = reg.claims.get(args.id)
    if not claim:
        print(f"找不到结论：{args.id}", file=sys.stderr)
        return 1
    status = claim.get("status")
    citable = status in ("supported", "conditional")
    if args.audit:
        from research_query import audit_citations, citation_lines

        if not citable:
            print(f"{claim['id']} [{status}] 当前不可引用", file=sys.stderr)
            return 1
        block = "\n".join(citation_lines(claim))
        audit = audit_citations(reg, block)
        if args.json:
            _emit(args, {"citation_block": block, "audit": audit})
        else:
            print(block)
            print("引用块自检通过", file=sys.stderr)
        return 0
    evidence = claim.get("evidence") or {}
    has_experiments = bool(evidence.get("experiments"))
    tier = reg.max_evidence_tier(claim)
    tier_label = tier if has_experiments else "文档"
    risks: list[str] = []
    if citable and not has_experiments:
        risks.append("仅文档证据（无实验记录）：引用时说明来自文档/审计，未独立复现")
    if citable and has_experiments:
        if TIER_RANK.get(tier, 0) < TIER_RANK["T2"]:
            risks.append(f"证据等级低（{tier}）：引用时必须说明证据强度")
    if requires_high_evidence_tier(claim) and TIER_RANK.get(tier, 0) < TIER_RANK["T3"]:
        risks.append(f"high 影响但证据仅 {tier_label}：按 SCHEMA §7 应降 conditional 或补独立验证")
    if args.json:
        _emit(
            args,
            {
                "id": claim["id"],
                "status": status,
                "citable": citable,
                "statement": claim.get("statement"),
                "conditions": claim.get("conditions"),
                "limitations": claim.get("limitations"),
                "evidence_tier": tier_label,
                "risks": risks,
                "label": STATUS_LABEL.get(status),
            },
        )
        return 0
    print(f"{claim['id']} [{status}] {STATUS_LABEL.get(status)}")
    if status in ("invalid", "superseded"):
        print("\n⛔ 被撤回/取代的表述（禁止引用，只能作为历史记录）：")
    elif status in ("contested", "needs_review", "unverified"):
        print("\n⚠️ 以下表述当前不可作为已验证事实（禁止单独引用）：")
    else:
        print("\n可引用表述：")
    print(f"  「{claim.get('statement')}」")
    if claim.get("conditions"):
        print("\n必须附带的条件：")
        for cond in claim["conditions"]:
            print(f"  - {cond}")
    if claim.get("limitations"):
        print("\n必须声明的限制：")
        for lim in claim["limitations"]:
            print(f"  - {lim}")
    print(
        f"\n证据：实验 {', '.join(evidence.get('experiments') or []) or '—'}"
        f"（{tier_label}）；文档 {', '.join(evidence.get('documents') or []) or '—'}"
    )
    if risks:
        print("\n⚠️ 引用风险：")
        for risk in risks:
            print(f"  - {risk}")
    if not citable:
        print("\n⛔ 该结论当前不可作为有效证据引用。")
    return 0


def cmd_index(reg: Registry, args) -> int:
    sources = source_status(reg.root)
    if sources['status'] not in ('current', 'partial'):
        print('来源已变化、缺失或清单不可读，拒绝重建以免掩盖漂移；先 rs freshness --json 核查。', file=sys.stderr)
        return 2
    digest = input_digest(reg.root)
    # Read the registry inside the fingerprint interval; the caller may have
    # loaded it before a concurrent edit. End-of-generation check detects drift.
    reg = Registry(reg.root).load()
    findings = [f for f in reg.validate() if f["level"] == "error"]
    if findings:
        print("❌ 注册表有错误，拒绝生成索引：", file=sys.stderr)
        for finding in findings:
            print(f"  - {finding['message']}", file=sys.stderr)
        return 1
    targets = {
        reg.root / "research/RESEARCH_INDEX.md": render_index(reg),
        reg.root / "research/context/RESEARCH_CONTEXT.md": render_context(reg),
        reg.root / "research/knowledge/active_findings.md": render_active_findings(reg),
        reg.root / "research/knowledge/rejected_hypotheses.md": render_rejected(reg),
        reg.root / "research/knowledge/research_questions.md": render_questions_doc(reg),
    }
    for path, content in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content.rstrip() + "\n", encoding="utf-8")
        print(f"✅ 写入 {path.relative_to(reg.root).as_posix()}")
    if digest != input_digest(reg.root):
        print('生成期间输入变化，未认证视图；请重试 rs index。', file=sys.stderr)
        return 2
    write_view_state(reg.root, digest)
    for attempt in pending_run_warnings(reg):
        print(f"⚠ 未登记运行：{attempt['message']}", file=sys.stderr)
    print(f"\n注册表：{_counts(reg)}")
    print(f"来源覆盖：已跟踪 {sources['tracked']}；未跟踪文档 {len(sources['untracked'])}（不是全仓审计通过）。")
    return 0


def cmd_context(reg: Registry, args) -> int:
    state = check_freshness(reg.root)
    if not state['usable']:
        if state["sources"]["status"] in ("current", "partial"):
            guidance = "运行 rs freshness 查看。仅派生视图为 stale 或未认证时，用 rs index 刷新。"
        else:
            guidance = "运行 rs freshness 查看来源变化、缺失或清单错误。先核对来源，再刷新派生视图。"
        if args.json:
            _emit(args, {**state, "guidance": guidance})
        else:
            print(f"上下文过期或未认证。{guidance}", file=sys.stderr)
        return 2
    path = reg.root / "research/context/RESEARCH_CONTEXT.md"
    if not path.exists():
        print("上下文尚未生成，先运行：python research/tools/rs.py index", file=sys.stderr)
        return 1
    if args.json:
        _emit(args, {'context': path.read_text(encoding='utf-8'), 'freshness': state})
    else:
        count = len(state['sources']['untracked'])
        print(f"来源覆盖：{count} 份文档未跟踪；仅确认已声明范围内的来源状态，不认证科研有效性。")
        print(path.read_text(encoding="utf-8"))
    return 0


def cmd_freshness(reg: Registry, args) -> int:
    state = check_freshness(reg.root)
    gaps = question_link_gaps(reg)
    state["question_link_gaps"] = gaps
    if args.json:
        _emit(args, state)
    else:
        s = state['sources']
        print(f"来源 {s['status']}：跟踪 {s['tracked']}，一致 {s['current']}，变化 {len(s['changed'])}，缺失 {len(s['missing'])}，未跟踪文档 {len(s['untracked'])}")
        print(f"派生视图：{state['views']['status']}；未变化不等于科研有效。")
        for line in s['changed'] + s['missing'] + s['errors'] + state['views']['reasons']:
            print(f'  - {line}')
        for gap in gaps:
            print(f'  ⚠ {question_gap_text(gap)}')
    return 0 if state['usable'] and (not args.strict_coverage or state['sources']['coverage_complete']) else 2


def cmd_register(reg: Registry, args) -> int:
    from run_lifecycle import LifecycleError, UnknownManifestError, adapt_manifest

    manifest_path = Path(args.manifest)
    if not manifest_path.is_absolute():
        manifest_path = reg.root / manifest_path
    if not manifest_path.exists():
        print(f"找不到 manifest：{manifest_path}", file=sys.stderr)
        return 1
    try:
        adapted = adapt_manifest(manifest_path, reg.root, family=args.family, attempt=args.attempt)
    except UnknownManifestError as exc:
        if args.family != 'auto' or args.attempt is not None:
            print(str(exc), file=sys.stderr)
            return 1
    except (LifecycleError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    else:
        return register_adapted(reg, args, adapted)

    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not isinstance(manifest, dict):
        print('manifest 须为 JSON 对象。', file=sys.stderr)
        return 1
    def has_failure(value):
        if isinstance(value, list):
            return any(has_failure(item) for item in value)
        if not isinstance(value, dict):
            return False
        return (value.get('status') not in (None, 'completed', 'success')
                or value.get('result_type') in ('failed', 'aborted')
                or value.get('exit_code') not in (None, 0)
                or value.get('ok') is False or value.get('success') is False
                or any(has_failure(item) for item in value.values()))

    if has_failure(manifest):
        print('通用旧清单的终态无法安全登记，请提供可识别的运行清单。', file=sys.stderr)
        return 1

    def find_first(obj: Any, keys: set[str]) -> Any:
        if isinstance(obj, dict):
            for key in keys:
                if key in obj and obj[key] not in (None, "", [], {}):
                    return obj[key]
            for value in obj.values():
                found = find_first(value, keys)
                if found not in (None, "", [], {}):
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = find_first(value, keys)
                if found not in (None, "", [], {}):
                    return found
        return None

    snapshot = find_first(manifest, {"snapshot_id", "snapshot", "dataset_snapshot", "dataset_id", "data_snapshot"})
    seed = find_first(manifest, {"seed", "seeds"})
    commit = find_first(manifest, {"git_commit", "commit", "git_sha", "code_commit"})
    if commit is None:
        code_digest = find_first(manifest, {"code_digest"})
        if isinstance(code_digest, dict):
            commit = code_digest.get("git_commit")
    manifest_hash = find_first(manifest, {"manifest_hash", "eval_manifest_hash", "hash"})
    command = find_first(manifest, {"command", "replay_command", "replay"})
    mode = find_first(manifest, {"mode"}) or "diagnostic"
    if mode not in EXP_MODES:
        mode = "diagnostic"

    record: dict[str, Any] = {
        "id": args.id or _next_auto_exp_id(reg),
        "line": args.line,
        "title": args.title or f"自动登记：{manifest_path.name}",
        "date": today(),
        "status": "archived",
        "result_type": args.result_type,
        "mode": mode,
        "hypothesis": args.hypothesis or "（未填写；自动登记需补 hypothesis）",
        "design": f"由 manifest 自动登记：{manifest_path.as_posix()}",
        "metrics": {"summary": args.metrics or f"见 manifest：{manifest_path.as_posix()}"},
        "artifacts": [str(manifest_path.as_posix())],
        "source_docs": [],
        "verification_tier": 'T0',
        "protocols": args.protocol or [],
        "datasets": [str(snapshot)] if snapshot else [],
        "components": args.component or [],
        "claims": args.claim or [],
        "questions": args.question or [],
        "sample_ids": args.sample or [],
        "issues": [],
        "replay": str(command) if command else "",
        "result": args.result or "（自动登记：待补结果事实）",
        "recorded_at": today(),
        "recorded_by": "auto-register",
        "manifest": {"path": str(manifest_path.as_posix()), "hash": manifest_hash, "seed": seed, "commit": commit},
    }
    if args.failure_type:
        record["failure_type"] = args.failure_type
    if args.dry_run:
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0
    return persist_experiment(reg, record, args)


def register_adapted(reg, args, adapted) -> int:
    from run_lifecycle import identity_of

    observed = parse_date(adapted.get('observed_at'))
    path = adapted['manifest_path']
    result = args.result or adapted['result']
    record = {
        'id': args.id or adapted['exp_id'], 'line': args.line,
        'title': args.title or f"{adapted['family']} {adapted['run_id']} / {adapted['attempt']}",
        'date': observed.isoformat() if observed else today(),
        'date_basis': 'manifest_observed' if observed else 'registration',
        'status': adapted['status'], 'mode': adapted['mode'],
        'result_type': (getattr(args, 'result_type', None)
                        or (None if adapted['result_type'] == 'unknown' else adapted['result_type'])),
        'hypothesis': args.hypothesis or '运行记录，研究假设见关联问题与原始交付。',
        'design': f'由 {adapted["family"]} manifest 登记',
        'metrics': {'summary': args.metrics or result, 'values': adapted['metrics']},
        'artifacts': [path], 'source_docs': [path], 'result': result,
        'verification_tier': args.tier or 'T0', 'recorded_at': today(), 'recorded_by': 'auto-register',
        'protocols': args.protocol or [], 'components': args.component or [], 'claims': args.claim or [],
        'questions': args.question or [], 'sample_ids': args.sample or [], 'issues': [],
        'datasets': [adapted['snapshot_id']] if adapted['snapshot_id'] else [],
        'replay': adapted['replay'] or '', 'lifecycle': identity_of(adapted),
        'manifest': {key: adapted[key] for key in ('manifest_path', 'manifest_sha256', 'upstream_hash',
                                                   'snapshot_id', 'snapshot_digest', 'seed', 'code_digest', 'observed_at')},
    }
    if failure_type := getattr(args, 'failure_type', None) or adapted['failure_type']:
        record['failure_type'] = failure_type
    if args.dry_run:
        _emit(args, record)
        return 0
    return persist_experiment(reg, record, args, adapted)


def cmd_run_eval(reg: Registry, args) -> int:
    from run_lifecycle import LifecycleError, adapt_manifest, capture_eval_validation

    unknown = set(args.question or []) - reg.questions.keys()
    if unknown:
        print('未知研究问题：' + ', '.join(sorted(unknown)), file=sys.stderr)
        return 1
    try:
        path = capture_eval_validation(reg.root, Path(args.handoff), run_id=args.run_id,
                                       attempt=args.attempt, timeout=args.timeout, workspace=DEFAULT_ROOT)
        adapted = adapt_manifest(path, reg.root)
    except (LifecycleError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    registration = argparse.Namespace(json=args.json, line='L1', id=None, title=None, hypothesis=None,
                                      result=None, metrics=None, tier='T0', protocol=None, component=None,
                                      claim=None, question=args.question, sample=None, dry_run=False)
    code = register_adapted(reg, registration, adapted)
    return code or int(adapted['status'] == 'failed')


def pending_run_warnings(reg):
    if not (reg.root / 'output/research-runs').exists():
        return []
    from run_lifecycle import pending_attempts

    return [{'level': 'warning', 'code': 'RUN_UNREGISTERED', 'message': json.dumps(item, ensure_ascii=False)}
            for item in pending_attempts(reg.root, reg.experiments)]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def cmd_resume(reg: Registry, args) -> int:
    """研究恢复卡：新 session 用 ≤2KB 接续任务，不重读全仓文档。"""
    plan = load_plan(reg.root)
    text = render_resume(plan, reg, reg.root)
    findings = validate_plan(plan, reg, reg.root)
    errors = [f for f in findings if f["level"] == "error"]
    if args.write:
        path = write_now(reg.root, plan, reg, args.path or "research/NOW.md")
        print(f"✅ 已写入 {path.relative_to(reg.root).as_posix()}")
    if args.json:
        summary = status_summary(plan)
        _emit(
            args,
            {
                "updated_at": plan.get("updated_at"),
                "current_phase": plan.get("current_phase"),
                "summary": {"total": summary["total"], "status": summary["status"]},
                "next": [t["id"] for t in actionable_tasks(plan)[:5]],
                "errors": len(errors),
                "text": text,
            },
        )
    else:
        print(text)
    return 1 if errors else 0


def cmd_plan(reg: Registry, args) -> int:
    plan = load_plan(reg.root)
    if plan.get("_missing"):
        print("找不到 research/registry/plan.yaml（先建计划）", file=sys.stderr)
        return 1
    action = args.action

    if action == "list":
        tasks = list(plan.get("tasks") or [])
        if args.phase:
            tasks = [t for t in tasks if t.get("phase") == args.phase]
        if args.status:
            tasks = [t for t in tasks if t.get("status") == args.status]
        phase_order = {p.get("id"): i for i, p in enumerate(plan.get("phases") or [])}
        tasks.sort(
            key=lambda t: (
                phase_order.get(t.get("phase"), 99),
                t.get("priority", 99),
                t.get("id", ""),
            )
        )
        if args.json:
            _emit(args, tasks)
            return 0
        rows = [
            [
                t.get("id"),
                t.get("phase"),
                t.get("status"),
                t.get("priority"),
                f"{t.get('estimate')}/{t.get('cost')}",
                truncate(t.get("title"), 60),
            ]
            for t in tasks
        ]
        print(text_table(["ID", "阶段", "状态", "优先级", "估算", "任务"], rows) if rows else "（无）")
        return 0

    if action == "show":
        tasks = task_index(plan)
        task = tasks.get(args.id)
        if not task:
            print(f"找不到任务：{args.id}", file=sys.stderr)
            return 1
        if args.json:
            _emit(args, task)
            return 0
        print(f"{task.get('id')} [{task.get('status')}] {task.get('title')}")
        print(
            f"阶段：{task.get('phase')} · 优先级：{task.get('priority')}"
            f" · 估算：{task.get('estimate')}/{task.get('cost')}"
            f" · 更新：{task.get('updated_at') or '—'}"
        )
        deps = task.get("deps") or []
        print("\n依赖：", ", ".join(deps) if deps else "无")
        for dep in deps:
            dep_task = tasks.get(dep) or {}
            print(f"  - {dep} [{dep_task.get('status', 'MISSING')}] {dep_task.get('title', '')}")
        print("\n验收标准：")
        for item in task.get("acceptance") or ["（未定义）"]:
            print(f"  - {item}")
        if task.get("refs"):
            print(f"\n注册表引用：{', '.join(task['refs'])}")
        if task.get("docs"):
            print("文档：")
            for doc in task["docs"]:
                print(f"  - {doc}")
        if task.get("artifacts"):
            print("产物：")
            for art in task["artifacts"]:
                print(f"  - {art}")
        if task.get("note"):
            print(f"\n备注：{task['note']}")
        return 0

    if action == "next":
        tasks = actionable_tasks(plan)
        tasks = tasks[: args.limit]
        if args.json:
            _emit(args, tasks)
            return 0
        if not tasks:
            print("没有可立即开始的任务（检查依赖/阻塞）。")
            return 0
        print("== 下一步可做（依赖已完成，按阶段/优先级排序）==")
        for task in tasks:
            print(
                f"  {task.get('id')} [{task.get('estimate')}/{task.get('cost')}] "
                f"{task.get('title')}"
            )
            print(f"    验收：{truncate((task.get('acceptance') or ['—'])[0], 90)}")
        return 0

    if action == "check":
        findings = validate_plan(plan, reg, reg.root)
        findings.extend(pending_run_warnings(reg))
        errors = [f for f in findings if f["level"] == "error"]
        warnings = [f for f in findings if f["level"] == "warning"]
        summary = status_summary(plan)
        if args.json:
            _emit(
                args,
                {
                    "errors": errors,
                    "warnings": warnings,
                    "summary": {"total": summary["total"], "status": summary["status"]},
                },
            )
        else:
            print(f"计划：{plan.get('updated_at')} · 当前阶段：{plan.get('current_phase')}")
            print(f"任务：{summary['total']} · 状态：{dict(summary['status'])}")
            for level, items in (("ERROR", errors), ("WARN", warnings)):
                if not items:
                    continue
                print(f"\n[{level}] {len(items)} 条")
                for finding in items:
                    print(f"  [{finding['code']}] {finding['message']}")
            if not errors and not warnings:
                print("\n✅ 计划校验通过（无错误、无警告）")
            elif not errors:
                print(f"\n⚠️ 计划校验通过（{len(warnings)} 条警告）")
            else:
                print(f"\n❌ 计划校验失败（{len(errors)} 条错误）")
        if errors:
            return 1
        if args.strict and warnings:
            return 1
        return 0

    if action == "set-status":
        try:
            task = set_task_status(plan, args.id, args.status, args.note or "", today())
        except KeyError:
            print(f"找不到任务：{args.id}", file=sys.stderr)
            return 1
        save_plan(reg.root, plan)
        path = write_now(reg.root, plan, reg)
        print(
            f"✅ {task['id']}: {args.status} 已写入 plan.yaml"
            f"（note: {args.note or '—'}）；已刷新 {path.relative_to(reg.root).as_posix()}"
        )
        return 0

    return 2


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=None, help="仓库根目录（默认自动定位）")
    common.add_argument("--json", action="store_true", help="输出 JSON")

    parser = argparse.ArgumentParser(
        prog="rs",
        description="AI Research OS 注册表 CLI（实验/结论/问题/组件/基线/研究问题）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """\
            典型流程：
              rs resume                    # 新 session 先读恢复卡（≤2KB）
              rs plan next                 # 计划里下一步可做的任务
              rs plan show T-P1-01         # 任务详情与验收
              rs validate --strict
              rs search "扩池"
              rs claim show CLAIM-L1-001
              rs impact COMP-BACKTEST-CORE
              rs review-queue
              rs next
              rs index
            """
        ),
    )
    parser.add_argument("--version", action="version", version=f"rs {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("resume", parents=[common], help="研究恢复卡（新 session 先读，≤2KB）")
    p.add_argument("--write", action="store_true", help="写入 research/NOW.md")
    p.add_argument("--path", default=None, help="自定义输出路径")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("plan", parents=[common], help="科研计划：任务/阶段/校验/状态")
    plan_sub = p.add_subparsers(dest="action", required=True)
    pp = plan_sub.add_parser("list", parents=[common], help="列出任务")
    pp.add_argument("--phase")
    pp.add_argument("--status", choices=sorted(TASK_STATUS))
    pp.set_defaults(func=cmd_plan)
    pp = plan_sub.add_parser("show", parents=[common], help="任务详情")
    pp.add_argument("id")
    pp.set_defaults(func=cmd_plan)
    pp = plan_sub.add_parser("next", parents=[common], help="下一步可做任务")
    pp.add_argument("--limit", type=int, default=5)
    pp.set_defaults(func=cmd_plan)
    pp = plan_sub.add_parser("check", parents=[common], help="校验计划（依赖/阶段/引用/文档）")
    pp.add_argument("--strict", action="store_true", help="警告也视为失败")
    pp.set_defaults(func=cmd_plan)
    pp = plan_sub.add_parser("set-status", parents=[common], help="更新任务状态（写 log + NOW）")
    pp.add_argument("id")
    pp.add_argument("status", choices=sorted(TASK_STATUS))
    pp.add_argument("--note", default="")
    pp.set_defaults(func=cmd_plan)

    p = sub.add_parser("validate", parents=[common], help="校验注册表不变式")
    p.add_argument("--strict", action="store_true", help="警告也视为失败")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("status", parents=[common], help="看板")
    p.add_argument("--line", choices=sorted(LINES))
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("brief", parents=[common], help="科研简报（基线/下一步/复核）")
    p.set_defaults(func=cmd_brief)

    p = sub.add_parser("index", parents=[common], help="生成 RESEARCH_INDEX.md 与 AI 上下文")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("context", parents=[common], help="打印 AI 科研上下文")
    p.set_defaults(func=cmd_context)

    p = sub.add_parser('freshness', parents=[common], help='检查来源内容变化、覆盖缺口与派生视图新鲜度')
    p.add_argument('--strict-coverage', action='store_true', help='未跟踪文档也视为未通过')
    p.set_defaults(func=cmd_freshness)

    p = sub.add_parser("search", parents=[common], help="跨实验/结论/问题/文档检索")
    p.add_argument('query', nargs='?', default='')
    matching = p.add_mutually_exclusive_group()
    matching.add_argument('--regex', action='store_true')
    matching.add_argument('--literal', action='store_true', help='使用旧版字面匹配，供基准对照')
    matching.add_argument('--retrieval', choices=['h0'], help='显式启用冻结语料试点')
    p.add_argument('--kind', choices=['claim', 'experiment', 'issue', 'question', 'component', 'baseline'])
    p.add_argument('--status', help='精确匹配登记状态')
    p.add_argument('--protocol', help='精确匹配登记的协议组件ID')
    p.add_argument("--no-docs", action="store_true", help="不扫描项目文档")
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("preflight", parents=[common], help="按主题核对重复实验、基线与结论状态")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--line", type=str.upper, choices=LINE_ORDER, help="只显示与指定研究线关联的停止提示")
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("blocked", parents=[common], help="列出失败及已撤回或作废的实验记录")
    p.add_argument("--all", action="store_true", help="同时列出其他历史归档")
    p.add_argument("--limit", type=int, help="最多显示的条目数，优先显示失败和撤回")
    p.set_defaults(func=cmd_blocked)

    p = sub.add_parser("impact", parents=[common], help="变更影响分析（组件→实验→结论）")
    p.add_argument("targets", nargs="+", help="COMP-*/EXP-*/CLAIM-*/BASE-*")
    p.add_argument("--issue", help="关联 ISSUE-*")
    p.add_argument("--at-version", action="append", default=[], metavar="COMP=VERSION",
                   help="查询一个精确运行版本的影响，可重复；仅排除明确不匹配的路径，未知版本保留")
    p.add_argument("--apply", action="store_true", help="标记有合格直接证据路径的结论；仅协议引用不写入")
    p.set_defaults(func=cmd_impact)

    p = sub.add_parser("review-queue", aliases=["review"], parents=[common], help="复核队列")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=cmd_review_queue)

    p = sub.add_parser("next", parents=[common], help="现在最值得研究什么")
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("cite", parents=[common], help="结论引用卡片")
    p.add_argument("id")
    p.add_argument("--audit", action="store_true", help="生成可粘贴引用块并现场自检")
    p.set_defaults(func=cmd_cite)

    p = sub.add_parser('question', parents=[common], help='读取研究问题、已知部分和证据缺口')
    question_sub = p.add_subparsers(dest='action', required=True)
    pp = question_sub.add_parser('show', parents=[common], help='完整问题记录')
    pp.add_argument('id')
    pp.set_defaults(func=cmd_question)
    pp = question_sub.add_parser('links', parents=[common], help='查询明确登记的双向实验关联')
    pp.add_argument('id')
    pp.set_defaults(func=cmd_question)
    pp = question_sub.add_parser('packet', parents=[common], help='生成受预算约束的问题证据包')
    pp.add_argument('id')
    pp.add_argument('--section', help='按分节展开完整记录')
    pp.set_defaults(func=cmd_question)
    pp = question_sub.add_parser('list', parents=[common], help='按优先级列出研究问题')
    pp.add_argument('--status', choices=sorted(QUESTION_STATUS))
    pp.add_argument('--line', choices=sorted(LINES))
    pp.set_defaults(func=cmd_question)

    p = sub.add_parser('sample', parents=[common], help='查询已登记的样本暴露')
    sample_sub = p.add_subparsers(dest='action', required=True)
    sp = sample_sub.add_parser('claim', parents=[common], help='沿明确证据关联查询结论的样本暴露')
    sp.add_argument('id')
    sp.set_defaults(func=cmd_sample)
    sp = sample_sub.add_parser('list', parents=[common], help='列出已登记样本段')
    sp.set_defaults(func=cmd_sample)
    sp = sample_sub.add_parser('check', parents=[common], help='在新实验前查日期区间的候选复用风险')
    sp.add_argument('--start', required=True)
    sp.add_argument('--end', required=True)
    sp.add_argument('--precision', choices=['year', 'day'], required=True)
    sp.set_defaults(func=cmd_sample)

    p = sub.add_parser("claim", parents=[common], help="结论注册表操作")
    claim_sub = p.add_subparsers(dest="action", required=True)
    cp = claim_sub.add_parser("list", parents=[common], help="列出结论")
    cp.add_argument("--status", choices=sorted(CLAIM_STATUS))
    cp.add_argument("--line", choices=sorted(LINES))
    cp.set_defaults(func=cmd_claim)
    cp = claim_sub.add_parser("show", parents=[common], help="结论详情/可信度")
    cp.add_argument("id")
    cp.set_defaults(func=cmd_claim)
    cp = claim_sub.add_parser("draft", parents=[common], help="从已登记实验输出待审 unverified 草稿（只读）")
    cp.add_argument("experiment_id", metavar="EXP-ID")
    cp.set_defaults(func=cmd_claim)
    for action, description in (("add", "新增待审结论"), ("patch", "补录待审或撤回结论的证据")):
        options = {"epilog": f"--file 中的 JSON 示例 {CLAIM_PATCH_EXAMPLE}"} if action == "patch" else {}
        cp = claim_sub.add_parser(action, parents=[common], help=description, **options)
        if action == "patch":
            cp.add_argument("id")
        cp.add_argument("--file", required=True, help="JSON 文件路径，或 - 表示 stdin")
        cp.add_argument("--reason", required=True)
        cp.add_argument("--by", help="操作人名称，默认取 RS_ACTOR")
        cp.set_defaults(func=cmd_claim)
    cp = claim_sub.add_parser("set-status", parents=[common], help="变更结论状态（写 history）")
    cp.add_argument("id")
    cp.add_argument("status", choices=sorted(CLAIM_STATUS))
    cp.add_argument("--reason", required=True)
    cp.add_argument("--issue", help="关联 ISSUE-*")
    cp.add_argument("--by", help="实际操作人或 agent 名称，默认取 RS_ACTOR")
    cp.set_defaults(func=cmd_claim)
    cp = claim_sub.add_parser('approve', parents=[common], help='Lead 本机交互审批引用恢复或升级')
    cp.add_argument('id')
    cp.add_argument('status', choices=['conditional', 'supported'])
    cp.add_argument('--reviewer', required=True)
    cp.add_argument('--reason', required=True)
    cp.add_argument('--evidence', required=True)
    cp.set_defaults(func=cmd_claim)

    p = sub.add_parser("exp", parents=[common], help="实验注册表操作")
    exp_sub = p.add_subparsers(dest="action", required=True)
    ep = exp_sub.add_parser("list", parents=[common], help="列出实验")
    ep.add_argument("--status", choices=sorted(EXP_STATUS))
    ep.add_argument("--line", choices=sorted(LINES))
    ep.add_argument("--result-type", choices=sorted(OUTCOMES))
    ep.set_defaults(func=cmd_exp)
    ep = exp_sub.add_parser("show", parents=[common], help="实验详情")
    ep.add_argument("id")
    ep.set_defaults(func=cmd_exp)
    ep = exp_sub.add_parser('questions', parents=[common], help='查询明确登记的双向研究问题关联')
    ep.add_argument('id')
    ep.set_defaults(func=cmd_exp)
    ep = exp_sub.add_parser("add", parents=[common], help="追加一条实验记录（JSON）")
    ep.add_argument("--file", required=True, help="JSON 文件路径，或 - 表示 stdin")
    ep.add_argument("--patch", metavar="EXP-ID", help="追加实验元数据补录事件")
    ep.add_argument("--remove", action="store_true", help="把 JSON 中列出的元数据引用记为移除")
    ep.add_argument("--reason", help="补录原因，与 --patch 一起使用")
    ep.set_defaults(func=cmd_exp)

    p = sub.add_parser("issue", parents=[common], help="问题登记操作")
    issue_sub = p.add_subparsers(dest="action", required=True)
    ip = issue_sub.add_parser("list", parents=[common])
    ip.add_argument("--status", choices=sorted(ISSUE_STATUS))
    ip.set_defaults(func=cmd_issue)
    ip = issue_sub.add_parser("show", parents=[common])
    ip.add_argument("id")
    ip.set_defaults(func=cmd_issue)

    p = sub.add_parser("register", parents=[common], help="从 run manifest 自动登记实验")
    p.add_argument("--manifest", required=True)
    p.add_argument("--line", required=True, choices=sorted(LINES))
    p.add_argument("--id", help="实验 ID（默认自动生成）")
    p.add_argument("--title")
    p.add_argument("--hypothesis")
    p.add_argument("--result")
    p.add_argument("--result-type", choices=sorted(OUTCOMES), help="按原假设与判据记录结果类型")
    p.add_argument("--failure-type", choices=sorted(FAILURES), help="failed/aborted 时的失败原因分类")
    p.add_argument("--metrics", help="一句话指标摘要")
    p.add_argument("--tier", choices=sorted(TIERS), help='已识别 manifest 默认 T0，通用旧清单按 T0 归档')
    p.add_argument("--protocol", action="append", help="可重复；COMP-* 协议组件")
    p.add_argument("--component", action="append", help="可重复；COMP-* 组件")
    p.add_argument("--claim", action="append", help="可重复；CLAIM-* 结论")
    p.add_argument('--family', default='auto', help='manifest 类型，默认按已知格式识别')
    p.add_argument('--attempt', type=int, help='上游未写尝试序号时明确提供')
    p.add_argument('--question', action='append', help='可重复；Q-* 研究问题')
    p.add_argument('--sample', action='append', help='可重复；SAMPLE-* 已登记样本段')
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_register)

    p = sub.add_parser('run', parents=[common], help='采集支持的实验工具运行并登记')
    run_sub = p.add_subparsers(dest='action', required=True)
    rp = run_sub.add_parser('eval-validate', parents=[common], help='只读验证 L1 交付并记录每次尝试')
    rp.add_argument('--handoff', required=True)
    rp.add_argument('--run-id', required=True)
    rp.add_argument('--attempt', type=int, default=1)
    rp.add_argument('--timeout', type=float, help='等待秒数，超时登记为中止')
    rp.add_argument('--question', action='append')
    rp.set_defaults(func=cmd_run_eval)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    if yaml is None:
        print("缺少 PyYAML：请用项目 .venv 运行（.venv\\Scripts\\python.exe）", file=sys.stderr)
        return 2
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else DEFAULT_ROOT
    reg = Registry(root).load()
    try:
        return int(args.func(reg, args) or 0)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
