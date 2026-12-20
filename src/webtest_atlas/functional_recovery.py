"""在新会话中核实已结案的单字段中断写入。仅在原账号、原对象和唯一测试样本均可证明时提供恢复。"""

import json

from .functional_access import original, private_state
from .functional_browser import _describe, _issue, _one_change
from .functional_dom import same_object
from .functional_plan import sample
from .functional_record import selection_conflict
from .functional_rules import constrained
from .functional_state import changes, same_controls
from .site_config import SiteConfigError


def restore_source(db, task, source, current, case):
    """授权前和领取时均核对旧运行。只读本机备份，不把原值、标识或身份信息写入公开计划。"""
    if not task["account_id"] or not task["authenticated"] or source == task["run_id"]:
        raise SiteConfigError("恢复需要在新运行中核实原登录账号。")
    row = db.execute("""SELECT e.test_plan, f.active_case, q.evidence
        FROM runs r JOIN browser_tasks b USING(run_id) JOIN exploration_runs e USING(run_id)
        JOIN functional_runs f USING(run_id) JOIN query_results q ON q.run_id=r.run_id AND q.scenario=f.active_case
        WHERE r.run_id=? AND r.finished_at IS NOT NULL AND b.phase='done' AND b.authenticated=1
        AND b.deployment_id=? AND b.account_id=? AND f.permission='once' AND f.recovery='pending'""",
        (source, task["deployment_id"], task["account_id"])).fetchone()
    if not row:
        raise SiteConfigError("原账号没有可核实的中断提交，未准备恢复。")
    record, scope = private_state(db, source)
    if (scope["account"] != task["account_id"] or scope["deployment"] != task["deployment_id"]
            or scope["environment"] != task["environment"] or scope["spec"].get("restore_run_id")):
        raise SiteConfigError("原运行范围不匹配或已经是恢复操作。")
    for prior in db.execute("""SELECT f.run_id FROM functional_runs f JOIN browser_tasks b USING(run_id)
            WHERE b.deployment_id=? AND b.account_id=? AND f.run_id<>? AND f.recovery<>'untouched'""",
            (task["deployment_id"], task["account_id"], task["run_id"])):
        _, other = private_state(db, prior["run_id"])
        if other["spec"].get("restore_run_id") == source:
            raise SiteConfigError("已有对应的恢复尝试，请核对其结果，不能再次恢复。")
    cases = json.loads(row["test_plan"])["scenarios"]
    index = row["active_case"]
    if not index or not 1 <= index <= len(cases):
        raise SiteConfigError("原运行缺少明确的中断用例。")
    old = cases[index - 1]
    label = case["field"]
    if (case["check"] != "edit" or old["check"] != "edit" or old["field"] != label
            or old.get("other") or case.get("other") or case["control"] == "file"):
        raise SiteConfigError("只能恢复先前实际修改的单一普通字段。")
    evidence = json.loads(row["evidence"])
    actions = evidence.get("actions", [])
    if (len(actions) != 1 or actions[0].get("phase") != "测试" or not actions[0].get("sent")
            or actions[0].get("blocked") or _issue(actions[0]) or len(actions[0].get("requests", [])) != 1
            or not 200 <= actions[0]["requests"][0].get("status", 0) < 300):
        raise SiteConfigError("原写入没有唯一成功回执或已尝试恢复，未准备再次提交。")
    before = original(record)
    previous, live = before.get("record", {}), current.get("record", {})
    if (not previous.get("object") or not previous.get("url") or not same_object(before, current)
            or not same_controls(before, current) or not _one_change(before, current) or current.get("record_error")
            or any(previous.get(key) != live.get(key) for key in ("url", "object", "echoes", "save_key"))
            or (before["receiver"], before["receiver_path"]) != (current["receiver"], current["receiver_path"])):
        raise SiteConfigError("原对象、版本、字段或接口未能核实，未准备恢复。")
    if not before.get("active_marker") or changes(before, current) != [label]:
        raise SiteConfigError("当前资料已还原或存在其他差异，未安排写入。")
    item = constrained(before["controls"][label], old.get("constraints", {}))
    expected = sample(item, "edit", before["active_marker"])
    # 单选组件可能把其他后台编码映射到同一选项。跨会话恢复与正常回读须同样核对实际编码。
    if selection_conflict(current, {label: expected}):
        raise SiteConfigError("记录中的选项编码与中断运行的提交值不一致，未覆盖。")
    if (current["controls"][label]["value"] != expected or expected == item["value"]
            or evidence.get("sample") != _describe(item, expected, "edit")):
        raise SiteConfigError("当前值与中断运行的合成样本不匹配，未覆盖。")
    return before
