"""给 DSH 原生对话提供本次真实结果。仅宿主可登记消息归属，网页不能提交路径或图片。"""

import base64
import json
import re
from pathlib import Path

from .query_report import VERDICT_LABELS, _comparison, evidence_rows, overview
from .query_testing import test_report
from .site_config import SiteConfigError


def _photos(row, evidence):
    """新版多张证据按现场顺序排列；旧记录只沿用其原有截图的文件名。"""
    if evidence.get("images"):
        return evidence["images"]
    return [{"file": Path(row["screenshot"]).name, "caption": "原步骤现场"}] if row["screenshot"] else []


def _image(store, db, run, number, index):
    """先核实原判的证据归属，再从当前运行的证据目录读单张 PNG，拒绝符号链接及异常大小。"""
    if type(number) is not int or type(index) is not int or not 1 <= number <= 30 or not 0 <= index < 12:
        return {"status": "unavailable"}
    row = db.execute("""SELECT step,evidence,screenshot FROM query_results
                      WHERE run_id=? AND scenario=? AND reassesses IS NULL""", (run, number)).fetchone()
    if not row:
        return {"status": "unavailable"}
    photos = _photos(row, json.loads(row["evidence"]))
    if index >= len(photos):
        return {"status": "unavailable"}
    name = photos[index]["file"]
    if not re.fullmatch(str(row["step"]) + r"-[a-f0-9]{12}\.png", name):
        return {"status": "unavailable"}
    folder = store.db_path.resolve().parent / "evidence" / run
    path = folder / name
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            return {"status": "unavailable"}
        with path.open("rb") as stream:
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return {"status": "unavailable"}
        return {"status": "image", "png": base64.b64encode(raw).decode("ascii")}
    except OSError:
        return {"status": "unavailable"}


def _details(db, run):
    """只交付可见文字、证据标题和数字序号。不会把原值、原请求或磁盘位置送到前端。"""
    report = test_report(db, run)
    if report is None:
        return {"status": "unavailable"}
    steps = [dict(row) for row in db.execute("SELECT seq,detail FROM steps WHERE run_id=? ORDER BY seq", (run,))]
    info = overview(report, steps)
    rows = []
    for case in report["cases"]:
        number = case["scenario"]
        status = case["verdict"]
        if status == "pending":
            expectation, actual = "", case.get("reason", "本项没有执行记录。")
        elif case["kind"] in {"form", "function"}:
            expectation, actual = case.get("expected", ""), case.get("actual", "")
        elif not case.get("action_step"):
            expectation, actual = "取得独立操作证据", "原记录未包含可独立核实的业务操作。"
            if case.get("http_status"):
                actual = f"入口文档 HTTP {case['http_status']}"
        else:
            expectation, actual = _comparison(case)
        rows.append({"number": number, "title": case["name"], "verdict": status,
                     "label": VERDICT_LABELS.get(status, "未执行"), "expected": expectation, "actual": actual,
                     "step": case.get("step"), "operation_step": case.get("action_step"),
                     "basis": case.get("basis") if isinstance(case.get("basis"), str) else None,
                     "evidence": evidence_rows(case), "recovery": case.get("recovery"),
                     "images": [x["caption"] for x in _photos(case, case)] if case.get("images") or case.get("screenshot") else [],
                     "image_note": case.get("image_note")})
    return {"status": "report", "run": run, "module": report.get("module") or "页面测试",
            "environment": report.get("environment"), "rows": rows, "overview": info,
            "reused_access": report.get("permission") == "remembered",
            "recovery": report.get("recovery_note"), "active": report.get("active_case")}


def private_evidence(store, data, run):
    """宿主按真实工具回执绑定原回复。浏览器只可获取所在对话已登记的报告与图片。"""
    session, action = data.get("session"), data["action"]
    if not isinstance(session, str) or not session or len(session) > 128:
        raise SiteConfigError("当前对话无效。")
    with store._transaction(mode="rw" if action == "bind_report" else "ro") as db:
        if action == "report_index":
            views = db.execute("SELECT turn_start,run_id FROM test_report_views WHERE session_id=? ORDER BY turn_start",
                               (session,))
            return {"views": [[item[0], item[1]] for item in views]}
        turn = data.get("turn")
        if type(turn) is not int or not 0 <= turn <= 2**53 or not run:
            return {"status": "unavailable"}
        if action == "bind_report":
            found = db.execute("""SELECT 1 FROM exploration_runs e JOIN browser_tasks b USING(run_id)
                WHERE run_id=? AND b.phase='done' AND e.test_plan IS NOT NULL""", (run,)).fetchone()
            if not found:
                return {"status": "unavailable"}
            db.execute("INSERT OR IGNORE INTO test_report_views(session_id,turn_start,run_id) VALUES(?,?,?)",
                       (session, turn, run))
            return {"status": "bound"}
        if not db.execute("SELECT 1 FROM test_report_views WHERE session_id=? AND turn_start=? AND run_id=?",
                          (session, turn, run)).fetchone():
            return {"status": "unavailable"}
        if action == "report_image":
            return _image(store, db, run, data.get("number"), data.get("index"))
        return _details(db, run)
