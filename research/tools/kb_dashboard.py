"""Serve the local Research OS operations dashboard on loopback."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen
import webbrowser

from freshness import check
from historical_exp_inventory import discover
from kb_store import current_corpus, header, source_drift, stored_manifest
from plan_tool import load_plan, validate_plan
from rs import DEFAULT_ROOT, Registry
from weekly_review import streak


ROOT = DEFAULT_ROOT
UI = Path(__file__).with_name("dashboard")


def snapshot(root):
    reg = Registry(root).load()
    checks = []

    def row(name, label, ok, detail, action=""):
        checks.append(dict(name=name, label=label, ok=ok, detail=detail, action=action))

    def validation(name, findings):
        problems = [f for f in findings if f["level"] in ("error", "warning")]
        row(name, "需核查" if problems else "通过", not problems,
            " · ".join(f["message"] for f in problems[:5]) or "严格检查通过")

    validation("注册表", reg.validate())
    experiments = []
    for ident, exp in reg.experiments.items():
        experiments.append(dict(id=ident, title=exp.get("title", ""), date=str(exp.get("date") or ""),
                                line=exp.get("line"), result=exp.get("result_type"), docs=exp.get("source_docs") or [],
                                replay=exp.get("replay"), artifacts=len(exp.get("artifacts") or []),
                                claims=sorted(reg.claims_using_experiment(ident)),
                                identity=bool(exp.get("manifest") or exp.get("lifecycle"))))
    experiments.sort(key=lambda e: (e["date"], e["id"]), reverse=True)
    plan = load_plan(root)
    validation("计划", validate_plan(plan, reg, root))
    fresh = check(root)
    src, views = fresh["sources"], fresh["views"]
    source_errors = src["changed"] + src["missing"] + src["errors"]
    row("来源指纹", "部分覆盖" if src["status"] == "partial" else src["status"],
        not source_errors, f"已核对 {src['current']}/{src['tracked']} 个来源，另有 {len(src['untracked'])} 份文档未纳入指纹。" +
        " ".join(source_errors[:5]))
    row("主索引", views["status"], views["status"] == "current",
        " · ".join(views["reasons"]) or "派生视图与登记输入一致", "rs index")

    for name, path, regex, action in [
        ("恢复卡", "research/NOW.md", r"注册表：实验 (\d+)", "rs resume --write"),
        ("复现目录", "research/replay/INDEX.md", r"共 (\d+) 项已登记实验", "python research/tools/experiment_replay_inventory.py"),
    ]:
        file = root / path
        match = re.search(regex, file.read_text(encoding="utf-8")) if file.is_file() else None
        count = int(match[1]) if match else None
        equal = count == len(experiments)
        row(name, "数量一致" if equal else "待同步", equal,
            f"页面记录 {count if count is not None else '未知'} 项，当前登记 {len(experiments)} 项。", action)

    drift = []
    try:
        uri = (root / "output/research_kb/corpus.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            active = header(conn)
            if active:
                drift = list(source_drift(root, stored_manifest(conn, active[0])))
            current, manifest, passages = current_corpus(conn, root)
        row("原文快照", "可用", True, f"{len(passages)} 个片段 · {current[:12]}")
    except (OSError, sqlite3.Error, ValueError) as exc:
        row("原文快照", "校验失败", False, "来源已变动：" + "、".join(drift) if drift else str(exc),
            "核对变更后运行 python research/tools/kb_store.py freeze")

    receipts, invalid = [], []
    for file in sorted((root / "research/ops/weekly").glob("*.json")):
        try:
            record = json.loads(file.read_text(encoding="utf-8"))
            stamp = date.fromisoformat(record["date"])
            if type(record["clean_week"]) is not bool or stamp.isoformat() != file.stem:
                raise ValueError("日期或状态错误")
            receipts.append({k: record[k] for k in ("date", "clean_week", "review_note")})
        except (OSError, KeyError, ValueError, TypeError):
            invalid.append(file.name)
    today = date.today()
    weeks = []
    monday = today - timedelta(days=today.weekday())
    for offset in range(3, -1, -1):
        start = monday - timedelta(weeks=offset)
        records = [r for r in receipts if start <= date.fromisoformat(r["date"]) < start + timedelta(days=7)
                   and date.fromisoformat(r["date"]) <= today]
        state = ("通过" if all(r["clean_week"] for r in records) else "未通过") if records else ("本周待检" if not offset else "缺回执")
        weeks.append(dict(date=start.isoformat(), state=state, records=records))
    consecutive = streak(receipts, today)
    row("周检回执", "待核查" if invalid else f"{consecutive}/4 周", consecutive >= 4 and not invalid,
        "异常回执：" + "、".join(invalid) if invalid else f"最近回执 {receipts[-1]['date'] if receipts else '暂无'}",
        "按运维手册完成实际复核并记录回执")
    pending = []
    try:
        for item in discover(root)["candidates"]:
            if item["status"] == "report_to_review":
                pending.append(dict(id=item["id"], docs=[d["path"] for d in item["documents"]]))
        pending.reverse()
    except (OSError, ValueError) as exc:
        row("报告盘点", "无法核对", False, str(exc))
    return dict(time=datetime.now().astimezone().isoformat(timespec="seconds"), checks=checks,
                experiments=experiments, pending=pending, weeks=weeks, streak=consecutive,
                counts=dict(experiments=len(experiments), claims=len(reg.claims), issues=len(reg.issues)),
                plan=dict(phase=plan.get("current_phase"), updated=plan.get("updated_at"),
                          counts=Counter(t["status"] for t in plan.get("tasks", [])),
                          active=[(t["id"], t["title"], t["status"]) for t in plan.get("tasks", [])
                                  if t["status"] in ("doing", "blocked")]))


def probe():
    from research_query import query

    data = query(Registry(ROOT).load(), {"action": "preflight", "text": "engine"})
    return dict(mode=data["mode"], counts=data["counts"])


class Handler(BaseHTTPRequestHandler):
    def send(self, status, content, mime):
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        try:
            assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                      "/style.css": ("style.css", "text/css")}
            if url.path in assets:
                name, mime = assets[url.path]
                return self.send(200, (UI / name).read_text(encoding="utf-8"), mime)
            if url.path == "/report":
                rel = parse_qs(url.query).get("path", [""])[0]
                file = (ROOT / rel).resolve()
                if file.suffix.lower() != ".md" or not any(file.is_relative_to(ROOT / p) for p in
                      ("research", "project/linglai/docs", "lines", "shared")) or not file.is_file():
                    return self.send(404, "文档不在面板可读范围", "text/plain")
                return self.send(200, file.read_text(encoding="utf-8-sig"), "text/plain")
            if url.path == "/api/status":
                with self.server.lock:
                    if monotonic() >= self.server.expiry:
                        self.server.data = snapshot(ROOT)
                        self.server.expiry = monotonic() + 3
                    data = self.server.data
            elif url.path == "/api/probe":
                with self.server.probe_lock:
                    if monotonic() >= self.server.probe_expiry:
                        self.server.probe_data = probe()
                        self.server.probe_expiry = monotonic() + 10
                    data = self.server.probe_data
            elif url.path == "/api/identity":
                data = {"service": "research-kb-dashboard", "root": str(ROOT)}
            else:
                return self.send(404, "未找到", "text/plain")
            self.send(200, json.dumps(data, ensure_ascii=False, default=str), "application/json")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            detail = type(exc).__name__ if url.path == "/api/probe" and not isinstance(exc, ValueError) else str(exc)
            self.send(503, json.dumps({"error": detail}, ensure_ascii=False), "application/json")


class DashboardServer(ThreadingHTTPServer):
    # Windows permits two listeners on a port when both request SO_REUSEADDR.
    allow_reuse_address = False
    allow_reuse_port = False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}/"
    try:
        server = DashboardServer(("127.0.0.1", args.port), Handler)
    except OSError:
        with urlopen(url + "api/identity", timeout=2) as response:
            if json.load(response) != {"service": "research-kb-dashboard", "root": str(ROOT)}:
                raise RuntimeError("端口已被其他服务占用")
        if args.open:
            webbrowser.open(url)
        return
    with server:
        server.lock, server.probe_lock = Lock(), Lock()
        server.expiry = server.probe_expiry = 0
        print(url, flush=True)
        if args.open:
            webbrowser.open(url)
        server.serve_forever()


if __name__ == "__main__":
    main()
