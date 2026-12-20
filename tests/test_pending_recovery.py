"""用独立临时库复现单字段保存已确认、恢复前重进中断，再由同账号核对原记录。"""

from copy import deepcopy
import json
from uuid import uuid4

import pytest

from examples.functional_site import ORIGINAL
from webtest_atlas.browser_tasks import task_row
from webtest_atlas.functional_access import original, prepare_access, private_state
from webtest_atlas.functional_browser import _describe
from webtest_atlas.functional_plan import FunctionalSpec, sample
from webtest_atlas.functional_record import _match
from webtest_atlas.functional_recovery import restore_source
from webtest_atlas.site_config import SiteConfigError, _seal
from webtest_atlas.store import Store, _utc_now


def _task(db, *, closed):
    """在合成部署下登记同一账号的新旧两次运行，原运行已结案，新会话独立核实登录。"""
    run = str(uuid4())
    now = _utc_now()
    db.execute("""INSERT INTO runs(run_id,status,reason,started_at,finished_at,owner_pid)
                  VALUES(?,?,'合成恢复',?,?,1)""", (run, "read" if closed else "running", now, now if closed else None))
    db.execute("""INSERT INTO browser_tasks(run_id,deployment_id,session_id,phase,account_id,new_account,authenticated)
                  VALUES(?,'demo',?,?,'reader',0,1)""", (run, str(uuid4()), "done" if closed else "acting"))
    return task_row(db, run)


@pytest.fixture
def interrupted(tmp_path, request):
    """以真实表结构、密封授权和样本算法保存原记录。样本位于第二条用例，当前窗口有新的登录指纹。"""
    store = Store(tmp_path / "recovery.sqlite3")
    with store._transaction() as db:
        db.execute("INSERT INTO deployments VALUES ('demo','https://atlas.invalid/','测试')")
        db.execute("""INSERT INTO deployment_accounts(account_id,deployment_id,number,username)
                      VALUES('reader','demo',1,?)""", (b"synthetic",))
        prior = _task(db, closed=True)
        task = dict(_task(db, closed=False))
        source = prior["run_id"]
        target = getattr(request, "param", "预约日期")
        spec = FunctionalSpec(module="借阅偏好", fields=["昵称", target], checks=["edit"]).model_dump()
        spec.pop("restore_run_id", None)
        controls, cases = {}, []
        row = {"id": 42, "alias": ORIGINAL["alias"], "day": ORIGINAL["day"], "weight": 4}
        for label, key, kind in (("昵称", "alias", "text"), ("预约日期", "day", "date"), ("排序", "weight", "radio")):
            controls[label] = {"type": kind, "label": label, "name": key, "binding": key, "id": key,
                               "value": row[key], "ambiguous": False, "min": "", "max": ""}
            if kind == "radio":
                controls[label].update(value=[str(row[key])], multiple=False,
                                       choices=[{"value": v, "disabled": False} for v in ("2", "4")])
            if label not in spec["fields"]:
                continue
            cases.append({"kind": "function", "field": label, "control": kind, "check": "edit",
                          "name": label + " · 修改并重新读取", "blocked": ""})
        before = {"tab": 1, "url": "https://atlas.invalid/preferences", "form": "preferences", "ids": {},
                  "object_ids": {}, "target": "https://atlas.invalid/save", "method": "POST", "submit": "保存",
                  "autosave": False, "receiver": "https://atlas.invalid", "receiver_path": "/save",
                  "identity": {"cookies": "old", "storage": "old"}, "controls": controls, "version": "",
                  "active_marker": "acdf0310"}
        before["record"] = _match(before, "https://atlas.invalid/record", row, [])
        assert before["record"]
        permission, _ = prepare_access(db, prior, spec, before, cases)
        assert permission == "ask"
        db.execute("""UPDATE functional_runs SET permission='once',recovery='pending',active_case=2
                      WHERE run_id=?""", (source,))
        plan = {"functional": True, "module": spec["module"], "operation": spec["operation"], "scenarios": cases}
        db.execute("INSERT INTO exploration_runs(run_id,test_plan) VALUES(?,?)", (source, json.dumps(plan)))
        item = controls[target]
        value = sample(item, "edit", before["active_marker"])
        evidence = {"sample": _describe(item, value, "edit"), "recovery": "pending", "verdict": "error",
                    "actions": [{"phase": "测试", "sent": True, "pending": False,
                                 "requests": [{"method": "POST", "status": 200}]}]}
        db.execute("INSERT INTO steps VALUES(?,2,'read','回读中断',?)", (source, _utc_now()))
        db.execute("""INSERT INTO query_results(run_id,step,scenario,verdict,evidence)
                      VALUES(?,2,2,'error',?)""", (source, json.dumps(evidence)))
        current = deepcopy(before)
        current.pop("active_marker")
        current["identity"] = {"cookies": "new", "storage": "new"}
        current["controls"][target]["value"] = value
        row[item["binding"]] = int(value[0]) if item["type"] == "radio" else value
        current["record"] = _match(current, before["record"]["url"], row, [])
        yield db, task, source, current, cases[1]


def test_verified_restore_source(interrupted):
    """只交还匹配的旧基线供恢复使用，核对本身不得修改现场或提前登记恢复成功。"""
    db, _, _, current, _ = interrupted
    unchanged = deepcopy(current)
    writes = db.total_changes
    saved = restore_source(*interrupted)
    assert saved["controls"]["预约日期"]["value"] == ORIGINAL["day"]
    assert current == unchanged and db.total_changes == writes


