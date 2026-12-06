"""Local manifest adapters and attempt capture for the read-only L1 evaluator."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


SPOOL = Path("output/research-runs")
ATTEMPT_SCHEMA = "rs-run-attempt-v1"
FAMILIES = ("train_harness", "eval_tools", "research_l1", "r08_pipeline")
IDENTITY_FIELDS = ("family", "run_id", "attempt", "payload_sha256")


class LifecycleError(ValueError):
    """A recognized manifest, registration, or attempt is invalid."""


class UnknownManifestError(LifecycleError):
    """Auto detection found no supported manifest shape."""


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _canonical(data):
    try:
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise LifecycleError(f"清单包含不能规范化的 JSON 值：{exc}") from exc


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LifecycleError(f"清单 JSON 键重复：{key}")
        result[key] = value
    return result


def _read_json(path):
    try:
        raw = path.read_bytes()
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LifecycleError(f"无法读取 JSON 清单 {path}：{exc}") from exc
    if not isinstance(body, dict):
        raise LifecycleError(f"清单必须为 JSON 对象：{path}")
    return body, raw


def _display(root, path):
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _object(body, key, *, required=False):
    value = body.get(key)
    if value is None and not required:
        return {}
    if not isinstance(value, dict):
        raise LifecycleError(f"{key} 必须为对象")
    return value


def _text(value, field, *, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise LifecycleError(f"{field} 必须为非空字符串")
    return value


def _run_id(value):
    value = _text(value, "run_id", required=True)
    if value != value.strip() or len(value) > 160 or not value.isprintable():
        raise LifecycleError("run_id 须为不带首尾空格的 1–160 个可见字符")
    return value


def _attempt(value):
    if type(value) is not int or not 1 <= value <= 9999:
        raise LifecycleError("attempt 须为 1–9999 的整数")
    return value


def _seed(value):
    values = value if isinstance(value, list) else [value]
    if value is not None and any(not (type(seed) is int and seed >= 0 or seed == "raw") for seed in values):
        raise LifecycleError("seed/seeds 须为非负整数或 raw")
    return value


def _detect(body):
    schema = body.get("schema")
    if isinstance(schema, str) and schema.startswith("rs-run-attempt-"):
        if schema != ATTEMPT_SCHEMA:
            raise LifecycleError(f"不支持的 attempt 清单版本：{schema}")
        if body.get("family") != "eval_tools":
            raise LifecycleError("当前 attempt 清单只支持 eval_tools 只读校验")
        return "eval_tools"
    version = body.get("manifest_version")
    if isinstance(version, str) and version.startswith("train-harness"):
        return "train_harness"
    if body.get("report_type") == "eval_report" or {"contract", "manifest_ref", "overall_verdict"} <= body.keys():
        return "eval_tools"
    if "hypothesis_id" in body and ("arm" in body or "predictions_sha256" in body):
        return "research_l1"
    kind = body.get("object_kind")
    if kind in ("panel_manifest_v2", "frozen_snapshot_v2", "frozen_snapshot_v3") or (
            "tag" in body and ("registry" in body or "chunks" in body)):
        return "r08_pipeline"
    raise UnknownManifestError("未识别清单格式")


def _fields(body, family):
    """Extract declared fields. Unknown values stay null."""
    meta = {"run_id": body.get("run_id"), "snapshot_id": body.get("snapshot_id"),
            "snapshot_digest": body.get("snapshot_digest"), "code_digest": body.get("code_digest"),
            "seed": body.get("seeds", body.get("seed")), "metrics": _object(body, "metrics"),
            "upstream_hash": body.get("manifest_hash"), "status": "completed",
            "result_type": "unknown", "failure_type": None, "mode": "diagnostic",
            "replay": body.get("repro_command") or body.get("command"),
            "observed_at": body.get("generated_at_utc") or body.get("generated_at"),
            "result": "保留清单的运行事实，待人工审阅。"}

    if body.get("schema") == ATTEMPT_SCHEMA:
        status = body.get("status")
        failure = body.get("failure_type")
        if status not in ("completed", "failed", "aborted"):
            raise LifecycleError("attempt 清单须有终态")
        if (status == "completed" and failure is not None) or (
                status != "completed" and failure not in ("execution", "protocol", "unknown")):
            raise LifecycleError("attempt 的失败类型与终态不一致")
        try:
            started_at = datetime.fromisoformat(_text(body.get("started_at"), "started_at", required=True))
            finished_at = datetime.fromisoformat(_text(body.get("finished_at"), "finished_at", required=True))
            if started_at.utcoffset() is None or finished_at.utcoffset() is None or started_at > finished_at:
                raise ValueError
        except ValueError as exc:
            raise LifecycleError("attempt 起止时间须带时区且顺序有效") from exc
        code = body.get("exit_code")
        if code is not None and type(code) is not int:
            raise LifecycleError("exit_code 须为整数或 null")
        validation = meta["metrics"].get("validation")
        passed = code == 0 and isinstance(validation, dict) and validation.get('ok') is True and validation.get('verdict') == 'PASS'
        drift = body.get('input_drift', False)
        if type(drift) is not bool or (drift and (status, failure) != ('failed', 'protocol')):
            raise LifecycleError('输入漂移标记与运行终态不一致')
        if drift:
            request = _object(body, 'request', required=True)
            after = _object(body, 'inputs_after', required=True)
            before_inputs = _object(request, 'input_sha256', required=True)
            before_code = _object(_object(request, 'code_digest', required=True), 'package_files', required=True)
            after_inputs = _object(after, 'input_sha256', required=True)
            after_code = _object(after, 'package_files', required=True)
            if before_inputs == after_inputs and before_code == after_code:
                raise LifecycleError('输入漂移缺少变化指纹')
        if status == 'completed' and not passed:
            raise LifecycleError("completed attempt 缺通过的只读校验结果")
        if passed and status != 'completed' and not drift:
            raise LifecycleError('通过的只读校验与失败或中止终态矛盾')
        meta.update(status="completed" if status == "completed" else "failed", failure_type=failure, mode="audit",
                    result_type="unknown" if status == "completed" else status,
                    observed_at=body["finished_at"], result=_text(body.get("result"), "result", required=True))

    elif family == "train_harness":
        core = _object(body, "core", required=True)
        version = body.get("manifest_version")
        if version == "train-harness-run-v2":
            identity = _object(body, "identity")
            meta["snapshot_id"] = body.get("snapshot_id") or identity.get("snapshot_id")
            meta["snapshot_digest"] = body.get("snapshot_digest") or identity.get("snapshot_digest")
            meta["code_digest"] = body.get("code_digest_detail") or core.get("code_digest")
        elif version == "train-harness-v2-run-v1":
            panel = _object(core, "panel", required=True)
            meta["snapshot_id"] = panel.get("snapshot_id")
            meta["snapshot_digest"] = panel.get("panel_digest")
            meta["seed"] = core.get("seed")
            meta["metrics"] = {**meta["metrics"], "results": _object(body, "results")}
        else:
            raise LifecycleError(f"不支持的训练清单版本：{version}")
        if "metrics_sha256" in body:
            meta["metrics"] = {**meta["metrics"], "metrics_sha256": body["metrics_sha256"]}

    elif family == "eval_tools":
        contract = _object(body, "contract", required=True)
        round_id = _text(body.get("round_id"), "round_id", required=True)
        verdict = body.get("overall_verdict")
        if verdict not in ("PASS", "FAIL", "BLOCKED"):
            raise LifecycleError("评估报告缺有效 overall_verdict")
        meta.update(run_id=meta["run_id"] if meta["run_id"] is not None else f"eval:{round_id}",
                    snapshot_id=contract.get("snapshot_id"), snapshot_digest=contract.get("snapshot_digest"),
                    metrics={**meta["metrics"], **{key: body[key] for key in (
                        "overall_verdict", "validity", "hypotheses", "schema_validation") if key in body}},
                    result=f"评估报告记录 overall_verdict={verdict}，沿用报告条件。")
        if verdict == "BLOCKED":
            meta.update(status="failed", result_type="failed", failure_type="protocol")

    elif family == "research_l1":
        for key in ("hypothesis_id", "arm", "model"):
            _text(body.get(key), key, required=True)
        if "seed" not in body or body["seed"] is None:
            raise LifecycleError("L1 run 清单缺 seed")

    elif family == "r08_pipeline":
        kind = body.get("object_kind")
        snapshot_id = _text(meta["snapshot_id"], "snapshot_id", required=True)
        if kind in ("frozen_snapshot_v2", "frozen_snapshot_v3"):
            meta["snapshot_digest"] = body.get("digest") or body.get("snapshot_digest")
            inferred_id = f"snapshot:{snapshot_id}"
        else:
            tag = _text(body.get("tag"), "tag", required=True)
            inferred_id = f"panel:{snapshot_id}:{tag}"
        meta.update(run_id=meta["run_id"] if meta["run_id"] is not None else inferred_id,
                    mode="infra", metrics={**meta["metrics"], **{key: body[key] for key in (
                        "stats", "n_candidates", "n_feature_rows") if key in body}})

    _run_id(meta["run_id"])
    for key in ("snapshot_id", "snapshot_digest", "upstream_hash", "replay", "observed_at"):
        _text(meta[key], key, required=key == "snapshot_id" and body.get("schema") != ATTEMPT_SCHEMA)
    if meta["code_digest"] is not None and not (
            isinstance(meta["code_digest"], dict) and meta["code_digest"] or
            isinstance(meta["code_digest"], str) and meta["code_digest"].strip()):
        raise LifecycleError("code_digest 须为非空对象或字符串")
    _seed(meta["seed"])
    return meta


def adapt_manifest(path, root, *, family="auto", attempt=None):
    """Read a known manifest and derive a stable family/run/attempt identity."""
    root = Path(root).resolve()
    path = Path(path)
    path = (path if path.is_absolute() else root / path).resolve()
    body, raw = _read_json(path)
    try:
        detected = _detect(body)
    except UnknownManifestError as exc:
        if family != "auto":
            raise LifecycleError(f"指定 {family} 但清单格式无法识别") from exc
        raise
    if family != "auto" and (family not in FAMILIES or family != detected):
        raise LifecycleError(f"清单格式 {detected} 与指定类型 {family} 不符")
    fields = _fields(body, detected)
    declared = body.get("attempt")
    if body.get("schema") == ATTEMPT_SCHEMA:
        if declared is None:
            raise LifecycleError("attempt 清单缺 attempt")
        logs = _object(body, "logs", required=True)
        if set(logs) != {"stdout.txt", "stderr.txt"}:
            raise LifecycleError("attempt 清单缺固定的 stdout/stderr 产物")
        validation = None
        for name, info in logs.items():
            try:
                raw_log = (path.parent / name).read_bytes()
            except OSError as exc:
                raise LifecycleError(f"attempt 日志不可读：{name}") from exc
            if (not isinstance(info, dict) or type(info.get("bytes")) is not int or
                    info["bytes"] != len(raw_log) or _sha(raw_log) != info.get("sha256")):
                raise LifecycleError(f"attempt 日志缺失或哈希不一致：{name}")
            if name == 'stdout.txt':
                validation = _parse_validation(raw_log)
        if _canonical(validation) != _canonical(fields['metrics'].get('validation')):
            raise LifecycleError('attempt 清单中的校验结果与 stdout 不一致')
    number = _attempt(declared if declared is not None else 1 if attempt is None else attempt)
    if attempt is not None and _attempt(attempt) != number:
        raise LifecycleError("指定 attempt 与清单声明不一致")
    key = [detected, fields["run_id"], number]
    return {**fields, "family": detected, "attempt": number,
            "exp_id": "EXP-RUN-" + _sha(_canonical(key))[:24].upper(),
            "payload_sha256": _sha(_canonical(body)), "manifest_sha256": _sha(raw),
            "manifest_path": _display(root, path)}


def identity_of(adapted):
    return {field: adapted[field] for field in IDENTITY_FIELDS}


def registration_action(experiments, adapted, exp_id=None):
    """Call under registration_lock after reloading the experiment registry."""
    if not isinstance(experiments, Mapping):
        raise LifecycleError("experiments 须为按 EXP-ID 索引的登记对象")
    identity = identity_of(adapted)
    key_fields = IDENTITY_FIELDS[:-1]
    matching = [(ident, record["lifecycle"]) for ident, record in experiments.items()
                if isinstance(record.get("lifecycle"), dict) and all(
                    record["lifecycle"].get(field) == identity[field] for field in key_fields)]
    if len(matching) > 1:
        raise LifecycleError("同一运行尝试已有多条实验记录，需人工核对")
    if matching:
        ident, existing = matching[0]
        if existing.get("payload_sha256") != identity["payload_sha256"]:
            raise LifecycleError(f"运行尝试与 {ident} 的清单内容冲突；保留原记录")
        if exp_id is not None and ident != exp_id:
            raise LifecycleError(f"同一运行尝试已登记为 {ident}")
        return "duplicate"
    target = exp_id or adapted["exp_id"]
    if target in experiments:
        raise LifecycleError(f"目标 EXP-ID {target} 已占用")
    return "append"


@contextmanager
def registration_lock(root, timeout=10.0):
    """Serialize readers/writers that participate in the rs append protocol."""
    path = Path(root).resolve() / SPOOL / ".registry.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            def lock():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

            def unlock():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def lock():
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def unlock():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        end = time.monotonic() + timeout
        while True:
            try:
                lock()
                break
            except OSError as exc:
                if time.monotonic() >= end:
                    raise LifecycleError("实验登记锁等待超时") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            unlock()


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_json(path, payload):
    raw = _canonical(payload) + b"\n"
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _file_sha(path):
    try:
        if not path.is_file():
            return None
        hashed = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                hashed.update(chunk)
        return hashed.hexdigest()
    except OSError:
        return None


def _input_hashes(workspace, handoff):
    paths = {handoff / name for name in ("BINDING.json", "eval_spec.json", "README.md")}
    runs = handoff / "runs"
    if runs.is_dir():
        for run in runs.iterdir():
            if run.is_dir():
                paths.update(run / name for name in ("run_manifest.json", "predictions.parquet"))
    try:
        binding, _ = _read_json(handoff / "BINDING.json")
    except LifecycleError:
        binding = {}
    snapshot, contract = binding.get("snapshot"), binding.get("contract")
    if isinstance(snapshot, dict) and isinstance(contract, dict):
        directory = snapshot.get("snapshot_dir")
        if isinstance(directory, str) and directory.strip():
            for key in ("label_table", "feature_table", "controls_table"):
                value = contract.get(key)
                if isinstance(value, str) and value.strip():
                    paths.add(workspace / directory / value)
    try:
        readme = (handoff / "README.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        readme = ""
    # The evaluator resolves README hash entries against handoff, then workspace.
    for line in readme.splitlines():
        has_sha = re.search(r"\b[0-9a-fA-F]{64}\b", line)
        for token in re.findall(r"[A-Za-z0-9_./\\-]+\.(?:json|parquet|csv|md|npz|txt|py)", line):
            if has_sha or "validate" in token.lower():
                relative = token.replace("\\", "/").lstrip("./")
                paths.update((handoff / relative, workspace / relative))
    paths = {path.resolve() for path in paths}
    return {_display(workspace, path): _file_sha(path) for path in sorted(paths)}


def _evaluator_hashes(workspace):
    package = workspace / "project/linglai/eval_tools"
    paths = sorted([*package.glob("*.py"), *(package / "schemas").glob("*.json")])
    return {_display(workspace, path): _file_sha(path) for path in paths}


def _parse_validation(stdout):
    try:
        body = json.loads(stdout.decode("utf-8"))
        _canonical(body)
    except (UnicodeError, json.JSONDecodeError, LifecycleError):
        return None
    if not isinstance(body, dict) or type(body.get("ok")) is not bool:
        return None
    return body


def capture_eval_validation(root, handoff, spool=None, *, run_id, attempt=1, timeout=None,
                            python=sys.executable, workspace=None):
    """Run the existing evaluator in validate-only mode and persist its attempt."""
    root = Path(root).resolve()
    workspace = Path(workspace or root).resolve()
    spool = Path(spool) if spool is not None else root / SPOOL
    if not spool.is_absolute():
        spool = root / spool
    handoff = Path(handoff)
    handoff = (handoff if handoff.is_absolute() else workspace / handoff).resolve()
    if not handoff.is_relative_to(workspace):
        raise LifecycleError("只读校验交付目录须位于工作区内")
    run_id = _run_id(run_id)
    attempt = _attempt(attempt)
    if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
        raise LifecycleError("timeout 须为正的有限秒数")
    code = workspace / "project/linglai/eval_tools/l1_eval.py"
    code_hash = _file_sha(code)
    if code_hash is None:
        raise LifecycleError(f"工作区缺只读校验入口：{code}")
    code_digest = {"eval_script_sha256": code_hash, "package_files": _evaluator_hashes(workspace)}
    argv = [str(python), "-m", "eval_tools.l1_eval", "--handoff", str(handoff), "--validate-only"]
    request = {"handoff": _display(workspace, handoff), "timeout_seconds": timeout,
               "input_sha256": _input_hashes(workspace, handoff), "code_digest": code_digest, "argv": argv}
    job = spool / _sha(_canonical(["eval_tools", run_id]))[:24]
    directory = job / f"attempt-{attempt:04d}"
    terminal = directory / "manifest.json"
    if terminal.is_file():
        existing, _ = _read_json(terminal)
        if existing.get("run_id") == run_id and existing.get("attempt") == attempt and existing.get("request") == request:
            adapt_manifest(terminal, root)
            return terminal
        raise LifecycleError("该运行尝试已存在，输入或执行选项发生变化")
    if attempt > 1:
        previous_path = job / f"attempt-{attempt - 1:04d}" / "manifest.json"
        if not previous_path.is_file():
            raise LifecycleError("重试须接在上一已落盘的终态之后")
        previous = adapt_manifest(previous_path, root)
        if previous["run_id"] != run_id or previous["attempt"] != attempt - 1 or previous["status"] != "failed":
            raise LifecycleError("同一 run_id 只可在失败或中止后重试")
    job.mkdir(parents=True, exist_ok=True)
    try:
        directory.mkdir()
    except FileExistsError as exc:
        raise LifecycleError("运行尝试已预留或未形成终态；先核对现有记录") from exc
    started = {"schema": ATTEMPT_SCHEMA, "family": "eval_tools", "run_id": run_id, "attempt": attempt,
               "started_at": _utc_now(), "request": request}
    _atomic_json(directory / "started.json", started)

    stdout = stderr = b""
    code_value = None
    status, failure, result = "failed", "execution", "只读校验未正常返回。"
    try:
        child = subprocess.run(argv, cwd=workspace / "project/linglai", capture_output=True,
                               env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"},
                               timeout=timeout, check=False)
        stdout, stderr, code_value = child.stdout, child.stderr, child.returncode
        validation = _parse_validation(stdout)
        if child.returncode == 0 and validation and validation["ok"] and validation.get("verdict") == "PASS":
            status, failure, result = "completed", None, "只读交付校验通过。"
        elif child.returncode in (-2, -15, -1073741510, 130, 143, 3221225786):
            status, result = "aborted", "只读校验被中止。"
        elif child.returncode == 1 and validation and not validation["ok"]:
            failure, result = "protocol", "只读交付校验未通过。"
    except subprocess.TimeoutExpired as exc:
        stdout, stderr = exc.stdout or b"", exc.stderr or b""
        status, result = "aborted", "只读校验超时中止。"
    except KeyboardInterrupt:
        status, result = "aborted", "只读校验收到键盘中断。"
    except OSError as exc:
        stderr = str(exc).encode("utf-8")

    binding = {}
    binding_key = _display(workspace, (handoff / "BINDING.json").resolve())
    binding_hash = request["input_sha256"].get(binding_key)
    inputs_after = {'input_sha256': _input_hashes(workspace, handoff), 'package_files': _evaluator_hashes(workspace)}
    input_drift = (inputs_after['input_sha256'] != request['input_sha256']
                   or inputs_after['package_files'] != code_digest['package_files'])
    if input_drift:
        status, failure, result = "failed", "protocol", "校验期间输入或脚本发生变化，需重试。"
    elif binding_hash is not None:
        try:
            candidate, raw = _read_json(handoff / "BINDING.json")
            if _sha(raw) == binding_hash:
                binding = candidate
        except LifecycleError:
            pass
    snapshot = binding.get("snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    seeds = binding.get("seeds")
    try:
        _seed(seeds)
    except LifecycleError:
        seeds = None
    cwd = str(workspace / "project/linglai")
    if os.name == "nt":
        def quote(arg):
            return "'" + arg.replace("'", "''") + "'"
        replay = (f"Push-Location -LiteralPath {quote(cwd)}; try {{ & " + " ".join(map(quote, argv)) +
                  " } finally { Pop-Location }")
    else:
        replay = f"(cd {shlex.quote(cwd)} && {shlex.join(argv)})"
    (directory / "stdout.txt").write_bytes(stdout)
    (directory / "stderr.txt").write_bytes(stderr)
    _atomic_json(terminal, {**started, "finished_at": _utc_now(), "status": status,
                           "input_drift": input_drift,
                           "inputs_after": inputs_after if input_drift else None,
                           "failure_type": failure, "result": result, "exit_code": code_value,
                           "snapshot_id": snapshot.get("snapshot_id") if isinstance(snapshot.get("snapshot_id"), str) and snapshot["snapshot_id"].strip() else None,
                           "snapshot_digest": snapshot.get("snapshot_digest") if isinstance(snapshot.get("snapshot_digest"), str) and snapshot["snapshot_digest"].strip() else None,
                           "seeds": seeds, "code_digest": code_digest, "command": replay,
                           "metrics": {"validation": _parse_validation(stdout)},
                           "logs": {name: {"sha256": _sha(data), "bytes": len(data)} for name, data in (
                               ("stdout.txt", stdout), ("stderr.txt", stderr))}})
    return terminal


def pending_attempts(root, experiments):
    """Report pending, incomplete or conflicted attempts in the default spool."""
    root = Path(root).resolve()
    spool = root / SPOOL
    pending = []
    for directory in sorted(spool.glob("*/attempt-*")):
        terminal = directory / "manifest.json"
        started = directory / "started.json"
        if not terminal.is_file():
            pending.append({"state": "incomplete", "path": _display(root, started if started.is_file() else directory)})
            continue
        row = {"path": _display(root, terminal)}
        try:
            adapted = adapt_manifest(terminal, root, family="eval_tools")
        except LifecycleError as exc:
            pending.append({**row, "state": "invalid", "error": str(exc)})
            continue
        row.update(run_id=adapted["run_id"], attempt=adapted["attempt"], exp_id=adapted["exp_id"])
        try:
            if registration_action(experiments, adapted) == "append":
                pending.append({**row, "state": "unregistered"})
        except LifecycleError as exc:
            pending.append({**row, "state": "conflict", "error": str(exc)})
    return pending
