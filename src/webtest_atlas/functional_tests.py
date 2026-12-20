"""在原测试运行内登记、授权并串行核实业务用例。每次提交前先独立提交受保护的恢复点。"""

import json
from time import monotonic
from uuid import uuid4

from . import functional_access as access
from . import functional_rules
from . import query_testing as testing
from .agent_transport import BrowserTaskError, ControlDenied, call_worker
from .functional_plan import FunctionalSpec, design_cases
from .functional_recovery import restore_source
from .functional_state import assert_object, assert_original
from .query_knowledge import public_text
from .site_config import SiteConfigError, _seal
from .store import _utc_now


def _safe_spec(handle, data):
    """严格接收业务目的和页面字段，不接收脚本、文件路径、账号、地址、预期实测值或批准标记。"""
    try:
        spec = FunctionalSpec.model_validate(data).model_dump()
    except ValueError as exc:
        raise SiteConfigError("请核对功能模块、范围、深度和当前字段，不传脚本或测试结果。") from exc
    labels = [spec["module"], spec["operation"], *spec["fields"], *spec["exclude"]]
    if spec["submit"]:
        labels.append(spec["submit"])
    if (not all(0 < len(s) <= 80 and s.strip() == s and s.isprintable() and "〔" not in s and public_text(s) == s
                for s in labels) or not call_worker(handle, "safe_plan", plan=spec)):
        raise SiteConfigError("请仅提供不含地址、个人资料和凭据的页面标签。")
    return spec


def _existing(db, task, old, plan, group):
    """只对同一对象修改待执行项。授权前可重新核实已变化的字段值，不能替换原接口或记录。"""
    if not old:
        return set()
    if not old.get("functional") or (old["module"], old["operation"]) != (plan["module"], plan["operation"]):
        raise SiteConfigError("已有测试计划不能换模块、对象或测试方式，请保留本次运行记录。")
    run = task["run_id"]
    record, scope = access.private_state(db, run)
    if record["recovery"] in access.UNRESOLVED or scope["account"] != task["account_id"]:
        raise SiteConfigError("原记录存在待核实变更或身份已变，不能重新安排写入。")
    original = access.original(record)
    if record["permission"] != "ask":
        assert_original(original, group)
    else:
        try:
            assert_object(original, group)
        except ControlDenied as exc:
            raise SiteConfigError("身份或页面对象已经变化，请结束旧任务，不能替换原授权对象。") from exc
    done = {row[0] for row in db.execute("SELECT scenario FROM query_results WHERE run_id=?", (run,))}
    if not done:
        return done
    completed = {i: old["scenarios"][i - 1] for i in done}

    def purpose(case):
        """调整范围不能因更改深度、文案或规则把做过的同一操作重新提交。"""
        return case["field"], case["check"], case.get("other")

    performed = {purpose(c) for c in completed.values()}
    additions = [c for c in plan["scenarios"] if purpose(c) not in performed]
    if len(additions) + len(done) < max(done):
        raise SiteConfigError("请保留已执行场景的编号，不能移除位于其前面的全部待办。")
    plan["scenarios"] = [completed[n] if n in done else additions.pop(0)
                         for n in range(1, min(len(additions) + len(done), 30) + 1)]
    plan["omitted"].extend(c["name"] for c in additions)
    return done


def register(store, task, handle, data, observation):
    """从真实表单生成计划；不选择任何文件、不触发输入。只有本机卡可将待授权状态改为允许。"""
    from .browser_tasks import open_input_card
    run = task["run_id"]
    if task["account_id"] and not task["authenticated"]:
        raise SiteConfigError("请先按原身份核实受保护页面，再登记业务测试。")
    with store._transaction(mode="ro") as db:
        testing._test_state(db, run)
    spec = _safe_spec(handle, data)
    if spec.get("restore_run_id") and (len(spec["fields"]) != 1 or spec["checks"] != ["edit"]
                                       or spec["conversation"] or spec["exclude"] or spec["autosave"]):
        raise SiteConfigError("恢复时只选原运行的一个普通字段和 edit，不能混入新测试。")
    group = call_worker(handle, "functional_snapshot", spec=spec)
    with store._transaction() as db:
        state = testing._test_state(db, run)
        rules = functional_rules.resolve(db, state, task, spec, group)
        plan = design_cases(group, spec, rules=rules)
        plan.update(functional=True, environment=task["environment"])
        if source := spec.get("restore_run_id"):
            if len(plan["scenarios"]) != 1 or plan["scenarios"][0]["blocked"]:
                raise SiteConfigError("原字段无法唯一定位或不可安全修改，未准备恢复。")
            case = plan["scenarios"][0]
            restore_source(db, task, source, group, case)
            plan["operation"] = "恢复原值并复查"
            case["restore_only"] = True
            case["name"] = f"{case['field']} · 恢复原值并复查"
        done = _existing(db, task, json.loads(state["test_plan"]), plan, group)
        offered = [c for i, c in enumerate(plan["scenarios"], 1) if i not in done
                   and c["check"] != "display" and not c["blocked"]]
        permission, reason = access.prepare_access(db, task, spec, group, offered)
        db.execute("UPDATE exploration_runs SET test_plan=? WHERE run_id=?", (testing._json(plan), run))
        store._step(db, run, "read", "功能测试计划：" + "、".join(c["name"] for c in plan["scenarios"]), _utc_now())
        if permission == "ask":
            result = open_input_card(store, db, run, access.card_fields(db, task, state["deadline_at"]))
        else:
            if task["private_fields"]:
                db.execute("UPDATE browser_tasks SET private_fields=NULL WHERE run_id=?", (run,))
                db.execute("UPDATE runs SET status='running',reason=? WHERE run_id=?", (reason or "功能计划已更新。", run))
            result = {"run_id": run, "status": "running", "reason": (
                reason or "已核实当前测试环境的对应授权。") + "请直接 check_test 核对未完成的用例。"}
        return {**result, "plan": plan, "permission": permission}


