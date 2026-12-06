"""Build review drafts from registered evidence without changing the registry."""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

from freshness import local_path
from impact_graph import claim_evidence, reference_items
from sample_registry import samples_for_claim


DOCUMENT_LIMIT = 128 * 1024
RETRACTION_LEDGER = "project/linglai/docs/RETRACTED_RESULTS.md"
LEGACY_EXPERIMENT_ID = re.compile(r"EXP-?(\d+)([a-z]?)", re.IGNORECASE)


def retraction_ledger(root, experiment_id):
    # Import the existing parser from this checkout, even when --root selects a fixture.
    package_root = Path(__file__).resolve().parents[2] / "project" / "linglai"
    sys.path.insert(0, str(package_root))
    try:
        from eval_tools.retracted import parse_retracted_markdown
    finally:
        sys.path.pop(0)

    try:
        data = local_path(root, RETRACTION_LEDGER).read_bytes()
        ledger = parse_retracted_markdown(data.decode("utf-8-sig"), source=RETRACTION_LEDGER)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"无法读取撤回清单 {RETRACTION_LEDGER}：{exc}") from exc
    if not ledger["entries"] or ledger["parse_errors"]:
        raise ValueError(f"撤回清单无法完整解析：{RETRACTION_LEDGER}")
    match = LEGACY_EXPERIMENT_ID.fullmatch(experiment_id)
    if match:
        identifier = f"exp{int(match[1])}{match[2].lower()}"
        for entry in ledger["entries"]:
            if identifier in {ident.lower() for ident in entry["ids"]}:
                raise ValueError(f"{experiment_id} 在撤回或降级清单 {RETRACTION_LEDGER}:{entry['line']}，请先人工核查")
    return {"path": RETRACTION_LEDGER, "sha256": hashlib.sha256(data).hexdigest()}


def describe_file(root, reference, experiment_id, *, preview=False):
    entry = {"path": reference, "status": "unavailable"}
    try:
        path = local_path(root, reference)
        if not path.is_file():
            return entry
        entry["status"] = "present"
        if not preview or path.suffix.lower() not in {".md", ".txt"}:
            return entry
        with path.open("rb") as stream:
            content = stream.read(DOCUMENT_LIMIT + 1)
        truncated = len(content) > DOCUMENT_LIMIT
        data = content[:DOCUMENT_LIMIT]
        lines = data.decode("utf-8-sig", errors="replace").splitlines()
    except (OSError, ValueError, RuntimeError):
        entry["status"] = "unavailable"
        return entry
    entry.update(preview_sha256=hashlib.sha256(data).hexdigest(), preview_bytes=len(data),
                 preview_truncated=truncated)
    # Keep the observed text and line number separate from the proposed claim.
    candidates = [(number, line.strip()) for number, line in enumerate(lines, 1) if line.strip()]
    selected = next((item for item in candidates if experiment_id.casefold() in item[1].casefold()),
                    candidates[0] if candidates else None)
    if selected:
        number, line = selected
        entry["excerpt"] = {"line": number, "text": line[:300], "truncated": len(line) > 300}
    return entry


