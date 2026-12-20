"""本机功能测试授权。运行、部署、账号、具体对象、字段、接收方和操作范围均由受信端绑定。"""

import hashlib
import json
import sqlite3
from uuid import uuid4

from .agent_transport import BrowserTaskError, call_worker
from .auth_receivers import origin
from .functional_route import confirmed_target
from .functional_plan import DEPTH
from .functional_state import assert_original
from .site_config import SiteConfigError, _seal, _unseal
from .store import _utc_now


_TEST = {"测试", "测试环境", "test", "testing", "qa"}
_KNOWN = _TEST | {"生产", "生产环境", "prod", "production", "预发", "预发环境", "staging", "开发", "开发环境", "dev", "本地", "本地环境", "local"}
_PRODUCTION = {"生产", "生产环境", "prod", "production"}
UNRESOLVED = {"pending", "failed", "conflict"}


def private_state(db, run):
    """只在原运行读取授权边界，不信任上层传来的决定或表单描述。"""
    record = db.execute("SELECT * FROM functional_runs WHERE run_id=?", (run,)).fetchone()
    if not record:
        raise SiteConfigError("本次运行没有已登记的功能用例。")
    return record, _unseal(record["scope"], run + "/scope")


def original(record):
    """中断后仍能定位原始材料；没有备份时禁止将当前状态当成原值。"""
    if not record["baseline"]:
        raise SiteConfigError("未保留可核实的原始记录，不能执行写入。")
    return _unseal(record["baseline"], record["run_id"] + "/before")