@pytest.mark.parametrize("interrupted", ["排序"], indirect=True)
def test_restore_refuses_conflicting_radio_code(interrupted):
    """原值为 4，提交了 2。页面仍选中 2 时，接口返回 8 不能算作原测试写入。"""
    _, _, _, current, _ = interrupted
    assert current["controls"]["排序"]["value"] == ["2"]
    assert restore_source(*interrupted)["controls"]["排序"]["value"] == ["4"]
    row = {"id": 42, "alias": ORIGINAL["alias"], "day": ORIGINAL["day"], "weight": 8}
    current["record"] = _match(current, current["record"]["url"], row, [])
    assert current["record"]["selected"] == {"weight": 8}
    with pytest.raises(SiteConfigError):
        restore_source(*interrupted)


@pytest.mark.parametrize("section,key,value", [
    ("task", "account_id", "another"), ("task", "deployment_id", "another"),
    ("task", "environment", "other"), ("task", "authenticated", 0),
    ("case", "field", "昵称"), ("case", "other", "昵称"), ("case", "check", "cancel"),
    ("current", "record", {}), ("current", "record_error", "来源不唯一"),
    ("current", "target", "https://atlas.invalid/other"), ("current", "receiver_path", "/other"),
    ("current", "version", "42"), ("record", "object", "another-record"),
    ("record", "url", "https://atlas.invalid/other"), ("record", "echoes", {}),
    ("预约日期", "binding", "changed"), ("昵称", "value", "别人修改"),
    ("预约日期", "value", "2028-06-12"), ("预约日期", "value", ORIGINAL["day"]),
])
def test_restore_refuses_changed_scope_or_record(interrupted, section, key, value):
    """逐项替换新任务的身份、单项范围或回读记录。原值已恢复或存在其他差异时也要阻止再次提交。"""
    _, task, _, current, case = interrupted
    sections = {"task": task, "case": case, "current": current, "record": current["record"], **current["controls"]}
    sections[section][key] = value
    with pytest.raises(SiteConfigError):
        restore_source(*interrupted)


@pytest.mark.parametrize("statement", [
    "UPDATE runs SET status='running',finished_at=NULL WHERE run_id=?",
    "UPDATE browser_tasks SET phase='acting' WHERE run_id=?",
    "UPDATE browser_tasks SET authenticated=0 WHERE run_id=?",
    "UPDATE functional_runs SET permission='readonly' WHERE run_id=?",
    "UPDATE functional_runs SET recovery='restored' WHERE run_id=?",
    "UPDATE functional_runs SET active_case=NULL WHERE run_id=?",
    "UPDATE functional_runs SET baseline=NULL WHERE run_id=?",
    "DELETE FROM query_results WHERE run_id=?",
])
def test_restore_requires_closed_source(interrupted, statement):
    """来源任务尚未结案、缺少写入授权或缺少原材料时均不能恢复。"""
    db, _, source, _, _ = interrupted
    assert db.execute(statement, (source,)).rowcount == 1
    with pytest.raises(SiteConfigError):
        restore_source(*interrupted)


@pytest.mark.parametrize("marker", ["", "acdf0311"])
def test_restore_requires_matching_sample_marker(interrupted, marker):
    """即使公开报告中的合成日期与当前值一致，也必须能用原私有标识独立重建该日期。"""
    db, _, source, _, _ = interrupted
    record, _ = private_state(db, source)
    prior = original(record)
    prior["active_marker"] = marker
    db.execute("UPDATE functional_runs SET baseline=? WHERE run_id=?", (_seal(prior, source + "/before"), source))
    with pytest.raises(SiteConfigError):
        restore_source(*interrupted)


@pytest.mark.parametrize("recovery", ["pending", "failed", "restored"])
def test_restore_never_replays_a_prior_attempt(interrupted, recovery):
    """同一账号已有对应恢复尝试，无论结果如何都不能再次领取原样本。"""
    db, _, source, current, case = interrupted
    another = _task(db, closed=True)
    spec = FunctionalSpec(module="借阅偏好", fields=["预约日期"], checks=["edit"]).model_dump()
    prepare_access(db, another, {**spec, "restore_run_id": source}, current, [case])
    db.execute("UPDATE functional_runs SET permission='once',recovery=? WHERE run_id=?", (recovery, another["run_id"]))
    with pytest.raises(SiteConfigError):
        restore_source(*interrupted)


@pytest.mark.parametrize("fault", ["missing", "unconfirmed", "pending", "failed", "rejected", "twice", "restored", "sample"])
def test_restore_requires_one_verified_write(interrupted, fault):
    """仅一次已完成且未被业务拒绝的提交才可进入恢复。已发过恢复请求时不能再次提交。"""
    db, _, source, _, _ = interrupted
    evidence = json.loads(db.execute("SELECT evidence FROM query_results WHERE run_id=?", (source,)).fetchone()[0])
    action, = evidence["actions"]
    if fault == "missing":
        action["requests"] = []
    elif fault == "unconfirmed":
        del action["requests"][0]["status"]
    elif fault == "pending":
        action["pending"] = True
    elif fault == "failed":
        action["requests"][0]["status"] = 503
    elif fault == "rejected":
        action["requests"][0]["rejected"] = True
    elif fault == "twice":
        action["requests"] *= 2
    elif fault == "restored":
        evidence["actions"].append({**action, "phase": "恢复"})
    elif fault == "sample":
        evidence["sample"] = "合成日期 2028-06-12"
    db.execute("UPDATE query_results SET evidence=? WHERE run_id=?", (json.dumps(evidence), source))
    with pytest.raises(SiteConfigError):
        restore_source(*interrupted)