def build_draft(reg, experiment_id):
    exp = reg.experiments.get(experiment_id)
    if exp is None:
        raise ValueError(f"找不到实验：{experiment_id}")
    if exp.get("status") != "completed" or exp.get("result_type") in {"failed", "aborted"}:
        raise ValueError(f"{experiment_id} 的状态为 {exp.get('status')} / {exp.get('result_type')}，仅已完成实验可生成候选")
    if experiment_id.startswith("EXP-L3-G1-"):
        raise ValueError(f"{experiment_id} 属于 L3 一代归档，数字仅保留作历史审计")
    verification = exp.get("verification") or {}
    notes = verification.get("notes") if isinstance(verification, dict) else None
    if isinstance(notes, str) and any(marker in notes for marker in ("结果不可引用", "结果不得引用")):
        raise ValueError(f"{experiment_id} 的核查记录明确限制引用，请先人工复核")
    replacements = [item["id"] for item in reg.experiments.values()
                    if experiment_id in reference_items(item.get("supersedes"))]
    if replacements:
        raise ValueError(f"{experiment_id} 已被勘误记录取代：{', '.join(sorted(replacements))}")

    linked_claim_ids = set(reference_items(exp.get("claims")))
    linked_issue_ids = set(reference_items(exp.get("issues")))
    linked_claims = []
    for claim in sorted(reg.claims.values(), key=lambda item: item["id"]):
        counter = claim.get("counter_evidence") or {}
        as_counter = isinstance(counter, dict) and experiment_id in reference_items(counter.get("experiments"))
        if (claim["id"] in linked_claim_ids or as_counter
                or experiment_id in reference_items(claim_evidence(claim).get("experiments"))):
            linked_claims.append({"id": claim["id"], "status": claim.get("status"), "as_counter_evidence": as_counter})
            linked_issue_ids.update(reference_items(claim.get("related_issues")))
    invalid = [item["id"] for item in linked_claims if item["status"] == "invalid"]
    if invalid:
        raise ValueError(f"{experiment_id} 关联作废结论 {', '.join(invalid)}；请先人工核查原记录及反证")
    retractions = retraction_ledger(reg.root, experiment_id)

    metrics = exp.get("metrics") or {}
    if not isinstance(metrics, dict):
        raise ValueError(f"{experiment_id} 的 metrics 不是对象")
    values = metrics.get("values")
    if isinstance(values, dict) and any(
        set(key.lower().split("_")) & {"invalid", "retracted", "buggy"} for key in values
    ):
        raise ValueError(f"{experiment_id} 登记了明确失效的指标字段；请人工拆分审计记录与候选证据")
    documents = [describe_file(reg.root, path, experiment_id, preview=path != RETRACTION_LEDGER)
                 for path in dict.fromkeys(reference_items(exp.get("source_docs")))]
    artifact_refs = reference_items(exp.get("artifacts"))
    metric_artifact = metrics.get("artifact")
    if isinstance(metric_artifact, str) and metric_artifact.strip():
        artifact_refs.append(metric_artifact)
    artifacts = [describe_file(reg.root, path, experiment_id) for path in dict.fromkeys(artifact_refs)]

    linked_issue_ids.update(issue["id"] for issue in reg.issues.values()
                            if experiment_id in reference_items(issue.get("affected_experiments")))
    related_issues = [{"id": ident, "status": reg.issues.get(ident, {}).get("status", "unknown")}
                      for ident in sorted(linked_issue_ids)]
    samples = samples_for_claim(reg.samples, {"id": None, "evidence": {"experiments": [experiment_id]}}, reg.experiments)

    limitations = ["登记值与文档摘录仅为待审来源。待核对指标定义、单位、产物版本与原始计算。",
                   "待审查样本复用、对照可比性、反证及撤回记录。仅供研究线索。"]
    if not any(item["status"] == "present" for item in documents):
        limitations.append("没有可用的仓内登记文档，待补来源。")
    if not isinstance(values, dict) or not any(value is not None for value in values.values()):
        limitations.append("缺可用的结构化指标值，待补原始产物和计算口径。")
    if any(item["status"] != "present" for item in documents + artifacts):
        limitations.append("部分登记来源当前不可用，见 sources；待核对路径及证据完整性。")
    if exp.get("mode") in {"diagnostic", "audit", "infra"}:
        limitations.append("本实验为诊断、审计或基础设施用途，不能据此主张模型表现或准入。")
    if isinstance(verification, dict):
        limitations.extend(f"登记阻断：{note}" for note in reference_items(verification.get("blockers")))
    limitations.extend(f"关联结论 {item['id']} 状态为 {item['status']}，待审查反证或取代关系。"
                       for item in linked_claims if item["status"] in {"invalid", "superseded", "contested", "needs_review"})

    keys = "、".join(key for key, value in list(values.items())[:6] if value is not None) if isinstance(values, dict) else ""
    return {
        "kind": "claim_draft",
        "claim": {
            "id": None, "line": exp.get("line"), "status": "unverified", "level": "observation",
            "statement": f"待核对 {experiment_id} 的登记观察"
                         + (f"，涉及指标 {keys}。" if keys else "。"),
            "conditions": ["待核实样本区间、股票池和时间切分。", "待核实冻结数据、模型版本、评估协议和适用口径。"],
            "limitations": limitations,
            "evidence": {"experiments": [experiment_id],
                         "documents": [item["path"] for item in documents if item["status"] == "present"],
                         "artifacts": [item["path"] for item in artifacts if item["status"] == "present"],
                         "components": reference_items(exp.get("components"))},
            "scope": {"mode": exp.get("mode")},
            "related_issues": [item["id"] for item in related_issues if item["id"] in reg.issues],
            "review": {"last_reviewed": None, "reviewed_by": None,
                       "next_action": "审计指标与文档并补齐条件、限制和反证，再按注册表规则处理。"},
        },
        "registered_experiment": {"location": exp.get("_file"), **{key: exp[key] for key in
            ("title", "date", "mode", "result_type", "verification_tier", "design", "result", "verification",
             "datasets", "protocols", "component_versions", "sample_ids", "manifest") if key in exp}, "metrics": metrics},
        "sources": {"documents": documents, "artifacts": artifacts, "retraction_ledger": retractions},
        "related_claims": linked_claims, "related_issues": related_issues, "sample_exposure": samples,
    }