def _show(case, observation, group):
    """复用现有表单检查。展示项与实际修改项在同一计划中各自计数。"""
    context = {"form_page": [observation.get("tab"), observation.get("navigation_key")],
               "baseline": observation.get("query_view", {})}
    result = testing._form_check(case, observation, context)
    if case["control"] == "file" and result["verdict"] == "passed":
        result["actual"] = "文件选择框可见，" + ("已核实原件" if group.get("attachment") else "原件未核实")
    result.update(path=[f"查看「{case['field']}」"], basis="当前控件、回填状态与页面约束",
                  object_ids=group["object_ids"], recovery="untouched", recovery_note="未写入。")
    return result


def _prepare(store, task, index, case):
    """领取一条用例并提交恢复点。原值与 pending 状态先于任何输入落盘，断线后不自动重试。"""
    from .browser_tasks import exploration_row, exploration_unavailable, task_row
    run = task["run_id"]
    with store._transaction() as db:
        live = task_row(db, run)
        state = exploration_row(db, run)
        if (live["claim_token"] != task["claim_token"] or live["phase"] != "acting"
                or exploration_unavailable(state)):
            return None
        record, scope = access.private_state(db, run)
        if db.execute("SELECT 1 FROM query_results WHERE run_id=? AND scenario=?", (run, index)).fetchone():
            return None
        reason = case["blocked"]
        if record["recovery"] in access.UNRESOLVED:
            reason = "前一项存在未核实写入或恢复冲突，本项未开始。"
        elif not access.authorized(db, live, record, scope):
            reason = reason or scope.get("readonly_reason") or "没有本次写入权限或授权已撤销，未尝试输入。"
        elif any(active or prior not in scope.get("previous", []) for prior, active in access.unresolved(db, live, scope)):
            reason = "另一运行正在修改此对象或产生了待核实变更，已停止本次写入。"
        group = access.original(record)
        if case["check"] != "display" and not reason:
            if source := scope["spec"].get("restore_run_id"):
                if record["permission"] != "once" or source not in scope.get("previous", []):
                    raise SiteConfigError("请在原对象的本机卡确认本次恢复。")
                scope["restore_from"] = restore_source(db, live, source, group, case)
            group["active_marker"] = uuid4().hex[:8]
            db.execute("""UPDATE functional_runs SET active_case=?,recovery='pending',baseline=?,
                         recovery_note='操作可能已生效，需先核实原对象，禁止重发。' WHERE run_id=?""",
                       (index, _seal(group, run + "/before"), run))
            db.execute("UPDATE exploration_runs SET step_count=step_count+1 WHERE run_id=?", (run,))
        return scope, record, reason, group