def scope_for(task, spec, group, cases):
    """绑定本次接收地址和原记录。前后端分离时卡片区分两个来源，只允许当次明确选择。"""
    fields = list(dict.fromkeys(n for c in cases for n in (c["field"], c.get("other")) if n))
    instructions = [[c["field"], c["check"], c.get("other"),
                     {k: v["value"] for k, v in c.get("constraints", {}).items()},
                     {k: v["value"] for k, v in c.get("other_constraints", {}).items()}] for c in cases]
    boundary = {"site": task["deployment_id"], "environment": task["environment"], "account": task["account_id"],
                "identity": "" if task["account_id"] else group["identity"], "url": group["url"], "ids": group["ids"],
                "form": group["form"], "target": group["target"], "submit": group["submit"], "actions": instructions,
                "automatic": spec["autosave"] or group["autosave"], "conversation": spec["conversation"],
                "fields": [{key: group["controls"][name][key] for key in ("type", "name", "id", "binding")} for name in fields]}
    record = group.get("record")
    if record:
        boundary.update(target=confirmed_target(group), read=record["url"], record=record["object"])
    if spec.get("restore_run_id"):
        boundary["restore_run_id"] = spec["restore_run_id"]
    key = hashlib.sha256(json.dumps(boundary, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    env = task["environment"].strip().lower()
    named = " · ".join(f"{k}={v}" for k, v in group["object_ids"].items())
    display = {"module": spec["module"], "target": named or "当前页面唯一表单", "fields": fields,
               "depth": DEPTH[spec["depth"]], "count": len(cases), "production": env in _PRODUCTION,
               "remember": not record and env in _TEST and bool(task["account_id"] or group["object_ids"]),
               "source": origin(group["url"]), "receiver": group["receiver"] + group["receiver_path"],
               "explicit_target": bool(boundary["target"]), "conversation": spec["conversation"],
               "upload": any(c["control"] == "file" for c in cases),
               "automatic": boundary["automatic"], "operations": [c["name"] for c in cases]}
    if spec.get("restore_run_id"):
        display.update(restore_run_id=spec["restore_run_id"], remember=False)
    # 对象归属与本次勾选的用例分开，避免两个测试运行各改一项时互相恢复。
    identity = {k: boundary[k] for k in ("site", "environment", "account", "url", "ids", "form")}
    return key, {"spec": spec, "account": task["account_id"], "session": task["session_id"], "object": identity,
                 "deployment": task["deployment_id"], "environment": task["environment"], "display": display}


def unresolved(db, task, scope):
    """在领取写操作的同一事务检查同对象的活动测试与未确认结果，不读取其他记录的原始资料。"""
    rows = db.execute("""SELECT f.run_id,f.scope,t.phase FROM functional_runs f JOIN browser_tasks t USING(run_id)
        WHERE f.run_id<>? AND t.deployment_id=? AND t.account_id IS ?
          AND f.recovery IN ('pending','failed','conflict')""", (task["run_id"], task["deployment_id"], task["account_id"]))
    for row in rows:
        other = _unseal(row["scope"], row["run_id"] + "/scope")
        if other.get("object") == scope["object"]:
            yield row["run_id"], row["phase"] != "done"


def prepare_access(db, task, spec, group, cases):
    """只有已绑定的对话才发卡。无环境、无身份依据、未绑定或当前任务只读时不试写。"""
    scope_key, scope = scope_for(task, spec, group, cases)
    run = task["run_id"]
    permission = "ask"
    reason = ""
    if not cases:
        reason = "当前未选择可安全执行的写入用例。"
    elif group.get("record_error"):
        reason = group["record_error"]
    elif task["environment"].strip().lower() not in _KNOWN:
        reason = "环境尚未核实，请先确认是测试环境还是生产环境。"
    elif not task["session_id"]:
        reason = "未绑定 DSH 本机对话，无法核实写入授权。"
    elif spec.get("restore_run_id") and spec["restore_run_id"] not in dict(unresolved(db, task, scope)):
        reason = "没有匹配的待恢复对象，未开放写入。"
    elif task["account_id"] and not task["authenticated"]:
        reason = "当前账号身份未核实。"
    elif pending := dict(unresolved(db, task, scope)):
        # 历史异常须重新核实，不能沿用旧许可。原值及处理状态仍归原运行。
        scope["previous"] = list(pending)
        scope["display"].update(remember=False, prior=True)
        if any(pending.values()):
            reason = "同一对象另有在途修改或恢复，已阻止并发操作。"
    elif scope["display"]["remember"] and db.execute(
            "SELECT 1 FROM test_grants WHERE scope_key=? AND deployment_id=?", (scope_key, task["deployment_id"])).fetchone():
        permission = "remembered"
    if reason:
        permission = "readonly"
        scope["readonly_reason"] = reason
    db.execute("""INSERT INTO functional_runs(run_id,scope_key,scope,baseline,permission)
                VALUES(?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET scope_key=excluded.scope_key,scope=excluded.scope,
                baseline=excluded.baseline,permission=excluded.permission""",
               (run, scope_key, _seal(scope, run + "/scope"), _seal(group, run + "/before"), permission))
    return permission, reason


def card_fields(db, task, deadline):
    """生成一次性私有卡。卡片只显示账号称呼及已脱敏的目标，不公开受保护的恢复原值。"""
    _, scope = private_state(db, task["run_id"])
    label = "当前公开页面（无指定账号）"
    if scope["account"]:
        info = db.execute("SELECT number,alias FROM deployment_accounts WHERE account_id=? AND deployment_id=?",
                          (scope["account"], task["deployment_id"])).fetchone()
        if not info:
            raise SiteConfigError("本机账号已变化，未开放写入。")
        label = (_unseal(info["alias"], scope["account"] + "/alias")["alias"] if info["alias"]
                 else f"账号 {info['number']}")
    return {"card_id": str(uuid4()), "purpose": "test_changes", "deadline_at": deadline,
            "account_label": label, **scope["display"]}


def same_scope(task, scope):
    """跨部署、环境、原对话或身份的运行不能使用这次回执。"""
    return bool(scope["session"] and scope["session"] == task["session_id"]
                and scope["account"] == task["account_id"] and (not scope["account"] or task["authenticated"])
                and scope["deployment"] == task["deployment_id"] and scope["environment"] == task["environment"])


def verify_card(store, session, run, card_id):
    """在持写锁前向原浏览器复查，持锁后还会核对卡号、预算和归属。"""
    with store._transaction(mode="ro") as db:
        task = db.execute("""SELECT t.*,d.environment FROM browser_tasks t JOIN deployments d USING(deployment_id)
            WHERE run_id=? AND session_id=? AND phase='input'""", (run, session)).fetchone()
        if not task:
            return False
        fields = _unseal(task["private_fields"], run + "/fields")
        if (fields.get("purpose") != "test_changes" or fields["card_id"] != card_id or _utc_now() >= fields["deadline_at"]):
            return False
        record, scope = private_state(db, run)
        if not same_scope(task, scope) or record["permission"] != "ask":
            return False
        baseline = original(record)
        handle = _unseal(task["handle"], run + "/browser")
    try:
        current = call_worker(handle, "functional_snapshot", spec=scope["spec"], previous=baseline)
        assert_original(baseline, current)
        return True
    except BrowserTaskError:
        return False


def accept_card(db, task, fields, data, valid):
    """仅允许本机卡改变决定。记住严格限定于测试环境的固定对象，可随时撤销。"""
    run = task["run_id"]
    record, scope = private_state(db, run)
    decision = data.get("decision")
    if (fields["card_id"] != data.get("card_id") or record["permission"] != "ask" or not same_scope(task, scope)):
        return {"status": "stale_card", "reason": "授权卡或对象已变化，未执行修改。"}
    if data.get("action") != "submit" or decision not in ("once", "remember", "readonly", "review"):
        raise SiteConfigError("请在本机确认卡选择允许范围或仅只读。")
    if decision == "review":
        return None
    if decision != "readonly" and (not valid or _utc_now() >= fields["deadline_at"]):
        return {"status": "expired", "reason": "页面、身份或原值已变化，未放行。可仅只读或重新核对任务。"}
    if decision == "remember":
        if not scope["display"]["remember"] or task["environment"].lower() not in _TEST:
            raise SiteConfigError("该环境或对象不支持记住写入权限，请仅允许本次。")
        display = _seal(scope["display"], record["scope_key"] + "/grant")
        db.execute("""INSERT OR REPLACE INTO test_grants(scope_key,deployment_id,source_run,approved_at,display)
                   VALUES(?,?,?,?,?)""", (record["scope_key"], task["deployment_id"], run, _utc_now(), display))
    permission = "remembered" if decision == "remember" else decision
    db.execute("UPDATE functional_runs SET permission=? WHERE run_id=?", (permission, run))
    return None


def authorized(db, task, record, scope):
    """每条用例发起前检查即时撤销。已经开始的原值恢复不会被新授权请求覆盖。"""
    if not same_scope(task, scope) or record["permission"] in ("ask", "readonly"):
        return False
    if record["permission"] == "once":
        return True
    return bool(scope["display"]["remember"] and db.execute(
        "SELECT 1 FROM test_grants WHERE scope_key=? AND deployment_id=?",
        (record["scope_key"], task["deployment_id"])).fetchone())


def can_continue(lease):
    """每次输入和写入前重查原宿主、领取号和授权。已发出请求的恢复独立核实，不依赖新操作许可。"""
    from .browser_tasks import exploration_row, task_row
    from .store import Store, _owner_exited
    run = lease["run"]
    try:
        with Store(lease["database"], initialize=False)._transaction(mode="ro") as db:
            task = task_row(db, run)
            state = exploration_row(db, run)
            record, scope = private_state(db, run)
            # 本条的预算在领取时已经扣除，此处不能因恰好到达最后一步把它判作超限。
            return bool(state and not state["stop_requested"] and _utc_now() < state["deadline_at"]
                        and state["host_pid"] and not _owner_exited(state["host_pid"], state["host_stamp"])
                        and task["phase"] == "acting" and task["claim_token"] == lease["claim"]
                        and record["active_case"] == lease["number"] and record["recovery"] == "pending"
                        and authorized(db, task, record, scope))
    except (OSError, sqlite3.DatabaseError, SiteConfigError):
        return False


def session_grants(db, session, revoke=None):
    """展示当前对话使用过的测试授权，客户端仅指定已列出的不可猜范围摘要。"""
    result = []
    for item in db.execute("""SELECT g.scope_key,g.display,d.environment FROM test_grants g
            JOIN deployments d USING(deployment_id) WHERE EXISTS (SELECT 1 FROM browser_tasks t
            JOIN functional_runs f USING(run_id) WHERE t.session_id=? AND (f.scope_key=g.scope_key
            OR t.run_id=g.source_run))""", (session,)):
        key = item["scope_key"]
        if key == revoke:
            db.execute("DELETE FROM test_grants WHERE scope_key=?", (key,))
            continue
        info = _unseal(item["display"], key + "/grant")
        result.append({"id": key, "purpose": "test_changes", "environment": item["environment"],
                       "source": info["source"], "target": info["receiver"], "module": info["module"],
                       "object": info["target"], "fields": info["fields"]})
    return result