def _save(store, task, index, case, record, group, result):
    """判定、图片及恢复状态同一事务登记。后续阻塞不能抹掉之前未完成的恢复或已有残留。"""
    run = task["run_id"]
    version = result.pop("next_version", group["version"])
    recovery = result["recovery"]
    if recovery not in access.UNRESOLVED:
        group.pop("active_marker", None)
    with store._transaction() as db:
        step = testing._record_result(store, db, run, index, case, result)
        if not case.get("restore_only"):
            functional_rules.learn(db, task, case, result, step)
        if recovery == "untouched":
            # 受保护操作启动前的拒绝不改变此前的恢复结论。
            if record["recovery"] not in access.UNRESOLVED:
                db.execute("UPDATE functional_runs SET active_case=NULL,recovery=?,recovery_note=?,baseline=? WHERE run_id=?",
                           (record["recovery"], record["recovery_note"], record["baseline"], run))
            return
        if recovery in access.UNRESOLVED:
            db.execute("UPDATE functional_runs SET recovery=?,recovery_note=?,active_case=? WHERE run_id=?",
                       (recovery, result["recovery_note"], index, run))
            return
        if recovery == "unchanged" and record["recovery"] in {"restored", "residue"}:
            recovery = record["recovery"]
        group["version"] = version
        db.execute("""UPDATE functional_runs SET recovery=?,recovery_note=?,active_case=NULL,baseline=? WHERE run_id=?""",
                   (recovery, result["recovery_note"] if recovery == result["recovery"] else record["recovery_note"],
                    _seal(group, run + "/before"), run))


def _blocked(reason, pending):
    """故障发生时不把未知写入记成普通跳过，保留重启后仍可核实的线索。"""
    return {"verdict": "error" if pending else "blocked", "actual": reason,
            "expected": "核实当前对象后执行计划内操作", "recovery": "pending" if pending else "untouched",
            "recovery_note": "需核实原对象，禁止重发。" if pending else "未开始写入。",
            "image_note": "原浏览器现场不可用，未能安全截取。"}


def check(store, task, handle, observation, scenario, capture):
    """按用例检查停止、预算和授权，将写前重读经过记到本项路径。中断后不重发。"""
    run = task["run_id"]
    with store._transaction(mode="ro") as db:
        plan = json.loads(testing._test_state(db, run)["test_plan"])
        record, scope = access.private_state(db, run)
    cases = plan["scenarios"]
    if scenario is not None and (type(scenario) is not int or scenario < 1 or scenario > len(cases)):
        raise SiteConfigError("请使用当前功能计划中从 1 开始的用例序号。")
    if record["permission"] == "ask":
        raise SiteConfigError("请在当前对话的本机卡完成选择，不能在工具参数中批准。")
    verified = False
    stopped = ""
    started = monotonic()
    for number, case in enumerate(cases, 1):
        if scenario is not None and number != scenario:
            continue
        if monotonic() - started > 35:
            break
        ready = _prepare(store, task, number, case)
        if not ready:
            continue
        scope, record, reason, group = ready
        display = case["check"] == "display"
        photograph = False
        if display:
            result = _show(case, observation, group)
            photograph = capture or result["verdict"] != "passed"
        elif stopped and not reason:
            result = _blocked(stopped, False)
            result["image_note"] = "本项未开始，未重复截取前一项现场。"
        else:
            checked = False
            reentry_note = ""
            try:
                # 在首次可能写入前先证实原记录能独立重读。无法重进的弹窗不允许试写。
                if not reason and not verified:
                    fresh = call_worker(handle, "functional_snapshot", spec=scope["spec"], previous=group,
                                        reload=not scope["spec"]["conversation"])
                    assert_original(group, fresh)
                    reentry_note = fresh.get("reentry_note", "")
                    verified = True
                checked = not reason
                lease = {"database": str(store.db_path.absolute()), "run": run,
                         "number": number, "claim": task["claim_token"]}
                result = call_worker(handle, "functional_case", spec=scope["spec"], baseline=group, case=case,
                                     restore_from=scope.get("restore_from"),
                                     marker=group.get("active_marker", ""), lease=lease, blocked=reason, capture=capture)
            except BrowserTaskError as exc:
                if checked or reason:
                    result = _blocked(str(exc), checked)
                else:
                    result = _blocked("写入前核验未通过，" + str(exc), False)
                    result["path"] = ["写入前核对原对象" if scope["spec"]["conversation"] else "写入前重新进入原页面"]
                    photograph = True
                stopped = f"用例 {number} 未完成，本项未开始。{result['actual']}"
            if reentry_note:
                result.setdefault("path", []).insert(0, "写入前" + reentry_note)
        if photograph:
            try:
                picture = call_worker(handle, "field_photo", label=case["field"])
            except BrowserTaskError:
                picture = None
            if picture:
                result["photos"] = [picture]
                result.pop("image_note", None)
            else:
                result["image_note"] = "当前字段缺失或不能安全截取，已保留脱敏状态。"
        _save(store, task, number, case, record, group, result)
    with store._transaction(mode="ro") as db:
        report = testing.test_report(db, run)
    reason = "请继续 check_test 执行剩余场景。" if report["pending"] else "计划中各项均已记录，直接 finish_tests 汇总。"
    return {"run_id": run, "status": "running", "test": report, "reason": reason}
